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


def _row(marker_id, minutes_before_onset, image="shop/orders:v2", git_ref="abc", config=None, state="unverified", replaces=None,
         rolled_back_from=None):
    return (marker_id, "orders", image, git_ref, config or {}, state,
            ONSET - timedelta(minutes=minutes_before_onset), replaces, rolled_back_from)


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
        "state": "unverified", "previous_marker": 4, "rolled_back_from": None,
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


# --- the soak rule's reads and writes ------------------------------------------------


class _Outcome:
    def __init__(self, rowcount=0, rows=()):
        self.rowcount = rowcount
        self._rows = list(rows)

    def fetchall(self):
        return self._rows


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


def test_marking_good_is_a_conditional_update_from_unverified_only(monkeypatch):
    pool = _WritePool(rowcount=1)
    monkeypatch.setattr(persist, "_get_pool", lambda: pool)

    assert marker_store.soak_mark_good(7) is True

    sql, params = pool.executed[0]
    assert sql.startswith("UPDATE markers SET state = 'good'")
    assert "WHERE id = %(id)s AND state = 'unverified'" in sql
    assert params == {"id": 7}
    assert pool.commits == 1


def test_marking_good_a_marker_that_is_no_longer_unverified_changes_nothing(monkeypatch):
    pool = _WritePool(rowcount=0)
    monkeypatch.setattr(persist, "_get_pool", lambda: pool)

    assert marker_store.soak_mark_good(7) is False


def test_recording_a_result_only_touches_an_unverified_marker_and_never_its_state(monkeypatch):
    pool = _WritePool(rowcount=1)
    monkeypatch.setattr(persist, "_get_pool", lambda: pool)

    assert marker_store.soak_record_unverified(7, "prometheus_unreachable") is True

    sql, params = pool.executed[0]
    assert "SET soak_result = %(result)s" in sql
    assert "state =" not in sql.split("WHERE")[0]
    assert "AND state = 'unverified'" in sql
    assert params == {"id": 7, "result": "prometheus_unreachable"}


def test_a_result_that_is_not_one_of_the_known_ones_is_refused(monkeypatch):
    pool = _WritePool()
    monkeypatch.setattr(persist, "_get_pool", lambda: pool)

    for bad in ("quiet", "good", "", None):
        with pytest.raises(ValueError):
            marker_store.soak_record_unverified(7, bad)
    assert pool.executed == []


def test_the_soak_list_asks_only_for_unverified_markers_whose_alert_has_not_fired(monkeypatch):
    when = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
    pool = _WritePool(rows=[(3, "orders", when)])
    monkeypatch.setattr(persist, "_get_pool", lambda: pool)

    rows = marker_store.markers_to_soak()

    assert rows == [{"id": 3, "service": "orders", "recorded_at": when}]
    sql = pool.executed[0][0]
    assert "WHERE state = 'unverified'" in sql
    assert "soak_result IS NULL OR soak_result IN ('prometheus_unreachable', 'prometheus_unreadable')" in sql


def test_soak_reads_and_writes_raise_when_the_database_cannot_be_reached(monkeypatch):
    monkeypatch.setattr(persist, "_get_pool", lambda: None)
    with pytest.raises(marker_store.MarkerStoreError):
        marker_store.soak_mark_good(1)
    with pytest.raises(marker_store.MarkerStoreError):
        marker_store.markers_to_soak()

    monkeypatch.setattr(persist, "_get_pool", lambda: _WritePool(error=OSError("down")))
    with pytest.raises(marker_store.MarkerStoreError):
        marker_store.soak_mark_good(1)


# The only statements in the code base allowed to UPDATE a marker or set its state to good,
# each named by file and module-level constant. Anything else fails the scan below. Adding a
# writer means adding a line here, in a change that says why.
#   MARK_GOOD           the soak rule (ticket 11): a quiet marker becomes good after its window.
#   RECORD_UNVERIFIED   the soak rule: records why a marker stayed unverified (soak_result only).
#   INSERT_BASELINE_MARKER  the baseline command: a marker recorded already good, after the
#                       user confirmed the running image.
#   MARK_BAD            the deployment rollback (ticket 16): the marker rolled back from becomes bad,
#                       the only state that statement writes; never good.
#   MARK_MARKER_GOOD    the approver's override (ticket 12), in the API because the API image does
#                       not carry the graph package; conditional on the marker being unverified.
ALLOWED_MARKER_WRITERS = {
    ("graph/marker_store.py", "MARK_GOOD"),
    ("graph/marker_store.py", "RECORD_UNVERIFIED"),
    ("graph/marker_store.py", "INSERT_BASELINE_MARKER"),
    ("graph/marker_store.py", "MARK_BAD"),
    ("api/db.py", "MARK_MARKER_GOOD"),
}


