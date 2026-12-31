"""The soak rule: after its window, a marker with no firing alert on its service becomes good.

This is the only rule that makes a marker good, and a good marker is the only kind a
rollback may use, so every uncertain path ends the same way: the marker stays unverified.

For each unverified marker whose window has ended, the watcher asks Prometheus's own
ALERTS series whether any alert carrying the service's label was firing during the window.
The check reads Prometheus, not Phoenix's webhook, and it counts every alert on the
service, including one that is not on the allowlist.

    quiet (a readable answer with no series)  -> good
    any series                                -> unverified, recorded as alert_firing (final)
    Prometheus cannot be reached              -> unverified, recorded, tried again next pass
    an answer that is not exactly a vector    -> unverified, recorded, tried again next pass

A marker is not looked at before recorded_at + window. The window is read from
phoenix.yaml (default 600 seconds) and the query is evaluated at the end of that window,
so a check that runs later (a watcher that was down, Prometheus that was unreachable)
still asks about the same ten minutes and not about the present.

Known limit, as the spec says: an empty answer cannot tell "nothing fired" from "Prometheus
was not collecting then". A broken service that raises no alert can be called good.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Callable

import requests

from phoenix.graph import marker_store
from phoenix.tools import observer_config
from phoenix.tools.observer_config import ObserverConfig

QUERY_TIMEOUT_SECONDS = 5

_LABEL_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _quote(value: str) -> str:
    """A PromQL string literal for the value, so it can never end the selector early."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def firing_alerts_query(label: str, value: str, window_seconds: int) -> str | None:
    """The PromQL that returns a series when any alert with this label value fired in the window.

    None when the label name is not a plain name: such a name could only come from a
    hand-edited configuration, and nothing is queried on it.
    """
    if not _LABEL_NAME.match(label):
        return None
    return f"max_over_time(ALERTS{{{label}={_quote(value)},alertstate=\"firing\"}}[{window_seconds}s])"


def prometheus_instant_query(promql: str, at: float) -> object:
    """Run an instant query at `at` (unix seconds) and return the decoded body.

    Any failure to reach or read Prometheus raises; the caller records it as unreachable.
    """
    response = requests.get(
        f"{observer_config.active().prometheus_url}/api/v1/query",
        params={"query": promql, "time": at},
        timeout=QUERY_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def _classify(body: object) -> str:
    """quiet, alert_firing, or prometheus_unreadable. Only an exact, empty vector is quiet."""
    if not isinstance(body, dict) or body.get("status") != "success":
        return "prometheus_unreadable"
    data = body.get("data")
    if not isinstance(data, dict) or data.get("resultType") != "vector":
        return "prometheus_unreadable"
    result = data.get("result")
    if not isinstance(result, list):
        return "prometheus_unreadable"
    return "alert_firing" if result else "quiet"


def _window_end(recorded_at: object, window_seconds: int) -> datetime | None:
    if not isinstance(recorded_at, datetime) or recorded_at.tzinfo is None:
        return None
    return recorded_at + timedelta(seconds=window_seconds)


def check_markers(config: ObserverConfig, *, now: datetime, query: Callable[[str, float], object] = prometheus_instant_query,
                  store=marker_store) -> dict[int, str]:
    """Run one soak pass. Returns each marker it settled or recorded -> the result.

    `now` is passed in, so a test owns the clock. Nothing here raises for one marker's
    trouble: a failure on one marker leaves it unverified and the pass goes on.
    """
    settings = config.settings
    window = settings.soak_window_seconds
    label = settings.alerts.service_label
    outcomes: dict[int, str] = {}
    for marker in store.markers_to_soak():
        try:
            end = _window_end(marker["recorded_at"], window)
            if end is None or now < end:
                continue
            try:
                service = config.service(marker["service"])
            except LookupError:
                continue  # no longer a listed service: invisible, and never made good
            promql = firing_alerts_query(label, service.alert_label_value, window)
            if promql is None:
                continue
            try:
                body = query(promql, end.timestamp())
            except Exception:  # noqa: BLE001 - any failure to ask is "unknown", never "quiet"
                result = "prometheus_unreachable"
            else:
                result = _classify(body)
            if result == "quiet":
                store.soak_mark_good(marker["id"])
            else:
                store.soak_record_unverified(marker["id"], result)
            outcomes[marker["id"]] = result
        except Exception as exc:  # noqa: BLE001 - one marker's trouble leaves it unverified
            print(f"[soak] marker {marker.get('id')} could not be checked, left as it was: {type(exc).__name__}")
    return outcomes


def check_active_config() -> dict[int, str]:
    """One pass against the loaded configuration and the real clock."""
    return check_markers(observer_config.active(), now=datetime.now(timezone.utc))
