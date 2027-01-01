"""phoenix.yaml: a file goes in, and either loaded settings or a named error comes out.

No network and no Docker. Secrets are read from a fake environment mapping, and the
files are written to a temporary directory.
"""

import copy
from pathlib import Path

import pytest
import yaml

from phoenix import config
from phoenix.config import ConfigError, load_settings

ENV = {"PHOENIX_ACTUATOR_TOKEN": "actuator-secret", "LLM_API_KEY": "llm-secret"}

VALID = {
    "backends": {
        "prometheus": "http://prometheus:9090",
        "loki": "http://loki:3100",
        "compose": {"project": "shop", "file": "/compose/docker-compose.yml"},
    },
    "services": [
        {"name": "orders", "restart": True, "config_keys": ["POOL_SIZE"],
         "repo": {"path": "/repos/shop", "source_dir": "orders",
                  "install_command": "pip install -r requirements.txt", "test_command": "pytest"}},
        {"name": "web", "container": "shop-web-1", "prometheus_job": "web-app",
         "alert_label_value": "web-frontend", "compose_service": "web-svc",
         "queries": {"error_rate": 'rate(my_errors{job="{service}"}[5m])'},
         "selector": '{app="{service}"}'},
    ],
    "alerts": {"service_label": "svc", "extra_names": ["DiskFull"]},
    "queries": {"up": 'up{job="{service}"}'},
    "selectors": {"logs": '{container="{service}"}'},
    "actuator": {"driver": "builtin", "url": "http://actuator:8080", "token_env": "PHOENIX_ACTUATOR_TOKEN"},
    "soak_window_seconds": 300,
    "policy": {"execution_policy": "guarded", "approvers": ["a@example.com"], "approval_ttl_seconds": 600},
    "model": {"base_url": "http://llm:8000/v1", "model": "m1", "api_key_env": "LLM_API_KEY"},
}


def write(tmp_path, doc):
    path = tmp_path / "phoenix.yaml"
    path.write_text(doc if isinstance(doc, str) else yaml.safe_dump(doc))
    return path


def load(tmp_path, doc, env=ENV):
    return load_settings(write(tmp_path, doc), env)


def mutated(fn):
    doc = copy.deepcopy(VALID)
    fn(doc)
    return doc


def rejected(tmp_path, doc, field, env=ENV):
    with pytest.raises(ConfigError) as caught:
        load(tmp_path, doc, env)
    assert field in str(caught.value)
    return caught.value


def test_a_valid_file_loads_every_section(tmp_path):
    s = load(tmp_path, VALID)
    assert s.backends.prometheus == "http://prometheus:9090"
    assert s.backends.loki == "http://loki:3100"
    assert s.backends.compose_project == "shop"
    assert s.backends.compose_file == "/compose/docker-compose.yml"
    assert [x.name for x in s.services] == ["orders", "web"]
    assert s.alerts.service_label == "svc"
    assert s.alerts.allowlist == frozenset({"HighErrorRate", "HighLatency", "ServiceDown", "DiskFull"})
    assert s.queries["up"] == 'up{job="{service}"}'
    assert s.selectors["logs"] == '{container="{service}"}'
    assert s.actuator.driver == "builtin"
    assert s.actuator.url == "http://actuator:8080"
    assert s.actuator.secret == "actuator-secret"
    assert s.soak_window_seconds == 300
    assert s.policy.execution_policy == "guarded"
    assert s.policy.approvers == frozenset({"a@example.com"})
    assert s.policy.approval_ttl_seconds == 600
    assert s.model.base_url == "http://llm:8000/v1"
    assert s.model.model == "m1"
    assert s.model.api_key == "llm-secret"


def test_service_names_default_every_derived_field_and_each_can_be_overridden(tmp_path):
    s = load(tmp_path, VALID)
    orders, web = s.services
    assert (orders.container, orders.compose_service, orders.prometheus_job, orders.alert_label_value) == ("orders",) * 4
    assert (web.container, web.compose_service, web.prometheus_job, web.alert_label_value) == (
        "shop-web-1", "web-svc", "web-app", "web-frontend")
    assert orders.restart is True and web.restart is False
    assert orders.config_keys == ("POOL_SIZE",) and web.config_keys == ()
    assert orders.repo.path == "/repos/shop" and orders.repo.base_branch == "main"
    assert orders.repo.lint_command is None and web.repo is None
    assert web.queries["error_rate"].startswith("rate(my_errors")
    assert web.selector == '{app="{service}"}'


