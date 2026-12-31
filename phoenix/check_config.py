"""phoenix check-config: which names, queries and selectors resolve to real data.

Run before going live. It loads phoenix.yaml (an invalid file stops it with the field
named and exit code 2, never a partial pass), then for every service checks that its
container exists, that the container carries the configured compose service (and
project), that the Prometheus job has series, and that every metric query and the log
selector return data. Each item is reported as `pass`, `no data` or `error`.

It goes through the same registry-based observer tools the incident path uses, so a
check that passes here passes for the same reason during an incident. It only reads:
Prometheus and Loki queries and a container inspect through the docker-socket-proxy.

Exit codes: 0 every item passes, 1 at least one item has no data or errored,
2 the configuration is invalid or cannot be read.
"""

import sys
from dataclasses import dataclass
from typing import Mapping, Sequence

from phoenix.cli import command
from phoenix.config import DEFAULT_QUERIES, ConfigError, config_path, load_settings
from phoenix.tools import docker_tool, loki_tool, observer_config, prometheus_tool

PASS, NO_DATA, ERROR = "pass", "no data", "error"

COMPOSE_SERVICE_LABEL = "com.docker.compose.service"
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"


@dataclass(frozen=True)
class Item:
    service: str
    name: str
    status: str
    detail: str = ""


def _from_query_result(result) -> tuple[str, str]:
    """Pass, no data or error for a Prometheus or Loki response."""
    if not isinstance(result, dict) or result.get("status") != "success":
        error = result.get("error") if isinstance(result, dict) else None
        return ERROR, str(error or "unexpected response")
    data = result.get("data")
    rows = data.get("result") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return ERROR, "unexpected response shape"
    return (PASS, f"{len(rows)} result(s)") if rows else (NO_DATA, "the query returned nothing")


def _container_items(service, settings, inspect) -> list[Item]:
    name = service.name
    if not isinstance(inspect, dict) or inspect.get("status") == "error":
        reason = inspect.get("error", "unexpected response") if isinstance(inspect, dict) else "unexpected response"
        items = [Item(name, "container", ERROR, f"{service.container}: {reason}"),
                 Item(name, "compose_service", ERROR, "container could not be inspected")]
        if settings.backends.compose_project:
            items.append(Item(name, "compose_project", ERROR, "container could not be inspected"))
        return items
    labels = (inspect.get("Config") or {}).get("Labels") or {}
    items = [Item(name, "container", PASS, service.container)]

    def label(item, key, expected):
        actual = labels.get(key)
        if actual == expected:
            items.append(Item(name, item, PASS, expected))
        else:
            items.append(Item(name, item, ERROR, f"expected {expected!r}, the container has {actual!r}"))

    label("compose_service", COMPOSE_SERVICE_LABEL, service.compose_service)
    if settings.backends.compose_project:
        label("compose_project", COMPOSE_PROJECT_LABEL, settings.backends.compose_project)
    return items


def check(settings) -> list[Item]:
    """Run every check against the configured backends and return one Item per check."""
    config = observer_config.configure(settings)
    items: list[Item] = []
    for name in config.registry.names():
        service = config.service(name)
        items += _container_items(service, settings, docker_tool.get_container_state(name))
        status, detail = _from_query_result(
            prometheus_tool.query_prometheus(f'up{{job="{service.prometheus_job}"}}'))
        items.append(Item(name, "prometheus_job", status, f"{service.prometheus_job}: {detail}"))
        for kind in DEFAULT_QUERIES:
            status, detail = _from_query_result(prometheus_tool.query_service_metric(name, kind))
            items.append(Item(name, kind, status, detail))
        status, detail = _from_query_result(loki_tool.query_service_logs(name))
        items.append(Item(name, "logs", status, f"{service.log_selector}: {detail}"))
    return items


def render(items: Sequence[Item]) -> str:
    lines = [f"{i.status:<7} {i.service}: {i.name}" + (f" ({i.detail})" if i.detail else "") for i in items]
    failed = sum(1 for i in items if i.status != PASS)
    lines.append(f"check-config: {len(items) - failed} passing, {failed} not passing")
    return "\n".join(lines)


@command("check-config")
def main(argv: Sequence[str], env: Mapping[str, str]) -> int:
    path = None
    args = list(argv)
    if len(args) == 2 and args[0] == "--config":
        path = args[1]
    elif args:
        print("usage: python -m phoenix check-config [--config PATH]", file=sys.stderr)
        return 2
    try:
        settings = load_settings(path or config_path(env), env)
    except ConfigError as exc:
        print(f"check-config: invalid configuration: {exc}", file=sys.stderr)
        return 2
    items = check(settings)
    print(render(items))
    return 0 if all(i.status == PASS for i in items) else 1
