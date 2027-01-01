"""Carrying out a deployment rollback: every gate, in order, against fakes.

Fakes: the marker store (an in-memory history and a call log), the Docker read-only view
(a container whose image a test controls), the actuator driver (records what it is asked
and can flip the container's image), the audit store and a fake clock. Nothing here touches
a database, Docker or the network.
"""

from types import SimpleNamespace

import pytest

from phoenix import actuator
from phoenix.graph import deployment_rollback, marker_store

SERVICE = "orders"
V1, V2, V3 = "shop/orders:v1", "shop/orders:v2", "shop/orders:v3"


def _marker(marker_id, image, state="unverified", rolled_back_from=None):
    return {"id": marker_id, "service": SERVICE, "timestamp": f"2026-12-31T10:{marker_id:02d}:00+00:00",
            "image_tag": image, "git_commit": "abc", "config": {}, "state": state,
            "previous_marker": None, "rolled_back_from": rolled_back_from}


class World:
    """One container, one marker history, and a log of every side effect in order."""

    def __init__(self, monkeypatch, *, history=None, running=V3, flips_to=V2, flip_after_reads=0):
        self.log = []
        self.history = history if history is not None else [_marker(1, V1, "good"), _marker(2, V2, "good"), _marker(3, V3)]
        self.running = running
        self.flips_to = flips_to
        self.flip_after_reads = flip_after_reads
        self.redeployed = False
        self.reads_after_redeploy = 0
        self.read_error_until = 0
        self.now = 0.0
        self.sleeps = []
        self.mark_bad_result = True
        self.mark_bad_error = None
        self.rollback_marker_error = None
        self.driver_error = None
        self.driver_result = {"ok": True}
        self.audit_fail = False
        self.audit_rows = []

        monkeypatch.setattr(marker_store, "recent_markers", lambda service, limit=10: list(reversed(self.history)))
        monkeypatch.setattr(marker_store, "mark_bad", self._mark_bad)
        monkeypatch.setattr(marker_store, "record_rollback_marker", self._record)
        monkeypatch.setattr(deployment_rollback, "get_container_state", self._state)
        monkeypatch.setattr(deployment_rollback, "_clock", lambda: self.now)
        monkeypatch.setattr(deployment_rollback, "_sleep", self._sleep)
        world = self

        class Driver:
            def restart(self, service):
                raise AssertionError("a rollback never restarts")

            def redeploy(self, service, marker_id):
                world.log.append(("redeploy", service, marker_id))
                if world.driver_error:
                    raise world.driver_error
                world.redeployed = True
                return world.driver_result

            def set_config(self, *a):
                raise AssertionError("a deployment rollback never sets config")

            def keep(self, *a):
                raise AssertionError("a deployment rollback never keeps")

        class Audit:
            def append(self, incident_id, event_type, detail):
                if world.audit_fail:
                    raise OSError("audit store down")
                world.audit_rows.append((incident_id, event_type, detail))

            def unfinished_actions(self):
                return []

        services = [SimpleNamespace(name=SERVICE, restart=True, config_keys=())]
        monkeypatch.setattr(actuator, "_active", actuator.Actuator(Driver(), Audit(), services))

    def _mark_bad(self, marker_id):
        self.log.append(("mark_bad", marker_id))
        if self.mark_bad_error:
            raise self.mark_bad_error
        return self.mark_bad_result

    def _record(self, service, target_id, from_id):
        self.log.append(("record_rollback_marker", service, target_id, from_id))
        if self.rollback_marker_error:
            raise self.rollback_marker_error
        return 20

    def _sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def _state(self, service):
        self.log.append(("read", service))
        if self.redeployed:
            self.reads_after_redeploy += 1
            if self.reads_after_redeploy <= self.read_error_until:
                return {"status": "error", "error": "proxy unreachable"}
            if self.reads_after_redeploy > self.flip_after_reads and self.flips_to is not None:
                self.running = self.flips_to
        if self.running is None:
            return {"status": "error", "error": "proxy unreachable"}
        return {"Config": {"Image": self.running}}

    def calls(self, name):
        return [entry for entry in self.log if entry[0] == name]


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


