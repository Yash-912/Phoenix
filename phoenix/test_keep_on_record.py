"""Recording a marker with the builtin driver triggers keep, through the Actuator interface.

The Actuator is built with the fake driver table; its audit store here is the log-only
store the API uses (a marker has no incident, and the audit table needs one).
"""

import logging

import pytest

from phoenix import keep_on_record
from phoenix.actuator import STARTED, FINISHED
from phoenix.test_actuator import FakeDriver, settings


def factories(driver):
    return {"builtin": lambda s: driver, "webhook": lambda s: driver}


def test_a_recorded_marker_with_the_builtin_driver_asks_the_actuator_to_keep(tmp_path):
    driver = FakeDriver()

    result = keep_on_record.keep_recorded_marker(settings(tmp_path), "orders", 7, factories=factories(driver))

    assert driver.calls == [("keep", "orders", "7")]
    assert result is None


def test_the_marker_id_is_handed_over_as_text(tmp_path):
    driver = FakeDriver()

    keep_on_record.keep_recorded_marker(settings(tmp_path), "orders", 12, factories=factories(driver))

    assert driver.calls[0][2] == "12"


def test_the_webhook_driver_is_never_asked_to_keep(tmp_path):
    driver = FakeDriver()
    s = settings(tmp_path, driver="webhook", url="http://hook.example/x", secret_env="PHOENIX_ACTUATOR_SECRET")

    result = keep_on_record.keep_recorded_marker(s, "orders", 7, factories=factories(driver))

    assert driver.calls == [] and result is None


def test_a_failed_keep_is_returned_as_an_error_and_never_raised(tmp_path):
    driver = FakeDriver(fail=RuntimeError("actuator down"))

    result = keep_on_record.keep_recorded_marker(settings(tmp_path), "orders", 7, factories=factories(driver))

    assert result == {"error": "RuntimeError: actuator down"}
    assert len(driver.calls) == 1


def test_a_driver_that_reports_not_ok_is_a_failed_keep(tmp_path):
    driver = FakeDriver(result={"ok": False, "error": "cannot tag"})

    result = keep_on_record.keep_recorded_marker(settings(tmp_path), "orders", 7, factories=factories(driver))

    assert result == {"error": "cannot tag"}


def test_a_service_the_actuator_does_not_list_is_a_failed_keep_not_a_crash(tmp_path):
    driver = FakeDriver()

    result = keep_on_record.keep_recorded_marker(settings(tmp_path), "payments", 7, factories=factories(driver))

    assert result and "payments" in result["error"] and driver.calls == []


def test_an_unknown_driver_in_a_hand_built_config_is_a_failed_keep(tmp_path):
    result = keep_on_record.keep_recorded_marker(settings(tmp_path), "orders", 7, factories={})

    assert result and "error" in result


def test_the_attempt_and_its_outcome_are_logged_without_a_database(tmp_path, caplog):
    driver = FakeDriver()

    with caplog.at_level(logging.INFO, logger="phoenix.keep_on_record"):
        keep_on_record.keep_recorded_marker(settings(tmp_path), "orders", 7, factories=factories(driver))

    messages = " ".join(r.getMessage() for r in caplog.records)
    assert STARTED in messages and FINISHED in messages and "orders" in messages


def test_the_log_audit_never_raises_and_has_nothing_unfinished():
    audit = keep_on_record.LogAudit()

    audit.append(0, STARTED, {"operation": "keep", "service": "orders"})

    assert audit.unfinished_actions() == []
