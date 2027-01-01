"""Polls for incidents nobody has investigated yet, and runs the graph on each.

This is the piece that was missing for Phoenix to be autonomous end to end.
phoenix/api creates an incident row when Alertmanager fires; nothing after
that point ever called the graph -- every investigation in this lab so far was
started by a human running `python -m phoenix.graph.graph <id> <service>` by
hand. "Detect" worked; "investigate" needed a person to notice and type a
command. This closes that gap without changing phoenix/api or its container:
it is a second host-side process, run the same way the graph itself is run,
that asks persist.list_unhandled_incidents() what needs starting and starts it.

**Why a poller instead of calling the graph from inside the API request.**
The API container doesn't have the graph's code, its dependencies (langgraph,
openai, the LLM credentials), or network reach to the lab the way this process
does -- the graph runs host-side against localhost-mapped ports, same as every
chaos script, and persist.py's own docstring records that as the deliberate
split between the two services' failure domains. Polling from here needs
nothing added to the API image and crosses no boundary that wasn't already
crossed by running the graph manually.

**Why oldest-unhandled rather than a push from the webhook.** A push would
still need the two processes to agree on a transport (HTTP callback, a queue,
a signal) and to handle the webhook succeeding while the push fails. A poll
against list_unhandled_incidents() needs none of that: the audit trail already
is the record of what has been investigated, so asking "what has no audit row"
on an interval is sufficient and NEVER double-starts a run that already has
one row, even across a watcher restart.

**Why one incident at a time.** Running two investigations concurrently means
sharing nothing that isn't already safe to share (persist's pool is) and
budgeting LLM spend across both at once, which the guardrails were not built
for. A queue of N incidents finishes N times slower this way, which is the
accepted cost of not having to reason about concurrent token budgets yet.

Usage: python -m phoenix.graph.watcher
"""

from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass

from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from phoenix import actuator
from phoenix.config import load_or_exit
from phoenix.graph import approvals, safety_policy, soak
from phoenix.graph.graph import build_graph
from phoenix.graph.memory import remember_run
from phoenix.graph.persist import close_persistence, list_unhandled_incidents, max_incident_id, record_audit
from phoenix.graph.state import AgentState
from phoenix.tools import observer_config

POLL_INTERVAL_SECONDS = int(os.environ.get("PHOENIX_WATCH_INTERVAL_SECONDS", "10"))

# A run that fails is tried again a bounded number of times, each after a longer wait,
# and then marked failed. Without a bound, an incident whose run keeps failing (the LLM
# provider down, a rate limit, a bug in one node) is started again on every poll for
# ever: it never reaches a terminal state, spends a call per poll on a provider that is
# already refusing, and its first failure is buried under the repeats.
DEFAULT_MAX_FAILURES = 3
DEFAULT_BACKOFF_BASE_SECONDS = 30.0
BACKOFF_CAP_SECONDS = 600.0


def _max_failures_from_env() -> int:
    try:
        value = int(os.environ.get("PHOENIX_WATCH_MAX_FAILURES", ""))
    except ValueError:
        return DEFAULT_MAX_FAILURES
    return value if value >= 1 else DEFAULT_MAX_FAILURES


def _backoff_base_from_env() -> float:
    try:
        value = float(os.environ.get("PHOENIX_WATCH_BACKOFF_SECONDS", ""))
    except ValueError:
        return DEFAULT_BACKOFF_BASE_SECONDS
    return value if value > 0 else DEFAULT_BACKOFF_BASE_SECONDS


MAX_FAILURES = _max_failures_from_env()
BACKOFF_BASE_SECONDS = _backoff_base_from_env()

_now = time.monotonic


@dataclass
class _Failure:
    service_name: str
    count: int = 0
    next_at: float = 0.0
    gave_up: bool = False


# incident id -> its failures so far. In-process, like _paused: the durable record of
# giving up is the investigation_failed audit row, which takes the incident out of
# list_unhandled_incidents for good, so a restarted watcher does not start over.
_failures: dict[int, _Failure] = {}

# approval id -> (incident id, the compiled app, its thread config). A run that
# asked for an approval is held here, in this process, until the decision lands.
# MemorySaver is in-process, so a restart drops these runs. Their requests then
# expire, and an expiry is an escalation, never an approval.
_paused: dict[int, tuple[int, object, dict]] = {}


