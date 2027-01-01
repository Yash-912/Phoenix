import os

# pyrefly: ignore [missing-import]
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

DATABASE_URL = os.environ["DATABASE_URL"]

pool = ConnectionPool(DATABASE_URL, min_size=1, max_size=5, open=False)

UPSERT_ACTIVE_INCIDENT = """
INSERT INTO incidents (service_name, alertname, severity, raw_payload)
VALUES (%(service_name)s, %(alertname)s, %(severity)s, %(raw_payload)s)
ON CONFLICT (service_name, alertname) WHERE status = 'active'
DO UPDATE SET
    last_seen_at = now(),
    alert_count = incidents.alert_count + 1,
    raw_payload = EXCLUDED.raw_payload
RETURNING id, (xmax = 0) AS inserted;
"""

RESOLVE_INCIDENT = """
UPDATE incidents
SET status = 'resolved', last_seen_at = now()
WHERE service_name = %(service_name)s
  AND alertname = %(alertname)s
  AND status = 'active'
RETURNING id;
"""

# incidents.status is the Alertmanager alert lifecycle (active or resolved), not
# the investigation outcome. The outcome lives in incident_memory.status, and is
# null until the investigation has finished.
LIST_INCIDENTS = """
SELECT i.id, i.service_name, i.alertname, i.severity, i.status,
       m.status AS investigation_status,
       i.first_seen_at, i.last_seen_at, i.alert_count
FROM incidents i
LEFT JOIN incident_memory m ON m.incident_id = i.id
ORDER BY i.first_seen_at DESC;
"""


def upsert_active_incident(service_name: str, alertname: str, severity: str, raw_payload: dict) -> tuple[int, bool]:
    with pool.connection() as conn:
        row = conn.execute(
            UPSERT_ACTIVE_INCIDENT,
            {
                "service_name": service_name,
                "alertname": alertname,
                "severity": severity,
                "raw_payload": Jsonb(raw_payload),
            },
        ).fetchone()
        return row[0], row[1]


def resolve_incident(service_name: str, alertname: str) -> int | None:
    with pool.connection() as conn:
        row = conn.execute(
            RESOLVE_INCIDENT,
            {"service_name": service_name, "alertname": alertname},
        ).fetchone()
        return row[0] if row else None


RECORD_IGNORED_ALERT = """
INSERT INTO ignored_alerts (service_name, alertname, severity, reason, raw_payload)
VALUES (%(service_name)s, %(alertname)s, %(severity)s, %(reason)s, %(raw_payload)s)
ON CONFLICT ((COALESCE(service_name, '')), (COALESCE(alertname, '')), reason)
DO UPDATE SET
    seen_count = ignored_alerts.seen_count + 1,
    last_seen_at = now(),
    raw_payload = EXCLUDED.raw_payload;
"""

LIST_IGNORED_ALERTS = """
SELECT id, service_name, alertname, severity, reason, seen_count, first_seen_at, last_seen_at
FROM ignored_alerts
ORDER BY last_seen_at DESC
LIMIT %(limit)s;
"""

STORED_TEXT_MAX = 200  # service and alert names come from the network


def record_ignored_alert(service_name: str | None, alertname: str | None, severity: str, reason: str, raw_payload: dict) -> None:
    with pool.connection() as conn:
        conn.execute(
            RECORD_IGNORED_ALERT,
            {
                "service_name": service_name[:STORED_TEXT_MAX] if service_name is not None else None,
                "alertname": alertname[:STORED_TEXT_MAX] if alertname is not None else None,
                "severity": severity[:STORED_TEXT_MAX],
                "reason": reason,
                "raw_payload": Jsonb(raw_payload),
            },
        )


def list_ignored_alerts(limit: int) -> list[dict]:
    columns = ["id", "service_name", "alertname", "severity", "reason", "seen_count", "first_seen_at", "last_seen_at"]
    with pool.connection() as conn:
        rows = conn.execute(LIST_IGNORED_ALERTS, {"limit": limit}).fetchall()
    return [dict(zip(columns, row)) for row in rows]


def list_incidents() -> list[dict]:
    columns = [
        "id", "service_name", "alertname", "severity", "status",
        "investigation_status", "first_seen_at", "last_seen_at", "alert_count",
    ]
    with pool.connection() as conn:
        rows = conn.execute(LIST_INCIDENTS).fetchall()
    return [dict(zip(columns, row)) for row in rows]


# --- dashboard reads ---------------------------------------------------------
# Everything below is a SELECT. The dashboard never writes through these.

