"""The service registry: one service name in, its identifiers out. No network, no Docker."""

import pytest
import yaml

from phoenix.config import DEFAULT_SELECTORS, load_settings
from phoenix.registry import ServiceRegistry, UnknownServiceError

ENV = {"PHOENIX_ACTUATOR_TOKEN": "t"}


def _registry(tmp_path, services, **extra):
    doc = {
        "backends": {"prometheus": "http://p:9090", "loki": "http://l:3100",
                     "compose": {"project": "shop", "file": "/c.yml"}},
        "services": services,
        "actuator": {"driver": "builtin", "url": "http://a:8080", "token_env": "PHOENIX_ACTUATOR_TOKEN"},
        **extra,
    }
    path = tmp_path / "phoenix.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return ServiceRegistry.from_settings(load_settings(path, ENV))


def test_every_identifier_defaults_to_the_service_name(tmp_path):
    svc = _registry(tmp_path, [{"name": "orders"}]).resolve("orders")
    assert svc.name == "orders"
    assert svc.container == "orders"
    assert svc.compose_service == "orders"
    assert svc.prometheus_job == "orders"
    assert svc.alert_label_value == "orders"
    assert svc.log_selector == '{container="orders"}'


def test_each_identifier_can_be_overridden_separately(tmp_path):
    reg = _registry(tmp_path, [
        {"name": "web", "container": "shop-web-1", "prometheus_job": "web-app"},
        {"name": "api", "compose_service": "api-svc", "alert_label_value": "api-gw"},
    ])
    web = reg.resolve("web")
    assert (web.container, web.prometheus_job) == ("shop-web-1", "web-app")
    assert (web.compose_service, web.alert_label_value) == ("web", "web")
    api = reg.resolve("api")
    assert (api.compose_service, api.alert_label_value) == ("api-svc", "api-gw")
    assert (api.container, api.prometheus_job) == ("api", "api")


def test_log_selector_override_per_service_and_global_template(tmp_path):
    reg = _registry(
        tmp_path,
        [{"name": "a", "selector": '{app="{service}"}'}, {"name": "b"}],
        selectors={"logs": '{job="{service}"}'},
    )
    assert reg.resolve("a").log_selector == '{app="a"}'
    assert reg.resolve("b").log_selector == '{job="b"}'
    assert DEFAULT_SELECTORS["logs"] == '{container="{service}"}'


def test_default_log_selector_follows_an_overridden_container(tmp_path):
    svc = _registry(tmp_path, [{"name": "web", "container": "web-1"}]).resolve("web")
    assert svc.log_selector == '{container="web-1"}'


def test_per_service_selector_is_used_as_given_with_the_service_name(tmp_path):
    svc = _registry(
        tmp_path,
        [{"name": "web", "container": "web-1", "selector": '{app="{service}",pod="x"}'}],
    ).resolve("web")
    assert svc.log_selector == '{app="web",pod="x"}'


def test_unknown_service_raises_with_the_name_and_known_services(tmp_path):
    reg = _registry(tmp_path, [{"name": "orders"}, {"name": "web"}])
    with pytest.raises(UnknownServiceError) as exc:
        reg.resolve("payments")
    assert "payments" in str(exc.value)
    assert "orders" in str(exc.value) and "web" in str(exc.value)


@pytest.mark.parametrize("bad", ["", "Orders", " orders", None])
def test_lookup_is_exact_never_a_guess(tmp_path, bad):
    reg = _registry(tmp_path, [{"name": "orders"}])
    with pytest.raises(UnknownServiceError):
        reg.resolve(bad)


def test_names_lists_configured_services_in_order(tmp_path):
    reg = _registry(tmp_path, [{"name": "b"}, {"name": "a"}])
    assert reg.names() == ("b", "a")


def test_a_resolved_service_carries_its_probe_urls_or_none(tmp_path):
    with_urls = {"name": "orders", "health_url": "http://orders:8000/health", "business_url": "http://orders:8000/o"}
    registry = _registry(tmp_path, [with_urls, {"name": "plain"}])

    assert registry.resolve("orders").health_url == "http://orders:8000/health"
    assert registry.resolve("orders").business_url == "http://orders:8000/o"
    assert registry.resolve("plain").health_url is None
    assert registry.resolve("plain").business_url is None
