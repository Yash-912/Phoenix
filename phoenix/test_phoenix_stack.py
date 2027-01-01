"""Phoenix as its own Compose stack: docker-compose.yml at the repository root.

A stranger copies phoenix.example.yaml and .env.example, edits both and runs
`docker compose up -d`. These tests read the stack as YAML (no docker, no daemon): the
root file plus the file it includes for the actuator. They pin what makes the stack safe
(the actuator is not published, the proxy is read-only, nothing but the proxy and the
actuator holds the Docker socket, no secret is written in the file) and what makes it
work (the mounts, the networks, the startup order, the healthchecks).

The one docker-dependent check at the end uses `docker compose config`, which parses
and interpolates without a daemon, and skips when docker is not installed.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "docker-compose.yml"
SNIPPET = ROOT / "phoenix" / "actuator_service" / "compose.snippet.yml"
ENV_EXAMPLE = ROOT / ".env.example"
SAMPLE_CONFIG = ROOT / "phoenix.example.yaml"

EXPECTED_SERVICES = {"phoenix-api", "phoenix-watcher", "postgres", "docker-socket-proxy", "actuator", "slack-bridge"}
LAB_SERVICES = {
    "checkout-service", "auth-service", "payment-service", "worker-service", "api-gateway", "demo-checkout",
    "redis", "rabbitmq", "cadvisor", "prometheus", "alertmanager", "loki", "promtail",
}
SECRET_KEY = re.compile(r"PASSWORD|TOKEN|SECRET|API_KEY")


def _root() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _stack() -> dict:
    """The root file with its includes merged in, as compose sees the service list."""
    document = _root()
    merged = {key: dict(document.get(key) or {}) for key in ("services", "networks", "volumes")}
    for entry in document.get("include", []):
        path = ROOT / (entry["path"] if isinstance(entry, dict) else entry)
        included = yaml.safe_load(path.read_text(encoding="utf-8"))
        for key in merged:
            for name, value in (included.get(key) or {}).items():
                assert name not in merged[key], f"{key[:-1]} {name} is defined in both files"
                merged[key][name] = value
    return merged


def _service(name: str) -> dict:
    return _stack()["services"][name]


def _env(service: dict) -> dict:
    env = service.get("environment") or {}
    if isinstance(env, list):
        env = dict(item.split("=", 1) for item in env)
    return env


def _env_example() -> dict[str, str]:
    values = {}
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            name, _, value = line.partition("=")
            values[name.strip()] = value.strip()
    return values


def _mounts(service: dict) -> dict[str, str]:
    """container path -> the whole volume entry, for bind and named volumes."""
    mounts = {}
    for volume in service.get("volumes", []):
        parts = volume.split(":")
        if parts[-1] in ("ro", "rw"):
            parts = parts[:-1]
        mounts[parts[-1]] = volume
    return mounts


def test_the_stack_holds_exactly_phoenixs_services():
    assert set(_stack()["services"]) == EXPECTED_SERVICES


def test_the_actuator_is_the_existing_snippet_included_not_a_copy():
    include = _root()["include"]

    assert len(include) == 1
    assert include[0]["path"] == "phoenix/actuator_service/compose.snippet.yml"
    assert include[0]["project_directory"] == "."
    assert "actuator" not in _root()["services"], "the actuator is defined once, in the snippet"


def test_no_lab_service_is_in_the_stack():
    stack = _stack()

    assert set(stack["services"]) & LAB_SERVICES == set()
    text = COMPOSE.read_text(encoding="utf-8") + SNIPPET.read_text(encoding="utf-8")
    assert "examples/" not in text and "services/" not in text and "chaos" not in text


def test_the_actuator_publishes_nothing_and_sits_only_on_the_internal_network():
    stack = _stack()
    actuator = stack["services"]["actuator"]

    assert "ports" not in actuator and "expose" not in actuator
    assert actuator["networks"] == ["actuator-internal"]
    assert stack["networks"]["actuator-internal"]["internal"] is True


def test_only_the_api_publishes_a_port_and_only_on_the_host_loopback_by_default():
    stack = _stack()
    published = {name: s["ports"] for name, s in stack["services"].items() if s.get("ports")}

    assert set(published) == {"phoenix-api"}
    (port,) = published["phoenix-api"]
    assert re.fullmatch(r"\$\{PHOENIX_API_BIND:-127\.0\.0\.1\}:\$\{PHOENIX_API_PORT:-5000\}:8000", port)


def test_the_actuator_is_reachable_only_from_the_api_and_the_watcher():
    services = _stack()["services"]
    on_actuator_net = {n for n, s in services.items() if "actuator-internal" in (s.get("networks") or [])}

    assert on_actuator_net == {"actuator", "phoenix-api", "phoenix-watcher"}


def test_only_the_proxy_and_the_actuator_mount_the_docker_socket_and_the_proxy_does_so_read_only():
    services = _stack()["services"]
    holders = {
        n: [v for v in s.get("volumes", []) if "docker.sock" in v] for n, s in services.items()
    }

    assert {n for n, v in holders.items() if v} == {"docker-socket-proxy", "actuator"}
    assert holders["docker-socket-proxy"] == ["/var/run/docker.sock:/var/run/docker.sock:ro"]


def test_the_proxy_is_pinned_read_only_unpublished_and_takes_its_rules_from_the_template():
    proxy = _service("docker-socket-proxy")

    assert re.search(r"@sha256:[0-9a-f]{64}$", proxy["image"])
    assert "ports" not in proxy
    assert "environment" not in proxy, "access is decided by the template, not env flags"
    template = "./infra/docker-socket-proxy/haproxy.cfg.template:/usr/local/etc/haproxy/haproxy.cfg.template:ro"
    assert template in proxy["volumes"]
    assert (ROOT / "infra" / "docker-socket-proxy" / "haproxy.cfg.template").is_file()


def test_the_proxy_image_is_the_one_the_lab_stack_pins():
    lab = (ROOT / "examples" / "lab" / "docker-compose.yml").read_text(encoding="utf-8")
    image = _service("docker-socket-proxy")["image"]

    assert f"image: {image}" in lab


def test_the_watcher_gets_the_users_compose_directory_the_repo_clones_and_the_config():
    mounts = _mounts(_service("phoenix-watcher"))

    assert mounts["/compose"] == "${COMPOSE_DIR:?set COMPOSE_DIR to your compose directory}:/compose:ro"
    assert mounts["/repos"] == "${REPOS_DIR:?set REPOS_DIR to the folder holding your repo clones}:/repos"
    assert mounts["/etc/phoenix/phoenix.yaml"] == "${PHOENIX_CONFIG_FILE:-./phoenix.yaml}:/etc/phoenix/phoenix.yaml:ro"


def test_the_repo_clones_are_writable_because_tier_3_cuts_a_worktree_in_them():
    assert not _mounts(_service("phoenix-watcher"))["/repos"].endswith(":ro")


def test_the_watcher_reads_the_proxy_the_config_and_the_database_as_the_app_role():
    env = _env(_service("phoenix-watcher"))

    assert env["PHOENIX_CONFIG"] == "/etc/phoenix/phoenix.yaml"
    assert env["DOCKER_PROXY_URL"] == "http://docker-socket-proxy:2375"
    assert env["DATABASE_URL"] == "postgresql://phoenix_app:${PHOENIX_APP_PASSWORD}@postgres:5432/phoenix"
    for name in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"):
        assert env[name].startswith("${" + name)


def test_the_api_reads_the_config_and_the_database_as_the_app_role_and_keeps_the_approval_gate_closed_by_default():
    env = _env(_service("phoenix-api"))

    assert env["PHOENIX_CONFIG"] == "/etc/phoenix/phoenix.yaml"
    assert env["DATABASE_URL"] == "postgresql://phoenix_app:${PHOENIX_APP_PASSWORD}@postgres:5432/phoenix"
    assert env["PHOENIX_APPROVAL_TOKEN"] == "${PHOENIX_APPROVAL_TOKEN:-}"
    assert env["PHOENIX_APPROVERS"] == "${PHOENIX_APPROVERS:-}"
    assert env["PHOENIX_DEPLOYMENTS_TOKEN"] == "${PHOENIX_DEPLOYMENTS_TOKEN:-}"
    assert "${PHOENIX_CONFIG_FILE:-./phoenix.yaml}:/etc/phoenix/phoenix.yaml:ro" in _service("phoenix-api")["volumes"]


def test_the_api_and_the_watcher_get_the_actuator_token_from_the_host_environment():
    for name in ("phoenix-api", "phoenix-watcher"):
        assert _env(_service(name))["PHOENIX_ACTUATOR_TOKEN"] == "${PHOENIX_ACTUATOR_TOKEN:-}"


def test_the_images_are_built_from_the_repository_root_with_their_own_dockerfiles():
    services = _stack()["services"]

    assert services["phoenix-api"]["build"] == {"context": ".", "dockerfile": "phoenix/api/Dockerfile"}
    assert services["phoenix-watcher"]["build"] == {"context": ".", "dockerfile": "phoenix/graph/Dockerfile"}
    assert services["actuator"]["build"] == {"context": ".", "dockerfile": "phoenix/actuator_service/Dockerfile"}
    assert services["slack-bridge"]["build"] == {"context": "./phoenix", "dockerfile": "slack/Dockerfile"}
    for dockerfile in ("api", "graph", "actuator_service"):
        assert (ROOT / "phoenix" / dockerfile / "Dockerfile").is_file()
    assert (ROOT / "phoenix" / "slack" / "Dockerfile").is_file()


def test_the_slack_bridge_is_optional_unpublished_and_connects_as_its_own_narrow_role():
    bridge = _service("slack-bridge")
    env = _env(bridge)

    assert bridge["profiles"] == ["slack"]
    assert "ports" not in bridge
    assert env["PHOENIX_API_URL"] == "http://phoenix-api:8000"
    assert env["DATABASE_URL"] == "postgresql://slack_bridge@postgres:5432/phoenix"
    assert env["PGPASSWORD"] == "${SLACK_BRIDGE_PASSWORD:-}"
    for forbidden in ("phoenix_app", "POSTGRES_PASSWORD", "PHOENIX_APP_PASSWORD", "LLM_API_KEY"):
        assert forbidden not in yaml.safe_dump(bridge)


def test_postgres_is_not_published_and_creates_every_role_on_a_fresh_volume():
    postgres = _service("postgres")
    env = _env(postgres)

    assert "ports" not in postgres
    assert "postgres-data:/var/lib/postgresql/data" in postgres["volumes"]
    assert env["POSTGRES_DB"] == "phoenix"
    assert env["POSTGRES_PASSWORD"].startswith("${POSTGRES_PASSWORD:?")
    assert env["PHOENIX_APP_PASSWORD"].startswith("${PHOENIX_APP_PASSWORD:?")
    assert env["SLACK_BRIDGE_PASSWORD"] == "${SLACK_BRIDGE_PASSWORD:-}"


def test_every_long_running_service_restarts_and_the_slack_bridge_retries_a_few_times_only():
    services = _stack()["services"]

    for name in ("phoenix-api", "phoenix-watcher", "postgres", "docker-socket-proxy", "actuator"):
        assert services[name]["restart"] == "unless-stopped", name
    assert re.fullmatch(r"on-failure:\d+", services["slack-bridge"]["restart"])


@pytest.mark.parametrize("name", ["postgres", "phoenix-api", "phoenix-watcher", "docker-socket-proxy", "actuator"])
def test_each_service_has_a_healthcheck_that_runs_a_command(name):
    check = _service(name)["healthcheck"]

    assert check["test"][0] in ("CMD", "CMD-SHELL")
    assert len(check["test"]) > 1
    assert {"interval", "timeout", "retries"} <= set(check)


def test_the_actuator_healthcheck_needs_no_shell_because_its_image_has_none():
    test = _service("actuator")["healthcheck"]["test"]

    assert test[0] == "CMD" and test[1] == "python3"


def test_nothing_starts_before_what_it_needs_is_healthy():
    services = _stack()["services"]

    def needs(name):
        return {dep: cfg["condition"] for dep, cfg in services[name]["depends_on"].items()}

    assert needs("phoenix-api") == {"postgres": "service_healthy"}
    assert needs("phoenix-watcher") == {
        "postgres": "service_healthy",
        "docker-socket-proxy": "service_healthy",
        "actuator": "service_healthy",
    }
    assert needs("slack-bridge") == {"postgres": "service_healthy", "phoenix-api": "service_healthy"}


def test_every_service_is_on_a_network_that_exists_and_the_volumes_are_declared():
    stack = _stack()

    for name, service in stack["services"].items():
        for network in service["networks"]:
            assert network in stack["networks"], (name, network)
        for volume in service.get("volumes", []):
            source = volume.split(":")[0]
            if not source.startswith(("/", ".", "$")):
                assert source in stack["volumes"], (name, source)


def test_no_secret_is_written_in_the_file_only_referenced_from_the_environment():
    for name, service in _stack()["services"].items():
        for key, value in _env(service).items():
            if SECRET_KEY.search(key):
                assert str(value).startswith("${"), f"{name}.{key} is not read from the host environment"
    text = COMPOSE.read_text(encoding="utf-8")
    assert not re.search(r"xox[abprs]-|xapp-|ghp_|sk-[A-Za-z0-9]{10,}", text)


def test_every_variable_the_stack_reads_is_named_in_the_env_template():
    text = COMPOSE.read_text(encoding="utf-8") + SNIPPET.read_text(encoding="utf-8")
    used = set(re.findall(r"\$\{([A-Z_]+)", text))
    template = _env_example()

    assert used, "no variables found"
    assert sorted(used - set(template)) == []


def test_the_env_template_holds_placeholders_for_every_secret_and_a_gid_for_the_socket():
    template = _env_example()

    for name in ("POSTGRES_PASSWORD", "PHOENIX_APP_PASSWORD", "LLM_API_KEY", "PHOENIX_APPROVAL_TOKEN",
                 "PHOENIX_ACTUATOR_TOKEN", "SLACK_BRIDGE_PASSWORD", "GH_TOKEN"):
        assert template[name].lower().startswith("change-me"), name
    assert template["DOCKER_GID"].isdigit()
    assert template["PHOENIX_CONFIG_FILE"] == "./phoenix.yaml"


def test_the_sample_config_matches_the_stacks_names_and_mount_points():
    sample = yaml.safe_load(SAMPLE_CONFIG.read_text(encoding="utf-8"))
    watcher_mounts = _mounts(_service("phoenix-watcher"))
    actuator_mounts = _mounts(_service("actuator"))

    assert sample["actuator"]["url"] == "http://actuator:8080"
    assert sample["actuator"]["token_env"] == "PHOENIX_ACTUATOR_TOKEN"
    assert sample["backends"]["compose"]["file"].startswith("/compose/")
    assert "/compose" in watcher_mounts and "/compose" in actuator_mounts
    for service in sample["services"]:
        repo = service.get("repo")
        if repo:
            assert repo["path"].startswith("/repos/")


def test_the_config_is_never_baked_into_an_image_or_committed_with_secrets():
    assert not (ROOT / "phoenix.yaml").exists() or "phoenix.yaml" in (ROOT / ".gitignore").read_text(encoding="utf-8")
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert re.search(r"^/?phoenix\.yaml$", ignored, re.MULTILINE)


def test_the_build_context_keeps_secrets_tests_and_the_lab_out_of_every_image():
    rules = [line.strip() for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
             if line.strip() and not line.startswith("#")]

    for rule in (".git", ".env", ".env.*", "**/__pycache__", "**/test_*.py", "examples", "chaos", "phoenix.yaml"):
        assert rule in rules, rule


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker is not installed")
def test_docker_compose_accepts_the_stack_when_it_is_available():
    env = dict(os.environ)
    env.update({
        "POSTGRES_PASSWORD": "x", "PHOENIX_APP_PASSWORD": "x", "COMPOSE_DIR": str(ROOT),
        "REPOS_DIR": str(ROOT), "LLM_BASE_URL": "http://llm.invalid/v1", "LLM_API_KEY": "x", "LLM_MODEL": "m",
    })
    try:
        done = subprocess.run(
            ["docker", "compose", "-f", str(COMPOSE), "--profile", "slack", "config", "--quiet"],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        pytest.skip(f"docker compose could not run: {exc}")
    if "is not a docker command" in done.stderr or "unknown shorthand flag" in done.stderr:
        pytest.skip("the docker compose plugin is not installed")

    assert done.returncode == 0, done.stderr
