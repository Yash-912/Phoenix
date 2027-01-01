"""The builtin actuator service, through its HTTP endpoints, with a fake runner.

Nothing here runs docker or compose. The runner is a fake that records every argument
list it is given, so what is asserted is what would have been executed: a fixed list of
strings, never a string, never through a shell, with nothing from the request in a
position it could be read as an option or a second command.
"""

import hashlib
import json
import subprocess
import threading
import time

import pytest
from fastapi.testclient import TestClient

from phoenix.actuator_service import app as app_module
from phoenix.actuator_service import runner as runner_module
from phoenix.actuator_service.app import create_app
from phoenix.actuator_service.config import ConfigError, ServiceConfig, ServiceEntry, load_config
from phoenix.actuator_service.service import CommandResult

SECRET = "actuator-secret-for-tests"
IMAGE_ID = "sha256:" + "a" * 64
RUNNING = json.dumps([{"Image": IMAGE_ID, "Config": {"Image": "shop/orders:v2"}}])

HOSTILE = ["orders; rm -rf /", "orders && id", "$(id)", "`id`", "../orders", "orders\nweb", "-orders",
           "orders web", "", "orders|id", "orders>x"]


class FakeRunner:
    """Records argument lists. `present` says which images `docker image inspect` finds."""

    def __init__(self, present=(), inspect_out=RUNNING, fail_on=None):
        self.calls: list = []
        self.present = set(present)
        self.inspect_out = inspect_out
        self.fail_on = fail_on  # a word that, when it is in the argument list, makes it fail

    def __call__(self, argv):
        self.calls.append(argv)
        if self.fail_on and self.fail_on in argv:
            return CommandResult(1, "", "boom: something secret-looking")
        if argv[:3] == ["docker", "image", "inspect"]:
            return CommandResult(0 if argv[3] in self.present else 1, "[]", "")
        if argv[:2] == ["docker", "inspect"]:
            return CommandResult(0, self.inspect_out, "")
        return CommandResult(0, "", "")


@pytest.fixture
def env(tmp_path):
    compose = tmp_path / "compose" / "docker-compose.yml"
    compose.parent.mkdir()
    compose.write_text("services:\n  orders:\n    image: shop/orders:v1\n", encoding="utf-8")
    overrides = tmp_path / "overrides"
    overrides.mkdir()
    config = ServiceConfig(
        project="shop",
        compose_file=str(compose),
        override_dir=str(overrides),
        services={
            "orders": ServiceEntry("orders", "shop-orders-1", "orders-svc", True, ("POOL_SIZE", "MODE")),
            "web": ServiceEntry("web", "web", "web", False, ()),
        },
    )
    runner = FakeRunner(present={"phoenix-keep/orders:7"})
    client = TestClient(create_app(config, runner, SECRET))
    client.runner, client.config, client.compose = runner, config, compose
    client.overrides = overrides
    return client


def call(client, path, body, secret=SECRET):
    headers = {"Authorization": f"Bearer {secret}"} if secret is not None else {}
    return client.post(path, json=body, headers=headers)


ENDPOINTS = [
    ("/restart", {"service": "orders"}),
    ("/redeploy", {"service": "orders", "marker_id": "7"}),
    ("/set-config", {"service": "orders", "key": "POOL_SIZE", "value": "20"}),
    ("/keep", {"service": "orders", "marker_id": "7"}),
]


# --- the bearer secret -------------------------------------------------------


@pytest.mark.parametrize("path, body", ENDPOINTS)
def test_a_missing_or_wrong_secret_is_refused_and_nothing_runs(env, path, body):
    assert call(env, path, body, secret=None).status_code == 401
    assert call(env, path, body, secret="wrong").status_code == 401
    assert call(env, path, body, secret=SECRET + "x").status_code == 401
    assert env.post(path, json=body, headers={"Authorization": SECRET}).status_code == 401
    assert env.runner.calls == []


