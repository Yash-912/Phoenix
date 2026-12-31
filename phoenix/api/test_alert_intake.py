"""Alert intake: only a listed service with an allowlisted name opens an incident.

The webhook is driven through the real app with the database calls replaced by a fake
that records what was written. Settings come from a real phoenix.yaml read by the real
loader, so the service list, the label key and the allowlist are the configured ones.
"""

import os

os.environ.setdefault("DATABASE_URL", "postgresql://phoenix_app:test@localhost:1/phoenix")

import pytest
import yaml
from fastapi.testclient import TestClient

import db
import main
from phoenix.config import load_settings

BASE = {
    "backends": {"prometheus": "http://prometheus:9090", "loki": "http://loki:3100",
                 "compose": {"project": "shop", "file": "/compose/docker-compose.yml"}},
    "services": [{"name": "orders"}, {"name": "storefront", "alert_label_value": "web"}],
    "actuator": {"driver": "builtin", "url": "http://actuator:8080", "token_env": "PHOENIX_ACTUATOR_TOKEN"},
}


class FakeDb:
    def __init__(self):
        self.opened, self.resolved, self.ignored = [], [], []

    def upsert_active_incident(self, service_name, alertname, severity, raw_payload):
        self.opened.append((service_name, alertname, severity))
        return 7, True

    def resolve_incident(self, service_name, alertname):
        self.resolved.append((service_name, alertname))
        return None

    def record_ignored_alert(self, service_name, alertname, severity, reason, raw_payload):
        self.ignored.append({"service": service_name, "alertname": alertname, "reason": reason, "payload": raw_payload})


@pytest.fixture
def make_client(tmp_path, monkeypatch):
    monkeypatch.setenv("PHOENIX_ACTUATOR_TOKEN", "t")
    fake = FakeDb()
    for name in ("upsert_active_incident", "resolve_incident", "record_ignored_alert"):
        monkeypatch.setattr(db, name, getattr(fake, name), raising=False)

    def build(alerts=None):
        path = tmp_path / "phoenix.yaml"
        path.write_text(yaml.safe_dump({**BASE, **({"alerts": alerts} if alerts else {})}))
        main.app.state.settings = load_settings(path)
        return TestClient(main.app), fake

    yield build
    if hasattr(main.app.state, "settings"):
        del main.app.state.settings


def alert(labels, status="firing"):
    return {"status": status, "labels": labels, "startsAt": "2026-12-31T10:00:00Z"}


def post(client, *alerts):
    return client.post("/webhooks/alertmanager", json={
        "version": "4", "groupKey": "g", "status": "firing", "receiver": "phoenix", "alerts": list(alerts)})


def test_a_listed_service_with_an_allowlisted_name_opens_an_incident(make_client):
    client, fake = make_client()
    response = post(client, alert({"alertname": "HighLatency", "service": "orders", "severity": "high"}))
    assert response.status_code == 200
    assert fake.opened == [("orders", "HighLatency", "high")]
    assert fake.ignored == []


def test_a_service_is_matched_by_its_alert_label_value_and_stored_by_its_name(make_client):
    client, fake = make_client()
    post(client, alert({"alertname": "ServiceDown", "service": "web"}))
    assert fake.opened == [("storefront", "ServiceDown", "unknown")]


def test_an_unlisted_service_is_stored_as_ignored_with_its_reason(make_client):
    client, fake = make_client()
    response = post(client, alert({"alertname": "HighLatency", "service": "billing"}))
    assert response.status_code == 200
    assert fake.opened == []
    assert len(fake.ignored) == 1
    assert fake.ignored[0]["service"] == "billing"
    assert "billing" in fake.ignored[0]["reason"] and "not listed" in fake.ignored[0]["reason"]


def test_a_name_off_the_allowlist_is_stored_as_ignored_with_its_reason(make_client):
    client, fake = make_client()
    post(client, alert({"alertname": "DiskAlmostFull", "service": "orders"}))
    assert fake.opened == []
    assert "DiskAlmostFull" in fake.ignored[0]["reason"] and "allowlist" in fake.ignored[0]["reason"]


