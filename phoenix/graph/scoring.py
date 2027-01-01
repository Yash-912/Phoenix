"""Deterministic evidence-weighted scoring (Slice 2.4, Step B).

The LLM may DESCRIBE hypotheses (see schemas.py). Only this module decides
how much to BELIEVE them — pure code, no model calls, fully unit-testable.

Rule (V1, deliberately simple):
  score = 0.4*prom + 0.3*loki + 0.3*docker + 0.15*health + 0.15*deploy
          + agreement_bonus - contradiction_penalty
  clamped to [0, 1], with a full breakdown dict for the audit trail.
"""

from __future__ import annotations

import re

from phoenix.graph.schemas import Hypothesis

PROM_WEIGHT = 0.4
LOKI_WEIGHT = 0.3
DOCKER_WEIGHT = 0.3
HEALTH_WEIGHT = 0.15
DEPLOYMENTS_WEIGHT = 0.15
AGREEMENT_BONUS = 0.2
CONTRADICTION_PENALTY = 0.3

SOURCE_PROM = "query_prometheus"
SOURCE_LOKI = "query_loki"
SOURCE_DOCKER = "get_container_state"
SOURCE_HEALTH = "inspect_health"
SOURCE_DEPLOYMENTS = "get_recent_deployments"

SOURCE_WEIGHTS: dict[str, float] = {
    SOURCE_PROM: PROM_WEIGHT,
    SOURCE_LOKI: LOKI_WEIGHT,
    SOURCE_DOCKER: DOCKER_WEIGHT,
    SOURCE_HEALTH: HEALTH_WEIGHT,
    SOURCE_DEPLOYMENTS: DEPLOYMENTS_WEIGHT,
}

SOURCE_SIGNAL_KEYS: dict[str, str] = {
    SOURCE_PROM: "has_prometheus_signal",
    SOURCE_LOKI: "has_loki_signal",
    SOURCE_DOCKER: "has_docker_signal",
    SOURCE_HEALTH: "has_health_signal",
    SOURCE_DEPLOYMENTS: "has_deploy_signal",
}

CATEGORY_KEYWORDS: dict[str, list[str]] = {
    "crash": ["down", "exit", "dead", "oom", "crash", "restart", "servicedown", "up==0"],
    # No "5xx" / "error rate" / "HighErrorRate": a bad deploy, a crash loop, a
    # config error and a blip all return 5xx, so they show that something is
    # wrong and not that the service is overloaded. They also match without any
    # error having happened -- the status class is a label on http_requests_total,
    # so "5xx" is in that read whenever the series exists -- which scored an
    # ambiguous blip at the restart threshold. Whether 5xx is present now is
    # measured by symptom.py and checked before and after any restart.
    "overload": ["latency", "slow", "p95", "highlatency", "cpu", "memory", "overload"],
    "deploy": ["deploy", "version", "release", "image", "rollout"],
    "config": ["config", "pool", "timeout", "connection", "env var", "setting"],
    "network": ["network", "connection refused", "dns", "unreachable", "timeout"],
    # Specific enough to separate a query regression from generic "overload":
    # a request duration climbing on one endpoint, not system-wide CPU/memory
    # pressure. Keywords match what query_prometheus/query_loki evidence
    # actually carries (request duration metric names, slow-request log lines)
    # rather than code identifiers, which scoring must never see -- the LLM
    # names the category, the evidence has to independently support it.
    "slow_query": [
        "request_duration", "queryseconds", "query_seconds", "db_query", "slowquery",
        "slow query", "slow", "p99", "full table", "fullscan", "sequential scan", "seq scan",
        # Postgres's own slow-statement log line ("duration: 1023.4 ms  statement: ...")
        # as shipped to Loki by log_min_duration_statement.
        "duration:", "statement:",
    ],
    # Distinct from "overload" for the same reason: a monotonically growing
    # working set over many samples is a different signal than a single
    # high-CPU/high-latency reading, and conflating them would let a one-off
    # spike satisfy a leak hypothesis.
    "memory_leak": [
        "memory leak", "leak", "leaking", "growing", "unbounded", "resident memory",
        "resident_memory", "working set", "working_set", "rss", "monotonic", "evict",
    ],
    "unknown": [],
}


