"""Carrying out a config rollback through the Actuator.

The Tier 2 action `rollback_config`. Its arguments are the key and two marker ids, all chosen
by code (config_rollback_target) and carried through the plan and the approval. The value is
not an argument at all: it is read from the target marker's snapshot here, at the moment of
acting, and sent only to the Actuator. The model supplies none of it.

The order below is the design, the same as deployment_rollback.py. Every step that cannot be
established ends in an error result, which the remediator turns into an escalation; nothing
falls back to a guessed key or value and nothing is retried.

1. The ids are parsed strictly (two different positive whole numbers as text).
2. The plan is re-derived from the live state: the service's reported value is read and the
   target is resolved again from the markers and phoenix.yaml. A key that is not listed, a
   history with no good snapshot, a snapshot without the key: all refusals, nothing is done.
   If the result is not the target the plan named, nothing is done (the history moved).
3. The Actuator must be configured. Checked before anything is written.
4. The marker being rolled back from is made bad, before the change on purpose (as the
   deployment rollback does): once Phoenix has acted on a marker it is never a target again.
5. The Actuator is asked to set the key, once. The Actuator itself refuses a key that is not
   listed, and the webhook driver refuses set_config, which escalates here.
6. Phoenix does not trust the reply. **What is read to confirm:** the running container's
   environment cannot be read (the read-only Docker view keeps variable names and drops
   values, on purpose, because that is where secrets live), so the only source is the
   service's own /health report of the key (lower case key name, the same convention
   verification.py uses). It is read until it equals the restored value, or the timeout
   passes. A service that does not report the key, or cannot be reached, cannot confirm, and
   that is an error, never a pass.
7. Phoenix records its own rollback marker. If that fails the rollback has happened and the
   history is not truthful, so the result is an error that says so.

The result's `to_value` is the value observed running, so the verifier that follows is asked
to confirm exactly what was seen here. Values are never put in the audit rows this module
causes (the Actuator leaves them out of its own).
"""

from __future__ import annotations

import time

from phoenix import actuator
from phoenix.graph import config_rollback_target, marker_store
from phoenix.graph.config_rollback_target import ConfigRollbackTarget
from phoenix.graph.rollback_target import RollbackRefusal
from phoenix.graph.verification import config_health_field
from phoenix.tools.health_tool import inspect_health

ACTION = "rollback_config"

# How long the service may take to report the restored value, and how often it is read.
VERIFY_TIMEOUT_SECONDS = 120
POLL_SECONDS = 3

# Seams for tests: the clock and the sleep.
_clock = time.monotonic
_sleep = time.sleep


def _error(message: str, **extra) -> dict:
    return {"status": "error", "action": ACTION, "error": message, **extra}


def _parse_id(value) -> int | None:
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        return None
    number = int(value)
    return number if number > 0 and str(number) == value else None


def reported_value(service: str, key: str) -> str | None:
    """The value the service itself reports for `key`, or None when it cannot be read."""
    try:
        health = inspect_health(service)
    except Exception:  # noqa: BLE001 - an unreadable report is None
        return None
    app = health.get("app") if isinstance(health, dict) else None
    if not isinstance(app, dict) or app.get("status") != "ok":
        return None
    value = app.get(config_health_field(key))
    return str(value) if value is not None else None


def rollback_config(service: str, key: str, target_marker_id: str, from_marker_id: str, incident_id: int | None) -> dict:
    """Restore `key` on `service` from marker `target_marker_id`'s snapshot, away from `from_marker_id`."""
    target_id, from_id = _parse_id(target_marker_id), _parse_id(from_marker_id)
    if target_id is None or from_id is None or target_id == from_id:
        return _error("a config rollback needs two different marker ids, so it was not run")
    if isinstance(incident_id, bool) or not isinstance(incident_id, int):
        return _error("a config rollback needs the incident it belongs to, so it was not run")
    if not isinstance(key, str) or not key:
        return _error("a config rollback needs a config key, so it was not run")

    resolved = config_rollback_target.resolve_config_rollback_target(service, key, reported_value(service, key))
    if isinstance(resolved, RollbackRefusal):
        return _error(f"the config rollback was refused ({resolved.code}): {resolved.reason}", refusal=resolved.code)
    if (resolved.marker_id, resolved.from_marker_id) != (target_id, from_id):
        return _error(
            f"the plan was to restore {key} from marker {target_id} away from marker {from_id}, but the history now says "
            f"marker {resolved.marker_id} away from marker {resolved.from_marker_id}, so nothing was done"
        )

    try:
        acting = actuator.active()
    except actuator.NotConfiguredError as exc:
        return _error(str(exc))

    try:
        marked = marker_store.mark_bad(from_id)
    except Exception as exc:  # noqa: BLE001 - not marked bad means not acted on
        return _error(f"marker {from_id} could not be marked bad, so nothing was done: {exc}")
    if not marked:
        return _error(f"marker {from_id} was not found, so it could not be marked bad and nothing was done")

    outcome = acting.set_config(incident_id, service, key, resolved.value)
    if not outcome.ok:
        return _error(f"setting {key} failed: {outcome.error}", action_id=outcome.action_id)

    observed = _wait_for_value(service, resolved)
    if observed["matched"] is False:
        return _error(observed["reason"], action_id=outcome.action_id)

    try:
        rollback_marker_id = marker_store.record_config_rollback_marker(service, key, target_id, from_id)
    except Exception as exc:  # noqa: BLE001
        return _error(
            f"{key} on {service} was restored from marker {target_id} and the service reports it, but Phoenix's own "
            f"rollback marker was not recorded: {exc}",
            action_id=outcome.action_id,
        )

    return {
        "status": "ok",
        "action": ACTION,
        "service": service,
        "key": key,
        "rolled_back_from": from_id,
        "to_marker": target_id,
        "to_value": observed["value"],
        "rollback_marker_id": rollback_marker_id,
        "action_id": outcome.action_id,
    }


def _wait_for_value(service: str, target: ConfigRollbackTarget) -> dict:
    """Re-read the service's own report until it is the restored value, or the timeout passes."""
    deadline = _clock() + VERIFY_TIMEOUT_SECONDS
    readable = False
    while True:
        value = reported_value(service, target.key)
        if value is not None:
            readable = True
            if value == target.value:
                return {"matched": True, "value": value}
        if _clock() >= deadline:
            break
        _sleep(POLL_SECONDS)
    seen = (
        f"{service} does not report the value marker {target.marker_id}'s snapshot holds"
        if readable
        else f"the value {service} reports could not be read"
    )
    return {
        "matched": False,
        "reason": f"within {VERIFY_TIMEOUT_SECONDS}s {seen} for {target.key}, so the rollback is not confirmed",
    }
