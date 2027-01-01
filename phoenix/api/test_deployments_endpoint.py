"""POST /deployments and GET /deployments/{service}: who may record a marker, and what is refused.

The database is replaced by a fake, so these check the gate in front of it (the token, the
service and config-key checks, the request shape) and what is handed to the store. The SQL
itself is checked by the statement tests at the bottom.
"""

import os

os.environ.setdefault("DATABASE_URL", "postgresql://phoenix_app:test@localhost:1/phoenix")

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import db
import main
from phoenix.config import load_settings

TOKEN = "deployments-token-for-tests"
APPROVAL_TOKEN = "approval-token-for-tests"

CONFIG_YAML = """
backends: {prometheus: "http://p:9090", loki: "http://l:3100", compose: {project: shop, file: /c.yml}}
services:
  - name: orders
    config_keys: [POOL_SIZE, MODE]
  - name: storefront
actuator: {driver: builtin, url: "http://actuator:8080", token_env: ACT}
"""


@pytest.fixture
def client(monkeypatch, tmp_path):
    path = tmp_path / "phoenix.yaml"
    path.write_text(CONFIG_YAML, encoding="utf-8")
    main.app.state.settings = load_settings(path, {"ACT": "x"})
    monkeypatch.setenv("PHOENIX_DEPLOYMENTS_TOKEN", TOKEN)
    monkeypatch.setenv("PHOENIX_APPROVAL_TOKEN", APPROVAL_TOKEN)
    calls: list[tuple] = []
    listed: list[dict] = []

    def record_marker(service, image, git_ref, config):
        calls.append((service, image, git_ref, config))
        return {"id": 5, "service": service, "state": "unverified",
                "recorded_at": datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc), "replaces_id": 4}

    def list_markers(service, limit):
        calls.append(("list", service, limit))
        return listed

    # Recording a marker asks the builtin actuator to keep; here it is a fake that accepts,
    # so no test in this file reaches for the network. test_deployments_keep.py covers keep.
    from phoenix import actuator as actuator_module

    class _AcceptsKeep:
        def keep(self, service, marker_id):
            return {"ok": True}

    monkeypatch.setitem(actuator_module.DRIVER_FACTORIES, "builtin", lambda settings: _AcceptsKeep())
    monkeypatch.setattr(db, "record_marker", record_marker)
    monkeypatch.setattr(db, "list_markers", list_markers)
    test_client = TestClient(main.app)
    test_client.calls = calls
    test_client.listed = listed
    yield test_client
    if hasattr(main.app.state, "settings"):
        del main.app.state.settings


def _post(client, body=None, token=TOKEN):
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    payload = body if body is not None else {"service": "orders", "image": "shop/orders:v2"}
    return client.post("/deployments", json=payload, headers=headers)


def test_a_valid_call_records_a_marker_and_returns_its_id_state_and_time(client):
    response = _post(client, {"service": "orders", "image": "shop/orders:v2", "git_ref": "abc123",
                              "config": {"POOL_SIZE": "20"}})

    assert response.status_code == 201
    assert response.json() == {"id": 5, "service": "orders", "state": "unverified",
                               "recorded_at": "2026-12-31T12:00:00+00:00", "replaces": 4}
    assert client.calls == [("orders", "shop/orders:v2", "abc123", {"POOL_SIZE": "20"})]


def test_git_ref_and_config_are_optional(client):
    assert _post(client).status_code == 201
    assert client.calls == [("orders", "shop/orders:v2", None, {})]


def test_with_no_token_configured_the_endpoint_refuses_everything(client, monkeypatch):
    monkeypatch.delenv("PHOENIX_DEPLOYMENTS_TOKEN")

    assert _post(client).status_code == 503
    assert _post(client, token="").status_code == 503
    assert client.calls == []


def test_a_blank_token_configuration_is_the_same_as_none(client, monkeypatch):
    monkeypatch.setenv("PHOENIX_DEPLOYMENTS_TOKEN", "   ")

    assert _post(client, token="   ").status_code == 503
    assert client.calls == []


def test_a_missing_or_wrong_token_is_refused(client):
    assert _post(client, token=None).status_code == 401
    assert _post(client, token="guessed").status_code == 401
    assert _post(client, token=TOKEN + "x").status_code == 401
    assert client.calls == []


def test_the_approval_token_does_not_open_the_deployments_endpoint(client):
    assert _post(client, token=APPROVAL_TOKEN).status_code == 401
    assert client.calls == []


def test_the_token_is_checked_before_the_body(client, monkeypatch):
    monkeypatch.delenv("PHOENIX_DEPLOYMENTS_TOKEN")
    assert client.post("/deployments", json={"nonsense": 1}).status_code == 503

    monkeypatch.setenv("PHOENIX_DEPLOYMENTS_TOKEN", TOKEN)
    assert client.post("/deployments", json={"nonsense": 1}).status_code == 401


def test_the_token_is_compared_in_constant_time(client, monkeypatch):
    compared = []
    real = main.hmac.compare_digest

    def spy(a, b):
        compared.append((a, b))
        return real(a, b)

    monkeypatch.setattr(main.hmac, "compare_digest", spy)

    _post(client, token="guessed")

    assert compared and compared[0][1] == f"Bearer {TOKEN}".encode()


def test_an_unknown_service_is_rejected(client):
    response = _post(client, {"service": "payments", "image": "shop/payments:v1"})

    assert response.status_code == 422
    assert "payments" in response.text
    assert client.calls == []


