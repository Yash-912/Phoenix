"""The Actuator wired into the rest of Phoenix: the audit table, the restart dispatch,
the remediator node, the watcher's startup, and the absence of any direct restart.

Offline: a stub psycopg, a fake driver and a fake audit store.
"""

import os
import re
from pathlib import Path

os.environ.setdefault("LLM_BASE_URL", "http://localhost:1/v1")
os.environ.setdefault("LLM_API_KEY", "test-key")
os.environ.setdefault("LLM_MODEL", "test-model")

import pytest
import yaml

from phoenix import actuator as actuator_module
from phoenix.config import load_settings
from phoenix.graph import persist, watcher
from phoenix.graph import remediation_dispatch as dispatch
from phoenix.graph.test_persist import _live, clean_persist  # noqa: F401 - the stub driver and its autouse reset
from phoenix.test_actuator import DOC, ENV, FakeAudit, FakeDriver, settings, webhook_settings
from phoenix.tools import remediation_tool

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _reset_actuator():
    actuator_module.reset()
    yield
    actuator_module.reset()


def _install(tmp_path, driver=None, audit=None):
    driver = driver or FakeDriver()
    audit = audit or FakeAudit()
    actuator_module.configure(settings(tmp_path), audit=audit, factories={"builtin": lambda s: driver})
    return driver, audit


# --- persist: strict writes and the unfinished-actions read -------------------


def test_the_strict_audit_write_inserts_one_committed_row(monkeypatch):
    recorder = _live(monkeypatch)

    persist.write_audit_strict(4, "actuator", "actuator_action_started", {"action_id": "a"}, "why")

    assert recorder.tables == ["audit_log"]
    row = recorder.writes[0][1]
    assert (row["incident_id"], row["node"], row["event_type"]) == (4, "actuator", "actuator_action_started")
    assert row["detail"].obj == {"action_id": "a"}
    assert recorder.commits == 1


def test_the_strict_audit_write_raises_when_there_is_nowhere_to_write(monkeypatch):
    with pytest.raises(persist.AuditUnavailable):
        persist.write_audit_strict(4, "actuator", "actuator_action_started", {}, None)


def test_the_strict_audit_write_raises_when_the_insert_fails(monkeypatch):
    _live(monkeypatch, execute_error=RuntimeError("disk full"))

    with pytest.raises(persist.AuditUnavailable, match="disk full"):
        persist.write_audit_strict(4, "actuator", "actuator_action_started", {}, None)


def test_unfinished_actions_asks_for_started_rows_without_a_closing_row(monkeypatch):
    recorder = _live(monkeypatch, query_results=[[(9, {"action_id": "a"})]])

    rows = persist.list_unfinished_actions("started_t", ("finished_t", "recovered_t"))

    assert rows == [(9, {"action_id": "a"})]
    sql, params = recorder.statements[-1]
    assert "NOT EXISTS" in sql and "audit_log" in sql
    assert params == {"started": "started_t", "closing": ["finished_t", "recovered_t"]}


def test_unfinished_actions_raises_rather_than_reporting_none_when_unreadable(monkeypatch):
    with pytest.raises(persist.AuditUnavailable):
        persist.list_unfinished_actions("s", ("f",))


def test_the_actions_reuse_audit_log_so_there_is_no_new_table():
    assert not (ROOT / "phoenix" / "db" / "init" / "014_actuator_actions.sql").exists()
    schema = (ROOT / "phoenix" / "db" / "init" / "002_evidence_hypotheses_audit.sql").read_text()
    assert "event_type TEXT NOT NULL" in schema and "detail JSONB NOT NULL" in schema
    assert "CHECK" not in schema.split("CREATE TABLE audit_log")[1]  # free-form event types are allowed


# --- the restart dispatch goes through the Actuator ---------------------------


def test_restart_service_dispatches_through_the_actuator(tmp_path):
    driver, audit = _install(tmp_path)

    result = dispatch.dispatch("restart_service", "orders", incident_id=12)

    assert result["status"] == "ok" and result["container"] == "orders"
    assert driver.calls == [("restart", "orders")]
    assert audit.types() == [actuator_module.STARTED, actuator_module.FINISHED]
    assert audit.rows[0][0] == 12


def test_a_driver_failure_comes_back_as_an_error_envelope(tmp_path):
    driver, audit = _install(tmp_path, driver=FakeDriver(fail=RuntimeError("boom")))

    result = dispatch.dispatch("restart_service", "orders", incident_id=12)

    assert result["status"] == "error" and "boom" in result["error"]
    assert len(driver.calls) == 1


def test_a_restart_with_no_incident_is_refused(tmp_path):
    driver, _ = _install(tmp_path)

    result = dispatch.dispatch("restart_service", "orders")

    assert result["status"] == "error" and "incident" in result["error"]
    assert driver.calls == []


def test_a_restart_before_the_actuator_is_configured_is_refused():
    result = dispatch.dispatch("restart_service", "orders", incident_id=1)

    assert result["status"] == "error" and "not configured" in result["error"]