def _run(**overrides):
    args = {"service": SERVICE, "target_marker_id": "2", "from_marker_id": "3", "incident_id": 9}
    args.update(overrides)
    return deployment_rollback.rollback_deployment(**args)


# --- the path that works --------------------------------------------------------------------


def test_it_redeploys_by_marker_id_then_rereads_the_running_image_and_reports_it(world):
    result = _run()

    assert result["status"] == "ok"
    assert result["action"] == "rollback_deployment"
    assert result["to_version"] == V2  # the image actually observed, which the verifier then expects
    assert result["rolled_back_from"] == 3
    assert result["to_marker"] == 2
    assert result["rollback_marker_id"] == 20
    assert world.calls("redeploy") == [("redeploy", SERVICE, "2")]  # the marker id, as text, and nothing else


def test_the_order_is_read_then_mark_bad_then_redeploy_then_read_then_record(world):
    _run()

    names = [entry[0] for entry in world.log]
    assert names == ["read", "mark_bad", "redeploy", "read", "record_rollback_marker"]
    assert world.calls("mark_bad") == [("mark_bad", 3)]
    assert world.calls("record_rollback_marker") == [("record_rollback_marker", SERVICE, 2, 3)]


def test_the_actuator_audits_the_redeploy_with_the_marker_id(world):
    _run()

    assert [row[1] for row in world.audit_rows] == ["actuator_action_started", "actuator_action_finished"]
    assert world.audit_rows[0][0] == 9
    assert world.audit_rows[0][2]["operation"] == "redeploy"
    assert world.audit_rows[0][2]["marker_id"] == "2"


def test_a_slow_redeploy_is_waited_for_within_the_timeout(monkeypatch):
    world = World(monkeypatch, flip_after_reads=3)

    result = _run()

    assert result["status"] == "ok"
    assert len(world.sleeps) == 3


def test_an_unreadable_reading_after_the_redeploy_is_retried_within_the_timeout(monkeypatch):
    world = World(monkeypatch)
    world.read_error_until = 2

    assert _run()["status"] == "ok"


def test_the_retained_tag_counts_as_the_restored_image(monkeypatch):
    World(monkeypatch, flips_to="phoenix-keep/orders:2")

    assert _run()["status"] == "ok"


# --- a mismatch, and every uncertain path, ends in an error the run escalates on --------------


def test_an_image_that_never_changes_within_the_timeout_is_an_error_and_no_rollback_marker(world):
    world.flips_to = None

    result = _run()

    assert result["status"] == "error"
    assert "still" in result["error"] or "within" in result["error"]
    assert V3 in result["error"]
    assert world.calls("redeploy") == [("redeploy", SERVICE, "2")]  # once: never retried
    assert world.calls("record_rollback_marker") == []
    assert sum(world.sleeps) >= deployment_rollback.VERIFY_TIMEOUT_SECONDS
    assert len(world.sleeps) < 1000


def test_a_different_image_than_the_restored_one_is_a_mismatch(world):
    world.flips_to = "shop/orders:surprise"

    result = _run()

    assert result["status"] == "error"
    assert "shop/orders:surprise" in result["error"]
    assert world.calls("record_rollback_marker") == []


def test_a_running_image_that_can_never_be_read_again_is_an_error(world):
    world.read_error_until = 10_000

    result = _run()

    assert result["status"] == "error"
    assert world.calls("record_rollback_marker") == []


def test_the_driver_reporting_success_is_not_proof(world):
    world.driver_result = {"ok": True, "image": V2}  # says so, but the container still runs v3
    world.flips_to = None

    assert _run()["status"] == "error"


def test_a_driver_that_raises_is_an_error_with_no_verification_wait_and_no_rollback_marker(world):
    world.driver_error = RuntimeError("compose failed")

    result = _run()

    assert result["status"] == "error"
    assert "compose failed" in result["error"]
    assert world.sleeps == []
    assert world.calls("record_rollback_marker") == []
    assert len(world.calls("redeploy")) == 1


