"""Verification takes every name and URL from phoenix.yaml, and fails closed without them.

The service is `billing`: its Prometheus job is billing-prod, it names its own health and
business URLs, and it has one config key. A check that fell back to the service name as
the job, to a localhost URL or to a lab table would query the wrong thing or nothing, and
a service with no configuration for what a check needs must never be graded as recovered.
"""

import pytest
import requests

from phoenix.graph import verification
from phoenix.tools import observer_config
from phoenix.tools.observer_fakes import observe

ACTION_AT = "2026-09-30T10:00:00Z"
STARTED_AFTER = "2026-09-30T10:00:30Z"
SERVICES = [
    {"name": "billing", "prometheus_job": "billing-prod", "config_keys": ["POOL_SIZE"],
     "health_url": "http://billing.internal:7000/healthz", "business_url": "http://billing.internal:7000/pay"},
    {"name": "ledger", "config_keys": ["A_KEY", "B_KEY"]},
]


@pytest.fixture(autouse=True)
def _observed(monkeypatch, tmp_path):
    observe(monkeypatch, tmp_path, SERVICES)
    monkeypatch.setattr(verification.time, "sleep", lambda s: None)


def _container(started_at=STARTED_AFTER, labels=None, image=None):
    config = {"Labels": labels or {}}
    if image:
        config["Image"] = image
    return {"State": {"Status": "running", "StartedAt": started_at}, "Image": "sha256:x", "Config": config}


# ---- memory queries are the configured ones ----------------------------------------------


def test_the_memory_queries_read_the_services_own_job():
    assert verification._memory_promql("billing") == 'process_resident_memory_bytes{job="billing-prod"}'
    assert verification._slope_promql("billing", 40) == 'deriv(process_resident_memory_bytes{job="billing-prod"}[40s])'
    assert verification._slope_promql("billing") == 'deriv(process_resident_memory_bytes{job="billing-prod"}[5m])'


def test_a_memory_query_override_replaces_the_default_and_the_slope_follows_it(monkeypatch, tmp_path):
    observe(monkeypatch, tmp_path, [{"name": "billing", "queries": {"memory": 'sum(rss_bytes{app="{service}"})'}}])

    assert verification._memory_promql("billing") == 'sum(rss_bytes{app="billing"})'
    assert verification._slope_promql("billing", 40) == 'deriv((sum(rss_bytes{app="billing"}))[40s:15s])'


def test_a_memory_check_for_an_unknown_service_is_inconclusive_and_asks_nothing(monkeypatch):
    monkeypatch.setattr(verification, "query_prometheus", lambda q: pytest.fail("Prometheus was asked"))

    outcome, detail = verification.run_check("memory_leak", "ghost", {"bytes": 9e8}, None)

    assert outcome == "inconclusive"
    assert "ghost" in detail["signal"]["error"]


# ---- the crash check probes the configured health URL -------------------------------------


def _crash_backends(monkeypatch, health):
    asked = []

    def get(url, params=None, timeout=None):
        asked.append(url)

        class Reply:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                if "/containers/" in url:
                    return _container()
                return health

        return Reply()

    from phoenix.tools import docker_tool, health_tool
    monkeypatch.setattr(docker_tool.requests, "get", get)
    monkeypatch.setattr(health_tool.requests, "get", get)
    return asked


def test_the_crash_check_passes_on_the_configured_health_url(monkeypatch):
    asked = _crash_backends(monkeypatch, {"status": "ok"})

    outcome, _ = verification.run_check("crash", "billing", {}, ACTION_AT)

    assert outcome == "pass"
    assert "http://billing.internal:7000/healthz" in asked


def test_the_crash_check_for_a_service_with_no_health_url_is_not_a_pass(monkeypatch):
    _crash_backends(monkeypatch, {"status": "ok"})

    outcome, detail = verification.run_check("crash", "ledger", {}, ACTION_AT)

    assert outcome == "inconclusive"
    assert "health_url" in detail["reason"]


# ---- the deploy check uses the configured business URL -----------------------------------


def test_the_business_endpoint_is_the_configured_url(monkeypatch):
    seen = []

    class Reply:
        status_code = 200
        text = "paid"

    monkeypatch.setattr(verification.requests, "get", lambda url, timeout=None: seen.append(url) or Reply())

    result = verification._probe_business_endpoint("billing")

    assert seen == ["http://billing.internal:7000/pay"]
    assert result["serving"] is True and result["url"] == "http://billing.internal:7000/pay"


def test_a_service_with_no_business_url_is_not_probed_and_the_deploy_check_is_inconclusive(monkeypatch):
    monkeypatch.setattr(verification.requests, "get", lambda *a, **k: pytest.fail("a request was made"))
    monkeypatch.setattr(verification, "get_container_state", lambda name: _container(image="r2"))

    result = verification._probe_business_endpoint("ledger")
    outcome, _ = verification.run_check("deploy", "ledger", {}, ACTION_AT, "r2")

    assert result["status"] == "error" and "business_url" in result["error"]
    assert outcome == "inconclusive"


def test_an_unreachable_business_url_stays_an_unreadable_signal(monkeypatch):
    def down(url, timeout=None):
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(verification.requests, "get", down)

    assert verification._probe_business_endpoint("billing")["status"] == "error"


# ---- the config check reads the configured key -------------------------------------------


def _health(monkeypatch, app):
    monkeypatch.setattr(verification, "inspect_health", lambda name: {"app": app})


def test_the_config_check_reads_the_services_one_configured_key(monkeypatch):
    _health(monkeypatch, {"status": "ok", "pool_size": 10})

    outcome, detail = verification.run_check("config", "billing", {}, ACTION_AT, "10")

    assert outcome == "pass"
    assert detail["key"] == "POOL_SIZE"


def test_the_config_check_fails_when_the_service_reports_another_value(monkeypatch):
    _health(monkeypatch, {"status": "ok", "pool_size": 1})

    assert verification.run_check("config", "billing", {}, ACTION_AT, "10")[0] == "fail"


@pytest.mark.parametrize("service", ["ledger", "ghost"])
def test_the_config_check_without_exactly_one_configured_key_is_inconclusive(monkeypatch, service):
    _health(monkeypatch, {"status": "ok", "a_key": 10})

    outcome, detail = verification.run_check("config", service, {}, ACTION_AT, "10")

    assert outcome == "inconclusive"
    assert detail["signal"]["error"]


def test_the_config_check_before_the_settings_load_is_inconclusive(monkeypatch):
    monkeypatch.setattr(observer_config, "_active", None)
    _health(monkeypatch, {"status": "ok", "pool_size": 10})

    assert verification.run_check("config", "billing", {}, ACTION_AT, "10")[0] == "inconclusive"
