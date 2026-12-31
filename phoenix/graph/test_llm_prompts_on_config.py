"""The observer's prompt names the configured service's own job, container and log selector.

The model writes PromQL and LogQL, so it has to be told what this service is called in
Prometheus and in Loki; an example written in the prompt for one particular system would
teach it the wrong names for every other. Before the settings are loaded nothing is
claimed about a service.
"""

import os

os.environ.setdefault("LLM_BASE_URL", "http://localhost:1/v1")
os.environ.setdefault("LLM_API_KEY", "test-key")
os.environ.setdefault("LLM_MODEL", "test-model")

from types import SimpleNamespace

from phoenix.graph import llm_client
from phoenix.tools import observer_config
from phoenix.tools.observer_fakes import observe


def _recorder(monkeypatch):
    recorded = []

    def create(**kwargs):
        recorded.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[]))], usage=None)

    monkeypatch.setattr(
        llm_client, "client", SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    )
    return recorded


def _system_prompt(recorded):
    return recorded[0]["messages"][0]["content"]


def test_the_observer_is_told_how_this_service_is_named_in_prometheus_and_loki(monkeypatch, tmp_path):
    observe(monkeypatch, tmp_path, [
        {"name": "billing", "container": "shop-billing-1", "prometheus_job": "billing-prod",
         "selector": '{app="{service}",env="prod"}'},
    ])
    recorded = _recorder(monkeypatch)

    llm_client.decide_tool_calls("billing", [], [])

    prompt = _system_prompt(recorded)
    assert 'job="billing-prod"' in prompt
    assert "shop-billing-1" in prompt
    assert '{app="billing",env="prod"}' in prompt


def test_an_unconfigured_service_is_described_by_nothing_but_its_name(monkeypatch, tmp_path):
    observe(monkeypatch, tmp_path, [{"name": "billing"}])
    recorded = _recorder(monkeypatch)

    llm_client.decide_tool_calls("ghost", [], [])

    prompt = _system_prompt(recorded)
    assert "ghost" in prompt and "job=" not in prompt


def test_before_the_settings_load_the_prompt_still_builds_without_identifiers(monkeypatch):
    monkeypatch.setattr(observer_config, "_active", None)
    recorded = _recorder(monkeypatch)

    llm_client.decide_tool_calls("billing", [], [])

    assert "job=" not in _system_prompt(recorded)