def test_a_minimal_file_loads_with_defaults(tmp_path):
    s = load(tmp_path, {
        "backends": {"prometheus": "http://p:9090", "loki": "http://l:3100"},
        "services": [{"name": "app"}],
        "actuator": {"driver": "webhook", "url": "https://ci.example.com/hook", "secret_env": "PHOENIX_ACTUATOR_TOKEN"},
    })
    assert s.alerts.service_label == "service"
    assert s.alerts.allowlist == frozenset({"HighErrorRate", "HighLatency", "ServiceDown"})
    assert s.soak_window_seconds == 600
    assert s.policy.execution_policy == "guarded"
    assert s.policy.approvers == frozenset()
    assert s.policy.approval_ttl_seconds == 900
    assert set(s.queries) == {"error_rate", "p95_latency", "request_rate", "up", "memory"}
    assert all("{service}" in q for q in s.queries.values())
    assert s.selectors["logs"] == '{container="{service}"}'
    assert s.model is None
    assert s.actuator.driver == "webhook"


@pytest.mark.parametrize("path,field", [
    (("backends",), "backends"),
    (("backends", "prometheus"), "backends.prometheus"),
    (("backends", "loki"), "backends.loki"),
    (("services",), "services"),
    (("actuator",), "actuator"),
    (("actuator", "driver"), "actuator.driver"),
])
def test_a_missing_required_part_is_named(tmp_path, path, field):
    def drop(doc):
        node = doc
        for key in path[:-1]:
            node = node[key]
        del node[path[-1]]
    rejected(tmp_path, mutated(drop), field)


def test_a_missing_file_is_named(tmp_path):
    with pytest.raises(ConfigError) as caught:
        load_settings(tmp_path / "nope.yaml", ENV)
    assert "nope.yaml" in str(caught.value)


@pytest.mark.parametrize("text", ["", "- a\n- b\n", "just text", "services: [\n"])
def test_an_empty_or_malformed_file_is_refused(tmp_path, text):
    with pytest.raises(ConfigError):
        load(tmp_path, text)


def test_an_empty_service_list_is_rejected(tmp_path):
    rejected(tmp_path, mutated(lambda d: d.update(services=[])), "services")


def test_a_duplicate_service_name_is_rejected(tmp_path):
    err = rejected(tmp_path, mutated(lambda d: d["services"].append({"name": "orders"})), "services[2].name")
    assert "orders" in str(err)


def test_a_duplicate_key_in_the_file_is_rejected(tmp_path):
    text = yaml.safe_dump(VALID) + "soak_window_seconds: 5\n"
    rejected(tmp_path, text, "soak_window_seconds")


def test_an_unknown_actuator_driver_is_rejected(tmp_path):
    rejected(tmp_path, mutated(lambda d: d["actuator"].update(driver="ssh")), "actuator.driver")


def test_an_unknown_key_is_rejected_not_ignored(tmp_path):
    rejected(tmp_path, mutated(lambda d: d.update(sooak_window_seconds=5)), "sooak_window_seconds")
    rejected(tmp_path, mutated(lambda d: d["services"][0].update(restrt=True)), "services[0].restrt")


def test_a_missing_secret_variable_is_named(tmp_path):
    err = rejected(tmp_path, VALID, "PHOENIX_ACTUATOR_TOKEN", env={"LLM_API_KEY": "x"})
    assert "actuator.token_env" in str(err)
    rejected(tmp_path, VALID, "LLM_API_KEY", env={"PHOENIX_ACTUATOR_TOKEN": "x"})
    rejected(tmp_path, VALID, "PHOENIX_ACTUATOR_TOKEN", env={**ENV, "PHOENIX_ACTUATOR_TOKEN": "  "})


