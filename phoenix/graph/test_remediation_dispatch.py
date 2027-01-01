import os

import pytest

os.environ.setdefault("LLM_BASE_URL", "http://localhost:1/v1")
os.environ.setdefault("LLM_API_KEY", "test-key")
os.environ.setdefault("LLM_MODEL", "test-model")

from phoenix.graph import nodes
from phoenix.graph.llm_client import TOOL_SCHEMAS
from phoenix.graph.remediation_dispatch import REMEDIATION_DISPATCH, TIER_2_DISPATCH

# Spelled out as a literal rather than derived from either table it checks.
# Deriving it would make the assertions tautological: a mutating action added to
# TOOL_DISPATCH would widen the expected set along with it, and the boundary
# would pass while broken. This is the same set test_nodes.py pins, kept here so
# the boundary this module exists to enforce is checked in the file that owns it.
OBSERVER_TOOLS = {
    "query_prometheus",
    "query_loki",
    "get_container_state",
    "inspect_health",
    "get_recent_deployments",
}


def test_no_mutating_action_is_reachable_from_the_observer():
    assert set(REMEDIATION_DISPATCH) & set(nodes.TOOL_DISPATCH) == set()


def test_every_action_the_policy_can_plan_is_dispatchable():
    """Both tiers are checked, since Phase 4 routes deploy to the Tier 2 table."""
    from phoenix.graph.remediation_dispatch import TIER_2_DISPATCH
    from phoenix.graph.remediation_policy import CATEGORY_ACTIONS

    for actions in CATEGORY_ACTIONS.values():
        for action in actions:
            assert action in REMEDIATION_DISPATCH | TIER_2_DISPATCH, action


def test_the_two_dispatch_tables_do_not_overlap():
    """An action in both tables would be reachable through the cheaper path."""
    assert set(REMEDIATION_DISPATCH) & set(TIER_2_DISPATCH) == set()


def test_the_llm_is_offered_exactly_the_five_read_only_tools():
    assert {schema["function"]["name"] for schema in TOOL_SCHEMAS} == OBSERVER_TOOLS
    assert set(nodes.TOOL_DISPATCH) == OBSERVER_TOOLS


def test_no_observer_tool_name_collides_with_a_remediation_action():
    assert OBSERVER_TOOLS & set(REMEDIATION_DISPATCH) == set()


def test_both_tier_2_actions_are_bound_to_their_own_tool():
    from phoenix.tools import remediation_tool

    # The deployment rollback goes through the Actuator, not through remediation_tool.
    assert TIER_2_DISPATCH["rollback_deployment"].__name__ == "_rollback_deployment"
    assert not hasattr(remediation_tool, "rollback_deployment")
    # The config rollback goes through the Actuator too, not through remediation_tool.
    assert TIER_2_DISPATCH["rollback_config"].__name__ == "_rollback_config"
    assert not hasattr(remediation_tool, "rollback_config")


def test_a_deployment_rollback_is_dispatched_with_the_incident_and_only_the_two_marker_ids(monkeypatch):
    from phoenix.graph import deployment_rollback
    from phoenix.graph.remediation_dispatch import dispatch

    calls = []
    monkeypatch.setattr(deployment_rollback, "rollback_deployment",
                        lambda service, target, origin, incident_id: calls.append((service, target, origin, incident_id))
                        or {"status": "ok"})

    assert dispatch("rollback_deployment", "orders", ("2", "3"), incident_id=9) == {"status": "ok"}

    assert calls == [("orders", "2", "3", 9)]


def test_a_deployment_rollback_with_the_wrong_number_of_arguments_is_refused_not_run(monkeypatch):
    from phoenix.graph import deployment_rollback
    from phoenix.graph.remediation_dispatch import dispatch

    monkeypatch.setattr(deployment_rollback, "rollback_deployment",
                        lambda *a: pytest.fail("a rollback with a version-shaped argument must not run"))

    for args in ((), ("v17",), ("2", "3", "v17"), ("latest", "3", "extra")):
        result = dispatch("rollback_deployment", "orders", args, incident_id=9)
        assert result["status"] == "error"


def test_a_config_rollback_is_dispatched_with_the_incident_the_key_and_only_the_two_marker_ids(monkeypatch):
    from phoenix.graph import config_rollback
    from phoenix.graph.remediation_dispatch import dispatch

    calls = []
    monkeypatch.setattr(config_rollback, "rollback_config",
                        lambda service, key, target, origin, incident_id: calls.append((service, key, target, origin, incident_id))
                        or {"status": "ok"})

    assert dispatch("rollback_config", "billing", ("POOL_SIZE", "2", "3"), incident_id=9) == {"status": "ok"}

    assert calls == [("billing", "POOL_SIZE", "2", "3", 9)]


@pytest.mark.parametrize("args", [(), ("POOL_SIZE",), ("POOL_SIZE", "2"), ("POOL_SIZE", "2", "3", "10"), ("POOL_SIZE", "10", "2", "3")])
def test_a_config_rollback_with_any_other_number_of_arguments_is_not_run(monkeypatch, args):
    from phoenix.graph import config_rollback
    from phoenix.graph.remediation_dispatch import dispatch

    monkeypatch.setattr(config_rollback, "rollback_config", lambda *a: pytest.fail("must not run"))

    assert dispatch("rollback_config", "billing", args, incident_id=9)["status"] == "error"