@pytest.mark.parametrize("path, body", ENDPOINTS)
@pytest.mark.parametrize("configured", ["", "   ", None])
def test_with_no_secret_configured_every_endpoint_refuses(env, path, body, configured):
    client = TestClient(create_app(env.config, env.runner, configured))

    assert call(client, path, body, secret="").status_code == 503
    assert call(client, path, body, secret="anything").status_code == 503
    assert call(client, path, body, secret=None).status_code == 503
    assert env.runner.calls == []


def test_the_secret_is_checked_before_the_body(env):
    assert call(env, "/restart", {"nonsense": 1}, secret="wrong").status_code == 401
    assert call(env, "/restart", {"nonsense": 1}).status_code == 422


def test_the_secret_is_compared_in_constant_time(env, monkeypatch):
    compared = []
    real = app_module.hmac.compare_digest

    def spy(a, b):
        compared.append((a, b))
        return real(a, b)

    monkeypatch.setattr(app_module.hmac, "compare_digest", spy)

    call(env, "/restart", {"service": "orders"}, secret="guess")

    assert compared and compared[0][1] == f"Bearer {SECRET}".encode()


def test_only_the_four_fixed_endpoints_exist(env):
    paths = {route.path for route in env.app.routes if hasattr(route, "methods")}
    assert paths == {"/restart", "/redeploy", "/set-config", "/keep"}
    for path in ("/exec", "/run", "/shell"):
        assert env.post(path, json={}, headers={"Authorization": f"Bearer {SECRET}"}).status_code == 404


# --- unlisted and malformed arguments ---------------------------------------


@pytest.mark.parametrize("path, body", ENDPOINTS)
def test_an_unlisted_service_is_refused(env, path, body):
    response = call(env, path, {**body, "service": "payments"})

    assert response.status_code == 404
    assert env.runner.calls == []


@pytest.mark.parametrize("path, body", ENDPOINTS)
@pytest.mark.parametrize("service", HOSTILE)
def test_a_hostile_service_name_never_reaches_a_command(env, path, body, service):
    response = call(env, path, {**body, "service": service})

    assert response.status_code in (404, 422)
    assert env.runner.calls == []


@pytest.mark.parametrize("path, body", [e for e in ENDPOINTS if "marker_id" in e[1]])
@pytest.mark.parametrize("marker_id", ["", "abc", "-1", "7; id", "7 8", "../7", "$(id)", "7\n8", "1" * 30, "07x"])
def test_a_malformed_marker_id_is_refused(env, path, body, marker_id):
    assert call(env, path, {**body, "marker_id": marker_id}).status_code == 422
    assert env.runner.calls == []


@pytest.mark.parametrize("path, body", ENDPOINTS)
def test_unknown_fields_are_refused_so_no_image_can_be_named(env, path, body):
    assert call(env, path, {**body, "image": "evil/image:latest"}).status_code == 422
    assert env.runner.calls == []


def test_an_unlisted_config_key_is_refused(env):
    response = call(env, "/set-config", {"service": "orders", "key": "DATABASE_URL", "value": "x"})

    assert response.status_code == 403
    assert env.runner.calls == []
    assert list(env.overrides.iterdir()) == []


def test_a_service_with_no_listed_keys_refuses_every_key(env):
    assert call(env, "/set-config", {"service": "web", "key": "POOL_SIZE", "value": "1"}).status_code == 403


@pytest.mark.parametrize("key", ["POOL SIZE", "POOL_SIZE;id", "1POOL", "", "POOL-SIZE", "$(id)", "POOL_SIZE\n"])
def test_a_malformed_key_is_refused(env, key):
    assert call(env, "/set-config", {"service": "orders", "key": key, "value": "1"}).status_code in (403, 422)
    assert env.runner.calls == []


@pytest.mark.parametrize("value", [
    "", "a b", "20; id", "$(id)", "`id`", "${HOME}", "$HOME", "a\nb", "a'b", 'a"b', "a|b", "a&b", "a>b",
    "a\\b", "x" * 257, "é", "a\x00b", "{{x}}", "%s", "a#b",
])
def test_a_malformed_value_is_refused(env, value):
    response = call(env, "/set-config", {"service": "orders", "key": "POOL_SIZE", "value": value})

    assert response.status_code == 422
    assert env.runner.calls == []
    assert list(env.overrides.iterdir()) == []