def test_a_config_key_not_listed_for_the_service_is_rejected(client):
    response = _post(client, {"service": "orders", "image": "shop/orders:v2",
                              "config": {"POOL_SIZE": "20", "DB_PASSWORD": "hunter2"}})

    assert response.status_code == 422
    assert "DB_PASSWORD" in response.text
    assert "hunter2" not in response.text
    assert client.calls == []


def test_a_service_with_no_listed_keys_accepts_no_config(client):
    assert _post(client, {"service": "storefront", "image": "i:1", "config": {"POOL_SIZE": "1"}}).status_code == 422
    assert client.calls == []


@pytest.mark.parametrize("body", [
    {"service": "orders"},
    {"image": "shop/orders:v2"},
    {"service": "orders", "image": ""},
    {"service": "orders", "image": "has space"},
    {"service": "orders", "image": "a;rm -rf /"},
    {"service": "orders", "image": "i:1", "git_ref": "bad ref"},
    {"service": "orders", "image": "i:1", "config": {"POOL_SIZE": 20}},
    {"service": "orders", "image": "i:1", "config": {"POOL_SIZE": "a\nb"}},
    {"service": "orders", "image": "i:1", "config": ["POOL_SIZE"]},
    {"service": "orders", "image": "i:1", "state": "good"},
])
def test_a_malformed_body_is_rejected(client, body):
    assert _post(client, body).status_code == 422
    assert client.calls == []


def test_a_caller_cannot_choose_the_state_or_the_replaced_marker(client):
    response = _post(client, {"service": "orders", "image": "i:1", "state": "good", "replaces": 1})

    assert response.status_code == 422
    assert client.calls == []


def test_an_unreachable_database_is_a_503_not_a_recorded_marker(client, monkeypatch):
    import psycopg

    def broken(*args):
        raise psycopg.OperationalError("down")

    monkeypatch.setattr(db, "record_marker", broken)

    assert _post(client).status_code == 503


def test_no_loaded_configuration_refuses_everything(client):
    del main.app.state.settings

    assert _post(client).status_code == 503
    assert client.calls == []


# --- listing -----------------------------------------------------------------


def test_the_listing_returns_the_stores_rows_in_the_order_given_newest_first(client):
    client.listed.extend([
        {"id": 5, "service": "orders", "image": "i:2", "git_ref": None, "config": {}, "state": "unverified",
         "recorded_at": datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc), "replaces_id": 4},
        {"id": 4, "service": "orders", "image": "i:1", "git_ref": "abc", "config": {"MODE": "a"}, "state": "good",
         "recorded_at": datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc), "replaces_id": None},
    ])

    response = client.get("/deployments/orders")

    assert response.status_code == 200
    markers = response.json()["markers"]
    assert [m["id"] for m in markers] == [5, 4]
    assert markers[0]["replaces"] == 4 and markers[1]["replaces"] is None
    assert markers[1]["state"] == "good" and markers[1]["config"] == {"MODE": "a"}
    assert client.calls == [("list", "orders", 50)]


def test_the_listing_of_an_unknown_service_is_a_404(client):
    assert client.get("/deployments/payments").status_code == 404
    assert client.calls == []


def test_the_listing_limit_is_bounded(client):
    assert client.get("/deployments/orders?limit=0").status_code == 422
    assert client.get("/deployments/orders?limit=501").status_code == 422
    assert client.get("/deployments/orders?limit=7").status_code == 200
    assert client.calls == [("list", "orders", 7)]


# --- the statements ----------------------------------------------------------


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


class _FakePool:
    def __init__(self, rows):
        self.rows = rows
        self.executed: list[tuple[str, dict]] = []
        self.transactions = 0

    def connection(self):
        pool = self

        class _Conn:
            def __enter__(self):
                pool.transactions += 1
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=None):
                pool.executed.append((" ".join(sql.split()), params or {}))
                names = ["id", "service", "state", "recorded_at", "replaces_id"]
                return _Cursor(pool.rows, [_Column(n) for n in names])

        return _Conn()


def test_recording_always_inserts_unverified_and_links_the_marker_it_replaced(monkeypatch):
    when = datetime(2026, 12, 31, tzinfo=timezone.utc)
    pool = _FakePool([(5, "orders", "unverified", when, 4)])
    monkeypatch.setattr(db, "pool", pool)

    row = db.record_marker("orders", "i:2", None, {"MODE": "a"})

    assert row == {"id": 5, "service": "orders", "state": "unverified", "recorded_at": when, "replaces_id": 4}
    insert = [sql for sql, _ in pool.executed if sql.startswith("INSERT INTO markers")]
    assert len(insert) == 1
    columns = insert[0].split("VALUES")[0]
    assert "state" not in columns  # the column default, unverified, is the only way in
    assert "good" not in insert[0] and "bad" not in insert[0]
    assert "replaces_id" in columns and "FROM markers WHERE service" in insert[0]
    assert pool.transactions == 1  # the lock and the insert share one transaction
    assert any("pg_advisory_xact_lock" in sql for sql, _ in pool.executed)


def test_listing_orders_newest_first_with_the_id_as_tiebreak(monkeypatch):
    pool = _FakePool([])
    monkeypatch.setattr(db, "pool", pool)

    db.list_markers("orders", 10)

    sql, params = pool.executed[0]
    assert "FROM markers WHERE service = %(service)s ORDER BY recorded_at DESC, id DESC LIMIT %(limit)s" in sql
    assert params == {"service": "orders", "limit": 10}
