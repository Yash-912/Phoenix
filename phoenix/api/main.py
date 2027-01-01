import hmac
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

# pyrefly: ignore [missing-import]
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Path as PathParam, Query
from fastapi.staticfiles import StaticFiles

import db
import incident_trace
import intake
from phoenix import keep_on_record
from phoenix.config import load_or_exit
from schemas import AlertmanagerWebhookPayload, ApprovalDecision, DeploymentRecord, MarkGood


@asynccontextmanager
async def lifespan(app: FastAPI):
    # The file is read before anything else is opened: a bad one stops the process here.
    app.state.settings = load_or_exit()
    db.pool.open()
    yield
    db.pool.close()


# The largest id the approvals table can hold (BIGSERIAL). A path id above it can never match
# a row, so it is refused as a bad request and not reported as "database unavailable".
MAX_BIGINT = 2**63 - 1

app = FastAPI(title="Phoenix API", lifespan=lifespan)


@app.post("/webhooks/alertmanager")
def receive_alertmanager_webhook(payload: AlertmanagerWebhookPayload):
    """Open an incident only for a listed service and an allowlisted alert name.

    Every other alert is stored as ignored with its reason and never reaches an
    investigation. The response is a success either way: an alert Phoenix will not touch
    is not an error, and Alertmanager must not retry it. A resolved notification for an
    ignored alert changes nothing, because no incident was ever opened for it.
    """
    settings = getattr(app.state, "settings", None)
    if settings is None:
        # Without the configuration nothing can be classified, so nothing may be opened.
        raise HTTPException(status_code=503, detail="phoenix.yaml is not loaded")

    results = []
    for alert in payload.alerts:
        decision = intake.classify(alert.labels, settings)
        severity = alert.labels.get("severity", "unknown")

        if not decision.accept:
            if alert.status == "firing":
                db.record_ignored_alert(
                    decision.service_name, decision.alertname, severity, decision.reason,
                    alert.model_dump(mode="json"),
                )
            results.append({"ignored": True, "reason": decision.reason})
        elif alert.status == "firing":
            incident_id, created = db.upsert_active_incident(
                decision.service_name, decision.alertname, severity, alert.model_dump(mode="json")
            )
            results.append({"incident_id": incident_id, "created": created})
        elif alert.status == "resolved":
            incident_id = db.resolve_incident(decision.service_name, decision.alertname)
            results.append({"incident_id": incident_id, "resolved": incident_id is not None})

    return {"processed": len(results), "results": results}


@app.get("/alerts/ignored")
def ignored_alerts(limit: int = 200):
    return {"ignored": _read(db.list_ignored_alerts, max(1, min(limit, 500)))}


@app.get("/incidents")
def get_incidents():
    return db.list_incidents()


# --- dashboard reads ---------------------------------------------------------
# Read-only. Nothing here writes, and nothing here decides an approval: the dashboard's
# Approve and Deny buttons call POST /approvals/{id}/decision below, behind its token.


def _read(fetch, *args):
    """Run a database read; a database that cannot be reached is a 503, not a stack trace."""
    try:
        return fetch(*args)
    except psycopg.Error as exc:
        raise HTTPException(status_code=503, detail=f"database unavailable: {type(exc).__name__}") from exc


@app.get("/dashboard-config")
def dashboard_config():
    """What the page needs before it can draw: the outcome vocabulary and whether
    approving is switched on. The token itself is never returned."""
    return {
        "approvals_enabled": bool(os.environ.get("PHOENIX_APPROVAL_TOKEN")) and bool(_approver_list()),
        "outcomes": incident_trace.OUTCOMES,
        "tiers": incident_trace.TIERS,
    }


@app.get("/incidents/overview")
def incidents_overview(limit: int = 200):
    rows = _read(db.overview, max(1, min(limit, 500)))
    return {"incidents": [incident_trace.overview_row(row) for row in rows]}


@app.get("/incidents/{incident_id}/trace")
def incident_trace_view(incident_id: int):
    rows = _read(db.incident_rows, incident_id)
    if rows is None:
        raise HTTPException(status_code=404, detail=f"no incident {incident_id}")
    return incident_trace.build_trace(rows)


@app.get("/incidents/{incident_id}/audit")
def incident_audit_view(incident_id: int):
    """The raw audit rows, redacted. The detail page's one-click-deeper layer."""
    rows = _read(db.incident_rows, incident_id)
    if rows is None:
        raise HTTPException(status_code=404, detail=f"no incident {incident_id}")
    return incident_trace.audit_rows(rows["audit"])


