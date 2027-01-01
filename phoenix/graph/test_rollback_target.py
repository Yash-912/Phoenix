"""Choosing the deployment rollback target from markers, and refusing when nothing is safe.

The store is a fake. Every uncertain input (no history, an unreadable history, an
unreadable running image, an image that is not the newest marker's) is a refusal with
a code and a reason, never a target.
"""

import inspect

import pytest

from phoenix.graph import marker_store, rollback_target
from phoenix.graph.rollback_target import RollbackRefusal, RollbackTarget, resolve_rollback_target

SERVICE = "orders"


def _marker(marker_id: int, image: str, state: str = "unverified", rolled_back_from=None) -> dict:
    return {
        "id": marker_id,
        "service": SERVICE,
        "timestamp": f"2026-12-31T10:{marker_id:02d}:00+00:00",
        "image_tag": image,
        "git_commit": "abc",
        "config": {},
        "state": state,
        "previous_marker": marker_id - 1 if marker_id > 1 else None,
        "rolled_back_from": rolled_back_from,
    }


def _history(monkeypatch, markers):
    """Markers oldest first here for readability; the store returns them newest first."""
    monkeypatch.setattr(marker_store, "recent_markers", lambda service, limit=10: list(reversed(markers)))


def test_the_target_is_the_newest_good_marker_older_than_the_suspect_one(monkeypatch):
    _history(monkeypatch, [
        _marker(1, "shop/orders:v1", "good"),
        _marker(2, "shop/orders:v2", "good"),
        _marker(3, "shop/orders:v3", "unverified"),
    ])

    target = resolve_rollback_target(SERVICE, "shop/orders:v3")

    assert isinstance(target, RollbackTarget)
    assert (target.marker_id, target.image) == (2, "shop/orders:v2")
    assert (target.from_marker_id, target.from_image) == (3, "shop/orders:v3")


def test_unverified_and_bad_markers_are_skipped(monkeypatch):
    _history(monkeypatch, [
        _marker(1, "shop/orders:v1", "good"),
        _marker(2, "shop/orders:v2", "bad"),
        _marker(3, "shop/orders:v3", "unverified"),
        _marker(4, "shop/orders:v4", "good"),
    ])

    target = resolve_rollback_target(SERVICE, "shop/orders:v4")

    assert target.marker_id == 1  # 2 is bad, 3 is unverified


def test_the_suspect_marker_is_never_its_own_target_even_when_it_is_good(monkeypatch):
    _history(monkeypatch, [_marker(1, "shop/orders:v1", "good"), _marker(2, "shop/orders:v2", "good")])

    target = resolve_rollback_target(SERVICE, "shop/orders:v2")

    assert target.marker_id == 1


def test_the_only_marker_has_nothing_older_so_there_is_no_target(monkeypatch):
    _history(monkeypatch, [_marker(1, "shop/orders:v1", "good")])

    refusal = resolve_rollback_target(SERVICE, "shop/orders:v1")

    assert isinstance(refusal, RollbackRefusal)
    assert refusal.code == "no_target"


def test_no_good_older_marker_is_a_refusal_not_a_guess(monkeypatch):
    _history(monkeypatch, [_marker(1, "shop/orders:v1", "unverified"), _marker(2, "shop/orders:v2", "bad"),
                           _marker(3, "shop/orders:v3", "unverified")])

    refusal = resolve_rollback_target(SERVICE, "shop/orders:v3")

    assert isinstance(refusal, RollbackRefusal)
    assert refusal.code == "no_target"


def test_a_marker_rolled_back_from_is_never_selected_even_if_it_still_reads_good(monkeypatch):
    """A rollback marker names the marker it undid. That one is excluded whatever its state says."""
    _history(monkeypatch, [
        _marker(1, "shop/orders:v1", "good"),
        _marker(2, "shop/orders:v2", "good"),  # rolled back from earlier, state write lost
        _marker(3, "shop/orders:v1", "good", rolled_back_from=2),  # rollback marker, newest good
        _marker(4, "shop/orders:v4", "unverified"),
    ])

    target = resolve_rollback_target(SERVICE, "shop/orders:v4")

    assert target.marker_id == 3


