"""The marker a config rollback records: the suspect marker with one key put back from the target.

The pool is a fake. The value never travels through Python: the SQL takes it from the
target's own row, so the only parameters are the service, the key and the two marker ids.
"""

import pytest

from phoenix.graph import marker_store, persist
from phoenix.graph.test_marker_store_rollback import _WritePool


def test_the_config_rollback_marker_keeps_the_suspects_image_and_puts_one_key_back_from_the_target(monkeypatch):
    pool = _WritePool(rows=[(11,)])
    monkeypatch.setattr(persist, "_get_pool", lambda: pool)

    new_id = marker_store.record_config_rollback_marker("billing", "POOL_SIZE", target_id=2, from_id=3)

    assert new_id == 11
    lock_sql, lock_params = pool.executed[0]
    assert "pg_advisory_xact_lock" in lock_sql and lock_params == {"lock_key": "markers:billing"}
    sql, params = pool.executed[1]
    assert sql.startswith("INSERT INTO markers")
    assert "rolled_back_from_id" in sql and "replaces_id" in sql
    assert "jsonb_build_object" in sql and "t.config ->" in sql
    assert "f.id = %(from_id)s" in sql and "t.id = %(target)s" in sql
    assert "f.service = %(service)s" in sql and "t.service = %(service)s" in sql
    assert "state" not in sql.split("SELECT")[0]
    assert "'good'" not in sql
    assert params == {"service": "billing", "key": "POOL_SIZE", "target": 2, "from_id": 3}
    assert pool.commits == 1


def test_a_target_snapshot_without_the_key_records_nothing(monkeypatch):
    pool = _WritePool(rows=[])
    monkeypatch.setattr(persist, "_get_pool", lambda: pool)

    with pytest.raises(marker_store.MarkerStoreError):
        marker_store.record_config_rollback_marker("billing", "POOL_SIZE", 2, 3)
    assert "t.config ? %(key)s" in pool.executed[1][0]


@pytest.mark.parametrize("target, origin, key", [(0, 3, "K"), (2, True, "K"), ("2", 3, "K"), (2, 3, ""), (2, 3, None)])
def test_bad_arguments_are_refused_before_the_database_is_touched(monkeypatch, target, origin, key):
    pool = _WritePool(rows=[(1,)])
    monkeypatch.setattr(persist, "_get_pool", lambda: pool)

    with pytest.raises(ValueError):
        marker_store.record_config_rollback_marker("billing", key, target, origin)
    assert pool.executed == []


def test_the_database_being_unreachable_is_an_error(monkeypatch):
    monkeypatch.setattr(persist, "_get_pool", lambda: None)
    with pytest.raises(marker_store.MarkerStoreError):
        marker_store.record_config_rollback_marker("billing", "POOL_SIZE", 2, 3)

    monkeypatch.setattr(persist, "_get_pool", lambda: _WritePool(error=OSError("down")))
    with pytest.raises(marker_store.MarkerStoreError):
        marker_store.record_config_rollback_marker("billing", "POOL_SIZE", 2, 3)
