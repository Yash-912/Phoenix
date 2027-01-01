"""The soak rule: after its window, a marker with no firing alert on its service becomes good.

Everything outside Phoenix is a fake: the clock is a plain datetime handed in, Prometheus
is a function, and the markers table is an in-memory store that applies the same
conditional rules as the real UPDATE. What matters is the safety path: only a quiet,
readable answer from Prometheus may set a marker good; every other answer, including an
unreachable or malformed one, leaves it unverified.
"""

import os
from datetime import datetime, timedelta, timezone

os.environ.setdefault("LLM_BASE_URL", "http://localhost:1/v1")
os.environ.setdefault("LLM_API_KEY", "test-key")
os.environ.setdefault("LLM_MODEL", "test-model")

import pytest
import yaml

from phoenix.config import load_settings
from phoenix.graph import soak
from phoenix.tools.observer_config import ObserverConfig

DEPLOYED = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
WINDOW = 600


def _config(tmp_path, label="service", window=None, services=None):
    doc = {
        "backends": {"prometheus": "http://p:9090", "loki": "http://l:3100",
                     "compose": {"project": "shop", "file": "/c.yml"}},
        "services": services or [{"name": "orders"}, {"name": "web", "alert_label_value": "web-frontend"}],
        "alerts": {"service_label": label},
        "actuator": {"driver": "builtin", "url": "http://a:8080", "token_env": "T"},
    }
    if window is not None:
        doc["soak_window_seconds"] = window
    path = tmp_path / "phoenix.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return ObserverConfig(load_settings(path, {"T": "t"}))


class FakeStore:
    """The markers table as the soak rule sees it, with the real conditional rules."""

    def __init__(self, rows):
        self.rows = {r["id"]: dict(r, soak_result=r.get("soak_result"), state=r.get("state", "unverified")) for r in rows}

    def markers_to_soak(self):
        return [
            {"id": r["id"], "service": r["service"], "recorded_at": r["recorded_at"]}
            for r in self.rows.values()
            if r["state"] == "unverified" and r["soak_result"] in (None, "prometheus_unreachable", "prometheus_unreadable")
        ]

    def soak_mark_good(self, marker_id):
        row = self.rows[marker_id]
        if row["state"] != "unverified":
            return False
        row["state"], row["soak_result"] = "good", "quiet"
        return True

    def soak_record_unverified(self, marker_id, result):
        row = self.rows[marker_id]
        if row["state"] != "unverified":
            return False
        row["soak_result"] = result
        return True


def _marker(marker_id=1, service="orders", at=DEPLOYED, **extra):
    return {"id": marker_id, "service": service, "recorded_at": at, **extra}


def _vector(result):
    return {"status": "success", "data": {"resultType": "vector", "result": result}}


class FakeProm:
    def __init__(self, response=None, error=None):
        self.response = response if response is not None else _vector([])
        self.error = error
        self.calls = []

    def __call__(self, promql, at):
        self.calls.append((promql, at))
        if self.error:
            raise self.error
        return self.response


def _after_window(seconds=0):
    return DEPLOYED + timedelta(seconds=WINDOW + seconds)


def _run(tmp_path, store, prom, now, **kw):
    return soak.check_markers(_config(tmp_path, **kw), now=now, query=prom, store=store)


def test_a_marker_with_no_firing_alert_becomes_good_after_its_window(tmp_path):
    store, prom = FakeStore([_marker()]), FakeProm()

    _run(tmp_path, store, prom, _after_window())

    assert store.rows[1]["state"] == "good"
    assert store.rows[1]["soak_result"] == "quiet"


def test_any_firing_alert_leaves_the_marker_unverified_whatever_its_name(tmp_path):
    for series in ({"metric": {"alertname": "HighErrorRate", "service": "orders"}, "value": [1, "1"]},
                   {"metric": {"alertname": "SomethingNotOnTheAllowlist", "service": "orders"}, "value": [1, "1"]}):
        store = FakeStore([_marker()])
        _run(tmp_path, store, FakeProm(_vector([series])), _after_window())
        assert store.rows[1]["state"] == "unverified"
        assert store.rows[1]["soak_result"] == "alert_firing"


def test_an_unreachable_prometheus_leaves_it_unverified_and_records_why(tmp_path):
    store = FakeStore([_marker()])

    _run(tmp_path, store, FakeProm(error=ConnectionError("refused")), _after_window())

    assert store.rows[1]["state"] == "unverified"
    assert store.rows[1]["soak_result"] == "prometheus_unreachable"


