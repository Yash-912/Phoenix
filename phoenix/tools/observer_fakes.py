"""Test support: build the observer's configuration for fake services, no network.

Not a test module. It writes a phoenix.yaml, loads it through the real loader and hands
the result to the observer seam, so a test exercises the same names and templates a
running Phoenix would.
"""

import yaml

from phoenix.config import load_settings
from phoenix.tools import observer_config

ENV = {"PHOENIX_ACTUATOR_TOKEN": "t"}


def settings_for(tmp_path, services, **extra):
    doc = {
        "backends": {"prometheus": "http://p:9090", "loki": "http://l:3100",
                     "compose": {"project": "shop", "file": "/c.yml"}},
        "services": services,
        "actuator": {"driver": "builtin", "url": "http://a:8080", "token_env": "PHOENIX_ACTUATOR_TOKEN"},
        **extra,
    }
    path = tmp_path / "phoenix.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return load_settings(path, ENV)


def observe(monkeypatch, tmp_path, services=None, **extra):
    """Make `services` (default: one service named svc) the observed set for this test."""
    config = observer_config.ObserverConfig(settings_for(tmp_path, services or [{"name": "svc"}], **extra))
    monkeypatch.setattr(observer_config, "_active", config)
    return config
