"""Choosing the config rollback target from the markers, and refusing when nothing is safe.

The service is `billing` and lists one key, POOL_SIZE. The fakes are an in-memory marker
history and the observer configuration built from a fake phoenix.yaml.
"""

import pytest

from phoenix.graph import config_rollback_target, marker_store
from phoenix.graph.config_rollback_target import ConfigRollbackTarget, resolve_config_rollback_target
from phoenix.graph.rollback_target import RollbackRefusal
from phoenix.tools.observer_fakes import observe

SERVICE = "billing"
KEY = "POOL_SIZE"
SERVICES = [
    {"name": SERVICE, "config_keys": [KEY]},
    {"name": "ledger", "config_keys": ["A_KEY", "B_KEY"]},
    {"name": "plain"},
]


@pytest.fixture(autouse=True)
def _observed(monkeypatch, tmp_path):
    observe(monkeypatch, tmp_path, SERVICES)


def _marker(marker_id, config, state="unverified", rolled_back_from=None):
    return {"id": marker_id, "service": SERVICE, "timestamp": f"2026-12-31T10:{marker_id:02d}:00+00:00",
            "image_tag": "shop/billing:v1", "git_commit": "abc", "config": config, "state": state,
            "previous_marker": None, "rolled_back_from": rolled_back_from}


def _history(monkeypatch, markers):
    """`markers` oldest first, as a test reads them; the store returns newest first."""
    monkeypatch.setattr(marker_store, "recent_markers", lambda service, limit=10: list(reversed(markers)))


GOOD_THEN_BAD = [_marker(1, {KEY: "10"}, "good"), _marker(2, {KEY: "1"})]


def test_the_target_is_the_newest_good_markers_snapshot_value(monkeypatch):
    _history(monkeypatch, [_marker(1, {KEY: "5"}, "good"), _marker(2, {KEY: "10"}, "good"), _marker(3, {KEY: "1"})])

    target = resolve_config_rollback_target(SERVICE, KEY, running_value="1")

    assert isinstance(target, ConfigRollbackTarget)
    assert (target.key, target.value, target.marker_id, target.from_marker_id) == (KEY, "10", 2, 3)


def test_the_reasoning_names_markers_and_key_but_not_the_value(monkeypatch):
    _history(monkeypatch, GOOD_THEN_BAD)

    target = resolve_config_rollback_target(SERVICE, KEY, running_value="1")

    assert KEY in target.reasoning and "marker 1" in target.reasoning and "marker 2" in target.reasoning
    assert "10" not in target.reasoning.replace("marker 1", "").replace("marker 2", "")


@pytest.mark.parametrize("state", ["unverified", "bad"])
def test_an_unverified_or_bad_marker_is_never_the_target(monkeypatch, state):
    _history(monkeypatch, [_marker(1, {KEY: "10"}, state), _marker(2, {KEY: "1"})])

    refusal = resolve_config_rollback_target(SERVICE, KEY, running_value="1")

    assert isinstance(refusal, RollbackRefusal) and refusal.code == "no_target"


def test_with_no_good_marker_at_all_it_refuses(monkeypatch):
    _history(monkeypatch, [_marker(1, {KEY: "1"})])

    assert resolve_config_rollback_target(SERVICE, KEY, running_value="1").code == "no_target"


def test_a_good_marker_whose_snapshot_lacks_the_key_is_refused_and_an_older_one_is_not_used(monkeypatch):
    _history(monkeypatch, [_marker(1, {KEY: "5"}, "good"), _marker(2, {}, "good"), _marker(3, {KEY: "1"})])

    assert resolve_config_rollback_target(SERVICE, KEY, running_value="1").code == "snapshot_missing_key"


def test_only_the_listed_key_is_ever_read_from_a_snapshot(monkeypatch):
    """A snapshot that holds a key that is not listed (a secret that got in) is never restored."""
    _history(monkeypatch, [_marker(1, {KEY: "10", "DB_PASSWORD": "hunter2"}, "good"), _marker(2, {KEY: "1"})])

    target = resolve_config_rollback_target(SERVICE, KEY, running_value="1")

    assert target.value == "10"
    assert "hunter2" not in repr(target)