@app.get("/approvals")
def list_approvals(status: Literal["pending"] = "pending"):
    return {"approvals": incident_trace.approval_queue(_read(db.pending_approvals))}


@app.get("/approvals/{approval_id}")
def get_approval(approval_id: int = PathParam(ge=1, le=MAX_BIGINT)):
    """One approval in any status, redacted like the list. A read, open like the others.

    The Slack bridge asks this to learn whether a request it posted has been decided, from
    any channel, or has expired, so it can close the message that still shows buttons.
    """
    row = _read(db.approval_by_id, approval_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"no approval {approval_id}")
    return {"approval": incident_trace.approval_queue([row])[0]}


def _approver_list() -> frozenset[str]:
    """The same list phoenix/graph/safety_policy.approver_list reads. The API image
    does not carry the graph code, so the rule is repeated here rather than imported."""
    raw = os.environ.get("PHOENIX_APPROVERS", "")
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


def _require_approver(authorization: str | None, approver: str) -> None:
    """The one gate for everything an approver may do: the approval token, then the approver list.

    With no token configured it refuses everything (503). Approving an action and marking a
    marker good both pass through here, so they cannot drift apart.
    """
    token = os.environ.get("PHOENIX_APPROVAL_TOKEN", "")
    if not token:
        raise HTTPException(status_code=503, detail="approvals are disabled: PHOENIX_APPROVAL_TOKEN is not set")
    if not authorization or not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        raise HTTPException(status_code=401, detail="missing or wrong approval token")
    if approver not in _approver_list():
        raise HTTPException(status_code=403, detail="that identity is not on the approver list")


@app.post("/approvals/{approval_id}/decision")
def decide_approval(
    approval_id: int,
    body: ApprovalDecision,
    authorization: str | None = Header(default=None),
):
    """Approve or deny one pending request. The first answer wins; later ones change nothing.

    Two checks sit in front of the database. The caller must present the approval
    token (PHOENIX_APPROVAL_TOKEN), and the named approver must be on the configured
    list. With no token configured the endpoint refuses everything. Until OIDC
    identity exists, the token is what proves the caller is the dashboard or Slack
    bridge, and the approver name is what that caller asserts.

    An answer after the deadline is refused here, and the graph turns the expiry into
    an escalation when it resumes. Nothing in this endpoint can approve an expired
    request.
    """
    _require_approver(authorization, body.approver)

    status = "approved" if body.decision == "approve" else "denied"
    outcome, detail = db.decide_approval(approval_id, status, body.approver, body.channel)
    if outcome == "decided":
        return {"approval_id": approval_id, "status": status, "decided_by": body.approver, "result": "recorded"}
    if outcome == "not_found":
        raise HTTPException(status_code=404, detail=f"no approval {approval_id}")
    if outcome == "expired":
        raise HTTPException(
            status_code=409,
            detail={"status": "expired", "result": "refused: the deadline has passed, and expiry is never an approval"},
        )
    raise HTTPException(
        status_code=409,
        detail={"status": detail["status"], "result": "ignored: the first answer already won"},
    )


# --- deployment markers ------------------------------------------------------
# The user's deploy step records each deployment with one authenticated call. A marker
# says what was deployed and in what order; it is never proof of what is running, and
# nothing here can mark one good. Its own token, separate from the approval token, so a
# credential that can approve actions cannot also rewrite the history rollback relies on.

DEPLOYMENTS_TOKEN_ENV = "PHOENIX_DEPLOYMENTS_TOKEN"


def require_deployments_token(authorization: str | None = Header(default=None)) -> None:
    """Refuse unless the caller holds the deployments token. Runs before the body is read."""
    token = os.environ.get(DEPLOYMENTS_TOKEN_ENV, "").strip()
    if not token:
        raise HTTPException(status_code=503, detail=f"deployments are disabled: {DEPLOYMENTS_TOKEN_ENV} is not set")
    if not authorization or not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        raise HTTPException(status_code=401, detail="missing or wrong deployments token")


def _service_settings(app_: FastAPI, service: str):
    """The service as phoenix.yaml lists it, or None. With no loaded configuration, refuse (503)."""
    settings = getattr(app_.state, "settings", None)
    if settings is None:
        raise HTTPException(status_code=503, detail="the configuration is not loaded")
    return next((s for s in settings.services if s.name == service), None)


def _marker_view(row: dict) -> dict:
    return {
        "id": row["id"], "service": row["service"], "image": row["image"], "git_ref": row["git_ref"],
        "config": row["config"], "state": row["state"], "recorded_at": row["recorded_at"],
        "replaces": row["replaces_id"],
    }