def test_a_restart_with_a_valid_but_unimplemented_driver_is_refused_and_audited(tmp_path, monkeypatch):
    audit = FakeAudit()
    # both real drivers exist now (tickets 14 and 15), so a table entry that is still a stub stands in
    monkeypatch.setitem(actuator_module.DRIVER_FACTORIES, "webhook", actuator_module._unimplemented("webhook"))
    actuator_module.configure(webhook_settings(tmp_path), audit=audit)

    result = dispatch.dispatch("restart_service", "orders", incident_id=3)

    assert result["status"] == "error" and "not implemented" in result["error"]
    assert audit.types() == [actuator_module.STARTED, actuator_module.FINISHED]


def test_the_incident_does_not_leak_past_the_dispatch(tmp_path):
    _install(tmp_path)
    dispatch.dispatch("restart_service", "orders", incident_id=12)

    assert dispatch.REMEDIATION_DISPATCH["restart_service"]("orders")["status"] == "error"


def test_the_remediator_node_passes_its_incident_to_the_dispatch(tmp_path, monkeypatch):
    from phoenix.graph import nodes, verification
    from phoenix.graph.test_nodes import SNAPSHOT, _remediator_state, _update

    driver, audit = _install(tmp_path)
    monkeypatch.setattr(nodes, "current_symptom", lambda category, service: {"state": "present"})
    monkeypatch.setattr(verification, "read_signal", lambda category, service: SNAPSHOT)
    monkeypatch.setattr(nodes, "plan_action", lambda state: _plan("orders"))
    state = _remediator_state("overload")

    command = nodes.remediator_node(state)

    assert command.goto == "verifier"
    assert driver.calls == [("restart", "orders")]
    assert {incident for incident, *_ in audit.rows} == {state.incident_id}


def _plan(container):
    from phoenix.graph.remediation_policy import ActionPlan

    return ActionPlan(available=True, action="restart_service", container=container,
                           check="overload", reasoning="test", args=())


# --- no direct restart remains ------------------------------------------------


def test_remediation_tool_has_no_direct_restart():
    assert not hasattr(remediation_tool, "restart_service")
    assert "restart_service" not in remediation_tool.ALLOWED_DOCKER_ACTIONS
    assert set(remediation_tool.ALLOWED_DOCKER_ACTIONS) == {"pause_worker", "resume_worker"}


def test_the_dispatch_table_does_not_bind_a_remediation_tool_restart():
    fn = dispatch.REMEDIATION_DISPATCH["restart_service"]
    assert getattr(fn, "__module__", "") != "phoenix.tools.remediation_tool"


def test_no_agent_code_posts_a_restart_to_docker():
    offenders = []
    for path in (ROOT / "phoenix").rglob("*.py"):
        if path.name.startswith("test_") or path.name == "conftest.py":
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"containers/\S*restart|\{name\}/restart|\.restart\(\s*\)", text):
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []


# --- startup ------------------------------------------------------------------


def _watcher_env(tmp_path, monkeypatch, doc):
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    path = tmp_path / "phoenix.yaml"
    path.write_text(yaml.safe_dump(doc))
    monkeypatch.setenv("PHOENIX_CONFIG", str(path))
    calls = []
    monkeypatch.setattr(watcher, "run_forever", lambda: calls.append("polling"))
    monkeypatch.setattr(watcher, "close_persistence", lambda: None)
    return calls


def test_the_watcher_recovers_unfinished_actions_before_it_polls(tmp_path, monkeypatch):
    calls = _watcher_env(tmp_path, monkeypatch, DOC)
    audit = FakeAudit()
    monkeypatch.setattr(actuator_module, "DatabaseAudit", lambda: audit)
    original = actuator_module.Actuator.recover
    monkeypatch.setattr(actuator_module.Actuator, "recover",
                        lambda self: (calls.append("recovering"), original(self))[1])

    watcher.main()

    assert calls == ["recovering", "polling"]


def test_a_recovery_that_blows_up_does_not_stop_the_watcher_and_nothing_is_rerun(tmp_path, monkeypatch, capsys):
    calls = _watcher_env(tmp_path, monkeypatch, DOC)
    monkeypatch.setattr(actuator_module, "DatabaseAudit", lambda: FakeAudit())

    def boom(self):
        raise RuntimeError("audit unreadable")

    monkeypatch.setattr(actuator_module.Actuator, "recover", boom)

    watcher.main()

    assert calls == ["polling"]
    assert "audit unreadable" in capsys.readouterr().out


def test_an_unknown_driver_stops_the_watcher_before_it_polls(tmp_path, monkeypatch):
    calls = _watcher_env(tmp_path, monkeypatch, DOC)
    monkeypatch.setattr(actuator_module, "DRIVER_FACTORIES", {"webhook": lambda s: FakeDriver()})

    with pytest.raises(SystemExit) as caught:
        watcher.main()

    assert caught.value.code not in (0, None)
    assert calls == []


def test_the_watcher_installs_the_configured_actuator(tmp_path, monkeypatch):
    _watcher_env(tmp_path, monkeypatch, DOC)
    monkeypatch.setattr(actuator_module, "DatabaseAudit", lambda: FakeAudit())

    watcher.main()

    assert actuator_module.active() is not None
