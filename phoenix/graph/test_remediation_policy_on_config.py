"""The config rollback target is chosen from the service's configured key, not a lab table.

The service is `billing` with one listed key. A service that lists none, several or is not
configured gets no plan: the policy refuses rather than picks a key.
"""

import pytest

from phoenix.graph import remediation_policy
from phoenix.graph.schemas import Hypothesis, ScoredHypothesis
from phoenix.graph.state import AgentState
from phoenix.tools.observer_fakes import observe

SERVICES = [
    {"name": "billing", "config_keys": ["POOL_SIZE"]},
    {"name": "ledger", "config_keys": ["A_KEY", "B_KEY"]},
    {"name": "plain"},
]


@pytest.fixture(autouse=True)
def _observed(monkeypatch, tmp_path):
    observe(monkeypatch, tmp_path, SERVICES)


def _target_for(monkeypatch, service, running):
    seen = {}

    def resolve(service_name, key, running_value=None):
        seen.update(service=service_name, key=key, running=running_value)
        return None

    monkeypatch.setattr(remediation_policy, "resolve_config_rollback_target", resolve)
    monkeypatch.setattr(remediation_policy, "inspect_health", lambda name: {"app": {"status": "ok", "pool_size": running}})
    remediation_policy._resolve_tier_2_target("rollback_config", service)
    return seen


def test_the_key_is_the_one_phoenix_yaml_lists_and_its_live_value_is_read_from_health(monkeypatch):
    assert _target_for(monkeypatch, "billing", 4) == {"service": "billing", "key": "POOL_SIZE", "running": "4"}


@pytest.mark.parametrize("service", ["ledger", "plain", "ghost"])
def test_no_single_configured_key_means_no_target_and_nothing_is_resolved(monkeypatch, service):
    assert _target_for(monkeypatch, service, 4) == {}


def test_a_config_diagnosis_for_a_service_with_no_key_has_no_action(monkeypatch):
    state = AgentState(
        incident_id=1, service_name="plain",
        hypotheses=[ScoredHypothesis(hypothesis=Hypothesis(description="bad value", category="config"),
                                     score=0.9, score_breakdown={})],
    )

    plan = remediation_policy.plan_action(state)

    assert plan.available is False and plan.action is None


def test_the_policy_holds_no_per_service_tables():
    assert not hasattr(remediation_policy, "CONFIG_KEYS_BY_SERVICE")
    assert not hasattr(remediation_policy, "CONFIG_HEALTH_FIELDS")
