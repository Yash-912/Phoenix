"""Carrying out a config rollback: every gate, in order, against fakes.

Fakes: the marker store (an in-memory history and a call log), the service's own /health
report (the only place the running value can be read: the read-only Docker view drops the
container's environment values), the actuator driver, the audit store and a fake clock.
Nothing here touches a database, Docker or the network.
"""

from types import SimpleNamespace

import pytest

from phoenix import actuator
from phoenix.graph import config_rollback, marker_store
from phoenix.tools.observer_fakes import observe

SERVICE = "billing"
KEY = "POOL_SIZE"
GOOD, BAD = "10", "1"


def _marker(marker_id, config, state="unverified", rolled_back_from=None):
    return {"id": marker_id, "service": SERVICE, "timestamp": f"2026-12-31T10:{marker_id:02d}:00+00:00",
            "image_tag": "shop/billing:v1", "git_commit": "abc", "config": config, "state": state,
            "previous_marker": None, "rolled_back_from": rolled_back_from}


class World:
    def __init__(self, monkeypatch, tmp_path, *, history=None, running=BAD, applies_as=GOOD,
                 applies_after_reads=0, keys=(KEY,)):
        observe(monkeypatch, tmp_path, [{"name": SERVICE, "config_keys": list(keys)}])
        self.log = []
        self.history = history if history is not None else [_marker(1, {KEY: GOOD}, "good"), _marker(2, {KEY: BAD})]
        self.running = running
        self.applies_as = applies_as
        self.applies_after_reads = applies_after_reads
        self.set_done = False
        self.reads_after_set = 0
        self.health_mode = "ok"  # ok | down | no_field
        self.now = 0.0
        self.sleeps = []
        self.mark_bad_result = True
        self.mark_bad_error = None
        self.rollback_marker_error = None
        self.driver_error = None
        self.driver_result = {"ok": True}
        self.audit_fail = False
        self.audit_rows = []
        self.keys = keys

        monkeypatch.setattr(marker_store, "recent_markers", lambda service, limit=10: list(reversed(self.history)))
        monkeypatch.setattr(marker_store, "mark_bad", self._mark_bad)
        monkeypatch.setattr(marker_store, "record_config_rollback_marker", self._record)
        monkeypatch.setattr(config_rollback, "inspect_health", self._health)
        monkeypatch.setattr(config_rollback, "_clock", lambda: self.now)
        monkeypatch.setattr(config_rollback, "_sleep", self._sleep)
        world = self

        class Driver:
            def restart(self, service):
                raise AssertionError("a config rollback never restarts")

            def redeploy(self, *a):
                raise AssertionError("a config rollback never redeploys")

            def set_config(self, service, key, value):
                world.log.append(("set_config", service, key, value))
                if world.driver_error:
                    raise world.driver_error
                world.set_done = True
                return world.driver_result

            def keep(self, *a):
                raise AssertionError("a config rollback never keeps")

        class Audit:
            def append(self, incident_id, event_type, detail):
                if world.audit_fail:
                    raise OSError("audit store down")
                world.audit_rows.append((incident_id, event_type, detail))

            def unfinished_actions(self):
                return []

        services = [SimpleNamespace(name=SERVICE, restart=True, config_keys=tuple(keys))]
        monkeypatch.setattr(actuator, "_active", actuator.Actuator(Driver(), Audit(), services))

    def _mark_bad(self, marker_id):
        self.log.append(("mark_bad", marker_id))
        if self.mark_bad_error:
            raise self.mark_bad_error
        return self.mark_bad_result

    def _record(self, service, key, target_id, from_id):
        self.log.append(("record_config_rollback_marker", service, key, target_id, from_id))
        if self.rollback_marker_error:
            raise self.rollback_marker_error
        return 20

    def _sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def _health(self, service):
        self.log.append(("health", service))
        if self.set_done:
            self.reads_after_set += 1
            if self.reads_after_set > self.applies_after_reads and self.applies_as is not None:
                self.running = self.applies_as
        if self.health_mode == "down":
            return {"container": {"status": "running"}, "app": {"status": "error", "error": "timeout"}}
        if self.health_mode == "no_field":
            return {"container": {"status": "running"}, "app": {"status": "ok"}}
        return {"container": {"status": "running"}, "app": {"status": "ok", KEY.lower(): self.running}}

    def calls(self, name):
        return [entry for entry in self.log if entry[0] == name]


