import os

import requests

from phoenix.registry import UnknownServiceError
from phoenix.tools import observer_config

# Used only until phoenix.yaml has been loaded; a loaded configuration names the backend.
PROMETHEUS_URL = os.environ.get("PROMETHEUS_URL", "http://localhost:9091")


def _base_url() -> str:
    try:
        return observer_config.active().prometheus_url
    except observer_config.NotConfiguredError:
        return PROMETHEUS_URL


def query_service_metric(service_name: str, kind: str) -> dict:
    """Run one configured query (error_rate, p95_latency, request_rate, up, memory) for a service.

    The PromQL comes from the service's override or the template, filled with the service's
    own Prometheus job. A service that is not configured, a kind that does not exist, or a
    configuration that has not been loaded is the error envelope and nothing is queried.
    """
    try:
        promql = observer_config.active().query(kind, service_name)
    except (UnknownServiceError, observer_config.NotConfiguredError, KeyError) as exc:
        return {"status": "error", "error": str(exc)}
    return query_prometheus(promql)


def query_prometheus(promql: str) -> dict:
    """Run an instant PromQL query and return Prometheus's raw JSON response.

    Read-only by construction: this only ever calls Prometheus's /api/v1/query
    endpoint, which has no side effects on Prometheus's own state.
    """
    try:
        response = requests.get(
            f"{_base_url()}/api/v1/query",
            params={"query": promql},
            timeout=5,
        )
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        return {"status": "error", "error": str(exc)}


def query_prometheus_range(promql: str, start: float, end: float, step: int) -> dict:
    """Run a PromQL range query and return Prometheus's raw JSON response.

    The same read-only contract as query_prometheus, against /api/v1/query_range:
    the samples over a window rather than the one value at an instant, which is
    what a trend is measured from.
    """
    try:
        response = requests.get(
            f"{_base_url()}/api/v1/query_range",
            params={"query": promql, "start": start, "end": end, "step": step},
            timeout=10,
        )
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        return {"status": "error", "error": str(exc)}