@pytest.mark.parametrize("key", ["DB_PASSWORD", "OTHER", "pool_size", "", None])
def test_a_key_not_listed_for_the_service_is_refused(monkeypatch, key):
    _history(monkeypatch, [_marker(1, {"DB_PASSWORD": "x", "OTHER": "y"}, "good"), _marker(2, {})])

    refusal = resolve_config_rollback_target(SERVICE, key, running_value=None)

    assert isinstance(refusal, RollbackRefusal) and refusal.code == "key_not_listed"


def test_a_service_that_is_not_configured_is_refused(monkeypatch):
    _history(monkeypatch, GOOD_THEN_BAD)

    assert resolve_config_rollback_target("ghost", KEY, running_value=None).code == "key_not_listed"


@pytest.mark.parametrize("value", [10, None, "", "  ", "a\nb", "x" * 1001, ["1"]])
def test_a_snapshot_value_that_is_not_plain_text_is_refused(monkeypatch, value):
    _history(monkeypatch, [_marker(1, {KEY: value}, "good"), _marker(2, {KEY: "1"})])

    assert resolve_config_rollback_target(SERVICE, KEY, running_value="1").code == "snapshot_value_unusable"


def test_a_service_already_reporting_the_snapshot_value_is_not_rolled_back_again(monkeypatch):
    _history(monkeypatch, GOOD_THEN_BAD)

    assert resolve_config_rollback_target(SERVICE, KEY, running_value="10").code == "already_at_target"


def test_an_unreadable_running_value_still_resolves(monkeypatch):
    """Not knowing the live value cannot prove the service healed; the check afterwards decides."""
    _history(monkeypatch, GOOD_THEN_BAD)

    assert resolve_config_rollback_target(SERVICE, KEY, running_value=None).value == "10"


def test_the_newest_marker_being_a_rollback_marker_refuses(monkeypatch):
    _history(monkeypatch, [_marker(1, {KEY: "10"}, "good"), _marker(2, {KEY: "1"}, "bad"),
                           _marker(3, {KEY: "10"}, rolled_back_from=2)])

    assert resolve_config_rollback_target(SERVICE, KEY, running_value="1").code == "already_rolled_back"


def test_a_marker_a_rollback_undid_is_not_a_target_even_if_it_reads_good(monkeypatch):
    _history(monkeypatch, [_marker(1, {KEY: "7"}, "good"), _marker(2, {KEY: "9"}, "good"),
                           _marker(3, {KEY: "8"}, rolled_back_from=2), _marker(4, {KEY: "1"})])
    # newest (4) is not a rollback marker; marker 2 was undone by 3, so 1 is the target.

    assert resolve_config_rollback_target(SERVICE, KEY, running_value="1").marker_id == 1


def test_an_empty_history_refuses(monkeypatch):
    _history(monkeypatch, [])

    assert resolve_config_rollback_target(SERVICE, KEY, running_value="1").code == "no_markers"


def test_an_unreadable_history_refuses_and_never_raises(monkeypatch):
    def boom(service, limit=10):
        raise marker_store.MarkerStoreError("database is down")

    monkeypatch.setattr(marker_store, "recent_markers", boom)

    assert resolve_config_rollback_target(SERVICE, KEY, running_value="1").code == "history_unreadable"


def test_a_row_that_cannot_be_read_refuses(monkeypatch):
    bad = _marker(1, {KEY: "10"}, "good")
    bad["state"] = "weird"
    _history(monkeypatch, [bad, _marker(2, {KEY: "1"})])

    assert resolve_config_rollback_target(SERVICE, KEY, running_value="1").code == "history_unreadable"


def test_the_lab_value_table_is_gone():
    assert not hasattr(config_rollback_target, "KNOWN_GOOD_CONFIG")
    assert not hasattr(config_rollback_target, "get_recent_deployments")