@pytest.fixture
def world(monkeypatch, tmp_path):
    return World(monkeypatch, tmp_path)


def _run(**overrides):
    args = {"service": SERVICE, "key": KEY, "target_marker_id": "1", "from_marker_id": "2", "incident_id": 7}
    args.update(overrides)
    return config_rollback.rollback_config(**args)


def _nothing_was_done(world):
    assert world.calls("mark_bad") == []
    assert world.calls("set_config") == []
    assert world.calls("record_config_rollback_marker") == []


def test_the_happy_path_orders_mark_bad_then_one_set_config_then_reads_then_the_marker(world):
    result = _run()

    assert result["status"] == "ok"
    assert (result["service"], result["key"], result["rolled_back_from"], result["to_marker"]) == (SERVICE, KEY, 2, 1)
    assert result["to_value"] == GOOD
    assert result["rollback_marker_id"] == 20
    names = [entry[0] for entry in world.log]
    assert names.index("mark_bad") < names.index("set_config") < names.index("record_config_rollback_marker")
    assert world.calls("set_config") == [("set_config", SERVICE, KEY, GOOD)]
    assert world.calls("mark_bad") == [("mark_bad", 2)]
    assert world.calls("record_config_rollback_marker") == [("record_config_rollback_marker", SERVICE, KEY, 1, 2)]
    # the reads after set_config came before the marker was recorded
    assert names.index("record_config_rollback_marker") > max(i for i, n in enumerate(names) if n == "health")


def test_the_value_comes_from_the_snapshot_and_the_audit_rows_never_hold_it(world):
    _run()

    rows = [row for row in world.audit_rows]
    assert {event for _, event, _ in rows} >= {"actuator_action_started", "actuator_action_finished"}
    assert all(GOOD not in repr(detail) for _, _, detail in rows)
    assert all(detail.get("key") in (KEY, None) for _, _, detail in rows)


def test_it_waits_for_the_service_to_report_the_restored_value(monkeypatch, tmp_path):
    world = World(monkeypatch, tmp_path, applies_after_reads=3)

    result = _run()

    assert result["status"] == "ok" and result["to_value"] == GOOD
    assert world.sleeps  # it waited, with the fake clock, rather than trusting the driver's reply


def test_a_value_that_never_appears_is_an_error_and_records_no_marker(monkeypatch, tmp_path):
    world = World(monkeypatch, tmp_path, applies_as=None)

    result = _run()

    assert result["status"] == "error" and "within" in result["error"]
    assert len(world.calls("set_config")) == 1
    assert world.calls("record_config_rollback_marker") == []
    assert world.now >= config_rollback.VERIFY_TIMEOUT_SECONDS


@pytest.mark.parametrize("mode", ["down", "no_field"])
def test_a_service_that_cannot_confirm_the_value_is_an_error(monkeypatch, tmp_path, mode):
    world = World(monkeypatch, tmp_path)
    world.health_mode = mode

    result = _run()

    assert result["status"] == "error" and "could not be read" in result["error"]
    assert world.calls("record_config_rollback_marker") == []


def test_the_running_value_is_read_from_the_health_report_not_the_container_environment(world, monkeypatch):
    """get_container_state keeps only variable names; the rollback never asks it for a value."""
    monkeypatch.setattr(config_rollback, "get_container_state", lambda *a: pytest.fail("the environment is not read"),
                        raising=False)

    assert _run()["status"] == "ok"


@pytest.mark.parametrize("target, origin", [("x", "2"), ("1", "1"), ("0", "2"), ("-1", "2"), ("1", ""), (1, "2"), (None, "2"), ("01", "2")])
def test_ids_that_are_not_two_different_positive_whole_numbers_run_nothing(world, target, origin):
    assert _run(target_marker_id=target, from_marker_id=origin)["status"] == "error"
    _nothing_was_done(world)


