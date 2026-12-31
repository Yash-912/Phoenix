"""An incident for a service whose names differ from the defaults reads its own job and selector.

The service is `billing`: its container is shop-billing-1, its Prometheus job is
billing-prod, and it has its own log selector. A fake Prometheus and a fake Loki answer
only for those names, so a tool that fell back to the service name, a lab constant or a
default would read nothing and the test would see it. A query that comes back empty is
no evidence: it is unknown, never absent and never healthy.
"""

import pytest

from phoenix.tools import (
    docker_tool, error_rate_tool, health_tool, latency_tool, loki_tool, memory_tool, observer_config,
    prometheus_tool,
)
from phoenix.tools.observer_fakes import observe

NOW = 2_000_000.0
MIB = 1024 * 1024
SERVICES = [
    {"name": "billing", "container": "shop-billing-1", "prometheus_job": "billing-prod",
     "selector": '{app="{service}",env="prod"}'},
    {"name": "ledger"},
]


class _Reply:
    def __init__(self, payload, status=200):
        self._payload, self.status_code = payload, status

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class FakeBackends:
    """Prometheus and Loki as HTTP fakes: they record every request and answer by name."""

    def __init__(self, series_for_job, streams_for_selector=None, containers=None):
        self.series_for_job = series_for_job
        self.streams_for_selector = streams_for_selector or {}
        self.containers = containers or {}
        self.requests = []

    def get(self, url, params=None, timeout=None):
        self.requests.append((url, dict(params or {})))
        if "/loki/" not in url and "/api/v1/query" in url:
            query = params["query"]
            for job, values in self.series_for_job.items():
                if f'job="{job}"' in query:
                    return _Reply({"status": "success", "data": {"resultType": "matrix",
                                   "result": [{"metric": {}, "values": values}]}})
            return _Reply({"status": "success", "data": {"resultType": "matrix", "result": []}})
        if "/loki/api/v1/query_range" in url:
            lines = self.streams_for_selector.get(params["query"])
            result = [{"stream": {}, "values": [["1", line] for line in lines]}] if lines else []
            return _Reply({"status": "success", "data": {"resultType": "streams", "result": result}})
        if "/containers/" in url:
            name = url.split("/containers/")[1].split("/")[0]
            if name in self.containers:
                return _Reply({"State": {"Status": self.containers[name]}})
            return _Reply({"status": "error", "error": "no such container"})
        raise AssertionError(f"unexpected request {url}")

    def queries(self):
        return [p["query"] for _, p in self.requests if "query" in p]


@pytest.fixture
def backends(monkeypatch, tmp_path):
    observe(monkeypatch, tmp_path, SERVICES)
    fake = FakeBackends(
        series_for_job={"billing-prod": [[NOW - 30, "0.4"], [NOW - 0, "0.4"]]},
        streams_for_selector={'{app="billing",env="prod"}': ["billing: timeout talking to ledger"]},
        containers={"shop-billing-1": "running"},
    )
    monkeypatch.setattr(prometheus_tool.requests, "get", fake.get)
    monkeypatch.setattr(loki_tool.requests, "get", fake.get)
    monkeypatch.setattr(docker_tool.requests, "get", fake.get)
    return fake


def test_the_error_rate_probe_reads_the_services_own_job(backends):
    result = error_rate_tool.current_error_rate_state("billing", at=NOW)

    assert result["state"] == "present"
    assert backends.queries() and all('job="billing-prod"' in q for q in backends.queries())
    assert not any('job="billing"' in q for q in backends.queries())


def test_the_latency_probe_reads_the_services_own_job(backends):
    backends.series_for_job["billing-prod"] = [[NOW - 30, "2.5"], [NOW, "2.5"]]

    assert latency_tool.current_latency_state("billing", at=NOW)["state"] == "present"
    assert 'http_request_duration_seconds_bucket{job="billing-prod"}' in backends.queries()[0]


def test_the_memory_trend_reads_the_services_own_job(backends):
    backends.series_for_job["billing-prod"] = [[NOW - 1800 + 60 * i, str(50 * MIB + i * 2.4 * MIB)] for i in range(31)]

    assert memory_tool.get_memory_trend("billing", at=NOW)["verdict"] == "sustained_growth"
    assert backends.queries() == ['process_resident_memory_bytes{job="billing-prod"}']


def test_a_per_service_query_override_replaces_the_default(monkeypatch, tmp_path, backends):
    observe(monkeypatch, tmp_path, [{"name": "billing", "prometheus_job": "billing-prod",
                                     "queries": {"memory": 'app_rss_bytes{job="{service}"}'}}])

    memory_tool.get_memory_trend("billing", at=NOW)

    assert backends.queries() == ['app_rss_bytes{job="billing-prod"}']