def poll_once(after_id: int = 0) -> list[int]:
    """Run every incident newer than `after_id` with no investigation yet.
    Returns the ids it started.

    A single pass is the unit this module is tested against: run_forever is a
    thin loop around it, and nothing here has to fake time passing to be
    exercised.

    One incident's exception does not cancel the rest of the batch, on the
    same reasoning the observer applies to a malformed tool call: whatever is
    wrong with one incident's run is not evidence that the next one would fail
    the same way, and silently never trying it would be a worse answer than
    the run it could not complete.
    """
    started: list[int] = []
    # Read once per pass. A bad configuration raises here, so the watcher stops
    # rather than starting investigations under a policy nobody checked.
    policy_mode = safety_policy.load_config().execution_policy
    todo = list(list_unhandled_incidents(after_id))
    # An outage run has audit rows, so the query above no longer returns it; the
    # failure record is what brings it back for its next attempt.
    listed = {incident_id for incident_id, _ in todo}
    todo += [
        (incident_id, record.service_name)
        for incident_id, record in sorted(_failures.items())
        if incident_id not in listed
    ]
    for incident_id, service_name in todo:
        record = _failures.get(incident_id)
        if record is not None and (record.gave_up or _now() < record.next_at):
            continue
        if record is None:
            print(f"[watcher] incident {incident_id} ({service_name}) has no investigation yet -- starting one")
        else:
            print(f"[watcher] incident {incident_id} ({service_name}) retrying after failure {record.count}")
        started.append(incident_id)
        app = None
        config = {"configurable": {"thread_id": str(incident_id)}}
        try:
            app = build_graph(checkpointer=MemorySaver())
            result = app.invoke(
                AgentState(incident_id=incident_id, service_name=service_name, policy_mode=policy_mode),
                config,
            )
            _handle_result(incident_id, app, config, result)
        except Exception as exc:
            print(f"[watcher] incident {incident_id} raised {type(exc).__name__}: {exc}")
            _note_failure(incident_id, service_name, f"{type(exc).__name__}: {exc}", _retry_safe_after_exception(app, config))
    return started


def _has_acted(values) -> bool:
    """Whether a run's state shows it changed something: a remediation attempted, a
    branch pushed or a PR opened. Running the investigation again would repeat it."""
    get = values.get if isinstance(values, dict) else lambda key: getattr(values, key, None)
    return bool(get("remediation_attempts") or get("worktree_branch") or get("pr_result"))


def _retry_safe_after_exception(app, config: dict) -> bool:
    """Whether a run that raised can be started again without repeating an action.

    The answer is read from the run's own checkpoint, which holds the state as of the
    last node that finished. No graph at all (build_graph raised) means nothing ran, so
    it is safe. A checkpoint that cannot be read is not evidence of "nothing happened",
    and a retry of a run that may have restarted a container is the worse error, so it
    counts as possibly acted.
    """
    if app is None:
        return True
    try:
        values = app.get_state(config).values
    except Exception:  # noqa: BLE001 - an unreadable checkpoint is treated as "may have acted"
        return False
    return not _has_acted(values)


def _backoff(failures: int) -> float:
    """Seconds to wait after the `failures`-th failure: doubling, up to a cap."""
    return min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (failures - 1))


def _note_failure(incident_id: int, service_name: str, error: str, retry_safe: bool = True) -> None:
    """Count a failed run, schedule its next attempt, or give up and say so.

    Giving up writes an investigation_failed audit row: that is the incident's
    terminal outcome, it is what keeps list_unhandled_incidents from returning the
    incident again, and it states how many attempts were made and what the last one
    died of. A run that is not retry_safe has already acted on the system (a restart,
    a pushed branch), and running the whole investigation again would repeat that
    action, so it is given up on at once.
    """
    record = _failures.setdefault(incident_id, _Failure(service_name))
    record.count += 1
    if retry_safe and record.count < MAX_FAILURES:
        wait = _backoff(record.count)
        record.next_at = _now() + wait
        print(f"[watcher] incident {incident_id} failed ({record.count}/{MAX_FAILURES}): {error} -- retrying in {wait:.0f}s")
        return
    record.gave_up = True
    reason = (
        f"the investigation failed {record.count} time(s), last with: {error}"
        if retry_safe
        else f"the investigation failed after it had already acted, so it was not run again: {error}"
    )
    print(f"[watcher] incident {incident_id} marked failed: {reason}")
    record_audit(
        incident_id, "watcher", "investigation_failed",
        {"attempts": record.count, "max_failures": MAX_FAILURES, "error": error, "retry_safe": retry_safe},
        reason,
    )