@pytest.mark.parametrize("incident", [None, True, "7"])
def test_a_rollback_without_its_incident_runs_nothing(world, incident):
    assert _run(incident_id=incident)["status"] == "error"
    _nothing_was_done(world)


def test_a_plan_the_history_has_moved_away_from_runs_nothing(world):
    world.history.append(_marker(3, {KEY: "2"}))  # a newer deploy arrived while the run waited

    result = _run()

    assert result["status"] == "error" and "nothing was done" in result["error"]
    _nothing_was_done(world)


def test_a_key_that_is_not_listed_is_refused_and_nothing_runs(world):
    world.history = [_marker(1, {KEY: GOOD, "DB_PASSWORD": "hunter2"}, "good"), _marker(2, {KEY: BAD})]

    result = _run(key="DB_PASSWORD")

    assert result["status"] == "error" and result["refusal"] == "key_not_listed"
    assert "hunter2" not in repr(result)
    _nothing_was_done(world)


@pytest.mark.parametrize("key", ["POOL_SIZE; rm -rf /", "pool_size", "", "A=B", "$(id)", None])
def test_hostile_or_malformed_keys_reach_nothing(world, key):
    assert _run(key=key)["status"] == "error"
    _nothing_was_done(world)


def test_no_good_snapshot_is_a_refusal_and_nothing_runs(monkeypatch, tmp_path):
    world = World(monkeypatch, tmp_path, history=[_marker(1, {KEY: GOOD}), _marker(2, {KEY: BAD})])

    result = _run()

    assert result["status"] == "error" and result["refusal"] == "no_target"
    _nothing_was_done(world)


def test_a_service_already_reporting_the_snapshot_value_runs_nothing(monkeypatch, tmp_path):
    world = World(monkeypatch, tmp_path, running=GOOD)

    assert _run()["refusal"] == "already_at_target"
    _nothing_was_done(world)


def test_an_actuator_that_is_not_configured_runs_nothing(world, monkeypatch):
    monkeypatch.setattr(actuator, "_active", None)

    assert _run()["status"] == "error"
    _nothing_was_done(world)


def test_a_marker_that_cannot_be_made_bad_stops_the_rollback(world):
    world.mark_bad_error = marker_store.MarkerStoreError("db down")

    assert "could not be marked bad" in _run()["error"]
    assert world.calls("set_config") == []


def test_a_marker_that_does_not_exist_stops_the_rollback(world):
    world.mark_bad_result = False

    assert _run()["status"] == "error"
    assert world.calls("set_config") == []


def test_the_suspect_is_marked_bad_even_if_the_set_config_then_fails(world):
    world.driver_error = RuntimeError("compose failed")

    result = _run()

    assert result["status"] == "error" and "compose failed" in result["error"]
    assert world.calls("mark_bad") == [("mark_bad", 2)]
    assert len(world.calls("set_config")) == 1  # never retried
    assert world.calls("record_config_rollback_marker") == []


def test_a_driver_that_refuses_set_config_is_an_error_not_a_retry(world):
    world.driver_error = actuator.DriverUnavailable("the webhook driver does not carry out set_config")

    result = _run()

    assert result["status"] == "error"
    assert len(world.calls("set_config")) == 1


def test_a_driver_reporting_not_ok_is_an_error(world):
    world.driver_result = {"ok": False, "error": "no such service"}

    assert _run()["status"] == "error"
    assert world.calls("record_config_rollback_marker") == []


def test_an_audit_store_that_cannot_be_written_means_the_driver_was_never_called(world):
    world.audit_fail = True

    assert _run()["status"] == "error"
    assert world.calls("set_config") == []


def test_a_rollback_marker_that_cannot_be_recorded_says_the_rollback_happened(world):
    world.rollback_marker_error = marker_store.MarkerStoreError("db down")

    result = _run()

    assert result["status"] == "error" and "was not recorded" in result["error"] and "restored" in result["error"]
    assert len(world.calls("set_config")) == 1