def test_a_non_string_value_is_refused(env):
    assert call(env, "/set-config", {"service": "orders", "key": "POOL_SIZE", "value": 20}).status_code == 422
    assert call(env, "/set-config", {"service": "orders", "key": "POOL_SIZE", "value": None}).status_code == 422


# --- restart -----------------------------------------------------------------


def test_restart_is_a_fixed_argument_list_on_the_configured_container(env):
    response = call(env, "/restart", {"service": "orders"})

    assert response.status_code == 200 and response.json()["ok"] is True
    assert env.runner.calls == [["docker", "restart", "shop-orders-1"]]


def test_restart_is_refused_for_a_service_whose_restart_is_not_allowed(env):
    assert call(env, "/restart", {"service": "web"}).status_code == 403
    assert env.runner.calls == []


# --- redeploy ----------------------------------------------------------------


def test_redeploy_checks_the_retained_image_then_recreates_one_service_without_building(env):
    response = call(env, "/redeploy", {"service": "orders", "marker_id": "7"})

    assert response.status_code == 200 and response.json()["ok"] is True
    override = str(env.overrides / "orders.override.yml")
    assert env.runner.calls == [
        ["docker", "image", "inspect", "phoenix-keep/orders:7"],
        ["docker", "compose", "-p", "shop", "-f", str(env.compose), "-f", override,
         "up", "-d", "--no-deps", "--no-build", "--pull", "never", "orders-svc"],
    ]


def test_redeploy_writes_an_override_setting_only_image_environment_and_no_pull(env):
    call(env, "/redeploy", {"service": "orders", "marker_id": "7"})

    written = json.loads((env.overrides / "orders.override.yml").read_text(encoding="utf-8"))
    assert written == {"services": {"orders-svc": {
        "image": "phoenix-keep/orders:7", "environment": {}, "pull_policy": "never"}}}


def test_the_users_compose_file_is_never_changed(env):
    before = hashlib.sha256(env.compose.read_bytes()).hexdigest()
    mtime = env.compose.stat().st_mtime_ns

    call(env, "/redeploy", {"service": "orders", "marker_id": "7"})
    call(env, "/set-config", {"service": "orders", "key": "POOL_SIZE", "value": "20"})

    assert hashlib.sha256(env.compose.read_bytes()).hexdigest() == before
    assert env.compose.stat().st_mtime_ns == mtime
    assert sorted(p.name for p in env.compose.parent.iterdir()) == ["docker-compose.yml"]


def test_a_redeploy_for_a_marker_with_no_retained_image_is_refused(env):
    response = call(env, "/redeploy", {"service": "orders", "marker_id": "8"})

    assert response.status_code == 409
    assert env.runner.calls == [["docker", "image", "inspect", "phoenix-keep/orders:8"]]
    assert list(env.overrides.iterdir()) == []


def test_the_retained_tag_is_built_by_the_service_from_the_service_and_marker_id(env):
    env.runner.present.add("phoenix-keep/web:7")

    call(env, "/redeploy", {"service": "orders", "marker_id": "7"})

    assert env.runner.calls[0][3] == "phoenix-keep/orders:7"


def test_a_failed_compose_command_is_reported_and_leaks_no_output(env):
    env.runner.fail_on = "up"

    response = call(env, "/redeploy", {"service": "orders", "marker_id": "7"})

    assert response.status_code == 502
    assert response.json()["ok"] is False
    assert "secret-looking" not in response.text


# --- set config --------------------------------------------------------------


def test_set_config_layers_an_override_on_the_running_image(env):
    response = call(env, "/set-config", {"service": "orders", "key": "POOL_SIZE", "value": "20"})

    assert response.status_code == 200 and response.json()["ok"] is True
    override = str(env.overrides / "orders.override.yml")
    assert env.runner.calls == [
        ["docker", "inspect", "--type", "container", "shop-orders-1"],
        ["docker", "compose", "-p", "shop", "-f", str(env.compose), "-f", override,
         "up", "-d", "--no-deps", "--no-build", "--pull", "never", "orders-svc"],
    ]
    written = json.loads((env.overrides / "orders.override.yml").read_text(encoding="utf-8"))
    assert written == {"services": {"orders-svc": {
        "image": "shop/orders:v2", "environment": {"POOL_SIZE": "20"}, "pull_policy": "never"}}}