def _handle_result(incident_id: int, app, config: dict, result) -> None:
    """Hold a run that paused for an approval, or report one that finished."""
    interrupts = result.get("__interrupt__") if isinstance(result, dict) else None
    if interrupts:
        approval_id = interrupts[0].value["approval_id"]
        _paused[approval_id] = (incident_id, app, config)
        _failures.pop(incident_id, None)
        print(f"[watcher] incident {incident_id} paused, waiting on approval {approval_id}")
        return
    status = result.get("status") if isinstance(result, dict) else getattr(result, "status", None)
    if status == "llm_unavailable":
        get = result.get if isinstance(result, dict) else lambda key: getattr(result, key, None)
        # Safe to run again only if the run changed nothing: no remediation attempted
        # and no branch pushed. An outage after either is a stop, not a retry.
        retry_safe = not _has_acted(result)
        _note_failure(incident_id, get("service_name") or "", get("escalation_reason") or "the LLM was unavailable", retry_safe)
        return
    _failures.pop(incident_id, None)
    remember_run(result)
    print(f"[watcher] incident {incident_id} finished: status={status}")
    if status in ("escalated", "insufficient_evidence"):
        get = result.get if isinstance(result, dict) else lambda key: getattr(result, key, None)
        print(f"[watcher] incident {incident_id} reason={get('escalation_reason')}")
        report = get("evidence_report") or {}
        if report.get("summary"):
            print(f"[watcher] incident {incident_id} {report['summary']}")


def resume_answered() -> list[int]:
    """Expire overdue requests, then resume each paused run whose request is decided.

    A request still pending is left alone. A decided or expired one is resumed, and
    the resumed node reads the decision from the database itself, so this function
    decides nothing. An expired request resumes into an escalation. Returns the
    approval ids resumed.
    """
    try:
        for row in approvals.expire_stale_approvals():
            record_audit(
                row["incident_id"], "watcher", "approval_expired",
                {"approval_id": row["id"], "action": row["action"], "container": row["container"]},
                "no one answered in time, so this is an escalation, not an approval",
            )
    except approvals.ApprovalStoreError as exc:
        print(f"[watcher] could not expire overdue approvals this pass: {exc}")

    resumed: list[int] = []
    for approval_id, (incident_id, app, config) in list(_paused.items()):
        try:
            row = approvals.read_approval(approval_id)
        except approvals.ApprovalStoreError as exc:
            print(f"[watcher] approval {approval_id} could not be read, will retry: {exc}")
            continue
        if row is not None and row["status"] == "pending":
            continue
        del _paused[approval_id]
        resumed.append(approval_id)
        state = row["status"] if row else "missing"
        print(f"[watcher] approval {approval_id} is {state} -- resuming incident {incident_id}")
        try:
            result = app.invoke(Command(resume=approval_id), config)
            _handle_result(incident_id, app, config, result)
        except Exception as exc:
            print(f"[watcher] incident {incident_id} raised on resume {type(exc).__name__}: {exc}")
    return resumed


def run_soak_pass() -> None:
    """Check the markers whose soak window has ended. Never raises: a pass that cannot run
    (no database, no configuration) leaves every marker unverified and is tried again."""
    try:
        settled = soak.check_active_config()
    except Exception as exc:  # noqa: BLE001 - the soak check must never stop the watcher
        print(f"[watcher] soak check skipped this pass: {type(exc).__name__}: {exc}")
        return
    for marker_id, result in settled.items():
        print(f"[watcher] marker {marker_id} soak result: {result}")


def run_forever() -> None:
    """Poll forever, starting from a floor set once at startup.

    The floor is read here, not inside poll_once, so it is fixed for the life
    of the process: once an incident above it has been investigated it drops
    out of list_unhandled_incidents on its own (it now has audit_log rows),
    and nothing here needs to raise the floor to keep up with that.
    """
    safety_policy.load_config()
    floor = max_incident_id()
    print(
        f"[watcher] polling for unhandled incidents every {POLL_INTERVAL_SECONDS}s "
        f"(ignoring incident {floor} and everything before it)"
    )
    while True:
        resume_answered()
        poll_once(floor)
        run_soak_pass()
        time.sleep(POLL_INTERVAL_SECONDS)


def _recover_actions() -> None:
    """Settle actuator actions a crash left started but unfinished. Never re-runs one.

    Each is checked against the real state and recorded as verified or escalated. A
    failure here (the trail unreadable, say) is reported and does not stop the
    watcher: nothing is run again either way, so the cost is a missed check, not a
    second action.
    """
    try:
        recovered = actuator.active().recover()
    except Exception as exc:  # noqa: BLE001
        print(f"[watcher] could not check for unfinished actuator actions: {type(exc).__name__}: {exc}")
        return
    for item in recovered:
        print(
            f"[watcher] unfinished {item.operation} of {item.service} (incident {item.incident_id}) "
            f"{item.outcome}: {item.reason}"
        )


def main() -> None:
    """Process entry point: read phoenix.yaml (a bad file exits non-zero), then poll."""
    settings = load_or_exit()
    observer_config.configure(settings)
    try:
        actuator.configure(settings)
    except actuator.UnknownDriverError as exc:
        print(f"phoenix cannot start: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    _recover_actions()
    try:
        run_forever()
    finally:
        close_persistence()


if __name__ == "__main__":
    main()