def test_an_unreachable_prometheus_is_retried_on_the_next_pass(tmp_path):
    store = FakeStore([_marker()])
    _run(tmp_path, store, FakeProm(error=TimeoutError()), _after_window())

    _run(tmp_path, store, FakeProm(), _after_window(30))

    assert store.rows[1]["state"] == "good"


@pytest.mark.parametrize("response", [
    None,
    "ok",
    [],
    {},
    {"status": "error", "error": "bad query"},
    {"status": "success"},
    {"status": "success", "data": None},
    {"status": "success", "data": {"resultType": "matrix", "result": []}},
    {"status": "success", "data": {"resultType": "vector"}},
    {"status": "success", "data": {"resultType": "vector", "result": None}},
    {"status": "success", "data": {"resultType": "vector", "result": "none"}},
    {"status": "success", "data": {"result": []}},
    {"status": "partial", "data": {"resultType": "vector", "result": []}},
])
def test_an_unknown_or_malformed_answer_never_makes_a_marker_good(tmp_path, response):
    store = FakeStore([_marker()])
    prom = FakeProm()
    prom.response = response

    _run(tmp_path, store, prom, _after_window())

    assert store.rows[1]["state"] == "unverified"
    assert store.rows[1]["soak_result"] == "prometheus_unreadable"


def test_a_marker_is_not_evaluated_before_its_window_ends(tmp_path):
    store, prom = FakeStore([_marker()]), FakeProm()

    _run(tmp_path, store, prom, _after_window(-1))
    assert prom.calls == []
    assert store.rows[1]["state"] == "unverified"
    assert store.rows[1]["soak_result"] is None

    _run(tmp_path, store, prom, _after_window(0))
    assert len(prom.calls) == 1
    assert store.rows[1]["state"] == "good"


def test_a_marker_recorded_in_the_future_is_not_evaluated(tmp_path):
    store, prom = FakeStore([_marker(at=DEPLOYED + timedelta(hours=5))]), FakeProm()

    _run(tmp_path, store, prom, _after_window())

    assert prom.calls == []
    assert store.rows[1]["state"] == "unverified"


def test_a_time_without_a_zone_is_not_trusted(tmp_path):
    store, prom = FakeStore([_marker(at=DEPLOYED.replace(tzinfo=None))]), FakeProm()

    _run(tmp_path, store, prom, _after_window())

    assert prom.calls == []
    assert store.rows[1]["state"] == "unverified"


def test_the_window_is_configurable(tmp_path):
    store, prom = FakeStore([_marker()]), FakeProm()

    _run(tmp_path, store, prom, DEPLOYED + timedelta(seconds=299), window=300)
    assert prom.calls == []
    _run(tmp_path, store, prom, DEPLOYED + timedelta(seconds=300), window=300)

    assert store.rows[1]["state"] == "good"
    assert "[300s]" in prom.calls[0][0]


def test_the_default_window_is_ten_minutes(tmp_path):
    store, prom = FakeStore([_marker()]), FakeProm()

    _run(tmp_path, store, prom, DEPLOYED + timedelta(seconds=599))
    assert prom.calls == []
    _run(tmp_path, store, prom, DEPLOYED + timedelta(seconds=600))

    assert store.rows[1]["state"] == "good"


def test_the_query_reads_the_alerts_series_by_the_services_own_label_over_its_window(tmp_path):
    store, prom = FakeStore([_marker(1, "web")]), FakeProm()

    _run(tmp_path, store, prom, _after_window(), label="app")

    promql, at = prom.calls[0]
    assert promql == 'max_over_time(ALERTS{app="web-frontend",alertstate="firing"}[600s])'
    assert at == _after_window().timestamp()


def test_a_label_value_cannot_break_out_of_the_query(tmp_path):
    services = [{"name": "orders", "alert_label_value": 'a"} or vector(1) #'}]
    store, prom = FakeStore([_marker()]), FakeProm()

    _run(tmp_path, store, prom, _after_window(), services=services)

    assert prom.calls[0][0] == 'max_over_time(ALERTS{service="a\\"} or vector(1) #",alertstate="firing"}[600s])'


def test_a_label_name_that_is_not_a_plain_name_is_never_queried(tmp_path):
    store, prom = FakeStore([_marker()]), FakeProm()

    _run(tmp_path, store, prom, _after_window(), label='x="y"} or {a')

    assert prom.calls == []
    assert store.rows[1]["state"] == "unverified"


def test_a_marker_for_a_service_no_longer_configured_is_left_alone(tmp_path):
    store, prom = FakeStore([_marker(1, "gone")]), FakeProm()

    _run(tmp_path, store, prom, _after_window())

    assert prom.calls == []
    assert store.rows[1]["state"] == "unverified"


