"""The marker writes a deployment rollback makes: mark bad, and record Phoenix's own marker.

The pool is a fake. The one state this module ever writes for a rollback is 'bad'; the
rollback marker starts unverified (the table default) and only the soak rule can make it good.
"""

import pytest

from phoenix.graph import marker_store, persist


class _Outcome:
    def __init__(self, rowcount=0, rows=()):
        self.rowcount = rowcount
        self._rows = list(rows)

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _WritePool:
    def __init__(self, rowcount=1, rows=(), error=None):
        self.rowcount, self.rows, self.error = rowcount, rows, error
        self.executed, self.commits = [], 0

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
                return _Outcome(pool.rowcount, pool.rows)

            def commit(self):
                pool.commits += 1

        return _Conn()


def test_recent_markers_carry_the_marker_a_rollback_undid(monkeypatch):
    from datetime import datetime, timezone

    when = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
    rows = [(6, "orders", "shop/orders:v1", "abc", {}, "unverified", when, 5, 5),
            (5, "orders", "shop/orders:v2", None, None, "bad", when, 4, None)]
    monkeypatch.setattr(persist, "_get_pool", lambda: _WritePool(rows=rows))

    markers = marker_store.recent_markers("orders", 10)

    assert [m["rolled_back_from"] for m in markers] == [5, None]
    assert markers[0]["previous_marker"] == 5


def test_marking_bad_is_an_update_of_that_marker_only_and_never_writes_good(monkeypatch):
    pool = _WritePool(rowcount=1)
    monkeypatch.setattr(persist, "_get_pool", lambda: pool)

    assert marker_store.mark_bad(7) is True

    sql, params = pool.executed[0]
    assert sql == "UPDATE markers SET state = 'bad' WHERE id = %(id)s"
    assert params == {"id": 7}
    assert pool.commits == 1


def test_marking_bad_a_marker_that_does_not_exist_reports_false(monkeypatch):
    monkeypatch.setattr(persist, "_get_pool", lambda: _WritePool(rowcount=0))

    assert marker_store.mark_bad(7) is False


@pytest.mark.parametrize("bad_id", [None, "7", True, 0, -1])
def test_marking_bad_refuses_an_id_that_is_not_a_positive_integer(monkeypatch, bad_id):
    pool = _WritePool()
    monkeypatch.setattr(persist, "_get_pool", lambda: pool)

    with pytest.raises(ValueError):
        marker_store.mark_bad(bad_id)
    assert pool.executed == []


def test_marking_bad_raises_when_the_database_cannot_be_reached(monkeypatch):
    monkeypatch.setattr(persist, "_get_pool", lambda: None)
    with pytest.raises(marker_store.MarkerStoreError):
        marker_store.mark_bad(1)

    monkeypatch.setattr(persist, "_get_pool", lambda: _WritePool(error=OSError("down")))
    with pytest.raises(marker_store.MarkerStoreError):
        marker_store.mark_bad(1)


def test_the_rollback_marker_copies_the_target_and_names_what_it_undid_under_the_service_lock(monkeypatch):
    pool = _WritePool(rows=[(11,)])
    monkeypatch.setattr(persist, "_get_pool", lambda: pool)

    new_id = marker_store.record_rollback_marker("orders", target_id=2, from_id=3)

    assert new_id == 11
    lock_sql, lock_params = pool.executed[0]
    assert "pg_advisory_xact_lock" in lock_sql and lock_params == {"lock_key": "markers:orders"}
    sql, params = pool.executed[1]
    assert sql.startswith("INSERT INTO markers")
    assert "rolled_back_from_id" in sql and "replaces_id" in sql
    assert "WHERE id = %(target)s AND service = %(service)s" in sql
    assert "state" not in sql.split("SELECT")[0]  # the INSERT never names the state: it starts unverified
    assert "'good'" not in sql
    assert params == {"service": "orders", "target": 2, "from_id": 3}
    assert pool.commits == 1


def test_a_rollback_marker_whose_target_row_is_missing_is_an_error_not_a_silent_no_op(monkeypatch):
    monkeypatch.setattr(persist, "_get_pool", lambda: _WritePool(rows=[]))

    with pytest.raises(marker_store.MarkerStoreError):
        marker_store.record_rollback_marker("orders", target_id=2, from_id=3)


def test_the_rollback_marker_raises_when_the_database_cannot_be_reached(monkeypatch):
    monkeypatch.setattr(persist, "_get_pool", lambda: None)
    with pytest.raises(marker_store.MarkerStoreError):
        marker_store.record_rollback_marker("orders", 2, 3)

    monkeypatch.setattr(persist, "_get_pool", lambda: _WritePool(error=OSError("down")))
    with pytest.raises(marker_store.MarkerStoreError):
        marker_store.record_rollback_marker("orders", 2, 3)