def test_an_alert_with_no_service_label_is_ignored_and_the_webhook_succeeds(make_client):
    client, fake = make_client()
    response = post(client, alert({"alertname": "HighLatency"}))
    assert response.status_code == 200
    assert fake.opened == []
    assert fake.ignored[0]["service"] is None
    assert "no 'service' label" in fake.ignored[0]["reason"]


def test_an_alert_with_no_alertname_is_ignored_not_rejected(make_client):
    client, fake = make_client()
    response = post(client, alert({"service": "orders"}))
    assert response.status_code == 200
    assert fake.opened == [] and "alertname" in fake.ignored[0]["reason"]


def test_the_service_label_key_is_configurable(make_client):
    client, fake = make_client({"service_label": "app"})
    post(client, alert({"alertname": "HighLatency", "app": "orders"}),
         alert({"alertname": "HighLatency", "service": "orders"}))
    assert fake.opened == [("orders", "HighLatency", "unknown")]
    assert "no 'app' label" in fake.ignored[0]["reason"]


def test_user_additions_to_the_allowlist_are_honoured_and_defaults_kept(make_client):
    client, fake = make_client({"extra_names": ["DiskAlmostFull"]})
    post(client, alert({"alertname": "DiskAlmostFull", "service": "orders"}),
         alert({"alertname": "HighErrorRate", "service": "orders"}),
         alert({"alertname": "Other", "service": "orders"}))
    assert [o[1] for o in fake.opened] == ["DiskAlmostFull", "HighErrorRate"]
    assert len(fake.ignored) == 1


def test_a_batch_is_classified_alert_by_alert_and_reported(make_client):
    client, fake = make_client()
    body = post(client,
                alert({"alertname": "HighLatency", "service": "orders"}),
                alert({"alertname": "HighLatency", "service": "nope"})).json()
    assert body["processed"] == 2
    assert body["results"][0] == {"incident_id": 7, "created": True}
    assert body["results"][1]["ignored"] is True and "not listed" in body["results"][1]["reason"]


def test_a_resolved_notification_for_an_ignored_alert_never_errors(make_client):
    client, fake = make_client()
    response = post(client,
                    alert({"alertname": "HighLatency", "service": "nope"}, "resolved"),
                    alert({"alertname": "HighLatency"}, "resolved"),
                    alert({"alertname": "Other", "service": "orders"}, "resolved"))
    assert response.status_code == 200
    assert fake.resolved == []
    assert all(r["ignored"] for r in response.json()["results"])


def test_a_resolved_notification_for_a_listed_alert_still_resolves(make_client):
    client, fake = make_client()
    post(client, alert({"alertname": "HighLatency", "service": "orders"}, "resolved"))
    assert fake.resolved == [("orders", "HighLatency")]


def test_an_alert_with_an_unknown_status_is_not_opened(make_client):
    client, fake = make_client()
    response = post(client, alert({"alertname": "HighLatency", "service": "orders"}, "weird"))
    assert response.status_code == 200
    assert fake.opened == [] and fake.resolved == []


def test_no_loaded_settings_fails_closed_and_opens_nothing(make_client):
    client, fake = make_client()
    del main.app.state.settings
    response = post(client, alert({"alertname": "HighLatency", "service": "orders"}))
    assert response.status_code == 503
    assert fake.opened == []


def test_overlong_label_values_are_cut_before_they_go_into_a_reason(make_client):
    client, fake = make_client()
    post(client, alert({"alertname": "HighLatency", "service": "x" * 5000}))
    assert len(fake.ignored[0]["reason"]) < 400


def test_the_dashboard_lists_ignored_alerts_with_their_reasons(make_client, monkeypatch):
    client, _ = make_client()
    rows = [{"id": 1, "service_name": "billing", "alertname": "HighLatency", "severity": "high",
             "reason": "service 'billing' is not listed in phoenix.yaml", "seen_count": 2,
             "first_seen_at": "2026-12-31T10:00:00+00:00", "last_seen_at": "2026-12-31T10:05:00+00:00"}]
    monkeypatch.setattr(db, "list_ignored_alerts", lambda limit: rows[:limit], raising=False)
    body = client.get("/alerts/ignored").json()
    assert body["ignored"][0]["reason"].startswith("service 'billing'")