def _marker_writers(root):
    """Every (file, constant) holding SQL that updates markers or sets a state good.

    Reads the syntax tree, so a comment or a docstring that merely mentions the text does not
    count, and a string anywhere else does. A writer that is not a module-level constant is
    reported as (file, None) and can never be on the allowlist.
    """
    import ast
    import re

    found = set()
    for path in root.rglob("*.py"):
        if path.name.startswith("test_"):
            continue
        relative = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)}
        named = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                for child in ast.walk(node.value):
                    named[id(child)] = node.targets[0].id
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)) or id(node) in docstrings:
                continue
            text = re.sub(r"\s+", " ", node.value).lower()
            if "update markers" in text or "state = 'good'" in text or ("into markers" in text and "'good'" in text):
                found.add((relative, named.get(id(node))))
    return found


def test_only_the_named_writers_set_a_marker_good():
    """Only the soak rule, and the approver's override, may write a marker's state; nothing else may.

    The allowlist names each writer. A new writer anywhere, or a known one moved to a
    different constant, fails here until a person adds it on purpose.
    """
    from pathlib import Path

    found = _marker_writers(Path(__file__).resolve().parents[1])

    assert found == ALLOWED_MARKER_WRITERS


def test_the_scan_catches_a_writer_that_is_not_on_the_list(tmp_path):
    (tmp_path / "sneaky.py").write_text("STEAL = \"UPDATE markers SET state = 'good' WHERE id = 1\"\n", encoding="utf-8")
    (tmp_path / "inline.py").write_text("def f(conn):\n    conn.execute(\"update  markers set x = 1\")\n", encoding="utf-8")
    (tmp_path / "quiet.py").write_text('"""Mentions UPDATE markers in a docstring."""\n# UPDATE markers in a comment\n', encoding="utf-8")

    assert _marker_writers(tmp_path) == {("sneaky.py", "STEAL"), ("inline.py", None)}


# --- one marker by id (the webhook driver resolves its image here) ---------------------


class _OneRow:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


def _one_marker_pool(row, error=None):
    pool = _Pool(error=error)

    class _Conn:
        def __enter__(self):
            if pool.error:
                raise pool.error
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            pool.executed.append((" ".join(sql.split()), params))
            return _OneRow(row)

    pool.connection = lambda: _Conn()
    return pool


def test_get_marker_returns_the_image_and_state_scoped_to_the_service(monkeypatch):
    pool = _one_marker_pool((42, "orders", "registry/orders:1.2", "good"))
    monkeypatch.setattr(persist, "_get_pool", lambda: pool)

    marker = marker_store.get_marker("orders", "42")

    assert marker == {"id": 42, "service": "orders", "image": "registry/orders:1.2", "state": "good"}
    assert pool.executed[0][1] == {"id": 42, "service": "orders"}


def test_get_marker_is_none_when_there_is_no_such_marker_for_that_service(monkeypatch):
    monkeypatch.setattr(persist, "_get_pool", lambda: _one_marker_pool(None))

    assert marker_store.get_marker("orders", "42") is None


@pytest.mark.parametrize("marker_id", ["", "abc", "4 2", "-1", "1.5", None])
def test_get_marker_does_not_query_for_an_id_that_is_not_a_number(monkeypatch, marker_id):
    pool = _one_marker_pool((1, "orders", "img", "good"))
    monkeypatch.setattr(persist, "_get_pool", lambda: pool)

    assert marker_store.get_marker("orders", marker_id) is None
    assert pool.executed == []


def test_get_marker_raises_when_the_database_is_missing_or_fails(monkeypatch):
    monkeypatch.setattr(persist, "_get_pool", lambda: None)
    with pytest.raises(marker_store.MarkerStoreError):
        marker_store.get_marker("orders", "1")

    monkeypatch.setattr(persist, "_get_pool", lambda: _one_marker_pool(None, error=OSError("down")))
    with pytest.raises(marker_store.MarkerStoreError):
        marker_store.get_marker("orders", "1")

