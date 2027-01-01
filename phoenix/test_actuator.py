"""The Actuator: the only write path to the user's containers.

Offline. The driver, the audit store and the state reader are fakes, so what is
asserted is observable behaviour: which calls the driver received, which audit
rows exist and in what order, and what the caller is told.
"""

import copy
from datetime import datetime, timezone

import pytest
import yaml

from phoenix import actuator as actuator_module
from phoenix.actuator import (
    Actuator,
    DriverUnavailable,
    NotConfiguredError,
    UnknownDriverError,
    build_actuator,
)
from phoenix.config import load_settings

ENV = {"PHOENIX_ACTUATOR_TOKEN": "tok", "PHOENIX_ACTUATOR_SECRET": "sec", "LLM_API_KEY": "k"}

DOC = {
    "backends": {"prometheus": "http://p:9090", "loki": "http://l:3100",
                 "compose": {"project": "shop", "file": "/c/docker-compose.yml"}},
    "services": [
        {"name": "orders", "restart": True, "config_keys": ["POOL_SIZE"]},
        {"name": "web"},  # restart not allowed
    ],
    "actuator": {"driver": "builtin", "url": "http://actuator:8080", "token_env": "PHOENIX_ACTUATOR_TOKEN"},
    "model": {"base_url": "http://llm/v1", "model": "m", "api_key_env": "LLM_API_KEY"},
}


def settings(tmp_path, **actuator):
    doc = copy.deepcopy(DOC)
    if actuator:
        doc["actuator"] = actuator
    path = tmp_path / "phoenix.yaml"
    path.write_text(yaml.safe_dump(doc))
    return load_settings(path, ENV)


def webhook_settings(tmp_path):
    return settings(tmp_path, driver="webhook", url="http://hook.example/deploy", secret_env="PHOENIX_ACTUATOR_SECRET")


class FakeDriver:
    def __init__(self, fail=None, result=None, on_call=None):
        self.calls = []
        self.fail = fail
        self.result = result if result is not None else {"detail": "done"}
        self.on_call = on_call

    def _do(self, *call):
        self.calls.append(call)
        if self.on_call:
            self.on_call()
        if self.fail:
            raise self.fail
        return self.result

    def restart(self, service):
        return self._do("restart", service)

    def redeploy(self, service, marker_id):
        return self._do("redeploy", service, marker_id)

    def set_config(self, service, key, value):
        return self._do("set_config", service, key, value)

    def keep(self, service, marker_id):
        return self._do("keep", service, marker_id)


class FakeAudit:
    """In-memory audit store. Rows are (incident_id, event_type, detail) in write order."""

    def __init__(self, fail_on=None):
        self.rows = []
        self.fail_on = fail_on  # an event_type whose write raises

    def append(self, incident_id, event_type, detail):
        if self.fail_on == event_type:
            raise OSError("audit store down")
        self.rows.append((incident_id, event_type, dict(detail)))

    def unfinished_actions(self):
        closed = {d["action_id"] for _, t, d in self.rows
                  if t in (actuator_module.FINISHED, actuator_module.RECOVERED)}
        return [(i, d) for i, t, d in self.rows
                if t == actuator_module.STARTED and d["action_id"] not in closed]

    def types(self):
        return [t for _, t, _ in self.rows]


def make(tmp_path, driver=None, audit=None, read_state=None):
    driver = driver or FakeDriver()
    audit = audit or FakeAudit()
    act = Actuator(driver, audit, settings(tmp_path).services, read_state=read_state or (lambda s: None))
    return act, driver, audit


# --- the interface -----------------------------------------------------------


def test_the_interface_offers_restart_redeploy_set_config_and_keep(tmp_path):
    act, driver, _ = make(tmp_path)

    assert act.restart(1, "orders").ok
    assert act.redeploy(1, "orders", "m-1").ok
    assert act.set_config(1, "orders", "POOL_SIZE", "10").ok
    assert act.keep(1, "orders", "m-1").ok

    assert driver.calls == [
        ("restart", "orders"),
        ("redeploy", "orders", "m-1"),
        ("set_config", "orders", "POOL_SIZE", "10"),
        ("keep", "orders", "m-1"),
    ]


