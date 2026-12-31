"""The observer's read of deployment markers from Postgres, and the deployment tool built on it.

The pool is a fake. What matters here: rows come back newest first in the shape the
correlation code reads, the timing annotation is attached, and a database that cannot
be read is an error, never an empty history (an empty one would look like a service
that was never deployed).
"""

from datetime import datetime, timedelta, timezone

import pytest

from phoenix.graph import marker_store, persist
from phoenix.tools import deploy_tool

ONSET = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _Pool:
    def __init__(self, rows=(), error=None):
        self.rows = list(rows)
        self.error = error
        self.executed = []

    def connection(self):
        pool = self

        class _Conn:
            def __enter__(self):
                if pool.error:
                    raise pool.error
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=None):
                pool.executed.append((" ".join(sql.split()), params))
                return _Result(pool.rows)

        return _Conn()


def _row(marker_id, minutes_before_onset, image="shop/orders:v2", git_ref="abc", config=None, state="unverified", replaces=None):
    return (marker_id, "orders", image, git_ref, config or {}, state,
            ONSET - timedelta(minutes=minutes_before_onset), replaces)


@pytest.fixture
def pool(monkeypatch):
    fake = _Pool()
    monkeypatch.setattr(persist, "_get_pool", lambda: fake)
    return fake


def test_markers_come_back_in_the_shape_the_observer_reads(pool):
    pool.rows = [_row(5, 3, config={"POOL_SIZE": "20"}, replaces=4), _row(4, 30, git_ref=None, state="good")]

    markers = marker_store.recent_markers("orders", 10)

    assert markers[0] == {
        "id": 5, "service": "orders", "timestamp": (ONSET - timedelta(minutes=3)).isoformat(),
        "image_tag": "shop/orders:v2", "git_commit": "abc", "config": {"POOL_SIZE": "20"},
        "state": "unverified", "previous_marker": 4,
    }
    assert markers[1]["git_commit"] == "unknown" and markers[1]["state"] == "good"
    assert markers[1]["previous_marker"] is None


def test_the_query_is_newest_first_for_one_service_and_limited(pool):
    marker_store.recent_markers("orders", 7)

    sql, params = pool.executed[0]
    assert "FROM markers WHERE service = %(service)s ORDER BY recorded_at DESC, id DESC LIMIT %(limit)s" in sql
    assert params == {"service": "orders", "limit": 7}


def test_an_unreadable_database_raises_instead_of_returning_an_empty_history(monkeypatch):
    monkeypatch.setattr(persist, "_get_pool", lambda: None)
    with pytest.raises(marker_store.MarkerStoreError):
        marker_store.recent_markers("orders", 10)

    monkeypatch.setattr(persist, "_get_pool", lambda: _Pool(error=OSError("connection refused")))
    with pytest.raises(marker_store.MarkerStoreError):
        marker_store.recent_markers("orders", 10)


def test_the_deployment_tool_annotates_each_marker_with_its_timing_against_the_incident(pool):
    pool.rows = [_row(5, 3), _row(4, 600)]
    deploy_tool.set_incident_started_at(ONSET.isoformat())

    result = deploy_tool.get_recent_deployments("orders", limit=10)

    assert result["status"] == "ok" and result["service"] == "orders"
    assert result["incident_started_at"] == ONSET.isoformat()
    assert [m["id"] for m in result["deployments"]] == [5, 4]
    assert all("correlation" in m for m in result["deployments"])
    assert result["deployments"][0]["correlation"] == "before_incident"
    assert result["deployments"][0]["state"] == "unverified"


def test_the_deployment_tool_reports_an_error_when_the_database_cannot_be_read(monkeypatch):
    monkeypatch.setattr(persist, "_get_pool", lambda: None)

    result = deploy_tool.get_recent_deployments("orders")

    assert result["status"] == "error"
    assert "deployments" not in result


def test_no_phoenix_module_reads_deployments_from_files_any_more():
    from pathlib import Path

    for rel in ("tools/deploy_tool.py", "graph/replay.py", "graph/marker_store.py"):
        text = (Path(__file__).resolve().parents[1] / rel).read_text(encoding="utf-8")
        assert "deploy_tracker" not in text, rel
        assert "chaos" not in text, rel
