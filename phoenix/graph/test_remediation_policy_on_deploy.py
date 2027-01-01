"""The deployment rollback plan against the real target resolution (only the reads are faked)."""

from phoenix.graph import marker_store, remediation_policy
from phoenix.graph.remediation_policy import plan_action
from phoenix.graph.schemas import Hypothesis, ScoredHypothesis
from phoenix.graph.state import AgentState

SERVICE = "orders"


def _state() -> AgentState:
    scored = ScoredHypothesis(hypothesis=Hypothesis(description="a bad deploy", category="deploy"),
                              score=0.9, score_breakdown={})
    return AgentState(incident_id=1, service_name=SERVICE, hypotheses=[scored])


def _marker(marker_id, image, state="unverified"):
    return {"id": marker_id, "service": SERVICE, "timestamp": "t", "image_tag": image, "git_commit": "a",
            "config": {}, "state": state, "previous_marker": None, "rolled_back_from": None}


def _world(monkeypatch, running, markers):
    monkeypatch.setattr(remediation_policy, "get_container_state",
                        lambda name: running if isinstance(running, dict) else {"Config": {"Image": running}})
    monkeypatch.setattr(marker_store, "recent_markers", lambda service, limit=10: list(reversed(markers)))


def test_a_plan_is_two_marker_ids_from_the_newest_good_marker_and_the_running_newest(monkeypatch):
    _world(monkeypatch, "shop/orders:v3", [_marker(1, "shop/orders:v1", "good"), _marker(2, "shop/orders:v2", "bad"),
                                           _marker(3, "shop/orders:v3")])

    plan = plan_action(_state())

    assert plan.available is True and plan.action == "rollback_deployment"
    assert plan.args == ("1", "3")
    assert plan.container == SERVICE and plan.check == "deploy"


def test_a_running_image_that_is_not_the_newest_markers_escalates_with_both_images(monkeypatch):
    _world(monkeypatch, "shop/orders:hotfix", [_marker(1, "shop/orders:v1", "good"), _marker(2, "shop/orders:v2")])

    plan = plan_action(_state())

    assert plan.available is False
    assert plan.escalation == "rollback_refused_running_image_differs_from_newest"
    assert "shop/orders:hotfix" in plan.reasoning and "shop/orders:v2" in plan.reasoning


def test_an_unreadable_container_escalates(monkeypatch):
    _world(monkeypatch, {"status": "error", "error": "proxy down"}, [_marker(1, "a", "good"), _marker(2, "b")])

    assert plan_action(_state()).escalation == "rollback_refused_running_image_unreadable"


def test_a_container_read_that_raises_escalates(monkeypatch):
    _world(monkeypatch, "x", [_marker(1, "a", "good"), _marker(2, "b")])

    def boom(name):
        raise RuntimeError("boom")

    monkeypatch.setattr(remediation_policy, "get_container_state", boom)

    assert plan_action(_state()).escalation == "rollback_refused_running_image_unreadable"


def test_no_good_marker_older_than_the_suspect_escalates(monkeypatch):
    _world(monkeypatch, "shop/orders:v2", [_marker(1, "shop/orders:v1"), _marker(2, "shop/orders:v2")])

    plan = plan_action(_state())

    assert plan.escalation == "rollback_refused_no_target"
    assert plan.args == ()


def test_an_unreadable_history_escalates(monkeypatch):
    _world(monkeypatch, "shop/orders:v2", [])

    def boom(service, limit=10):
        raise marker_store.MarkerStoreError("database down")

    monkeypatch.setattr(marker_store, "recent_markers", boom)

    assert plan_action(_state()).escalation == "rollback_refused_history_unreadable"
