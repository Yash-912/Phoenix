"""The only table a mutating action can be dispatched through.

Separate from nodes.TOOL_DISPATCH on purpose. That table is what the LLM's tool
decisions resolve into, so anything in it is reachable from the observer, and the
observer is read-only by the spec's first safety property. Keeping the mutating
actions in their own table is what makes that a property the test suite can
enforce rather than a property the code comments assert.

restart_service is Tier 1 and acts through the Actuator. rollback_deployment is
Tier 2 and acts through the Actuator too (graph/deployment_rollback.py): it takes the
incident from the dispatch and exactly two marker ids chosen by the policy, and never an
image or a version. rollback_config is still carried out by remediation_tool.
"""

from collections.abc import Callable
from contextvars import ContextVar

from phoenix import actuator
from phoenix.graph import deployment_rollback
from phoenix.tools import remediation_tool

# The incident whose action is being dispatched. The table's callables take only a
# container name, so the incident (which the actuator's audit rows belong to) rides
# alongside, set by dispatch() for exactly the duration of the call.
_incident: ContextVar[int | None] = ContextVar("dispatch_incident", default=None)


def restart_service(container: str) -> dict:
    """Tier 1 restart, carried out by the Actuator (never by a direct Docker call)."""
    incident_id = _incident.get()
    if incident_id is None:
        return {"status": "error", "action": "restart_service",
                "error": "a restart needs the incident it belongs to, so it was not run"}
    try:
        acting = actuator.active()
    except actuator.NotConfiguredError as exc:
        return {"status": "error", "action": "restart_service", "error": str(exc)}
    outcome = acting.restart(incident_id, container)
    if not outcome.ok:
        return {"status": "error", "action": "restart_service", "container": container,
                "error": outcome.error, "action_id": outcome.action_id}
    return {"status": "ok", "action": "restart_service", "container": container, "action_id": outcome.action_id}


# Actions taking only a container name.
REMEDIATION_DISPATCH: dict[str, Callable[[str], dict]] = {
    "restart_service": restart_service,
}

def _rollback_deployment(container: str, *args: str) -> dict:
    """Tier 2 deployment rollback: the service and two marker ids, through the Actuator."""
    if len(args) != 2:
        return {"status": "error", "action": "rollback_deployment",
                "error": "a deployment rollback takes exactly the target and the origin marker ids, so it was not run"}
    return deployment_rollback.rollback_deployment(container, args[0], args[1], _incident.get())


# Actions with a different signature, bound to their fixed extra arguments.
# rollback_deployment receives (service, target_marker_id, from_marker_id), both
# chosen by code from the markers via rollback_target, never by the model. rollback_config receives (service, key, target_value,
# rolled_back_from); key and value come from config_rollback_target on the
# same basis. The marker name in both is provenance for the audit trail.
TIER_2_DISPATCH: dict[str, Callable[..., dict]] = {
    "rollback_deployment": _rollback_deployment,
    "rollback_config": remediation_tool.rollback_config,
}


def dispatch(action: str, container: str | None, args: tuple[str, ...] = (), incident_id: int | None = None) -> dict:
    """Run `action`, refusing anything not present in one of the two tables."""
    if action in REMEDIATION_DISPATCH:
        token = _incident.set(incident_id)
        try:
            return REMEDIATION_DISPATCH[action](container)
        finally:
            _incident.reset(token)
    if action in TIER_2_DISPATCH:
        token = _incident.set(incident_id)
        try:
            return TIER_2_DISPATCH[action](container, *args)
        finally:
            _incident.reset(token)
    return {"status": "error", "error": f"action '{action}' is not dispatchable"}
