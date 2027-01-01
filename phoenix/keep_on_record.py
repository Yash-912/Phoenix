"""Keep the image a marker names, at the moment the marker is recorded.

With the builtin driver, recording a marker asks the actuator to tag the image the
service's container is running, so a later image prune cannot delete a rollback target.
It goes through the Actuator interface like any other action, so the call is audited
around the driver and gated on the service being listed.

Order and failure: the marker is recorded first and is never undone or hidden by what
happens here. The caller gets back None (kept, or this driver does not keep) or
{"error": ...}. A failed keep does not raise: the deploy did happen and the marker
is true; what is lost is the retained image, so a later redeploy to this marker will be
refused by the actuator (it finds no retained image) and Phoenix will escalate instead
of acting. The caller reports the error so the deploying pipeline can see it.

A marker belongs to no incident and the audit table needs one, so this uses a log-only
audit store: the started and finished records go to the process log, not the table.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

from phoenix.actuator import FINISHED, STARTED, UnknownDriverError, build_actuator
from phoenix.config import Settings

log = logging.getLogger("phoenix.keep_on_record")

NO_INCIDENT = 0


class LogAudit:
    """Started and finished records as log lines. Never raises; nothing is ever unfinished."""

    def append(self, incident_id: int, event_type: str, detail: dict) -> None:
        log.info("%s %s", event_type, {k: v for k, v in detail.items() if k != "value"})

    def unfinished_actions(self) -> list[tuple[int, dict]]:
        return []


def keep_recorded_marker(settings: Settings, service: str, marker_id: int,
                         factories: Mapping[str, Any] | None = None) -> dict | None:
    """Ask the builtin actuator to keep the running image for a newly recorded marker."""
    if settings.actuator.driver != "builtin":
        return None
    try:
        outcome = build_actuator(settings, LogAudit(), factories=factories).keep(NO_INCIDENT, service, str(marker_id))
    except UnknownDriverError as exc:
        return {"error": str(exc)}
    if outcome.ok:
        return None
    log.error("keep failed for %s marker %s: %s", service, marker_id, outcome.error)
    return {"error": outcome.error or "keep failed"}
