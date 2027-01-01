"""What the docker-socket-proxy lets through.

The socket behind the proxy is host-root equivalent once container create or
exec is reachable, so the proxy is read-only: GET and nothing else. Every write
goes through the actuator or the user's webhook. The image's own template
refuses every non-GET before it reaches the per-verb ALLOW_* flags unless
POST=1, and POST=1 opens create and exec, so the allowlist lives in
infra/docker-socket-proxy/haproxy.cfg.template.

These tests evaluate that template's allow rules against requests (no YAML
dependency, no docker) and check docker-compose.yml wires it in. The live check
is the same matrix sent to a running proxy.
"""

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "examples" / "lab" / "docker-compose.yml"
TEMPLATE = ROOT / "infra" / "docker-socket-proxy" / "haproxy.cfg.template"

RULE = re.compile(
    r"^\s*http-request allow if METH_(?P<method>[A-Z]+) "
    r"\{ path,url_dec -m reg -i (?P<regex>\S+) \}\s*$"
)


def _template_lines() -> list[str]:
    return TEMPLATE.read_text(encoding="utf-8").splitlines()


def _allow_rules() -> list[tuple[str, re.Pattern]]:
    return [
        (m["method"], re.compile(m["regex"], re.IGNORECASE))
        for m in map(RULE.match, _template_lines())
        if m
    ]


def proxy_allows(method: str, path: str) -> bool:
    return any(method == m and rx.search(path) for m, rx in _allow_rules())


def _service_block() -> list[str]:
    lines = COMPOSE.read_text(encoding="utf-8").splitlines()
    start = lines.index("  docker-socket-proxy:")
    block = []
    for line in lines[start + 1:]:
        if re.match(r"^  \S", line):
            break
        block.append(line)
    return block


def test_the_template_ends_in_a_deny_and_forwards_what_it_allows():
    rules = [line.strip() for line in _template_lines() if line.strip().startswith("http-request")]
    assert rules[-1] == "http-request deny"
    assert not any(line.strip().startswith("http-request deny unless") for line in _template_lines())
    assert any(line.strip() == "default_backend dockerbackend" for line in _template_lines())


def test_the_proxy_allows_get_only():
    rules = _allow_rules()
    assert rules, "the template has no allow rules to check"
    assert {method for method, _ in rules} == {"GET"}
    assert not any(
        re.search(r"METH_(?!GET\b)", line)
        for line in _template_lines()
        if line.strip().startswith("http-request")
    )


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
@pytest.mark.parametrize("verb", ["restart", "pause", "unpause", "stop", "kill", "start", "exec", "create"])
def test_no_write_verb_is_allowed_on_any_container_path(method, verb):
    assert not proxy_allows(method, f"/containers/courier-service/{verb}")
    assert not proxy_allows(method, f"/v1.43/containers/courier-service/{verb}")


def test_the_pause_resume_and_cache_tools_are_gone():
    assert importlib.util.find_spec("phoenix.tools.remediation_tool") is None


def test_container_inspection_is_allowed():
    assert proxy_allows("GET", "/containers/courier-service/json")
    assert proxy_allows("GET", "/v1.43/containers/courier-service/json")


def test_the_version_and_ping_reads_are_allowed():
    assert proxy_allows("GET", "/_ping")
    assert proxy_allows("GET", "/version")


@pytest.mark.parametrize(
    "method, path",
    [
        ("POST", "/containers/create"),
        ("POST", "/containers/courier-service/exec"),
        ("POST", "/containers/restart/exec"),
        ("POST", "/containers/courier-service/stop"),
        ("POST", "/containers/courier-service/kill"),
        ("POST", "/containers/courier-service/start"),
        ("POST", "/containers/courier-service/update"),
        ("POST", "/containers/courier-service/rename"),
        ("POST", "/containers/courier-service/restart/x"),
        ("POST", "/images/create"),
        ("POST", "/build"),
        ("POST", "/networks/create"),
        ("DELETE", "/containers/courier-service"),
        ("PUT", "/containers/courier-service/restart"),
        ("GET", "/containers/courier-service/restart"),
        ("GET", "/containers/json"),
        ("GET", "/containers/courier-service/logs"),
        ("GET", "/events"),
        ("GET", "/images/json"),
        ("GET", "/info"),
        ("GET", "/volumes"),
    ],
)
def test_everything_else_is_denied(method, path):
    assert not proxy_allows(method, path), f"{method} {path} must be denied by the proxy"


def test_compose_mounts_the_template_and_enables_no_proxy_flags():
    block = "\n".join(_service_block())
    assert "../../infra/docker-socket-proxy/haproxy.cfg.template:/usr/local/etc/haproxy/haproxy.cfg.template:ro" in block
    assert "environment:" not in block, "access is decided by the template, not env flags"


def test_the_proxy_image_is_pinned_by_digest():
    image = next(line for line in _service_block() if line.strip().startswith("image:"))
    assert re.search(r"@sha256:[0-9a-f]{64}$", image.strip())