# --- started before, finished after ------------------------------------------


@pytest.mark.parametrize("call", [
    lambda a: a.restart(7, "orders"),
    lambda a: a.redeploy(7, "orders", "m-1"),
    lambda a: a.set_config(7, "orders", "POOL_SIZE", "10"),
    lambda a: a.keep(7, "orders", "m-1"),
])
def test_a_started_row_exists_before_the_driver_runs_and_a_finished_row_after(tmp_path, call):
    audit = FakeAudit()
    seen_at_call = []
    driver = FakeDriver(on_call=lambda: seen_at_call.append(list(audit.types())))
    act, _, _ = make(tmp_path, driver=driver, audit=audit)

    outcome = call(act)

    assert seen_at_call == [[actuator_module.STARTED]]  # started was already there, finished was not
    assert audit.types() == [actuator_module.STARTED, actuator_module.FINISHED]
    started, finished = audit.rows[0][2], audit.rows[1][2]
    assert started["action_id"] == finished["action_id"] == outcome.action_id
    assert finished["ok"] is True
    assert audit.rows[0][0] == audit.rows[1][0] == 7


def test_the_started_row_names_the_call_but_never_stores_the_config_value(tmp_path):
    act, _, audit = make(tmp_path)

    act.set_config(1, "orders", "POOL_SIZE", "hunter2")

    started = audit.rows[0][2]
    assert started["operation"] == "set_config"
    assert started["service"] == "orders"
    assert started["key"] == "POOL_SIZE"
    assert "hunter2" not in repr(audit.rows)


def test_if_the_started_row_cannot_be_written_the_driver_is_not_called(tmp_path):
    act, driver, audit = make(tmp_path, audit=FakeAudit(fail_on=actuator_module.STARTED))

    outcome = act.restart(1, "orders")

    assert outcome.ok is False
    assert "audit" in outcome.error
    assert driver.calls == []


def test_if_the_finished_row_cannot_be_written_the_call_is_not_reported_as_ok(tmp_path):
    act, driver, audit = make(tmp_path, audit=FakeAudit(fail_on=actuator_module.FINISHED))

    outcome = act.restart(1, "orders")

    assert driver.calls == [("restart", "orders")]  # it did run, once
    assert outcome.ok is False
    assert "audit" in outcome.error
    assert len(audit.unfinished_actions()) == 1  # recovery will pick it up, not a rerun


# --- driver failure ----------------------------------------------------------


@pytest.mark.parametrize("failure", [RuntimeError("boom"), DriverUnavailable("down")])
def test_a_driver_failure_is_recorded_once_not_retried_and_reported_for_escalation(tmp_path, failure):
    act, driver, audit = make(tmp_path, driver=FakeDriver(fail=failure))

    outcome = act.restart(1, "orders")

    assert driver.calls == [("restart", "orders")]  # exactly one attempt
    assert audit.types() == [actuator_module.STARTED, actuator_module.FINISHED]
    finished = audit.rows[1][2]
    assert finished["ok"] is False
    assert str(failure) in finished["error"]
    assert outcome.ok is False and str(failure) in outcome.error


def test_a_driver_that_reports_failure_in_its_result_is_a_failure(tmp_path):
    act, driver, audit = make(tmp_path, driver=FakeDriver(result={"ok": False, "error": "refused"}))

    outcome = act.restart(1, "orders")

    assert outcome.ok is False and "refused" in outcome.error
    assert audit.rows[1][2]["ok"] is False
    assert len(driver.calls) == 1


# --- refusals before the driver ----------------------------------------------


@pytest.mark.parametrize("service", ["ghost", "", None, "orders ", "../orders", 7])
def test_an_unlisted_service_is_refused_without_calling_the_driver(tmp_path, service):
    act, driver, _ = make(tmp_path)

    for outcome in (act.restart(1, service), act.redeploy(1, service, "m-1"),
                    act.set_config(1, service, "POOL_SIZE", "1"), act.keep(1, service, "m-1")):
        assert outcome.ok is False

    assert driver.calls == []


def test_a_restart_of_a_service_that_does_not_allow_restart_is_refused(tmp_path):
    act, driver, _ = make(tmp_path)

    outcome = act.restart(1, "web")

    assert outcome.ok is False and "restart" in outcome.error
    assert driver.calls == []