@app.post("/deployments", status_code=201, dependencies=[Depends(require_deployments_token)])
def record_deployment(body: DeploymentRecord):
    service = _service_settings(app, body.service)
    if service is None:
        raise HTTPException(status_code=422, detail=f"unknown service {body.service!r}: it is not listed in phoenix.yaml")
    unlisted = sorted(set(body.config) - set(service.config_keys))
    if unlisted:
        raise HTTPException(
            status_code=422,
            detail=f"config keys not listed for service {body.service!r}: {', '.join(unlisted)}",
        )
    try:
        row = db.record_marker(body.service, body.image, body.git_ref, body.config)
    except psycopg.Error as exc:
        raise HTTPException(status_code=503, detail=f"database unavailable: {type(exc).__name__}") from exc
    recorded = {"id": row["id"], "service": row["service"], "state": row["state"],
                "recorded_at": row["recorded_at"], "replaces": row["replaces_id"]}
    # The marker is already recorded and stays so. A failed keep is reported beside it, not
    # as a failed deploy: a retry would record a second marker for the same deploy.
    try:
        failure = keep_on_record.keep_recorded_marker(app.state.settings, body.service, row["id"])
    except Exception as exc:  # noqa: BLE001
        failure = {"error": f"{type(exc).__name__}: {exc}"}
    if failure is not None:
        recorded["keep_error"] = failure["error"]
    return recorded


@app.get("/deployments/{service}")
def list_deployments(service: str, limit: int = Query(default=50, ge=1, le=500)):
    """A service's markers, newest first. A read, open like the other reads."""
    if _service_settings(app, service) is None:
        raise HTTPException(status_code=404, detail=f"unknown service {service!r}")
    return {"service": service, "markers": [_marker_view(row) for row in _read(db.list_markers, service, limit)]}


@app.get("/markers")
def list_markers_overview(limit: int = Query(default=200, ge=1, le=500)):
    """Every service's markers, newest first, with each one's state. A read, open like the others."""
    rows = _read(db.list_all_markers, limit)
    return {"markers": [{
        "id": r["id"], "service": r["service"], "image": r["image"], "git_ref": r["git_ref"],
        "state": r["state"], "soak_result": r["soak_result"], "recorded_at": r["recorded_at"],
        "overridden_by": r["overridden_by"], "overridden_at": r["overridden_at"],
    } for r in rows]}


@app.post("/markers/{marker_id}/mark-good")
def mark_marker_good(
    body: MarkGood,
    marker_id: int = PathParam(ge=1, le=MAX_BIGINT),
    authorization: str | None = Header(default=None),
):
    """An approver marks an unverified marker good by hand, recorded under their name and the time.

    The same gate as an approval: the approval token, then the approver list. A marker that
    is bad, or already good, is refused (409) and nothing is written: the UPDATE itself is
    conditional on the marker still being unverified, so a bad marker can never be overridden.
    """
    _require_approver(authorization, body.approver)
    try:
        outcome, detail = db.mark_marker_good(marker_id, body.approver)
    except psycopg.Error as exc:
        raise HTTPException(status_code=503, detail=f"database unavailable: {type(exc).__name__}") from exc
    if outcome == "marked":
        return {"id": detail["id"], "service": detail["service"], "state": detail["state"],
                "overridden_by": detail["overridden_by"], "overridden_at": detail["overridden_at"]}
    if outcome == "not_found":
        raise HTTPException(status_code=404, detail=f"no marker {marker_id}")
    raise HTTPException(
        status_code=409,
        detail={"state": detail["state"], "result": f"refused: the marker is {detail['state']}, and only an unverified marker can be marked good"},
    )


# The page is plain files, served from the same origin as the API. Mounted last so it
# can never shadow a route above. Absent in a checkout that has no dashboard directory.
class _RevalidatedFiles(StaticFiles):
    """Static files the browser must re-check on every load.

    The page is a set of ES modules. With no Cache-Control a browser caches each one by
    its own age, so right after a deploy it can pair a new module with an old one it
    imports from, and the page stays on its loading skeleton. no-cache still lets the
    ETag answer 304, so a repeat visit costs a header, not a download.
    """

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


_DASHBOARD_DIR = Path(__file__).parent / "dashboard"
if _DASHBOARD_DIR.is_dir():
    app.mount("/dashboard", _RevalidatedFiles(directory=_DASHBOARD_DIR, html=True), name="dashboard")