def _is_failure(payload) -> bool:
    """True of the error envelope the five read-only tools write when a read fails.

    Four of them write it flat -- phoenix/tools/prometheus_tool.py, loki_tool.py,
    docker_tool.py and deploy_tool.py all return
    ``{"status": "error", "error": <message>}`` -- and inspect_health nests one
    under container and one under app, so the same envelope arrives a level down
    in the one tool that asks two systems a question.

    Both parts of the envelope are required. A status field alone is not a
    failure: a successful Prometheus response says "status": "success" at the
    top and a metric inside its data can be labelled status="error" all day, and
    a payload that only looked like a failure would be discarded as if the read
    had never happened.
    """
    return isinstance(payload, dict) and payload.get("status") == "error" and "error" in payload


# Blocks the tools add from their own range reads. An empty instant result that carries
# one still holds a measurement, so it is kept.
_MEASURED_BLOCKS = ("latency_measure", "memory_trend")


def _is_no_data(payload) -> bool:
    """True of a successful Prometheus or Loki response that matched nothing.

    An empty result says the query selected no series or stream, which is as true of a
    job or selector that is wrong as of a service that is quiet. It is no evidence
    either way, so it is dropped like a failed read: it must not count as "looked and
    found nothing" (the contradiction penalty) and must never read as healthy.

    Not part of _is_usable: the read did not fail, and the investigation's own counts of
    what was read keep treating it as a read. Only the scorer ignores it.
    """
    if not isinstance(payload, dict) or payload.get("status") != "success":
        return False
    if any(block in payload for block in _MEASURED_BLOCKS):
        return False
    data = payload.get("data")
    return isinstance(data, dict) and data.get("result") == []


def _is_usable(evidence_item: dict) -> bool:
    """Usable = the read returned something, rather than failing.

    A failure is not a weaker measurement, it is no measurement. What it carries
    is the transport's own complaint -- "Connection refused", "Read timed out" --
    and both are network keywords below, so scoring a failure would let a broken
    read satisfy the network category, count toward sources_supporting, and
    suppress the contradiction penalty for a hypothesis that nothing observed.
    A failed measurement making a guess look better-supported than no measurement
    at all is the one direction this module must never be wrong in.

    So a payload is dropped when it is itself the error envelope, and when every
    sub-read nested one level inside it is: that is inspect_health having reached
    neither the container nor the app, which is a read that reached nothing. A
    read that answered on any one channel is kept -- inspect_health that reached
    the container but not /health still measured the container, and throwing that
    away over a missing health probe would cost the crash signal this whole
    module exists to find.
    """
    raw = evidence_item.get("raw_data", {})
    if not isinstance(raw, dict):
        return True
    if _is_failure(raw):
        return False
    sub_reads = [value for value in raw.values() if isinstance(value, dict)]
    return not (sub_reads and all(_is_failure(sub_read) for sub_read in sub_reads))


# The request target in an HTTP access-log line, e.g. "POST /chaos/slow/enable HTTP/1.1".
_REQUEST_LINE = re.compile(r'"(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) \S+ (HTTP/\d(?:\.\d)?)"')

# Fields whose value is what the caller asked for, not something observed: the
# handler label of a request metric is a URL path, and __name__ is the series the
# query named. Every service exports process_resident_memory_bytes and the latency
# histogram, so their names would match a keyword whatever the reading was.
_PATH_LABELS = frozenset({"handler", "__name__"})


def _content_values(payload) -> list[str]:
    """Scalar leaf values of a payload, field names discarded.

    A URL path is dropped wherever it is recognisable: the request target of an
    access-log line, and the value of a request metric's handler label. It is
    whatever the caller asked for, and the reset and chaos scripts call endpoints
    named /chaos/slow/disable and /chaos/leak/start, so scoring it would let the
    harness's own requests satisfy a category keyword. The method, protocol and
    status code of a request line are kept; they were observed.
    """
    if isinstance(payload, dict):
        return [
            text
            for key, value in payload.items()
            if key not in _PATH_LABELS
            for text in _content_values(value)
        ]
    if isinstance(payload, (list, tuple)):
        return [text for value in payload for text in _content_values(value)]
    return [_REQUEST_LINE.sub(r'"\1 \2"', str(payload))]


def _runtime_view(payload):
    """A payload with each docker-inspect object reduced to its runtime State.

    `docker inspect` returns the container's static configuration (HostConfig,
    Config, Mounts, ...) next to the one subtree that says what the container
    is doing, State. The static part is full of text that was never evidence:
    HostConfig.MaskedPaths alone lists /proc/latency_stats and
    /proc/timer_stats for every container ever started, and those satisfied
    the latency and slow keywords for a service that was perfectly healthy.
    Scoring State only keeps the crash/restart signal this tool exists to
    provide and drops the configuration it never described.

    Recognised by the pair State + HostConfig, which docker inspect always
    returns together; any other payload is returned unchanged, so test
    fixtures and the other tools' shapes are not affected.
    """
    if isinstance(payload, dict):
        if "State" in payload and "HostConfig" in payload:
            return payload["State"]
        return {key: _runtime_view(value) for key, value in payload.items()}
    if isinstance(payload, (list, tuple)):
        return [_runtime_view(value) for value in payload]
    return payload