def test_a_config_key_not_listed_for_the_service_is_refused(tmp_path):
    act, driver, _ = make(tmp_path)

    assert act.set_config(1, "orders", "SECRET_KEY", "x").ok is False
    assert act.set_config(1, "web", "POOL_SIZE", "x").ok is False
    assert driver.calls == []


@pytest.mark.parametrize("bad", ["", None, 5])
def test_an_empty_or_non_text_marker_or_value_is_refused(tmp_path, bad):
    act, driver, _ = make(tmp_path)

    assert act.redeploy(1, "orders", bad).ok is False
    assert act.keep(1, "orders", bad).ok is False
    assert act.set_config(1, "orders", "POOL_SIZE", bad).ok is False
    assert driver.calls == []


# --- crash recovery ----------------------------------------------------------


STARTED_AT = "2026-12-30T10:00:00+00:00"


def _crashed(audit, operation="restart", service="orders", incident=5, action_id="a-1"):
    audit.append(incident, actuator_module.STARTED, {
        "action_id": action_id, "operation": operation, "service": service, "requested_at": STARTED_AT,
    })


def _running(since):
    return lambda service: {"State": {"Running": True, "StartedAt": since}, "Config": {"Env": ["SECRET=1"]}}


def test_a_started_row_with_no_finished_row_is_checked_against_real_state_and_not_rerun(tmp_path):
    audit = FakeAudit()
    _crashed(audit)
    driver = FakeDriver()
    act, _, _ = make(tmp_path, driver=driver, audit=audit,
                     read_state=_running("2026-12-30T10:00:05.123456789Z"))

    recovered = act.recover()

    assert driver.calls == []
    assert [r.outcome for r in recovered] == ["verified"]
    row = audit.rows[-1]
    assert row[0] == 5 and row[1] == actuator_module.RECOVERED
    assert row[2]["action_id"] == "a-1" and row[2]["outcome"] == "verified"
    assert row[2]["observed_state"]["Running"] is True
    assert "SECRET" not in repr(row)  # only the State block is recorded


def test_a_restart_that_the_real_state_does_not_show_is_escalated_not_rerun(tmp_path):
    audit = FakeAudit()
    _crashed(audit)
    driver = FakeDriver()
    # the container is running, but it started before the action began
    act, _, _ = make(tmp_path, driver=driver, audit=audit,
                     read_state=_running("2026-12-30T09:00:00Z"))

    recovered = act.recover()

    assert driver.calls == []
    assert [r.outcome for r in recovered] == ["escalated"]
    assert audit.rows[-1][2]["outcome"] == "escalated"


@pytest.mark.parametrize("reader", [
    lambda s: None,
    lambda s: {"status": "error", "error": "proxy down"},
    lambda s: (_ for _ in ()).throw(RuntimeError("proxy down")),
    lambda s: {"State": {"Running": False, "StartedAt": "2026-12-30T10:00:05Z"}},
    lambda s: {"State": {"Running": True, "StartedAt": "not a time"}},
])
def test_an_unreadable_or_unhealthy_state_escalates(tmp_path, reader):
    audit = FakeAudit()
    _crashed(audit)
    driver = FakeDriver()
    act, _, _ = make(tmp_path, driver=driver, audit=audit, read_state=reader)

    assert [r.outcome for r in act.recover()] == ["escalated"]
    assert driver.calls == []


@pytest.mark.parametrize("operation", ["redeploy", "set_config", "keep"])
def test_an_unfinished_non_restart_is_recorded_and_escalated_never_rerun(tmp_path, operation):
    audit = FakeAudit()
    _crashed(audit, operation=operation)
    driver = FakeDriver()
    act, _, _ = make(tmp_path, driver=driver, audit=audit, read_state=_running("2026-12-30T10:00:05Z"))

    recovered = act.recover()

    assert [r.outcome for r in recovered] == ["escalated"]
    assert driver.calls == []
    assert audit.rows[-1][2]["observed_state"]["Running"] is True


