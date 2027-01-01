"""phoenix baseline against a fake Docker view and a fake marker store. No network, no database."""

import pytest
import yaml

from phoenix import baseline, cli
from phoenix.graph import marker_store, persist

SERVICES = [{"name": "orders", "compose_service": "orders-svc", "prometheus_job": "orders-app"}]
ENV = {"PHOENIX_ACTUATOR_TOKEN": "t"}


def _config(tmp_path):
    doc = {
        "backends": {"prometheus": "http://prom:9090", "loki": "http://loki:3100",
                     "compose": {"project": "shop", "file": "/c.yml"}},
        "services": SERVICES,
        "actuator": {"driver": "builtin", "url": "http://a:8080", "token_env": "PHOENIX_ACTUATOR_TOKEN"},
    }
    path = tmp_path / "phoenix.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return str(path)


def _inspect(image="orders:v17", running=True):
    return {"Config": {"Image": image}, "State": {"Running": running}}


class Env:
    def __init__(self, answers=(), inspect=None, interactive=True):
        self.answers = list(answers)
        self.prompts = []
        self.inspect = _inspect() if inspect is None else inspect
        self.reads = []
        self.recorded = []
        self.interactive = interactive

    def input_fn(self, prompt=""):
        self.prompts.append(prompt)
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)

    def reader(self, service):
        self.reads.append(service)
        return self.inspect

    def recorder(self, service, image, config):
        self.recorded.append((service, image, config))
        return {"id": 1, "state": "good"}

    def run(self, tmp_path, *args, config=True):
        argv = list(args) + (["--config", _config(tmp_path)] if config else [])
        return baseline.run(argv, ENV, input_fn=self.input_fn, reader=self.reader,
                            recorder=self.recorder, interactive=self.interactive)


def test_confirming_records_one_good_marker_for_the_running_image(tmp_path, capsys):
    e = Env(["yes"])
    assert e.run(tmp_path, "orders") == 0
    assert e.recorded == [("orders", "orders:v17", {})]
    assert "orders:v17" in capsys.readouterr().out


def test_the_image_is_shown_before_it_is_asked_for(tmp_path, capsys):
    e = Env(["yes"])
    shown_at_prompt = []
    original = e.input_fn

    def spying(prompt=""):
        shown_at_prompt.append(capsys.readouterr().out)
        return original(prompt)
    e.input_fn = spying
    e.run(tmp_path, "orders")
    assert "orders:v17" in shown_at_prompt[0]


@pytest.mark.parametrize("answer", ["no", "n", "", "y?", "maybe", "YESS"])
def test_anything_but_an_explicit_yes_writes_nothing(tmp_path, answer):
    e = Env([answer])
    assert e.run(tmp_path, "orders") == 1
    assert e.recorded == []


def test_end_of_input_writes_nothing(tmp_path):
    e = Env([])
    assert e.run(tmp_path, "orders") == 1
    assert e.recorded == []


def test_unknown_service_is_refused_and_nothing_is_read_or_written(tmp_path):
    e = Env(["yes"])
    assert e.run(tmp_path, "nope") == 2
    assert e.reads == [] and e.recorded == []


def test_a_container_name_is_not_a_service(tmp_path):
    e = Env(["yes"])
    assert e.run(tmp_path, "orders-svc") == 2
    assert e.recorded == []


def test_non_interactive_without_yes_flag_records_nothing(tmp_path):
    e = Env(["yes"], interactive=False)
    assert e.run(tmp_path, "orders") == 2
    assert e.recorded == [] and e.prompts == []


def test_non_interactive_with_yes_flag_records(tmp_path, capsys):
    e = Env([], interactive=False)
    assert e.run(tmp_path, "orders", "--yes") == 0
    assert e.recorded == [("orders", "orders:v17", {})]
    assert "orders:v17" in capsys.readouterr().out


@pytest.mark.parametrize("inspect", [
    {"status": "error", "error": "connection refused"},
    {},
    {"Config": {}},
    {"Config": {"Image": ""}, "State": {"Running": True}},
    {"Config": {"Image": 7}, "State": {"Running": True}},
    {"Config": {"Image": "orders:v17"}},
    _inspect(running=False),
    "garbage",
])
def test_an_unreadable_or_not_running_image_records_nothing(tmp_path, inspect):
    e = Env(["yes"], inspect=inspect)
    assert e.run(tmp_path, "orders", "--yes") == 1
    assert e.recorded == []


def test_a_user_typed_image_is_never_accepted(tmp_path):
    e = Env(["yes"])
    assert e.run(tmp_path, "orders", "--image", "evil:1") == 2
    assert e.recorded == []


def test_a_missing_config_writes_nothing(tmp_path):
    e = Env(["yes"])
    assert e.run(tmp_path, "orders", config=False) == 2
    assert e.recorded == []


def test_a_failing_store_is_reported_not_swallowed(tmp_path, capsys):
    e = Env(["yes"])

    def boom(*a):
        raise RuntimeError("db down")
    e.recorder = boom
    assert e.run(tmp_path, "orders") == 1
    assert "db down" in capsys.readouterr().err


def test_baseline_is_registered_in_the_dispatcher():
    cli._load()
    assert "baseline" in cli.COMMANDS


def test_the_insert_names_good_and_takes_the_image_as_a_parameter():
    sql = marker_store.INSERT_BASELINE_MARKER
    assert "'good'" in sql and "%(image)s" in sql


def test_the_default_recorder_is_the_marker_stores_baseline_write():
    import inspect
    default = inspect.signature(baseline.run).parameters["recorder"].default
    assert default is marker_store.record_baseline_marker


class _Row:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _Pool:
    def __init__(self, error=None):
        self.error, self.executed, self.commits = error, [], 0

    def connection(self):
        pool = self

        class _Conn:
            def __enter__(self):
                if pool.error:
                    raise pool.error
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=None):
                pool.executed.append((" ".join(sql.split()), params))
                return _Row((7, "orders", "good", "t", 3))

            def commit(self):
                pool.commits += 1
        return _Conn()


def test_the_baseline_write_locks_inserts_good_with_the_given_image_and_commits(monkeypatch):
    pool = _Pool()
    monkeypatch.setattr(persist, "_get_pool", lambda: pool)
    marker = marker_store.record_baseline_marker("orders", "orders:v17")
    assert marker["id"] == 7 and marker["state"] == "good" and marker["replaces_id"] == 3
    lock, insert = pool.executed
    assert "pg_advisory_xact_lock" in lock[0] and lock[1] == {"lock_key": "markers:orders"}
    assert insert[1]["image"] == "orders:v17" and insert[1]["service"] == "orders"
    assert pool.commits == 1


def test_the_baseline_write_fails_closed_without_a_database_or_on_error(monkeypatch):
    monkeypatch.setattr(persist, "_get_pool", lambda: None)
    with pytest.raises(marker_store.MarkerStoreError):
        marker_store.record_baseline_marker("orders", "orders:v17")
    monkeypatch.setattr(persist, "_get_pool", lambda: _Pool(error=OSError("down")))
    with pytest.raises(marker_store.MarkerStoreError):
        marker_store.record_baseline_marker("orders", "orders:v17")


def test_the_command_exits_1_when_the_default_store_has_no_database(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(persist, "_get_pool", lambda: None)
    argv = ["orders", "--yes", "--config", _config(tmp_path)]
    assert baseline.run(argv, ENV, reader=lambda s: _inspect(), interactive=False) == 1
    assert "not recorded" in capsys.readouterr().err