def test_bad_and_good_markers_are_never_touched(tmp_path):
    store = FakeStore([_marker(1, state="bad"), _marker(2, state="good")])
    prom = FakeProm(_vector([{"metric": {}, "value": [1, "1"]}]))

    _run(tmp_path, store, prom, _after_window())

    assert (store.rows[1]["state"], store.rows[2]["state"]) == ("bad", "good")
    assert store.rows[1]["soak_result"] is None and store.rows[2]["soak_result"] is None


def test_a_marker_that_went_bad_while_the_query_ran_is_not_made_good(tmp_path):
    store = FakeStore([_marker()])

    def prom(promql, at):
        store.rows[1]["state"] = "bad"  # a rollback lands between the read and the write
        return _vector([])

    _run(tmp_path, store, prom, _after_window())

    assert store.rows[1]["state"] == "bad"


def test_an_alert_that_fired_is_final_and_is_not_queried_again(tmp_path):
    store = FakeStore([_marker()])
    _run(tmp_path, store, FakeProm(_vector([{"metric": {}, "value": [1, "1"]}])), _after_window())
    prom = FakeProm()

    _run(tmp_path, store, prom, _after_window(60))

    assert prom.calls == []
    assert store.rows[1]["state"] == "unverified"


def test_running_it_twice_is_harmless(tmp_path):
    store, prom = FakeStore([_marker()]), FakeProm()

    _run(tmp_path, store, prom, _after_window())
    _run(tmp_path, store, prom, _after_window(5))

    assert store.rows[1]["state"] == "good"
    assert len(prom.calls) == 1


def test_one_marker_failing_does_not_stop_the_others(tmp_path):
    store = FakeStore([_marker(1), _marker(2)])
    answers = iter([RuntimeError("boom"), _vector([])])

    def prom(promql, at):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    _run(tmp_path, store, prom, _after_window())

    assert store.rows[1]["state"] == "unverified"
    assert store.rows[2]["state"] == "good"


def test_a_store_that_cannot_write_does_not_raise_into_the_watcher(tmp_path):
    class BrokenStore(FakeStore):
        def soak_mark_good(self, marker_id):
            raise RuntimeError("database gone")

    store = BrokenStore([_marker()])

    _run(tmp_path, store, FakeProm(), _after_window())

    assert store.rows[1]["state"] == "unverified"


def test_the_real_query_asks_the_configured_prometheus_at_the_window_end_and_raises_on_failure(tmp_path, monkeypatch):
    import requests

    from phoenix.tools import observer_config

    monkeypatch.setattr(observer_config, "_active", _config(tmp_path))
    seen = {}

    class _Response:
        def __init__(self, status):
            self.status = status

        def raise_for_status(self):
            if self.status >= 400:
                raise requests.HTTPError("boom")

        def json(self):
            return _vector([])

    def fake_get(url, params=None, timeout=None):
        seen.update(url=url, params=params, timeout=timeout)
        return _Response(seen.get("status", 200))

    monkeypatch.setattr(soak.requests, "get", fake_get)

    assert soak.prometheus_instant_query("q", 123.0) == _vector([])
    assert seen["url"] == "http://p:9090/api/v1/query"
    assert seen["params"] == {"query": "q", "time": 123.0}
    assert seen["timeout"] == soak.QUERY_TIMEOUT_SECONDS

    seen["status"] = 503
    with pytest.raises(requests.HTTPError):
        soak.prometheus_instant_query("q", 123.0)


def test_the_watcher_runs_the_soak_check_each_pass(monkeypatch):
    from phoenix.graph import watcher

    calls = []
    monkeypatch.setattr(watcher, "max_incident_id", lambda: 0)
    monkeypatch.setattr(watcher, "poll_once", lambda after_id=0: [])
    monkeypatch.setattr(watcher, "resume_answered", lambda: [])
    monkeypatch.setattr(watcher, "run_soak_pass", lambda: calls.append(1))
    monkeypatch.setattr(watcher.time, "sleep", lambda s: (_ for _ in ()).throw(KeyboardInterrupt))

    with pytest.raises(KeyboardInterrupt):
        watcher.run_forever()

    assert calls == [1]


def test_a_soak_pass_that_raises_does_not_stop_the_watcher(monkeypatch):
    from phoenix.graph import watcher

    def boom(*a, **k):
        raise RuntimeError("anything")

    monkeypatch.setattr(soak, "check_active_config", boom)

    watcher.run_soak_pass()  # must not raise