def test_recovery_runs_once_per_action_a_recovered_action_is_not_recovered_again(tmp_path):
    audit = FakeAudit()
    _crashed(audit)
    act, _, _ = make(tmp_path, audit=audit, read_state=_running("2026-12-30T10:00:05Z"))

    assert len(act.recover()) == 1
    assert act.recover() == []


def test_a_finished_action_is_not_recovered(tmp_path):
    act, driver, audit = make(tmp_path)
    act.restart(1, "orders")

    assert act.recover() == []
    assert audit.types() == [actuator_module.STARTED, actuator_module.FINISHED]


def test_recovery_that_cannot_write_its_row_leaves_the_action_unfinished(tmp_path):
    audit = FakeAudit(fail_on=actuator_module.RECOVERED)
    _crashed(audit)
    driver = FakeDriver()
    act, _, _ = make(tmp_path, driver=driver, audit=audit, read_state=_running("2026-12-30T10:00:05Z"))

    recovered = act.recover()

    assert [r.outcome for r in recovered] == ["escalated"]
    assert driver.calls == []
    assert len(audit.unfinished_actions()) == 1


# --- driver selection --------------------------------------------------------


def test_configuration_selects_the_driver(tmp_path):
    chosen = FakeDriver()
    seen = []

    def factory(actuator_settings):
        seen.append(actuator_settings.driver)
        return chosen

    act = build_actuator(settings(tmp_path), FakeAudit(), factories={"builtin": factory, "webhook": None})
    assert act.restart(1, "orders").ok
    assert seen == ["builtin"] and chosen.calls == [("restart", "orders")]

    seen.clear()
    other = FakeDriver()
    act = build_actuator(
        settings(tmp_path, driver="webhook", url="http://hook.example/x", secret_env="PHOENIX_ACTUATOR_SECRET"),
        FakeAudit(),
        factories={"builtin": factory, "webhook": lambda s: (seen.append(s.driver), other)[1]},
    )
    assert act.restart(1, "orders").ok
    assert seen == ["webhook"] and other.calls == [("restart", "orders")]


def test_an_unknown_driver_is_refused_at_startup(tmp_path):
    s = settings(tmp_path)
    object.__setattr__(s.actuator, "driver", "ssh")  # a hand-built Settings the loader never saw

    with pytest.raises(UnknownDriverError, match="ssh"):
        build_actuator(s, FakeAudit())


def test_both_real_drivers_are_registered_and_neither_is_a_stub(tmp_path):
    assert set(actuator_module.DRIVER_FACTORIES) == {"builtin", "webhook"}
    webhook = actuator_module.DRIVER_FACTORIES["webhook"](webhook_settings(tmp_path).actuator)
    assert type(webhook).__name__ == "WebhookDriver"
    assert actuator_module.DRIVER_FACTORIES["builtin"] is actuator_module.build_builtin_driver


def test_a_valid_but_unimplemented_driver_fails_closed_and_escalates(tmp_path):
    audit = FakeAudit()
    # both real drivers exist now (tickets 14 and 15), so a table entry that is still a stub stands in
    act = build_actuator(webhook_settings(tmp_path), audit,
                         factories={"webhook": actuator_module._unimplemented("webhook")})

    outcome = act.restart(1, "orders")

    assert outcome.ok is False
    assert "not implemented" in outcome.error
    assert audit.types() == [actuator_module.STARTED, actuator_module.FINISHED]
    assert audit.rows[1][2]["ok"] is False


# --- the process-wide seam ---------------------------------------------------


def test_an_unconfigured_process_has_no_actuator():
    actuator_module.reset()
    with pytest.raises(NotConfiguredError):
        actuator_module.active()


def test_configure_installs_the_actuator_for_the_process(tmp_path):
    actuator_module.reset()
    try:
        act = actuator_module.configure(settings(tmp_path), audit=FakeAudit())
        assert actuator_module.active() is act
    finally:
        actuator_module.reset()


def test_the_default_state_reader_reads_through_the_read_only_docker_tool(tmp_path, monkeypatch):
    from phoenix.tools import docker_tool

    asked = []
    monkeypatch.setattr(docker_tool, "get_container_state", lambda s: (asked.append(s), {"State": {}})[1])

    assert actuator_module.default_state_reader("orders") == {"State": {}}
    assert asked == ["orders"]
