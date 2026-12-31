"""An incident for a service that is not in the lab runs the whole graph on its own names.

The service is `billing`: its container is shop-billing-1, its Prometheus job is
billing-prod, it has its own log selector and its own health URL. Prometheus, Loki, the
Docker view and the service's /health are fakes that answer only for those names, and the
tool functions, scoring, policy and verification are the real ones. Only the model and
the actuator are replaced: the model by a script that asks for what the observer's prompt
told it to ask for, and the actuator because the restart path belongs to ticket 13.

The assertions are on what is observable afterwards: the run's final status, what the fakes
were asked, and the calls the actuator received.
"""

import os

os.environ.setdefault("LLM_BASE_URL", "http://localhost:1/v1")
os.environ.setdefault("LLM_API_KEY", "test-key")
os.environ.setdefault("LLM_MODEL", "test-model")

import pytest
import requests

from phoenix.graph import graph, nodes
from phoenix.graph import remediation_dispatch as dispatch
from phoenix.graph.llm_client import HypothesisDecision, ToolCallDecision
from phoenix.graph.schemas import DiagnoserOutput, Hypothesis
from phoenix.graph.state import AgentState
from phoenix.tools import docker_tool, health_tool, loki_tool, prometheus_tool
from phoenix.tools.observer_fakes import observe

SELECTOR = '{app="billing",env="prod"}'
HEALTH_URL = "http://billing.internal:7000/healthz"
LONG_AFTER = "2999-01-01T00:00:00.000000000Z"


class _Reply:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class Stack:
    """Prometheus, Loki, the Docker view and the service's /health, as one recording fake."""

    def __init__(self):
        self.restarted = False
        self.requests = []
        self.health = {"status": "ok"}

    def container(self):
        if self.restarted:
            return {"State": {"Status": "running", "StartedAt": LONG_AFTER}, "Config": {"Labels": {}}}
        return {"State": {"Status": "exited", "ExitCode": 1, "StartedAt": "2026-01-01T00:00:00Z"},
                "Config": {"Labels": {}}}

    def get(self, url, params=None, timeout=None):
        self.requests.append((url, dict(params or {})))
        if "/loki/api/v1/query_range" in url:
            lines = ["billing: fatal, process exit 1, crash"] if params["query"] == SELECTOR else []
            result = [{"stream": {}, "values": [["1", line] for line in lines]}] if lines else []
            return _Reply({"status": "success", "data": {"resultType": "streams", "result": result}})
        if "/api/v1/query" in url:
            up = 'up{job="billing-prod"}' in params["query"]
            result = [{"metric": {"job": "billing-prod"}, "value": [1.0, "0"]}] if up else []
            return _Reply({"status": "success", "data": {"resultType": "vector", "result": result}})
        if "/containers/shop-billing-1/json" in url:
            return _Reply(self.container())
        if url == HEALTH_URL:
            return _Reply(self.health)
        raise AssertionError(f"unexpected request {url}")


@pytest.fixture
def stack(monkeypatch):
    fake = Stack()
    for module in (prometheus_tool, loki_tool, docker_tool, health_tool):
        monkeypatch.setattr(module.requests, "get", fake.get)
    return fake


def _run(monkeypatch, tmp_path, stack, service):
    observe(monkeypatch, tmp_path, [service, {"name": "ledger"}])
    restarts = []
    asked_by_model = []

    def tool_calls(service_name, evidence_so_far, evidence_requests):
        asked_by_model.append(service_name)
        return ToolCallDecision(
            [
                {"name": "query_prometheus", "arguments": {"promql": 'up{job="billing-prod"}'}},
                {"name": "query_loki", "arguments": {"logql": SELECTOR}},
                {"name": "get_container_state", "arguments": {"container_name": "billing"}},
                {"name": "inspect_health", "arguments": {"service_name": "billing"}},
            ],
            1,
        )

    def hypotheses(service_name, evidence_so_far):
        return HypothesisDecision(
            DiagnoserOutput(hypotheses=[Hypothesis(description="billing crashed", category="crash")]), 1
        )

    def restart(name):
        restarts.append(name)
        stack.restarted = True
        return {"status": "ok"}

    monkeypatch.setattr(nodes, "decide_tool_calls", tool_calls)
    monkeypatch.setattr(nodes, "decide_hypotheses", hypotheses)
    monkeypatch.setitem(dispatch.REMEDIATION_DISPATCH, "restart_service", restart)
    monkeypatch.setattr(nodes.time, "sleep", lambda seconds: None)
    final = graph.build_graph().invoke(
        AgentState(incident_id=1, service_name="billing", token_budget=100000, max_iterations=5)
    )
    return dict(final), restarts, asked_by_model


SERVICE = {"name": "billing", "container": "shop-billing-1", "prometheus_job": "billing-prod",
           "selector": '{app="{service}",env="prod"}', "health_url": HEALTH_URL}


def test_a_non_lab_incident_passes_observer_diagnoser_router_and_verifier(monkeypatch, tmp_path, stack):
    final, restarts, asked = _run(monkeypatch, tmp_path, stack, SERVICE)

    assert asked == ["billing"]                                   # observer
    assert final["hypotheses"][0].hypothesis.category == "crash"  # diagnoser
    assert final["confidence"] >= final["confidence_threshold"]   # router let it act
    assert restarts == ["billing"]                                # remediator
    assert final["verification_result"]["outcome"] == "pass"      # verifier
    assert final["status"] == "resolved"


def test_every_read_in_the_run_used_the_services_own_names_and_urls(monkeypatch, tmp_path, stack):
    _run(monkeypatch, tmp_path, stack, SERVICE)

    urls = [url for url, _ in stack.requests]
    assert HEALTH_URL in urls
    assert any(url.endswith("/containers/shop-billing-1/json") for url in urls)
    assert not any(":800" in url for url in urls)
    queries = [params["query"] for _, params in stack.requests if "query" in params]
    assert SELECTOR in queries and 'up{job="billing-prod"}' in queries


def test_a_service_with_no_health_url_is_never_reported_recovered(monkeypatch, tmp_path, stack):
    no_url = {k: v for k, v in SERVICE.items() if k != "health_url"}

    final, restarts, _ = _run(monkeypatch, tmp_path, stack, no_url)

    assert final["verification_result"]["outcome"] == "inconclusive"
    assert final["status"] != "resolved"
    assert not any(url == HEALTH_URL for url, _ in stack.requests)


def test_a_health_endpoint_that_cannot_be_reached_is_never_reported_recovered(monkeypatch, tmp_path, stack):
    real_get = stack.get

    def get(url, params=None, timeout=None):
        if url == HEALTH_URL:
            raise requests.ConnectionError("refused")
        return real_get(url, params, timeout)

    for module in (prometheus_tool, loki_tool, docker_tool, health_tool):
        monkeypatch.setattr(module.requests, "get", get)

    final, _, _ = _run(monkeypatch, tmp_path, stack, SERVICE)

    assert final["verification_result"]["outcome"] == "inconclusive"
    assert final["status"] != "resolved"
