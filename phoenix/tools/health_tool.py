"""inspect_health: container state + /health endpoint combined.

Read-only. Used by Observer as the health signal.

The /health URL is the one phoenix.yaml names for the service (health_url). A service
with none has no app probe, which is reported as the error envelope, the same answer a
probe that could not be reached gives, so nothing downstream reads it as healthy. No port
or URL is guessed from the service name.
"""

from __future__ import annotations

import requests

from phoenix.registry import UnknownServiceError
from phoenix.tools import observer_config
from phoenix.tools.docker_tool import get_container_state


def _health_url(service_name: str) -> str | None:
    """The configured health URL, or None when the service has none."""
    try:
        return observer_config.active().service(service_name).health_url
    except (UnknownServiceError, observer_config.NotConfiguredError):
        return None


def inspect_health(service_name: str) -> dict:
    """Return container state + app /health JSON for a service."""
    container = get_container_state(service_name)  # resolved to the service's own container
    url = _health_url(service_name)
    if url is None:
        app_health = {"status": "error", "error": f"no health_url is configured for {service_name!r}"}
    else:
        try:
            r = requests.get(url, timeout=5)
            r.raise_for_status()
            app_health = r.json()
        except (requests.RequestException, ValueError) as exc:
            app_health = {"status": "error", "error": str(exc)}
    return {"container": container, "app": app_health}