def test_a_second_key_keeps_the_first(env):
    call(env, "/set-config", {"service": "orders", "key": "POOL_SIZE", "value": "20"})
    call(env, "/set-config", {"service": "orders", "key": "MODE", "value": "fast"})

    written = json.loads((env.overrides / "orders.override.yml").read_text(encoding="utf-8"))
    assert written["services"]["orders-svc"]["environment"] == {"POOL_SIZE": "20", "MODE": "fast"}


def test_a_redeploy_keeps_the_config_set_earlier(env):
    call(env, "/set-config", {"service": "orders", "key": "POOL_SIZE", "value": "20"})
    call(env, "/redeploy", {"service": "orders", "marker_id": "7"})

    written = json.loads((env.overrides / "orders.override.yml").read_text(encoding="utf-8"))
    assert written["services"]["orders-svc"] == {
        "image": "phoenix-keep/orders:7", "environment": {"POOL_SIZE": "20"}, "pull_policy": "never"}


def test_the_value_is_only_ever_data_in_the_override_never_in_a_command(env):
    call(env, "/set-config", {"service": "orders", "key": "POOL_SIZE", "value": "20"})

    assert not any("20" in part for argv in env.runner.calls for part in argv)


def test_an_override_that_cannot_be_read_back_is_refused_not_overwritten(env):
    (env.overrides / "orders.override.yml").write_text("{not json", encoding="utf-8")

    response = call(env, "/set-config", {"service": "orders", "key": "POOL_SIZE", "value": "20"})

    assert response.status_code == 500
    assert (env.overrides / "orders.override.yml").read_text(encoding="utf-8") == "{not json"
    assert not any(argv[:2] == ["docker", "compose"] for argv in env.runner.calls)


def test_set_config_with_no_readable_running_image_is_refused(env):
    env.runner.inspect_out = "not json"

    assert call(env, "/set-config", {"service": "orders", "key": "POOL_SIZE", "value": "20"}).status_code == 502
    assert not any(argv[:2] == ["docker", "compose"] for argv in env.runner.calls)


# --- keep --------------------------------------------------------------------


def test_keep_tags_the_image_the_container_is_running_found_by_inspection(env):
    response = call(env, "/keep", {"service": "orders", "marker_id": "7"})

    assert response.status_code == 200 and response.json()["ok"] is True
    assert env.runner.calls == [
        ["docker", "inspect", "--type", "container", "shop-orders-1"],
        ["docker", "tag", IMAGE_ID, "phoenix-keep/orders:7"],
    ]


@pytest.mark.parametrize("bad_out", [
    "not json", "[]", "{}", json.dumps([{"Image": "shop/orders:latest"}]), json.dumps([{"Image": "sha256:zz"}]),
    json.dumps([{"Image": "-rf sha256:" + "a" * 64}]), json.dumps([{"Config": {}}]), json.dumps([{"Image": 5}]),
])
def test_keep_refuses_an_inspection_it_cannot_read_as_an_image_id(env, bad_out):
    env.runner.inspect_out = bad_out

    response = call(env, "/keep", {"service": "orders", "marker_id": "7"})

    assert response.status_code == 502
    assert not any(argv[:2] == ["docker", "tag"] for argv in env.runner.calls)


def test_keep_reports_a_failed_tag(env):
    env.runner.fail_on = "tag"

    assert call(env, "/keep", {"service": "orders", "marker_id": "7"}).status_code == 502


# --- every command, in general ------------------------------------------------


def test_every_command_is_a_list_of_plain_strings_starting_with_docker(env):
    for path, body in ENDPOINTS:
        call(env, path, body)

    assert env.runner.calls
    for argv in env.runner.calls:
        assert isinstance(argv, list) and argv[0] == "docker"
        assert all(type(part) is str and part for part in argv)


