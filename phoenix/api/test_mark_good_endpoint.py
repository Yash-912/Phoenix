"""POST /markers/{id}/mark-good and GET /markers: the approver's override of a marker to good.

The database is replaced by a fake, so these check the gate in front of it (approval token,
approver list, id shape), how each outcome is answered, and that a refusal changes nothing.
The SQL is checked by the statement tests at the bottom.
"""

import os

os.environ.setdefault("DATABASE_URL", "postgresql://phoenix_app:test@localhost:1/phoenix")

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import db
import main

APPROVAL_TOKEN = "approval-token-for-tests"
WHEN = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("PHOENIX_APPROVAL_TOKEN", APPROVAL_TOKEN)
    monkeypatch.setenv("PHOENIX_APPROVERS", "alice, bob")
    calls: list[tuple] = []
    answer = {"value": ("marked", {"id": 7, "service": "orders", "state": "good",
                                   "overridden_by": "alice", "overridden_at": WHEN})}

    def mark_marker_good(marker_id, approver):
        calls.append((marker_id, approver))
        return answer["value"]

    monkeypatch.setattr(db, "mark_marker_good", mark_marker_good)
    test_client = TestClient(main.app)
    test_client.calls = calls
    test_client.answer = answer
    return test_client


def _post(client, marker_id=7, approver="alice", token=APPROVAL_TOKEN, body=None):
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    payload = body if body is not None else {"approver": approver}
    return client.post(f"/markers/{marker_id}/mark-good", json=payload, headers=headers)


def test_an_approver_with_the_token_marks_a_marker_good_under_their_name(client):
    response = _post(client)

    assert response.status_code == 200
    assert response.json() == {"id": 7, "service": "orders", "state": "good",
                               "overridden_by": "alice", "overridden_at": "2026-12-31T12:00:00+00:00"}
    assert client.calls == [(7, "alice")]


def test_a_name_not_on_the_approver_list_is_refused_and_nothing_is_written(client):
    response = _post(client, approver="mallory")

    assert response.status_code == 403
    assert client.calls == []


def test_a_name_must_match_exactly(client):
    assert _post(client, approver="Alice").status_code == 403
    assert _post(client, approver="alice ").status_code == 403
    assert client.calls == []


def test_a_wrong_or_missing_token_is_a_401_and_nothing_is_written(client):
    assert _post(client, token="wrong").status_code == 401
    assert _post(client, token=None).status_code == 401
    assert client.calls == []


def test_the_deployments_token_is_not_the_approval_token(client, monkeypatch):
    monkeypatch.setenv("PHOENIX_DEPLOYMENTS_TOKEN", "deploy-token")

    assert _post(client, token="deploy-token").status_code == 401
    assert client.calls == []


def test_with_no_token_configured_everything_is_refused(client, monkeypatch):
    monkeypatch.delenv("PHOENIX_APPROVAL_TOKEN")

    assert _post(client, token="").status_code == 503
    assert _post(client).status_code == 503
    assert client.calls == []


def test_with_an_empty_approver_list_everything_is_refused(client, monkeypatch):
    monkeypatch.setenv("PHOENIX_APPROVERS", "")

    assert _post(client).status_code == 403
    assert client.calls == []


def test_an_unknown_marker_is_a_404(client):
    client.answer["value"] = ("not_found", None)

    assert _post(client, marker_id=99).status_code == 404


@pytest.mark.parametrize("state", ["bad", "good"])
def test_a_bad_or_already_good_marker_is_a_409_that_names_its_state(client, state):
    client.answer["value"] = ("not_unverified", {"state": state})

    response = _post(client)

    assert response.status_code == 409
    assert response.json()["detail"]["state"] == state
    assert "refused" in response.json()["detail"]["result"]


@pytest.mark.parametrize("marker_id", ["0", "-1", "abc", str(2**63)])
def test_a_malformed_id_is_a_422_and_nothing_is_written(client, marker_id):
    assert _post(client, marker_id=marker_id).status_code == 422
    assert client.calls == []


