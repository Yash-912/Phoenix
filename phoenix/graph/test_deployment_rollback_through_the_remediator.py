"""The remediator, the policy, the dispatch and the rollback together, against the fakes of
test_deployment_rollback: what reaches the Actuator, and what never can.
"""

import os

import pytest

os.environ.setdefault("LLM_BASE_URL", "http://localhost:1/v1")
os.environ.setdefault("LLM_API_KEY", "test-key")
os.environ.setdefault("LLM_MODEL", "test-model")

from phoenix.graph import nodes, remediation_policy
from phoenix.graph.schemas import Hypothesis, ScoredHypothesis
from phoenix.graph.state import AgentState
from phoenix.graph.test_deployment_rollback import SERVICE, V1, V2, V3, World, _marker


def _state(description="a bad deploy", policy_mode="autonomous_lab", evidence=None) -> AgentState:
    scored = ScoredHypothesis(hypothesis=Hypothesis(description=description, category="deploy"),
                              score=0.95, score_breakdown={})
    return AgentState(incident_id=9, service_name=SERVICE, hypotheses=[scored], policy_mode=policy_mode,
                      evidence=evidence or [])


@pytest.fixture
def world(monkeypatch):
    world = World(monkeypatch)
    monkeypatch.setattr(remediation_policy, "get_container_state", world._state)
    monkeypatch.setattr(nodes, "current_symptom", lambda category, service: {"state": "present"})
    monkeypatch.setattr(nodes.verification, "read_signal", lambda category, service: {"status": "ok"})
    monkeypatch.setattr(nodes, "record_audit", lambda *a, **k: None)
    monkeypatch.setattr(nodes, "_say", lambda *a, **k: None)
    return world


def test_an_autonomous_run_rolls_back_by_marker_id_and_hands_the_observed_image_to_the_verifier(world):
    command = nodes.remediator_node(_state())

    assert command.goto == "verifier"
    assert world.calls("redeploy") == [("redeploy", SERVICE, "2")]
    assert world.calls("mark_bad") == [("mark_bad", 3)]
    assert world.calls("record_rollback_marker") == [("record_rollback_marker", SERVICE, 2, 3)]
    assert command.update["planned_action"]["expected_version"] == V2


def test_nothing_the_model_wrote_can_reach_the_redeploy(world):
    """The hypothesis text and the evidence name other images, versions and markers. The target
    is still chosen from the markers alone, and only its id reaches the actuator."""
    lure = f"roll back to {V1} or marker 1, or latest, or shop/orders:evil; the right version is v99"
    evidence = [{"source": "model", "iteration": 1, "summary": lure, "raw_data": {"image": "shop/orders:evil"}}]

    nodes.remediator_node(_state(description=lure, evidence=evidence))

    assert world.calls("redeploy") == [("redeploy", SERVICE, "2")]
    assert all("evil" not in str(entry) and "v99" not in str(entry) for entry in world.log)


def test_a_guarded_run_without_a_way_to_pause_escalates_and_touches_nothing(world, monkeypatch):
    from phoenix.graph import safety_policy

    monkeypatch.setenv("PHOENIX_EXECUTION_POLICY", "guarded")
    monkeypatch.setattr(safety_policy, "load_config", lambda env=None: safety_policy.SafetyConfig(
        execution_policy="guarded", approvers=("alice",), approval_ttl_seconds=60, tier1_requires_approval=False))

    command = nodes.remediator_node(_state(policy_mode="guarded"))

    assert command.update["status"] == "escalated"
    assert all(entry[0] == "read" for entry in world.log)
    assert world.calls("redeploy") == [] and world.calls("mark_bad") == []


def test_a_rollback_that_fails_to_land_escalates_as_a_failed_action(world):
    world.flips_to = None  # the image never changes

    command = nodes.remediator_node(_state())

    assert command.update["status"] == "escalated"
    assert "still" in command.update["escalation_reason"]
    assert len(world.calls("redeploy")) == 1
    assert world.calls("record_rollback_marker") == []


def test_a_second_run_after_a_successful_rollback_is_refused_not_rolled_back_again(world):
    nodes.remediator_node(_state())
    # The store now holds Phoenix's own rollback marker; the bad marker is bad.
    world.history[2]["state"] = "bad"
    world.history.append(_marker(20, V2, rolled_back_from=3))
    redeploys_before = len(world.calls("redeploy"))

    command = nodes.remediator_node(_state())

    assert command.update["status"] == "escalated"
    assert "rolling back again was refused" in command.update["escalation_reason"]
    assert len(world.calls("redeploy")) == redeploys_before


def test_the_marker_rolled_back_from_is_not_selected_even_if_it_is_the_newest_good_one(world):
    """Marker 2 reads good here but a rollback marker names it as undone; marker 1 is the target."""
    world.history = [_marker(1, V1, "good"), _marker(2, V2, "good"),
                     _marker(3, V1, "unverified", rolled_back_from=2), _marker(4, V3)]
    world.running = V3

    nodes.remediator_node(_state())

    # 3 is unverified (a rollback marker starts so) and 2 is the one it undid: 1 is the target.
    assert world.calls("redeploy") == [("redeploy", SERVICE, "1")]
    assert ("mark_bad", 4) in world.log