def test_a_bad_marker_is_not_selected_even_when_it_is_the_newest_good_looking_one(monkeypatch):
    _history(monkeypatch, [
        _marker(1, "shop/orders:v1", "good"),
        _marker(2, "shop/orders:v2", "bad"),
        _marker(3, "shop/orders:v3", "unverified"),
    ])

    assert resolve_rollback_target(SERVICE, "shop/orders:v3").marker_id == 1


def test_an_empty_history_is_a_refusal(monkeypatch):
    _history(monkeypatch, [])

    refusal = resolve_rollback_target(SERVICE, "shop/orders:v3")

    assert refusal.code == "no_markers"


def test_an_unreadable_history_is_a_refusal_never_an_empty_one(monkeypatch):
    def boom(service, limit=10):
        raise marker_store.MarkerStoreError("the database is not available")

    monkeypatch.setattr(marker_store, "recent_markers", boom)

    refusal = resolve_rollback_target(SERVICE, "shop/orders:v3")

    assert isinstance(refusal, RollbackRefusal)
    assert refusal.code == "history_unreadable"
    assert "database is not available" in refusal.reason


@pytest.mark.parametrize("running", [None, "", "   ", 42])
def test_an_unreadable_running_image_is_a_refusal(monkeypatch, running):
    _history(monkeypatch, [_marker(1, "shop/orders:v1", "good"), _marker(2, "shop/orders:v2")])

    refusal = resolve_rollback_target(SERVICE, running)

    assert refusal.code == "running_image_unreadable"


def test_a_running_image_that_differs_from_the_newest_marker_is_refused_with_both_images(monkeypatch):
    _history(monkeypatch, [_marker(1, "shop/orders:v1", "good"), _marker(2, "shop/orders:v2")])

    refusal = resolve_rollback_target(SERVICE, "shop/orders:hotfix")

    assert refusal.code == "running_image_differs_from_newest"
    assert "shop/orders:hotfix" in refusal.reason and "shop/orders:v2" in refusal.reason


def test_the_retained_tag_of_the_newest_marker_counts_as_its_image(monkeypatch):
    _history(monkeypatch, [_marker(1, "shop/orders:v1", "good"), _marker(2, "shop/orders:v2")])

    target = resolve_rollback_target(SERVICE, "phoenix-keep/orders:2")

    assert target.marker_id == 1


def test_the_retained_tag_of_a_different_marker_does_not_count(monkeypatch):
    _history(monkeypatch, [_marker(1, "shop/orders:v1", "good"), _marker(2, "shop/orders:v2")])

    refusal = resolve_rollback_target(SERVICE, "phoenix-keep/orders:1")

    assert refusal.code == "running_image_differs_from_newest"


def test_a_newest_marker_that_is_phoenixs_own_rollback_is_not_rolled_back_again(monkeypatch):
    """Stale evidence of the bad release still scores after a rollback. Without this the graph
    would roll back a healed service a second time."""
    _history(monkeypatch, [
        _marker(1, "shop/orders:v1", "good"),
        _marker(2, "shop/orders:v2", "bad"),
        _marker(3, "shop/orders:v1", "unverified", rolled_back_from=2),
    ])

    refusal = resolve_rollback_target(SERVICE, "shop/orders:v1")

    assert refusal.code == "already_rolled_back"


def test_a_target_running_the_same_image_as_the_suspect_changes_nothing_so_is_refused(monkeypatch):
    _history(monkeypatch, [_marker(1, "shop/orders:v2", "good"), _marker(2, "shop/orders:v2")])

    refusal = resolve_rollback_target(SERVICE, "shop/orders:v2")

    assert refusal.code == "target_is_the_running_image"


def test_the_resolver_takes_no_version_or_marker_from_its_caller():
    assert list(inspect.signature(resolve_rollback_target).parameters) == ["service_name", "running_image", "limit"]


def test_a_malformed_marker_row_is_a_refusal(monkeypatch):
    monkeypatch.setattr(marker_store, "recent_markers", lambda service, limit=10: [{"id": "x"}])

    refusal = resolve_rollback_target(SERVICE, "shop/orders:v2")

    assert isinstance(refusal, RollbackRefusal)


def test_no_hardcoded_version_remains_in_the_module():
    assert not hasattr(rollback_target, "KNOWN_GOOD_VERSIONS")