def test_a_body_that_names_a_state_or_nothing_is_refused(client):
    assert _post(client, body={"approver": "alice", "state": "good"}).status_code == 422
    assert _post(client, body={}).status_code == 422
    assert client.calls == []


def test_an_unreachable_database_is_a_503(client, monkeypatch):
    import psycopg

    def broken(*args):
        raise psycopg.OperationalError("down")

    monkeypatch.setattr(db, "mark_marker_good", broken)

    assert _post(client).status_code == 503


# --- listing every marker ------------------------------------------------------


def test_the_listing_shows_each_markers_state_and_who_overrode_it(client, monkeypatch):
    rows = [
        {"id": 7, "service": "orders", "image": "i:2", "git_ref": None, "state": "good", "soak_result": "alert_firing",
         "recorded_at": WHEN, "overridden_by": "alice", "overridden_at": WHEN},
        {"id": 6, "service": "orders", "image": "i:1", "git_ref": "abc", "state": "bad", "soak_result": None,
         "recorded_at": WHEN, "overridden_by": None, "overridden_at": None},
    ]
    seen = []
    monkeypatch.setattr(db, "list_all_markers", lambda limit: seen.append(limit) or rows)

    response = client.get("/markers")

    assert response.status_code == 200
    markers = response.json()["markers"]
    assert [(m["id"], m["state"], m["overridden_by"]) for m in markers] == [(7, "good", "alice"), (6, "bad", None)]
    assert markers[0]["overridden_at"] == "2026-12-31T12:00:00+00:00"
    assert markers[0]["soak_result"] == "alert_firing"
    assert seen == [200]
    assert client.get("/markers?limit=0").status_code == 422
    assert client.get("/markers?limit=501").status_code == 422


# --- the statements ------------------------------------------------------------


class _Cursor:
    def __init__(self, rows, description=()):
        self._rows = rows
        self.description = description

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class _Column:
    def __init__(self, name):
        self.name = name


class _ScriptedPool:
    """Answers each execute from a queue of row lists and records the statements."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.executed: list[tuple[str, dict]] = []

    def connection(self):
        pool = self

        class _Conn:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=None):
                pool.executed.append((" ".join(sql.split()), params or {}))
                rows = pool.answers.pop(0) if pool.answers else []
                return _Cursor(rows, [_Column(n) for n in ("id", "service", "state", "overridden_by", "overridden_at")])

        return _Conn()


def test_the_update_is_conditional_on_the_marker_still_being_unverified(monkeypatch):
    pool = _ScriptedPool([(7, "orders", "good", "alice", WHEN)])
    monkeypatch.setattr(db, "pool", pool)

    outcome, row = db.mark_marker_good(7, "alice")

    assert outcome == "marked"
    assert row["overridden_by"] == "alice" and row["state"] == "good"
    sql, params = pool.executed[0]
    assert sql.startswith("UPDATE markers SET state = 'good'")
    assert "WHERE id = %(id)s AND state = 'unverified'" in sql
    assert "overridden_by = %(approver)s" in sql and "overridden_at = now()" in sql
    assert params == {"id": 7, "approver": "alice"}
    assert len(pool.executed) == 1


def test_a_marker_that_is_not_unverified_reports_its_state_and_is_not_touched(monkeypatch):
    pool = _ScriptedPool([], [("bad",)])
    monkeypatch.setattr(db, "pool", pool)

    assert db.mark_marker_good(7, "alice") == ("not_unverified", {"state": "bad"})
    assert [sql.split()[0] for sql, _ in pool.executed] == ["UPDATE", "SELECT"]


def test_an_unknown_marker_is_not_found(monkeypatch):
    monkeypatch.setattr(db, "pool", _ScriptedPool([], []))

    assert db.mark_marker_good(7, "alice") == ("not_found", None)
