import os

import requests

from phoenix.registry import UnknownServiceError
from phoenix.tools import observer_config

DOCKER_PROXY_URL = os.environ.get("DOCKER_PROXY_URL", "http://localhost:2375")


def _without_env_values(inspect: dict) -> dict:
    """The inspect payload with Config.Env reduced to variable names.

    The payload is stored as evidence and shown to the model, and a container's
    environment is where its secrets live. Nothing reads the values -- verification
    and the policy read labels and State -- so the names stay, which is enough to
    see that a variable is set, and the values go before anything is stored.
    """
    config = inspect.get("Config") if isinstance(inspect, dict) else None
    env = config.get("Env") if isinstance(config, dict) else None
    if not isinstance(env, list):
        return inspect
    names = [entry.split("=", 1)[0] if isinstance(entry, str) else entry for entry in env]
    return {**inspect, "Config": {**config, "Env": names}}


def _container_for(name: str) -> str:
    """The container of a configured service, named by the service or by its container.

    A name that is neither is not a container Phoenix knows about: the registry raises
    UnknownServiceError rather than letting the lookup guess.
    """
    config = observer_config.active()
    try:
        return config.service(name).container
    except UnknownServiceError:
        if config.service_for_container(name) is not None:
            return name
        raise


def get_container_state(container_name: str) -> dict:
    """Inspect a configured service's container via the docker-socket-proxy.

    `container_name` is a service name (resolved through the registry to its container)
    or the name of a configured container. Anything else, or a configuration that has not
    been loaded, is the error envelope and no request is made.

    Never touches /var/run/docker.sock directly — every request goes through
    the proxy on port 2375. Its allowlist (infra/docker-socket-proxy/
    haproxy.cfg.template, mounted by the compose stack) permits GET on
    /containers/{name}/json, which is the one call made here; the only POSTs it
    lets through are restart, pause and unpause, used by remediation_tool.
    """
    try:
        container = _container_for(container_name)
    except (UnknownServiceError, observer_config.NotConfiguredError) as exc:
        return {"status": "error", "error": str(exc)}
    try:
        response = requests.get(
            f"{DOCKER_PROXY_URL}/containers/{container}/json",
            timeout=5,
        )
        response.raise_for_status()
        return _without_env_values(response.json())
    except requests.RequestException as exc:
        return {"status": "error", "error": str(exc)}