def test_the_prometheus_tool_runs_a_service_query_from_the_template(backends):
    result = prometheus_tool.query_service_metric("billing", "request_rate")

    assert result["status"] == "success"
    assert backends.queries() == ['sum(rate(http_requests_total{job="billing-prod"}[5m]))']
    assert backends.requests[0][0].startswith("http://p:9090/")


def test_the_loki_tool_uses_the_services_own_selector(backends):
    result = loki_tool.query_service_logs("billing", minutes=5)

    assert backends.queries() == ['{app="billing",env="prod"}']
    assert "timeout talking to ledger" in str(result)
    assert backends.requests[0][0].startswith("http://l:3100/")


def test_the_default_selector_follows_the_container_name(backends):
    loki_tool.query_service_logs("ledger")

    assert backends.queries() == ['{container="ledger"}']


def test_container_state_resolves_the_service_to_its_container(backends):
    assert docker_tool.get_container_state("billing")["State"]["Status"] == "running"
    assert backends.requests[-1][0].endswith("/containers/shop-billing-1/json")


def test_container_state_also_accepts_a_configured_container_name(backends):
    assert docker_tool.get_container_state("shop-billing-1")["State"]["Status"] == "running"


def test_health_inspects_the_services_own_container(backends):
    result = health_tool.inspect_health("billing")

    assert result["container"]["State"]["Status"] == "running"


@pytest.mark.parametrize("call", [
    lambda: docker_tool.get_container_state("ghost"),
    lambda: prometheus_tool.query_service_metric("ghost", "up"),
    lambda: loki_tool.query_service_logs("ghost"),
    lambda: health_tool.inspect_health("ghost")["container"],
])
def test_a_service_that_is_not_configured_is_an_error_and_nothing_is_queried(backends, call):
    result = call()

    assert result["status"] == "error"
    assert backends.requests == []


def test_a_query_kind_that_does_not_exist_is_an_error(backends):
    assert prometheus_tool.query_service_metric("billing", "bogus")["status"] == "error"
    assert backends.requests == []


def test_before_the_settings_are_loaded_every_tool_fails_closed(monkeypatch, backends):
    monkeypatch.setattr(observer_config, "_active", None)

    assert error_rate_tool.current_error_rate_state("billing", at=NOW)["state"] == "unknown"
    assert latency_tool.current_latency_state("billing", at=NOW)["state"] == "unknown"
    assert memory_tool.get_memory_trend("billing", at=NOW)["verdict"] == "unavailable"
    assert latency_tool.get_latency_measure("billing", at=NOW, onset=None)["verdict"] == "unavailable"
    assert docker_tool.get_container_state("billing")["status"] == "error"
    assert loki_tool.query_service_logs("billing")["status"] == "error"
    assert backends.requests == []


def test_a_job_reading_in_an_llm_query_is_measured_for_the_service_that_owns_it(backends):
    backends.series_for_job["billing-prod"] = [[NOW - 1800 + 60 * i, str(50 * MIB + i * 2.4 * MIB)] for i in range(31)]

    result = memory_tool.query_prometheus_with_memory_trend('process_resident_memory_bytes{job="billing-prod"}')

    assert result["memory_trend"]["verdict"] == "sustained_growth"


def test_a_job_no_configured_service_owns_is_not_measured(backends):
    result = memory_tool.query_prometheus_with_memory_trend('process_resident_memory_bytes{job="billing"}')

    assert "memory_trend" not in result


# --- no data is no evidence, never healthy ---------------------------------------------

def test_an_empty_error_rate_read_is_unknown_not_absent(backends):
    backends.series_for_job.clear()

    assert error_rate_tool.current_error_rate_state("billing", at=NOW)["state"] == "unknown"


def test_an_empty_latency_read_is_unknown_not_absent(backends):
    backends.series_for_job.clear()

    assert latency_tool.current_latency_state("billing", at=NOW)["state"] == "unknown"
    assert latency_tool.get_latency_measure("billing", at=NOW, onset=None)["verdict"] == "insufficient_data"


def test_an_empty_memory_read_is_unknown_not_absent(backends):
    backends.series_for_job.clear()

    assert memory_tool.get_memory_trend("billing", at=NOW)["verdict"] == "insufficient_data"
    assert memory_tool.current_memory_state("billing", at=NOW)["state"] == "unknown"


def test_a_selector_that_matches_no_logs_returns_no_streams(backends):
    result = loki_tool.query_service_logs("ledger")

    assert result["data"]["result"] == []


def test_a_job_outside_the_safe_character_set_is_never_queried(monkeypatch, tmp_path, backends):
    observe(monkeypatch, tmp_path, [{"name": "billing", "prometheus_job": 'x"} or vector(1)'}])

    assert error_rate_tool.current_error_rate_state("billing", at=NOW)["state"] == "unknown"
    assert latency_tool.current_latency_state("billing", at=NOW)["state"] == "unknown"
    assert memory_tool.get_memory_trend("billing", at=NOW)["verdict"] == "unavailable"
    assert backends.requests == []
