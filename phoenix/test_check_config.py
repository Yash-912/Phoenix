"""phoenix check-config against fake Prometheus, Loki and Docker proxy. No network."""

import pytest
import requests
import yaml

from phoenix import check_config, cli
from phoenix.tools import docker_tool, observer_config

ENV = {"PHOENIX_ACTUATOR_TOKEN": "t"}
SERVICES = [{"name": "orders", "compose_service": "orders-svc", "prometheus_job": "orders-app"}]


def _write(tmp_path, services=SERVICES):
    doc = {
        "backends": {"prometheus": "http://prom:9090", "loki": "http://loki:3100",
                     "compose": {"project": "shop", "file": "/c.yml"}},
        "services": services,
        "actuator": {"driver": "builtin", "url": "http://a:8080", "token_env": "PHOENIX_ACTUATOR_TOKEN"},
    }
    path = tmp_path / "phoenix.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return path


class _Response:
    def __init__(self, body, status=200):
        self._body, self.status_code = body, status
        self.text = str(body)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Error", response=self)

    def json(self):
        return self._body


def _vector(rows):
    return {"status": "success", "data": {"resultType": "vector", "result": rows}}


def _streams(rows):
    return {"status": "success", "data": {"resultType": "streams", "result": rows}}


class Fakes:
    """Routes the GETs the tools make; records every request of any method."""

    def __init__(self):
        self.calls = []
        self.empty_prom = set()      # substrings of promql that return no data
        self.empty_loki = False
        self.down = set()            # "prom", "loki", "docker"
        self.labels = {"com.docker.compose.service": "orders-svc", "com.docker.compose.project": "shop"}
        self.containers = {"orders", "billing"}

    def get(self, url, params=None, timeout=None, **kw):
        self.calls.append(("GET", url))
        if "/loki/" not in url and "/api/v1/query" in url:
            if "prom" in self.down:
                raise requests.ConnectionError("prometheus refused")
            if any(s in params["query"] for s in self.empty_prom):
                return _Response(_vector([]))
            return _Response(_vector([{"metric": {}, "value": [0, "1"]}]))
        if "/loki/api/v1/query_range" in url:
            if "loki" in self.down:
                raise requests.ConnectionError("loki refused")
            return _Response(_streams([] if self.empty_loki else [{"stream": {}, "values": [["1", "x"]]}]))
        if "/containers/" in url:
            if "docker" in self.down:
                raise requests.ConnectionError("docker refused")
            name = url.split("/containers/")[1].split("/")[0]
            if name not in self.containers:
                return _Response({"message": "No such container"}, 404)
            return _Response({"Name": name, "State": {"Running": True}, "Config": {"Labels": self.labels}})
        raise AssertionError(f"unexpected GET {url}")

    def other(self, *a, **k):
        self.calls.append(("WRITE", a))
        raise AssertionError("check-config must not write to any backend")


@pytest.fixture
def fakes(monkeypatch):
    f = Fakes()
    monkeypatch.setattr(requests, "get", f.get)
    for verb in ("post", "put", "patch", "delete", "request"):
        monkeypatch.setattr(requests, verb, f.other)
    yield f
    observer_config._active = None


def _lines(out):
    return out.out.splitlines()


def _run(tmp_path, capsys, services=SERVICES):
    path = _write(tmp_path, services)
    code = cli.main(["check-config"], env={**ENV, "PHOENIX_CONFIG": str(path)})
    return code, capsys.readouterr()


def test_exits_zero_and_lists_every_item_as_passing_when_everything_returns_data(tmp_path, fakes, capsys):
    code, out = _run(tmp_path, capsys)
    assert code == 0
    for item in ("container", "compose_service", "compose_project", "prometheus_job", "error_rate",
                 "p95_latency", "request_rate", "up", "memory", "logs"):
        assert any(line.startswith("pass") and item in line and "orders" in line
                   for line in _lines(out)), item
    assert all(line.startswith("pass") or not line.strip() or line.startswith("check-config")
               for line in _lines(out))


def test_a_query_returning_no_data_is_reported_and_fails_the_run(tmp_path, fakes, capsys):
    fakes.empty_prom = {"process_resident_memory_bytes"}
    code, out = _run(tmp_path, capsys)
    assert code == 1
    assert any(line.startswith("no data") and "memory" in line for line in _lines(out))
    assert any(line.startswith("pass") and "error_rate" in line for line in _lines(out))


def test_a_log_selector_returning_no_data_fails_the_run(tmp_path, fakes, capsys):
    fakes.empty_loki = True
    code, out = _run(tmp_path, capsys)
    assert code == 1
    assert any(line.startswith("no data") and "logs" in line for line in _lines(out))