# Verdicts correlation.correlate gives a deployment it measured to be unrelated
# to the incident's onset. The two "unknown" verdicts are deliberately absent: a
# gap in what the tool could read is not a ruling out, and treating it as one
# would drop evidence the run has no way to replace.
_RULED_OUT_BY_TIME = frozenset({"too_far_before", "after_incident", "superseded"})


def _in_scope_view(payload):
    """A payload with the deployments the tool ruled out by time removed.

    get_recent_deployments returns the service's recent history, each marker
    annotated with how it relates to this incident's start. A marker the tool
    itself measured as too far before, or after, the incident is history, not
    evidence of a cause; its tag and config still carry category keywords
    ("slow-query", a release tag), and scoring them would let a deployment from days ago
    support a diagnosis of an incident it had nothing to do with. Dropping it
    here, from the text that is matched, leaves the tool's output untouched.
    """
    if isinstance(payload, dict):
        view = {key: _in_scope_view(value) for key, value in payload.items()}
        deployments = view.get("deployments")
        if isinstance(deployments, list):
            view["deployments"] = [
                entry for entry in deployments
                if not (isinstance(entry, dict) and entry.get("correlation") in _RULED_OUT_BY_TIME)
            ]
        return view
    if isinstance(payload, (list, tuple)):
        return [_in_scope_view(value) for value in payload]
    return payload


def _blob(evidence_item: dict) -> str:
    """Lowercased content of one evidence item for keyword matching:
    raw_data's leaf values only.

    ``summary`` is excluded entirely -- it is always ``f"{tool_name}({call
    arguments})"`` (see nodes.py), so even with the tool-name label stripped
    it still carries the LLM's own query arguments (e.g. the PromQL it chose
    to write), never the data that came back. Letting it in would score the
    LLM's own wording of its request as evidence, regardless of what was
    actually observed. A label -- or the LLM's choice of what to ask for --
    must never satisfy a category keyword on its own; only returned data can.
    """
    try:
        values = _content_values(_in_scope_view(_runtime_view(evidence_item.get("raw_data", {}))))
    except RecursionError:
        values = []
    return "\n".join(values).lower()


def _deployed_tags(usable: list[dict]) -> list[str]:
    """The release tags the deployment markers in this evidence recorded, lowercased.

    A tag is the user's own string, so no list of tags can be written into Phoenix. The markers
    the deployment tool returned name them instead, and a deploy hypothesis is supported by the
    running container, the logs or the health answer carrying a tag a recorded deployment put
    there. Markers ruled out by time are left out, as they are from the matched text.
    """
    tags = []
    for item in usable:
        if item.get("source") != SOURCE_DEPLOYMENTS:
            continue
        deployments = _in_scope_view(item.get("raw_data")).get("deployments") if isinstance(item.get("raw_data"), dict) else None
        for marker in deployments if isinstance(deployments, list) else []:
            image = marker.get("image_tag") if isinstance(marker, dict) else None
            tag = str(image).rsplit(":", 1)[-1].strip().lower() if image else ""
            if len(tag) >= 2 and tag not in tags:
                tags.append(tag)
    return tags


def _supports(blob: str, category: str, extra_keywords: list[str] = ()) -> bool:
    keywords = [*CATEGORY_KEYWORDS.get(category, []), *(extra_keywords if category == "deploy" else [])]
    if not keywords:
        return False
    return any(kw in blob for kw in keywords)


def _measured_memory_growth(usable: list[dict]) -> bool:
    """True when a Prometheus read carries a memory_trend the tool measured and
    judged sustained growth.

    Only the typed field counts, and only on a usable query_prometheus item:
    that is where the observer attaches the measurement
    (phoenix/tools/memory_tool.py), so a block turning up anywhere else is not a
    measurement and is not credited.
    """
    for item in usable:
        if item.get("source") != SOURCE_PROM:
            continue
        raw = item.get("raw_data")
        trend = raw.get("memory_trend") if isinstance(raw, dict) else None
        if isinstance(trend, dict) and trend.get("sustained_growth") is True:
            return True
    return False