# The list the dashboard shows: the alert state beside the investigation outcome. Only
# terminal runs reach incident_memory, so a model outage, a crashed investigation and a
# run paused for approval are read from the audit trail and the approvals table instead.
OVERVIEW = """
SELECT i.id, i.service_name, i.alertname, i.severity, i.status,
       i.first_seen_at, i.last_seen_at, i.alert_count,
       m.status AS investigation_status,
       m.root_cause_category,
       (m.record ->> 'tier_used')::int AS tier_used,
       EXISTS (SELECT 1 FROM audit_log a WHERE a.incident_id = i.id AND a.event_type = 'llm_unavailable') AS llm_unavailable,
       EXISTS (SELECT 1 FROM audit_log a WHERE a.incident_id = i.id AND a.event_type = 'investigation_failed') AS investigation_failed,
       EXISTS (SELECT 1 FROM audit_log a WHERE a.incident_id = i.id AND a.event_type = 'symptom_cleared') AS symptom_cleared,
       (SELECT count(*) FROM approvals p
         WHERE p.incident_id = i.id AND p.status = 'pending' AND p.expires_at > now()) AS pending_approvals,
       (SELECT count(*) FROM audit_log a WHERE a.incident_id = i.id) AS audit_events,
       (SELECT max(a.created_at) FROM audit_log a WHERE a.incident_id = i.id) AS last_audit_at
FROM incidents i
LEFT JOIN incident_memory m ON m.incident_id = i.id
ORDER BY i.first_seen_at DESC
LIMIT %(limit)s;
"""

TRACE_INCIDENT = "SELECT id, service_name, alertname, severity, status, first_seen_at, last_seen_at, alert_count FROM incidents WHERE id = %(id)s;"
TRACE_EVIDENCE = "SELECT id, source, iteration, collected_at, summary, raw_data FROM evidence WHERE incident_id = %(id)s ORDER BY id;"
TRACE_HYPOTHESES = "SELECT id, iteration, created_at, description, score, score_breakdown FROM hypotheses WHERE incident_id = %(id)s ORDER BY id;"
TRACE_AUDIT = "SELECT id, created_at, node, event_type, detail, reasoning_text FROM audit_log WHERE incident_id = %(id)s ORDER BY id;"
TRACE_APPROVALS = """
SELECT id, action, container, args, tier, status, incident_summary, plan_reasoning, evidence,
       requested_at, expires_at, decided_at, decided_by, decision_channel
FROM approvals WHERE incident_id = %(id)s ORDER BY id;
"""
TRACE_MEMORY = "SELECT incident_id, service_name, root_cause_category, status, record, created_at FROM incident_memory WHERE incident_id = %(id)s;"

PENDING_APPROVALS = """
SELECT p.id, p.incident_id, i.service_name, p.action, p.container, p.args, p.tier, p.status,
       p.incident_summary, p.plan_reasoning, p.evidence, p.requested_at, p.expires_at,
       p.decided_at, p.decided_by, p.decision_channel
FROM approvals p JOIN incidents i ON i.id = p.incident_id
WHERE p.status = 'pending' AND p.expires_at > now()
ORDER BY p.requested_at DESC;
"""


# One approval whatever its status, for the Slack bridge to ask whether a request it posted
# has since been answered or has expired. The same columns as PENDING_APPROVALS, so the API
# can return both in one shape.
APPROVAL_BY_ID = """
SELECT p.id, p.incident_id, i.service_name, p.action, p.container, p.args, p.tier, p.status,
       p.incident_summary, p.plan_reasoning, p.evidence, p.requested_at, p.expires_at,
       p.decided_at, p.decided_by, p.decision_channel
FROM approvals p JOIN incidents i ON i.id = p.incident_id
WHERE p.id = %(id)s;
"""


