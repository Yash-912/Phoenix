"""Carrying out a deployment rollback through the Actuator.

The Tier 2 action `rollback_deployment`. Its arguments are two marker ids, both chosen by
code (rollback_target) and carried through the plan and the approval; no image, version or
tag is ever an argument, and the model supplies none of it. The Actuator is sent only the
service and the target marker id: the driver builds the retained tag itself.

The order below is the design. Every step that cannot be established ends in an error
result, which the remediator turns into an escalation; nothing falls back to a guessed
target and nothing is retried.

1. The ids are parsed strictly (two different positive whole numbers as text).
2. The plan is re-derived from the live state: the running image is read through the
   read-only view and the target is resolved again from the markers. If it is not the same
   target the plan named, nothing is done (the history moved while the run waited).
3. The Actuator must be configured. Checked before anything is written.
4. The marker being rolled back from is made bad. This is before the redeploy on purpose:
   once Phoenix has decided to act on a marker it is never a target again, even if the
   redeploy then fails. A marker that cannot be made bad stops the rollback.
5. The Actuator is asked to redeploy the target marker, once. A failure (including an
   audit store that cannot be written, which means the driver was never called) is an error.
6. Phoenix does not trust the reply. It re-reads the running image through the read-only
   view until it is the target's image (or its retained tag), or the timeout passes. A
   reading that fails is tried again until the timeout; a mismatch at the timeout is an error.
7. Phoenix records its own rollback marker. If that fails the rollback has happened and the
   history is not truthful, so the result is an error that says so.

The result's `to_version` is the image observed running, so the verifier that follows is
asked to confirm exactly what was seen here.
"""

from __future__ import annotations

import time

from phoenix import actuator
from phoenix.graph import marker_store, rollback_target
from phoenix.graph.rollback_target import RollbackRefusal, RollbackTarget
from phoenix.tools.docker_tool import get_container_state

ACTION = "rollback_deployment"

# How long the running image may take to become the restored one, and how often it is read.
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


def rollback_deployment(service: str, target_marker_id: str, from_marker_id: str, incident_id: int | None) -> dict:
    """Roll `service` back to the marker `target_marker_id`, away from `from_marker_id`."""
    target_id, from_id = _parse_id(target_marker_id), _parse_id(from_marker_id)
    if target_id is None or from_id is None or target_id == from_id:
        return _error("a rollback needs two different marker ids, so it was not run")
    if isinstance(incident_id, bool) or not isinstance(incident_id, int):
        return _error("a rollback needs the incident it belongs to, so it was not run")

    resolved = rollback_target.resolve_rollback_target(service, rollback_target.running_image_of(get_container_state(service)))
    if isinstance(resolved, RollbackRefusal):
        return _error(f"the rollback was refused ({resolved.code}): {resolved.reason}", refusal=resolved.code)
    if (resolved.marker_id, resolved.from_marker_id) != (target_id, from_id):
        return _error(
            f"the plan was to restore marker {target_id} from marker {from_id}, but the history now says "
            f"marker {resolved.marker_id} from marker {resolved.from_marker_id}, so nothing was done"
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

    outcome = acting.redeploy(incident_id, service, str(target_id))
    if not outcome.ok:
        return _error(f"the redeploy of marker {target_id} failed: {outcome.error}", action_id=outcome.action_id)

    observed = _wait_for_image(service, resolved)
    if observed["matched"] is False:
        return _error(observed["reason"], action_id=outcome.action_id)

    try:
        rollback_marker_id = marker_store.record_rollback_marker(service, target_id, from_id)
    except Exception as exc:  # noqa: BLE001
        return _error(
            f"{service} was rolled back to marker {target_id} (running {observed['image']}), but Phoenix's own "
            f"rollback marker was not recorded: {exc}",
            action_id=outcome.action_id,
        )

    return {
        "status": "ok",
        "action": ACTION,
        "service": service,
        "rolled_back_from": from_id,
        "to_marker": target_id,
        "to_version": observed["image"],
        "rollback_marker_id": rollback_marker_id,
        "action_id": outcome.action_id,
    }


def _wait_for_image(service: str, target: RollbackTarget) -> dict:
    """Re-read the running image until it is the restored one, or the timeout passes."""
    wanted = {"id": target.marker_id, "image_tag": target.image}
    deadline = _clock() + VERIFY_TIMEOUT_SECONDS
    last = None
    while True:
        try:
            image = rollback_target.running_image_of(get_container_state(service))
        except Exception:  # noqa: BLE001 - an unreadable reading is tried again until the timeout
            image = None
        if image is not None:
            last = image
            if rollback_target.image_matches_marker(service, image, wanted):
                return {"matched": True, "image": image}
        if _clock() >= deadline:
            break
        _sleep(POLL_SECONDS)
    seen = f"is still {last!r}" if last is not None else "could not be read"
    return {
        "matched": False,
        "reason": (
            f"within {VERIFY_TIMEOUT_SECONDS}s the image running for {service} {seen}, "
            f"not {target.image!r} (marker {target.marker_id}) that the redeploy should have put there"
        ),
    }