def _measured_slowdown(usable: list[dict]) -> bool:
    """True when a Prometheus read carries a latency_measure the tool measured and
    judged a sustained slowdown.

    Only the typed field counts, and only on a usable query_prometheus item: that
    is where the observer attaches the measurement (phoenix/tools/latency_tool.py),
    so a block turning up anywhere else is not a measurement and is not credited.
    """
    for item in usable:
        if item.get("source") != SOURCE_PROM:
            continue
        raw = item.get("raw_data")
        measure = raw.get("latency_measure") if isinstance(raw, dict) else None
        if isinstance(measure, dict) and measure.get("sustained_slow") is True:
            return True
    return False


def score_hypothesis(evidence: list[dict], hypothesis: Hypothesis) -> tuple[float, dict]:
    """Score one hypothesis against all evidence. Returns (score, breakdown).

    A memory_leak hypothesis is the one category whose Prometheus signal is not
    a keyword match. A keyword on a memory metric cannot tell a growing series
    from a flat one -- the metric's name is in both -- and a chaos endpoint's
    name in a request-count label says only that someone called it. So for this
    category the Prometheus signal is the measured trend, or nothing. The other
    sources still match on keywords as before; this only stops an unmeasured
    claim from clearing the routing threshold on its own.
    """
    usable = [e for e in evidence if _is_usable(e) and not _is_no_data(e.get("raw_data"))]
    blobs_by_source: dict[str, list[str]] = {src: [] for src in SOURCE_WEIGHTS}
    for item in usable:
        src = item.get("source", "")
        if src in blobs_by_source:
            blobs_by_source[src].append(_blob(item))

    tags = _deployed_tags(usable)
    signals = {
        src: 1 if any(_supports(b, hypothesis.category, tags) for b in blobs) else 0
        for src, blobs in blobs_by_source.items()
    }

    if hypothesis.category == "memory_leak":
        signals[SOURCE_PROM] = 1 if _measured_memory_growth(usable) else 0
    # Same reasoning for a slow query: the latency histogram's name is in every
    # service's reading, so a keyword match on it passes any service. Only a
    # measured, sustained p95 above the alert's threshold can.
    if hypothesis.category == "slow_query":
        signals[SOURCE_PROM] = 1 if _measured_slowdown(usable) else 0

    sources_supporting = sum(signals.values())
    agreement_bonus = AGREEMENT_BONUS if sources_supporting >= 2 else 0.0

    # Contradiction: we looked thoroughly (usable evidence from >=2 distinct
    # sources) but NOTHING matches this hypothesis -> penalize the guess.
    distinct_sources_with_data = sum(1 for blobs in blobs_by_source.values() if blobs)
    contradiction_penalty = (
        CONTRADICTION_PENALTY
        if (sources_supporting == 0 and distinct_sources_with_data >= 2 and hypothesis.category != "unknown")
        else 0.0
    )

    raw_score = (
        sum(SOURCE_WEIGHTS[src] * hit for src, hit in signals.items())
        + agreement_bonus
        - contradiction_penalty
    )
    score = round(max(0.0, min(1.0, raw_score)), 4)

    breakdown = {
        **{key: signals[src] for src, key in SOURCE_SIGNAL_KEYS.items()},
        "sources_supporting": sources_supporting,
        "agreement_bonus": agreement_bonus,
        "contradiction_penalty": contradiction_penalty,
        "weights": {
            "prometheus": PROM_WEIGHT,
            "loki": LOKI_WEIGHT,
            "docker": DOCKER_WEIGHT,
            "health": HEALTH_WEIGHT,
            "deploy": DEPLOYMENTS_WEIGHT,
        },
        "category": hypothesis.category,
    }
    if hypothesis.category == "memory_leak":
        breakdown["prometheus_signal_basis"] = "measured_memory_trend"
    if hypothesis.category == "slow_query":
        breakdown["prometheus_signal_basis"] = "measured_latency"
    return score, breakdown


def score_all(evidence: list[dict], hypotheses: list[Hypothesis]) -> list[tuple[Hypothesis, float, dict]]:
    """Score every hypothesis, sorted best-first. Empty input -> []."""
    scored = [(h, *score_hypothesis(evidence, h)) for h in hypotheses]
    scored.sort(key=lambda t: t[1], reverse=True)
    return scored


def top_confidence(evidence: list[dict], hypotheses: list[Hypothesis]) -> float:
    """Overall confidence = best hypothesis score, or 0.0 if none."""
    scored = score_all(evidence, hypotheses)
    return scored[0][1] if scored else 0.0