def test_the_real_runner_never_uses_a_shell(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"], seen["kwargs"] = argv, kwargs
        return subprocess.CompletedProcess(argv, 0, "out", "err")

    monkeypatch.setattr(runner_module.subprocess, "run", fake_run)

    result = runner_module.run_command(["docker", "restart", "x"])

    assert result == CommandResult(0, "out", "err")
    assert seen["argv"] == ["docker", "restart", "x"]
    assert seen["kwargs"].get("shell", False) is False
    assert seen["kwargs"]["timeout"] > 0
    assert seen["kwargs"]["stdin"] == subprocess.DEVNULL


def test_the_real_runner_refuses_a_string_command(monkeypatch):
    monkeypatch.setattr(runner_module.subprocess, "run", lambda *a, **k: pytest.fail("ran"))

    with pytest.raises(TypeError):
        runner_module.run_command("docker restart x")


def test_a_command_that_times_out_is_a_failure_not_a_hang(monkeypatch):
    def fake_run(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr(runner_module.subprocess, "run", fake_run)

    assert runner_module.run_command(["docker", "restart", "x"]).returncode != 0


def test_only_one_action_runs_at_a_time(env):
    active, overlap = [], []

    def slow(argv):
        active.append(1)
        if len(active) > 1:
            overlap.append(argv)
        time.sleep(0.05)
        active.pop()
        return CommandResult(0, "", "")

    client = TestClient(create_app(env.config, slow, SECRET))
    threads = [threading.Thread(target=call, args=(client, "/restart", {"service": "orders"})) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]

    assert overlap == []


# --- configuration -----------------------------------------------------------

PHOENIX_YAML = """
backends:
  prometheus: http://p:9090
  loki: http://l:3100
  compose: {project: shop, file: /compose/docker-compose.yml}
services:
  - name: orders
    restart: true
    config_keys: [POOL_SIZE]
  - name: storefront
    container: shop-storefront-1
    compose_service: front
actuator: {driver: builtin, url: "http://actuator:8080", token_env: PHOENIX_ACTUATOR_TOKEN}
"""


def _write(tmp_path, text=PHOENIX_YAML):
    path = tmp_path / "phoenix.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_the_config_is_read_from_phoenix_yaml_and_the_secret_from_its_named_variable(tmp_path):
    config, secret = load_config(_write(tmp_path), "/overrides", {"PHOENIX_ACTUATOR_TOKEN": "s3cret"})

    assert secret == "s3cret"
    assert (config.project, config.compose_file, config.override_dir) == ("shop", "/compose/docker-compose.yml", "/overrides")
    assert config.services["orders"] == ServiceEntry("orders", "orders", "orders", True, ("POOL_SIZE",))
    assert config.services["storefront"] == ServiceEntry("storefront", "shop-storefront-1", "front", False, ())


def test_an_unset_secret_variable_gives_no_secret_so_everything_is_refused(tmp_path):
    _, secret = load_config(_write(tmp_path), "/overrides", {})

    assert not secret


def test_a_config_without_a_compose_section_is_refused(tmp_path):
    text = PHOENIX_YAML.replace("  compose: {project: shop, file: /compose/docker-compose.yml}\n", "")

    with pytest.raises(ConfigError, match="compose"):
        load_config(_write(tmp_path, text), "/o", {})


@pytest.mark.parametrize("bad", ["container: 'a b'", "container: '-x'", "compose_service: 'x;id'", "container: '$(id)'"])
def test_a_service_name_that_is_not_a_plain_identifier_stops_the_service_starting(tmp_path, bad):
    text = PHOENIX_YAML.replace("    container: shop-storefront-1\n    compose_service: front\n", f"    {bad}\n")

    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, text), "/o", {})


def test_a_missing_file_stops_the_service_starting(tmp_path):
    with pytest.raises(ConfigError):
        load_config(tmp_path / "absent.yaml", "/o", {})


def test_the_strict_patterns_agree_with_phoenix_config():
    from phoenix import config as phoenix_config
    from phoenix.actuator_service import config as service_config

    assert service_config.NAME.pattern == phoenix_config._NAME.pattern
    assert service_config.CONFIG_KEY.pattern == phoenix_config._CONFIG_KEY.pattern
