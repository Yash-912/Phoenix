"""No lab service name, port or version is written into the graph, its policy, its prompts,
verification or the health tool, and no verification URL defaults to localhost.

Two scans, and neither skips a file quietly:

1. The strict modules (the prompts, the policy, verification, the health tool and the
   rest of the incident path) are scanned with no exemption at all.
2. Every other non-test module of the graph and the tools is scanned too. The few that
   still hold lab data are named in DEFERRED with the ticket that removes the data, and
   a test fails when an entry has nothing left to defer, so the list can only shrink.
"""

import re
from pathlib import Path

PHOENIX = Path(__file__).resolve().parents[1]

LAB_SERVICES = "api-gateway|auth-service|demo-checkout|checkout-service|payment-service|worker-service"
LAB_REFERENCE = re.compile(
    rf"\b(?:{LAB_SERVICES})\b"          # a lab service name
    r"|\b800[1-5]\b|\b9100\b"           # a lab service port
    r"|\bv1[0-9]\b"                     # a lab release version
    r"|\b(?:CHECKOUT|AUTH|PAYMENT|WORKER|GATEWAY)_PORT\b"
)
LOCAL_DEFAULT = re.compile(r"localhost|127\.0\.0\.1|0\.0\.0\.0")

STRICT = (
    "graph/llm_client.py",
    "graph/remediation_policy.py",
    "graph/verification.py",
    "graph/nodes.py",
    "graph/graph.py",
    "graph/replay.py",
    "graph/watcher.py",
    "graph/persist.py",
    "graph/investigation.py",
    "graph/symptom.py",
    "graph/tier3_nodes.py",
    "tools/health_tool.py",
    "tools/docker_tool.py",
    "tools/prometheus_tool.py",
    "tools/loki_tool.py",
    "tools/latency_tool.py",
    "tools/error_rate_tool.py",
    "tools/memory_tool.py",
    "tools/observer_config.py",
)

# Where verification looks: no localhost default may sit in these.
NO_LOCAL_DEFAULTS = ("graph/verification.py", "tools/health_tool.py", "graph/remediation_policy.py")

# Module -> (what it still holds, the ticket that removes it). Nothing else is exempt.
DEFERRED = {
    "graph/rollback_target.py": ("the known-good version v17", "ticket 16: targets come from markers"),
    "graph/config_rollback_target.py": ("the known-good value table for auth-service", "ticket 17: targets come from snapshots"),
    "graph/scoring.py": ("v17 and v18 as deploy keywords", "ticket 22: contract, with the scoring decision"),
    "tools/remediation_tool.py": ("the restart, rollback and config allowlists", "tickets 13 and 22: the actuator replaces them"),
}


def _modules():
    for folder in ("graph", "tools"):
        for path in sorted((PHOENIX / folder).glob("*.py")):
            if path.name.startswith("test_") or path.name == "conftest.py":
                continue
            yield path.relative_to(PHOENIX).as_posix(), path.read_text(encoding="utf-8")


def _text(rel):
    return (PHOENIX / rel).read_text(encoding="utf-8")


def test_the_scan_sees_the_modules_it_claims_to_guard():
    seen = {rel for rel, _ in _modules()}
    assert set(STRICT) | set(DEFERRED) | set(NO_LOCAL_DEFAULTS) <= seen


def test_the_strict_modules_name_no_lab_service_port_or_version():
    offenders = {rel: sorted(set(LAB_REFERENCE.findall(_text(rel)))) for rel in STRICT}
    assert {rel: hits for rel, hits in offenders.items() if hits} == {}


def test_every_other_module_is_clean_or_deferred_by_name():
    offenders = {}
    for rel, text in _modules():
        if rel in STRICT or rel in DEFERRED:
            continue
        hits = sorted(set(LAB_REFERENCE.findall(text)))
        if hits:
            offenders[rel] = hits
    assert offenders == {}


def test_every_deferred_module_still_holds_what_it_defers():
    stale = [rel for rel in DEFERRED if not LAB_REFERENCE.search(_text(rel))]
    assert stale == [], f"remove from DEFERRED, its data is gone: {stale}"


def test_no_verification_url_defaults_to_localhost():
    offenders = {rel: LOCAL_DEFAULT.findall(_text(rel)) for rel in NO_LOCAL_DEFAULTS}
    assert {rel: hits for rel, hits in offenders.items() if hits} == {}


def test_verification_and_the_health_tool_hold_no_url_literals():
    offenders = {rel: re.findall(r"https?://", _text(rel)) for rel in ("graph/verification.py", "tools/health_tool.py")}
    assert {rel: hits for rel, hits in offenders.items() if hits} == {}
