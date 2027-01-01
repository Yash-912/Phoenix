"""What the actuator service knows, read from the validated phoenix.yaml.

Only the parts it needs: the compose project and file, and per service the container,
the compose service name, whether restart is allowed and the listed config keys. Every
name is checked against a strict pattern here, at start, so a value that could be read
as an option or a second command never reaches a command line later. The file is
mounted read-only; the service never writes it.

The patterns are copies of phoenix.config's (a test keeps them equal) so that this image
does not have to carry the rest of Phoenix.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

import yaml

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
CONFIG_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class ConfigError(ValueError):
    """The service must not start on this configuration."""


@dataclass(frozen=True)
class ServiceEntry:
    name: str
    container: str
    compose_service: str
    restart: bool
    config_keys: tuple[str, ...]


@dataclass(frozen=True)
class ServiceConfig:
    project: str
    compose_file: str
    override_dir: str
    services: Mapping[str, ServiceEntry]


def _name(value, where: str) -> str:
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise ConfigError(f"{where}: {value!r} may use only letters, digits, '.', '_' and '-', and must start with a letter or digit")
    return value


def _path(value, where: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value or value.startswith("-"):
        raise ConfigError(f"{where}: must be a path")
    return value


def _service(node, index: int) -> ServiceEntry:
    where = f"services[{index}]"
    if not isinstance(node, dict):
        raise ConfigError(f"{where}: must be a mapping")
    name = _name(node.get("name"), f"{where}.name")
    keys = node.get("config_keys", [])
    if not isinstance(keys, list):
        raise ConfigError(f"{where}.config_keys: must be a list")
    for key in keys:
        if not isinstance(key, str) or not CONFIG_KEY.fullmatch(key):
            raise ConfigError(f"{where}.config_keys: {key!r} is not a valid variable name")
    restart = node.get("restart", False)
    if not isinstance(restart, bool):
        raise ConfigError(f"{where}.restart: must be true or false")
    return ServiceEntry(
        name=name,
        container=_name(node.get("container", name), f"{where}.container"),
        compose_service=_name(node.get("compose_service", name), f"{where}.compose_service"),
        restart=restart,
        config_keys=tuple(keys),
    )


def load_config(path, override_dir: str, env: Mapping[str, str]) -> tuple[ServiceConfig, str]:
    """The service's configuration and the bearer secret (empty when its variable is unset).

    An empty secret is not an error here: the app starts and refuses every call, which
    is the same fail-closed answer and is visible to the caller.
    """
    try:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read the configuration file ({type(exc).__name__})") from exc
    if not isinstance(doc, dict):
        raise ConfigError("the configuration must be a mapping")

    backends = doc.get("backends")
    compose = backends.get("compose") if isinstance(backends, dict) else None
    if not isinstance(compose, dict):
        raise ConfigError("backends.compose: is required by the builtin actuator driver")
    project = _name(compose.get("project"), "backends.compose.project")
    compose_file = _path(compose.get("file"), "backends.compose.file")

    raw = doc.get("services")
    if not isinstance(raw, list) or not raw:
        raise ConfigError("services: must be a non-empty list")
    entries = [_service(node, i) for i, node in enumerate(raw)]
    names = [e.name for e in entries]
    if len(set(names)) != len(names):
        raise ConfigError("services: a name is listed twice")

    actuator = doc.get("actuator")
    token_env = actuator.get("token_env") if isinstance(actuator, dict) else None
    if not isinstance(token_env, str) or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", token_env):
        raise ConfigError("actuator.token_env: must name an environment variable")
    secret = env.get(token_env, "")

    config = ServiceConfig(project, compose_file, _path(override_dir, "override directory"),
                           {e.name: e for e in entries})
    return config, secret