def test_a_driver_reply_of_failure_is_an_error(world):
    world.driver_result = {"ok": False, "error": "image not found locally"}

    result = _run()

    assert result["status"] == "error"
    assert "image not found locally" in result["error"]


def test_when_the_audit_cannot_be_written_the_driver_is_never_called(world):
    world.audit_fail = True

    result = _run()

    assert result["status"] == "error"
    assert world.calls("redeploy") == []


def test_an_actuator_that_is_not_configured_does_nothing_at_all(monkeypatch):
    world = World(monkeypatch)
    monkeypatch.setattr(actuator, "_active", None)

    result = _run()

    assert result["status"] == "error"
    assert world.calls("mark_bad") == [] and world.calls("redeploy") == []


def test_the_marker_is_not_marked_bad_and_nothing_is_deployed_when_the_running_image_differs(world):
    world.running = "shop/orders:hotfix"

    result = _run()

    assert result["status"] == "error"
    assert "hotfix" in result["error"]
    assert world.calls("mark_bad") == [] and world.calls("redeploy") == []


def test_an_unreadable_running_image_before_acting_is_an_error_with_no_action(world):
    world.running = None

    result = _run()

    assert result["status"] == "error"
    assert world.calls("mark_bad") == [] and world.calls("redeploy") == []


def test_a_history_that_moved_since_the_plan_is_not_acted_on(world):
    world.history.append(_marker(4, V3))  # a newer deploy of the same image was recorded meanwhile

    result = _run()  # the plan said: from 3, to 2

    assert result["status"] == "error"
    assert world.calls("mark_bad") == [] and world.calls("redeploy") == []


def test_a_target_that_is_no_longer_good_is_not_acted_on(world):
    world.history[1]["state"] = "bad"

    result = _run()

    assert result["status"] == "error"
    assert world.calls("redeploy") == []


def test_a_store_that_cannot_mark_the_marker_bad_stops_before_any_action(world):
    world.mark_bad_error = marker_store.MarkerStoreError("database down")

    result = _run()

    assert result["status"] == "error"
    assert world.calls("redeploy") == []


def test_a_marker_that_could_not_be_marked_bad_because_it_does_not_exist_stops_before_any_action(world):
    world.mark_bad_result = False

    assert _run()["status"] == "error"
    assert world.calls("redeploy") == []


def test_a_rollback_that_worked_but_could_not_be_recorded_is_an_error_that_says_so(world):
    world.rollback_marker_error = marker_store.MarkerStoreError("database down")

    result = _run()

    assert result["status"] == "error"
    assert "rolled back" in result["error"] and "not recorded" in result["error"]
    assert world.calls("mark_bad") == [("mark_bad", 3)]


def test_a_failed_redeploy_leaves_the_suspect_marker_bad_so_it_is_never_a_target(world):
    world.driver_error = RuntimeError("compose failed")

    _run()

    assert world.calls("mark_bad") == [("mark_bad", 3)]


# --- what may reach it ------------------------------------------------------------------------


@pytest.mark.parametrize("target, origin", [("latest", "3"), ("2", "v3"), ("", "3"), ("2.0", "3"), ("-2", "3"),
                                            ("2; rm -rf /", "3"), (2, "3"), ("2", None), ("0", "3"), ("3", "3")])
def test_ids_that_are_not_two_different_positive_whole_numbers_are_refused_before_anything_happens(world, target, origin):
    result = _run(target_marker_id=target, from_marker_id=origin)

    assert result["status"] == "error"
    assert world.log == []


def test_a_rollback_without_an_incident_is_refused(world):
    assert _run(incident_id=None)["status"] == "error"
    assert world.log == []


def test_an_unlisted_service_is_refused_by_the_actuator_not_the_model(monkeypatch):
    world = World(monkeypatch)
    world.history = [dict(m, service="ghost") for m in world.history]

    result = _run(service="ghost")

    assert result["status"] == "error"
    assert world.calls("redeploy") == []


def test_the_function_takes_no_image_or_version_parameter():
    import inspect

    assert list(inspect.signature(deployment_rollback.rollback_deployment).parameters) == [
        "service", "target_marker_id", "from_marker_id", "incident_id"]