def test_a_secret_written_into_the_file_is_not_accepted(tmp_path):
    rejected(tmp_path, mutated(lambda d: d["actuator"].update(token="hunter2")), "actuator.token")
    rejected(tmp_path, mutated(lambda d: d["model"].update(api_key="sk-abc")), "model.api_key")


def test_the_secret_value_never_appears_in_an_error(tmp_path):
    err = rejected(tmp_path, mutated(lambda d: d.update(soak_window_seconds=0)), "soak_window_seconds")
    assert "actuator-secret" not in str(err)


@pytest.mark.parametrize("change,field", [
    (lambda d: d.update(soak_window_seconds=0), "soak_window_seconds"),
    (lambda d: d.update(soak_window_seconds=-5), "soak_window_seconds"),
    (lambda d: d.update(soak_window_seconds="300"), "soak_window_seconds"),
    (lambda d: d.update(soak_window_seconds=True), "soak_window_seconds"),
    (lambda d: d.update(soak_window_seconds=1.5), "soak_window_seconds"),
    (lambda d: d["policy"].update(execution_policy="autonomus_lab"), "policy.execution_policy"),
    (lambda d: d["policy"].update(approval_ttl_seconds=0), "policy.approval_ttl_seconds"),
    (lambda d: d["policy"].update(approval_ttl_seconds="soon"), "policy.approval_ttl_seconds"),
    (lambda d: d["policy"].update(approvers="a@example.com"), "policy.approvers"),
    (lambda d: d["policy"].update(approvers=[""]), "policy.approvers"),
    (lambda d: d["backends"].update(prometheus="prometheus:9090"), "backends.prometheus"),
    (lambda d: d["backends"].update(loki="ftp://loki"), "backends.loki"),
    (lambda d: d["backends"].update(prometheus=None), "backends.prometheus"),
    (lambda d: d["backends"]["compose"].pop("file"), "backends.compose.file"),
    (lambda d: d["services"][0].update(restart="yes please"), "services[0].restart"),
    (lambda d: d["services"][0].update(name="bad name; rm"), "services[0].name"),
    (lambda d: d["services"][0].update(name=""), "services[0].name"),
    (lambda d: d["services"][0].pop("name"), "services[0].name"),
    (lambda d: d["services"][0].update(config_keys=["lower-case-bad"]), "services[0].config_keys"),
    (lambda d: d["services"][0].update(config_keys=["A", "A"]), "services[0].config_keys"),
    (lambda d: d["services"][0].update(config_keys="POOL_SIZE"), "services[0].config_keys"),
    (lambda d: d["services"][0]["repo"].pop("test_command"), "services[0].repo.test_command"),
    (lambda d: d["services"][0]["repo"].update(path=""), "services[0].repo.path"),
    (lambda d: d["services"][0].update(queries={"bogus": "x{service}"}), "services[0].queries.bogus"),
    (lambda d: d["services"][0].update(queries={"up": "up"}), "services[0].queries.up"),
    (lambda d: d["queries"].update(up='up{job="x"}'), "queries.up"),
    (lambda d: d["queries"].update(nope='up{job="{service}"}'), "queries.nope"),
    (lambda d: d["selectors"].update(logs='{container="x"}'), "selectors.logs"),
    (lambda d: d["alerts"].update(service_label=""), "alerts.service_label"),
    (lambda d: d["alerts"].update(extra_names="DiskFull"), "alerts.extra_names"),
    (lambda d: d["actuator"].pop("url"), "actuator.url"),
    (lambda d: d["actuator"].pop("token_env"), "actuator.token_env"),
    (lambda d: d["model"].pop("model"), "model.model"),
])
def test_an_invalid_value_is_rejected_and_named(tmp_path, change, field):
    rejected(tmp_path, mutated(change), field)


def test_the_builtin_driver_needs_the_compose_paths(tmp_path):
    rejected(tmp_path, mutated(lambda d: d["backends"].pop("compose")), "backends.compose")