def test_a_prometheus_job_with_no_series_is_reported(tmp_path, fakes, capsys):
    fakes.empty_prom = {'up{job="orders-app"}'}
    code, out = _run(tmp_path, capsys)
    assert code == 1
    assert any(line.startswith("no data") and "prometheus_job" in line for line in _lines(out))


def test_a_container_that_does_not_exist_is_reported_as_an_error(tmp_path, fakes, capsys):
    fakes.containers = set()
    code, out = _run(tmp_path, capsys)
    assert code == 1
    assert any(line.startswith("error") and "container" in line for line in _lines(out))


def test_a_compose_service_that_does_not_match_the_container_label_is_an_error(tmp_path, fakes, capsys):
    fakes.labels = {"com.docker.compose.service": "something-else", "com.docker.compose.project": "shop"}
    code, out = _run(tmp_path, capsys)
    assert code == 1
    assert any(line.startswith("error") and "compose_service" in line for line in _lines(out))


def test_a_compose_project_that_does_not_match_is_an_error(tmp_path, fakes, capsys):
    fakes.labels = {"com.docker.compose.service": "orders-svc", "com.docker.compose.project": "other"}
    code, out = _run(tmp_path, capsys)
    assert code == 1
    assert any(line.startswith("error") and "compose_project" in line for line in _lines(out))


@pytest.mark.parametrize("backend", ["prom", "loki", "docker"])
def test_an_unreachable_backend_is_reported_and_does_not_crash(tmp_path, fakes, capsys, backend):
    fakes.down = {backend}
    code, out = _run(tmp_path, capsys)
    assert code == 1
    assert "refused" in out.out
    assert any(line.startswith("error") for line in _lines(out))


def test_every_service_is_checked(tmp_path, fakes, capsys):
    code, out = _run(tmp_path, capsys, services=SERVICES + [{"name": "billing"}])
    assert code == 1
    assert any("billing" in line and "compose_service" in line and line.startswith("error")
               for line in _lines(out))
    assert any("billing" in line and "logs" in line and line.startswith("pass") for line in _lines(out))


def test_an_invalid_config_names_the_field_and_exits_non_zero_without_querying(tmp_path, fakes, capsys):
    path = tmp_path / "phoenix.yaml"
    path.write_text(yaml.safe_dump({
        "backends": {"prometheus": "nope", "loki": "http://l", "compose": {"project": "p", "file": "/c"}},
        "services": [{"name": "a"}],
        "actuator": {"driver": "builtin", "url": "http://a", "token_env": "PHOENIX_ACTUATOR_TOKEN"}}))
    code = cli.main(["check-config"], env={**ENV, "PHOENIX_CONFIG": str(path)})
    out = capsys.readouterr()
    assert code == 2
    assert "backends.prometheus" in out.err
    assert fakes.calls == []


def test_a_missing_config_file_exits_non_zero(tmp_path, fakes, capsys):
    code = cli.main(["check-config"], env={**ENV, "PHOENIX_CONFIG": str(tmp_path / "absent.yaml")})
    assert code == 2
    assert fakes.calls == []


def test_the_check_only_reads(tmp_path, fakes, capsys):
    _run(tmp_path, capsys)
    assert fakes.calls and {method for method, _ in fakes.calls} == {"GET"}


def test_docker_is_only_asked_to_inspect(tmp_path, fakes, capsys):
    _run(tmp_path, capsys)
    docker = [u for _, u in fakes.calls if u.startswith(docker_tool.DOCKER_PROXY_URL)]
    assert docker and all(u.endswith("/json") for u in docker)


def test_a_config_path_can_be_given_on_the_command_line(tmp_path, fakes, capsys):
    path = _write(tmp_path)
    assert cli.main(["check-config", "--config", str(path)], env=ENV) == 0


# --- the dispatcher ---

def test_an_unknown_command_lists_the_known_ones_and_exits_non_zero(capsys):
    assert cli.main(["nope"], env={}) == 2
    assert "check-config" in capsys.readouterr().err


def test_no_command_prints_usage_and_exits_non_zero(capsys):
    assert cli.main([], env={}) == 2
    assert "check-config" in capsys.readouterr().err


def test_a_command_can_be_added_to_the_registry_without_editing_check_config(capsys, monkeypatch):
    monkeypatch.setitem(cli.COMMANDS, "hello", lambda argv, env: (print("hi", *argv), 0)[1])
    assert cli.main(["hello", "x"], env={}) == 0
    assert "hi x" in capsys.readouterr().out
