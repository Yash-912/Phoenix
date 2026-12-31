"""The observer's one seam to phoenix.yaml: which names and queries a tool uses for a service."""

import pytest

from phoenix.registry import UnknownServiceError
from phoenix.tools import observer_config
from phoenix.tools.observer_fakes import observe, settings_for


def test_nothing_is_observed_until_the_settings_are_loaded(monkeypatch):
    monkeypatch.setattr(observer_config, "_active", None)

    with pytest.raises(observer_config.NotConfiguredError):
        observer_config.active()


def test_configure_makes_the_settings_the_observed_set(monkeypatch, tmp_path):
    monkeypatch.setattr(observer_config, "_active", None)

    observer_config.configure(settings_for(tmp_path, [{"name": "orders"}]))

    assert observer_config.active().service("orders").name == "orders"
    monkeypatch.setattr(observer_config, "_active", None)


def test_the_default_query_is_filled_with_the_services_prometheus_job(monkeypatch, tmp_path):
    config = observe(monkeypatch, tmp_path, [{"name": "web", "prometheus_job": "web-app"}])

    assert config.query("request_rate", "web") == 'sum(rate(http_requests_total{job="web-app"}[5m]))'
    assert 'http_request_duration_seconds_bucket{job="web-app"}' in config.query("p95_latency", "web")
    assert 'status=~"5.."' in config.query("error_rate", "web")


def test_a_service_override_replaces_the_default_query_for_that_service_only(monkeypatch, tmp_path):
    config = observe(monkeypatch, tmp_path, [
        {"name": "web", "prometheus_job": "web-app", "queries": {"up": 'my_up{app="{service}"}'}},
        {"name": "api"},
    ])

    assert config.query("up", "web") == 'my_up{app="web-app"}'
    assert config.query("up", "api") == 'up{job="api"}'


def test_a_global_override_applies_to_every_service_without_its_own(monkeypatch, tmp_path):
    config = observe(monkeypatch, tmp_path, [{"name": "a"}, {"name": "b", "queries": {"up": 'own{j="{service}"}'}}],
                     queries={"up": 'g_up{job="{service}"}'})

    assert config.query("up", "a") == 'g_up{job="a"}'
    assert config.query("up", "b") == 'own{j="b"}'


def test_the_log_selector_comes_from_the_registry(monkeypatch, tmp_path):
    config = observe(monkeypatch, tmp_path, [
        {"name": "web", "container": "shop-web-1"},
        {"name": "api", "selector": '{app="{service}"}'},
    ])

    assert config.log_selector("web") == '{container="shop-web-1"}'
    assert config.log_selector("api") == '{app="api"}'


def test_a_service_that_is_not_configured_is_invisible(monkeypatch, tmp_path):
    config = observe(monkeypatch, tmp_path, [{"name": "web"}])

    with pytest.raises(UnknownServiceError):
        config.query("up", "ghost")
    with pytest.raises(UnknownServiceError):
        config.log_selector("ghost")


def test_a_job_and_a_container_find_their_service_and_an_unknown_one_finds_none(monkeypatch, tmp_path):
    config = observe(monkeypatch, tmp_path, [{"name": "web", "prometheus_job": "web-app", "container": "shop-web-1"}])

    assert config.service_for_job("web-app") == "web"
    assert config.service_for_job("web") is None
    assert config.service_for_container("shop-web-1") == "web"
    assert config.service_for_container("other") is None


def test_the_backend_urls_come_from_the_settings(monkeypatch, tmp_path):
    config = observe(monkeypatch, tmp_path)

    assert (config.prometheus_url, config.loki_url) == ("http://p:9090", "http://l:3100")


def test_the_watcher_hands_the_loaded_settings_to_the_observer_before_it_polls(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:1/v1")
    monkeypatch.setenv("LLM_API_KEY", "k")
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.setenv("PHOENIX_ACTUATOR_TOKEN", "t")
    from phoenix.graph import watcher

    settings_for(tmp_path, [{"name": "orders", "prometheus_job": "orders-prod"}])
    monkeypatch.setenv("PHOENIX_CONFIG", str(tmp_path / "phoenix.yaml"))
    monkeypatch.setattr(observer_config, "_active", None)
    seen = []
    monkeypatch.setattr(watcher, "run_forever", lambda: seen.append(observer_config.active().service("orders")))
    monkeypatch.setattr(watcher, "close_persistence", lambda: None)

    watcher.main()

    assert seen[0].prometheus_job == "orders-prod"
    monkeypatch.setattr(observer_config, "_active", None)
