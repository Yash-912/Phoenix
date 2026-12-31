"""inspect_health probes the URL phoenix.yaml names for the service, and no other.

A service with no health_url has no app probe: that is the error envelope, which the
checks downstream grade as "could not check", never as healthy. Nothing is guessed from
the service name or from a port.
"""

import pytest
import requests

from phoenix.tools import docker_tool, health_tool, observer_config
from phoenix.tools.observer_fakes import observe


class _Reply:
    def __init__(self, payload, status=200):
        self._payload, self.status_code = payload, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")

    def json(self):
        return self._payload


@pytest.fixture
def web(monkeypatch, tmp_path):
    """One service with a health URL and one without, and a fake HTTP that records what is asked."""
    observe(monkeypatch, tmp_path, [
        {"name": "billing", "health_url": "http://billing.internal:7000/healthz"},
        {"name": "ledger"},
    ])
    asked = []

    def get(url, params=None, timeout=None):
        asked.append(url)
        if "/containers/" in url:
            return _Reply({"State": {"Status": "running"}})
        if url == "http://billing.internal:7000/healthz":
            return _Reply({"status": "ok", "pool": 4})
        raise AssertionError(f"unexpected request {url}")

    monkeypatch.setattr(health_tool.requests, "get", get)
    monkeypatch.setattr(docker_tool.requests, "get", get)
    return asked


def test_the_app_probe_goes_to_the_configured_health_url(web):
    result = health_tool.inspect_health("billing")

    assert result["app"] == {"status": "ok", "pool": 4}
    assert "http://billing.internal:7000/healthz" in web
    assert not any("localhost" in url for url in web if "/containers/" not in url)


def test_a_service_without_a_health_url_is_not_probed_and_is_not_healthy(web):
    result = health_tool.inspect_health("ledger")

    assert result["app"]["status"] == "error"
    assert "health_url" in result["app"]["error"]
    assert [u for u in web if "/containers/" not in u] == []


def test_a_health_endpoint_that_fails_is_the_error_envelope(web, monkeypatch):
    def refuse(url, params=None, timeout=None):
        if "/containers/" in url:
            return _Reply({"State": {"Status": "running"}})
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(health_tool.requests, "get", refuse)

    assert health_tool.inspect_health("billing")["app"]["status"] == "error"


def test_before_the_settings_are_loaded_nothing_is_probed(monkeypatch):
    monkeypatch.setattr(observer_config, "_active", None)
    monkeypatch.setattr(health_tool.requests, "get", lambda *a, **k: pytest.fail("a request was made"))

    result = health_tool.inspect_health("billing")

    assert result["app"]["status"] == "error"


def test_the_module_keeps_no_port_table():
    assert not hasattr(health_tool, "SERVICE_PORTS")