def test_the_webhook_driver_does_not_need_compose_and_uses_secret_env(tmp_path):
    def to_webhook(d):
        d["backends"].pop("compose")
        d["actuator"] = {"driver": "webhook", "url": "https://ci.example.com/hook", "secret_env": "PHOENIX_ACTUATOR_TOKEN"}
    s = load(tmp_path, mutated(to_webhook))
    assert s.actuator.secret == "actuator-secret"

    def with_wrong_key(d):
        to_webhook(d)
        d["actuator"]["token_env"] = "X"
    rejected(tmp_path, mutated(with_wrong_key), "actuator.token_env")


def test_the_execution_policies_match_the_graphs_own_list():
    from phoenix.graph import safety_policy
    assert config.EXECUTION_POLICIES == safety_policy.EXECUTION_POLICIES


def test_the_sample_file_in_the_repo_loads():
    sample = Path(__file__).resolve().parents[1] / "phoenix.example.yaml"
    s = load_settings(sample, {"PHOENIX_ACTUATOR_TOKEN": "t", "LLM_API_KEY": "k"})
    assert s.services


def test_the_file_path_comes_from_phoenix_config_and_defaults_to_the_working_directory(tmp_path):
    path = write(tmp_path, VALID)
    assert config.config_path({"PHOENIX_CONFIG": str(path)}) == path
    assert config.config_path({}).name == "phoenix.yaml"


# ---- health_url and business_url: where verification probes a service --------------------


def test_a_service_may_name_its_health_and_business_urls(tmp_path):
    doc = mutated(lambda d: d["services"][0].update(
        health_url="http://orders:8000/health", business_url="http://orders:8000/orders"))
    svc = load(tmp_path, doc).services[0]
    assert (svc.health_url, svc.business_url) == ("http://orders:8000/health", "http://orders:8000/orders")


def test_the_urls_are_absent_when_not_written_and_never_derived(tmp_path):
    svc = load(tmp_path, VALID).services[0]
    assert svc.health_url is None and svc.business_url is None


@pytest.mark.parametrize("key", ["health_url", "business_url"])
@pytest.mark.parametrize("value", ["orders:8000/health", "ftp://orders/health", "", 8000, ["http://x"]])
def test_a_probe_url_that_is_not_an_http_url_is_refused(tmp_path, key, value):
    rejected(tmp_path, mutated(lambda d: d["services"][0].update({key: value})), f"services[0].{key}")


# ---- Tier 3 runs Python repositories only -------------------------------------------------


def _repo_block(doc, **extra):
    doc["services"][0]["repo"].update(extra)
    return doc


def test_a_repo_block_without_a_language_is_python(tmp_path):
    assert load(tmp_path, VALID).services[0].repo.language == "python"


def test_a_repo_block_may_say_python_in_any_case(tmp_path):
    s = load(tmp_path, _repo_block(mutated(lambda d: None), language="Python"))
    assert s.services[0].repo.language == "python"


@pytest.mark.parametrize("language", ["node", "go", "java", "rust", "javascript", "ruby"])
def test_a_language_other_than_python_is_refused_at_startup(tmp_path, language):
    error = rejected(tmp_path, _repo_block(mutated(lambda d: None), language=language), "services[0].repo.language")
    assert "Python" in str(error)


@pytest.mark.parametrize("language", ["", "  ", 3, ["python"], True])
def test_a_language_that_is_not_plain_text_is_refused(tmp_path, language):
    rejected(tmp_path, _repo_block(mutated(lambda d: None), language=language), "services[0].repo.language")


@pytest.mark.parametrize("branch", ["--upload-pack=x", "-d", "main; rm -rf /", "a b", "../x", "/main", "a..b", "main.lock", "x@{1}"])
def test_an_unsafe_base_branch_is_refused(tmp_path, branch):
    rejected(tmp_path, _repo_block(mutated(lambda d: None), base_branch=branch), "services[0].repo.base_branch")


@pytest.mark.parametrize("branch", ["main", "release/1.2", "develop", "v1.0"])
def test_an_ordinary_base_branch_is_accepted(tmp_path, branch):
    s = load(tmp_path, _repo_block(mutated(lambda d: None), base_branch=branch))
    assert s.services[0].repo.base_branch == branch
