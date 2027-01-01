"""POST /deployments with the builtin driver: the marker is recorded first, then keep is asked for.

The marker record is the source of truth for the history, so a keep that fails never
undoes it and never hides it: the response is still 201 (a retry would record a second
marker) but carries `keep_error`, and a record that failed never triggers keep.
"""

import os

os.environ.setdefault("DATABASE_URL", "postgresql://phoenix_app:test@localhost:1/phoenix")

import pytest
import psycopg

import main
from phoenix import actuator as actuator_module
from phoenix import keep_on_record
from test_deployments_endpoint import TOKEN, _post, client  # noqa: F401 - the fixture


class FakeKeepDriver:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail

    def keep(self, service, marker_id):
        self.calls.append((service, marker_id))
        if self.fail:
            raise self.fail
        return {"ok": True}


@pytest.fixture
def keeper(client, monkeypatch):
    driver = FakeKeepDriver()
    monkeypatch.setitem(actuator_module.DRIVER_FACTORIES, "builtin", lambda s: driver)
    return driver


def test_recording_a_marker_triggers_keep_for_that_marker(client, keeper):
    response = _post(client, {"service": "orders", "image": "shop/orders:v2"})

    assert response.status_code == 201
    assert keeper.calls == [("orders", "5")]
    assert "keep_error" not in response.json()


def test_a_failed_keep_leaves_the_marker_recorded_and_says_so(client, keeper):
    keeper.fail = RuntimeError("actuator down")

    response = _post(client, {"service": "orders", "image": "shop/orders:v2"})

    assert response.status_code == 201
    assert response.json()["id"] == 5
    assert "actuator down" in response.json()["keep_error"]
    assert client.calls == [("orders", "shop/orders:v2", None, {})]


def test_a_marker_that_could_not_be_recorded_triggers_no_keep(client, keeper, monkeypatch):
    def fail(*_):
        raise psycopg.OperationalError("down")

    monkeypatch.setattr(main.db, "record_marker", fail)

    response = _post(client, {"service": "orders", "image": "shop/orders:v2"})

    assert response.status_code == 503
    assert keeper.calls == []
    assert "keep_error" not in response.json()


@pytest.mark.parametrize("body", [{"service": "payments", "image": "x:1"},
                                  {"service": "orders", "image": "x:1", "config": {"NOT_LISTED": "1"}}])
def test_a_refused_request_triggers_no_keep(client, keeper, body):
    assert _post(client, body).status_code == 422
    assert keeper.calls == []


def test_an_unauthorised_request_triggers_no_keep(client, keeper):
    assert _post(client, token="wrong").status_code == 401
    assert keeper.calls == []


def test_a_keep_that_raises_unexpectedly_never_fails_the_request(client, monkeypatch):
    monkeypatch.setattr(keep_on_record, "keep_recorded_marker", lambda *a, **k: (_ for _ in ()).throw(ValueError("x")))

    response = _post(client, {"service": "orders", "image": "shop/orders:v2"})

    assert response.status_code == 201
    assert "keep_error" in response.json()