def _rows(conn, sql: str, params: dict | None = None) -> list[dict]:
    cursor = conn.execute(sql, params or {})
    names = [column.name for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def overview(limit: int = 200) -> list[dict]:
    with pool.connection() as conn:
        return _rows(conn, OVERVIEW, {"limit": limit})


def incident_rows(incident_id: int) -> dict | None:
    """Every row Phoenix wrote for one incident, or None when there is no such incident."""
    params = {"id": incident_id}
    with pool.connection() as conn:
        incident = _rows(conn, TRACE_INCIDENT, params)
        if not incident:
            return None
        memory = _rows(conn, TRACE_MEMORY, params)
        return {
            "incident": incident[0],
            "evidence": _rows(conn, TRACE_EVIDENCE, params),
            "hypotheses": _rows(conn, TRACE_HYPOTHESES, params),
            "audit": _rows(conn, TRACE_AUDIT, params),
            "approvals": _rows(conn, TRACE_APPROVALS, params),
            "memory": memory[0] if memory else None,
        }


def pending_approvals() -> list[dict]:
    with pool.connection() as conn:
        return _rows(conn, PENDING_APPROVALS)


def approval_by_id(approval_id: int) -> dict | None:
    """One approval in any status, or None when there is no such request."""
    with pool.connection() as conn:
        rows = _rows(conn, APPROVAL_BY_ID, {"id": approval_id})
    return rows[0] if rows else None


# The first answer wins because this UPDATE only matches a row still pending and
# not yet expired. A second answer matches nothing and changes nothing. Expiry
# is refused here, not left to the sweep, so an answer that arrives after the
# deadline cannot be an approval even in the gap before the sweep runs.
DECIDE_APPROVAL = """
UPDATE approvals
SET status = %(status)s, decided_by = %(approver)s, decided_at = now(), decision_channel = %(channel)s
WHERE id = %(id)s AND status = 'pending' AND expires_at > now()
RETURNING id, incident_id, action, container, status, decided_by, decided_at;
"""

APPROVAL_CURRENT_STATE = """
SELECT status FROM approvals WHERE id = %(id)s;
"""


def decide_approval(approval_id: int, status: str, approver: str, channel: str) -> tuple[str, dict | None]:
    """Record one answer. Returns (outcome, detail).

    outcome is 'decided' (detail is the row), 'not_found', 'expired' (pending but
    past its deadline, so refused), or 'already_decided' (detail holds the status
    that won).
    """
    with pool.connection() as conn:
        row = conn.execute(
            DECIDE_APPROVAL,
            {"status": status, "approver": approver, "channel": channel, "id": approval_id},
        ).fetchone()
        if row:
            columns = ["id", "incident_id", "action", "container", "status", "decided_by", "decided_at"]
            return "decided", dict(zip(columns, row))
        current = conn.execute(APPROVAL_CURRENT_STATE, {"id": approval_id}).fetchone()
    if current is None:
        return "not_found", None
    if current[0] == "pending":
        return "expired", None
    return "already_decided", {"status": current[0]}


# --- deployment markers ------------------------------------------------------
# The INSERT never names the state column, so a new marker is always the table's default,
# unverified: nothing that records a deployment can record it as good. The marker it
# replaces is the service's newest one, found by the same statement, and the advisory
# lock keeps two deploys of one service from both claiming the same predecessor.

LOCK_SERVICE_MARKERS = "SELECT pg_advisory_xact_lock(hashtext(%(lock_key)s));"

INSERT_MARKER = """
INSERT INTO markers (service, image, git_ref, config, replaces_id)
VALUES (
    %(service)s, %(image)s, %(git_ref)s, %(config)s,
    (SELECT id FROM markers WHERE service = %(service)s ORDER BY recorded_at DESC, id DESC LIMIT 1)
)
RETURNING id, service, state, recorded_at, replaces_id;
"""

LIST_MARKERS = """
SELECT id, service, image, git_ref, config, state, recorded_at, replaces_id
FROM markers WHERE service = %(service)s ORDER BY recorded_at DESC, id DESC LIMIT %(limit)s;
"""


def record_marker(service: str, image: str, git_ref: str | None, config: dict) -> dict:
    """Insert one unverified marker and return its id, state, time and the id it replaced."""
    with pool.connection() as conn:
        conn.execute(LOCK_SERVICE_MARKERS, {"lock_key": f"markers:{service}"})
        rows = _rows(conn, INSERT_MARKER, {
            "service": service, "image": image, "git_ref": git_ref, "config": Jsonb(config),
        })
    return rows[0]


def list_markers(service: str, limit: int) -> list[dict]:
    """The service's markers, newest first."""
    with pool.connection() as conn:
        return _rows(conn, LIST_MARKERS, {"service": service, "limit": limit})


# --- the approver's override -------------------------------------------------
# One of the few statements that sets a marker good (the soak rule and the baseline, in
# phoenix/graph/marker_store.py, are the others). It is conditional on the marker still being
# unverified, in the statement itself, so a bad marker or one that is already good matches no
# row and is never touched. Who did it and when are written in the same statement.

MARK_MARKER_GOOD = """
UPDATE markers SET state = 'good', overridden_by = %(approver)s, overridden_at = now()
WHERE id = %(id)s AND state = 'unverified'
RETURNING id, service, state, overridden_by, overridden_at;
"""

MARKER_CURRENT_STATE = "SELECT state FROM markers WHERE id = %(id)s;"

LIST_ALL_MARKERS = """
SELECT id, service, image, git_ref, state, soak_result, recorded_at, overridden_by, overridden_at
FROM markers ORDER BY recorded_at DESC, id DESC LIMIT %(limit)s;
"""


def mark_marker_good(marker_id: int, approver: str) -> tuple[str, dict | None]:
    """Mark one unverified marker good, recorded under the approver's name.

    Returns (outcome, detail): 'marked' (detail is the row), 'not_found', or
    'not_unverified' (detail holds the state that blocked it, bad or good).
    """
    with pool.connection() as conn:
        rows = _rows(conn, MARK_MARKER_GOOD, {"id": marker_id, "approver": approver})
        if rows:
            return "marked", rows[0]
        current = conn.execute(MARKER_CURRENT_STATE, {"id": marker_id}).fetchone()
    if current is None:
        return "not_found", None
    return "not_unverified", {"state": current[0]}


def list_all_markers(limit: int) -> list[dict]:
    """Every service's markers, newest first, for the dashboard."""
    with pool.connection() as conn:
        return _rows(conn, LIST_ALL_MARKERS, {"limit": limit})
