"""The API and the watcher read phoenix.yaml at startup, and a bad file stops them.

Real startup paths: the subprocess tests start uvicorn on the API and run the watcher
module the way the stack does, with a bad file, and assert the exit code and the
field named on stderr. Nothing here needs Docker, a database or the network (the
startup stops before either is touched).
"""

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
API_DIR = ROOT / "phoenix" / "api"

ENV_SECRETS = {"PHOENIX_ACTUATOR_TOKEN": "actuator-secret", "LLM_API_KEY": "llm-secret"}

VALID = {
    "backends": {"prometheus": "http://prometheus:9090", "loki": "http://loki:3100",
                 "compose": {"project": "shop", "file": "/compose/docker-compose.yml"}},
    "services": [{"name": "orders"}],
    "actuator": {"driver": "builtin", "url": "http://actuator:8080", "token_env": "PHOENIX_ACTUATOR_TOKEN"},
    "model": {"base_url": "http://llm:8000/v1", "model": "m", "api_key_env": "LLM_API_KEY"},
}


def write_config(tmp_path, doc):
    path = tmp_path / "phoenix.yaml"
    path.write_text(yaml.safe_dump(doc))
    return path


def process_env(config_path):
    env = {k: v for k, v in os.environ.items() if k not in ("PHOENIX_CONFIG", *ENV_SECRETS)}
    env.update(
        PHOENIX_CONFIG=str(config_path),
        PYTHONPATH=os.pathsep.join([str(ROOT), str(API_DIR)]),
        DATABASE_URL="postgresql://phoenix_app:test@localhost:1/phoenix",
        LLM_BASE_URL="http://localhost:1/v1", LLM_MODEL="m",
        **ENV_SECRETS,
    )
    return env


def run_api(config_path):
    return subprocess.run(
        [sys.executable, "-m", "uvicorn", "main:app", "--port", "0"],
        cwd=API_DIR, env=process_env(config_path), capture_output=True, text=True, timeout=60,
    )


def run_watcher(config_path):
    return subprocess.run(
        [sys.executable, "-m", "phoenix.graph.watcher"],
        cwd=ROOT, env=process_env(config_path), capture_output=True, text=True, timeout=60,
    )


@pytest.mark.parametrize("runner", [run_api, run_watcher], ids=["api", "watcher"])
def test_a_missing_file_stops_the_process_non_zero(tmp_path, runner):
    result = runner(tmp_path / "absent.yaml")
    assert result.returncode != 0
    assert "absent.yaml" in result.stdout + result.stderr


@pytest.mark.parametrize("runner", [run_api, run_watcher], ids=["api", "watcher"])
def test_an_invalid_file_stops_the_process_and_names_the_field(tmp_path, runner):
    doc = dict(VALID, soak_window_seconds=-1)
    result = runner(write_config(tmp_path, doc))
    assert result.returncode != 0
    assert "soak_window_seconds" in result.stdout + result.stderr


@pytest.mark.parametrize("runner", [run_api, run_watcher], ids=["api", "watcher"])
def test_an_empty_service_list_stops_the_process(tmp_path, runner):
    result = runner(write_config(tmp_path, dict(VALID, services=[])))
    assert result.returncode != 0
    assert "services" in result.stdout + result.stderr


@pytest.mark.parametrize("runner", [run_api, run_watcher], ids=["api", "watcher"])
def test_a_missing_secret_variable_stops_the_process_and_is_named(tmp_path, runner, monkeypatch):
    original = process_env

    def without_secret(config_path):
        env = original(config_path)
        del env["PHOENIX_ACTUATOR_TOKEN"]
        return env
    monkeypatch.setitem(globals(), "process_env", without_secret)
    result = runner(write_config(tmp_path, VALID))
    assert result.returncode != 0
    assert "PHOENIX_ACTUATOR_TOKEN" in result.stdout + result.stderr


def test_the_api_loads_the_file_when_it_starts(tmp_path, monkeypatch):
    for key, value in process_env(write_config(tmp_path, VALID)).items():
        if key in ("PHOENIX_CONFIG", "DATABASE_URL", *ENV_SECRETS):
            monkeypatch.setenv(key, value)
    monkeypatch.syspath_prepend(str(API_DIR))
    import db
    import main

    opened = []
    monkeypatch.setattr(db.pool, "open", lambda *a, **k: opened.append(True))
    monkeypatch.setattr(db.pool, "close", lambda *a, **k: None)

    async def start_and_stop():
        async with main.lifespan(main.app):
            return main.app.state.settings

    settings = asyncio.run(start_and_stop())
    assert [s.name for s in settings.services] == ["orders"]
    assert opened == [True]


def test_the_api_opens_nothing_when_the_file_is_bad(tmp_path, monkeypatch):
    monkeypatch.setenv("PHOENIX_CONFIG", str(tmp_path / "absent.yaml"))
    monkeypatch.setenv("DATABASE_URL", "postgresql://phoenix_app:test@localhost:1/phoenix")
    monkeypatch.syspath_prepend(str(API_DIR))
    import db
    import main

    opened = []
    monkeypatch.setattr(db.pool, "open", lambda *a, **k: opened.append(True))

    async def start():
        async with main.lifespan(main.app):
            pass

    with pytest.raises(SystemExit) as caught:
        asyncio.run(start())
    assert caught.value.code not in (0, None)
    assert opened == []


def test_the_watcher_loads_the_file_before_it_polls(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:1/v1")
    monkeypatch.setenv("LLM_API_KEY", "k")
    monkeypatch.setenv("LLM_MODEL", "m")
    for key, value in ENV_SECRETS.items():
        monkeypatch.setenv(key, value)
    from phoenix.graph import watcher

    calls = []
    monkeypatch.setattr(watcher, "run_forever", lambda: calls.append("polling"))
    monkeypatch.setattr(watcher, "close_persistence", lambda: calls.append("closed"))

    monkeypatch.setenv("PHOENIX_CONFIG", str(write_config(tmp_path, VALID)))
    watcher.main()
    assert calls == ["polling", "closed"]

    calls.clear()
    monkeypatch.setenv("PHOENIX_CONFIG", str(tmp_path / "absent.yaml"))
    with pytest.raises(SystemExit):
        watcher.main()
    assert "polling" not in calls
