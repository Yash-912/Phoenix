"""The webhook driver: a signed request to the user's own pipeline.

Offline. The HTTP layer is a fake `post`, so nothing here touches a network.
"""

import copy
import hashlib
import hmac
import json
from datetime import datetime, timezone

import pytest
import requests
import yaml

from phoenix import actuator as actuator_module
from phoenix.actuator import CallContext, DriverUnavailable, call_context
from phoenix.config import ActuatorSettings, ConfigError, load_settings, webhook_url_problem
from phoenix.test_actuator import DOC, ENV, FakeAudit, settings
from phoenix.webhook_driver import WebhookDriver

SECRET = "s3cret-value"
URL = "https://hooks.example.com/phoenix"
NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
CTX = CallContext(incident_id=7, action_id="a" * 32, requested_at=NOW.isoformat())


class FakeResponse:
    def __init__(self, status=200):
        self.status_code = status


class FakePost:
    def __init__(self, status=200, raises=None):
        self.calls = []
        self.status, self.raises = status, raises

    def __call__(self, url, data, headers, timeout):
        self.calls.append({"url": url, "data": data, "headers": headers, "timeout": timeout})
        if self.raises:
            raise self.raises
        return FakeResponse(self.status)


IMAGE = "registry.example.com/orders:1.2"


class FakeMarkers:
    """The marker read. Returns a row for the marker it knows, None otherwise."""

    def __init__(self, row="default", raises=None):
        self.row = {"id": 42, "service": "orders", "image": IMAGE, "state": "good"} if row == "default" else row
        self.raises = raises
        self.asked = []

    def __call__(self, service, marker_id):
        self.asked.append((service, marker_id))
        if self.raises:
            raise self.raises
        return self.row


def driver(post=None, secret=SECRET, url=URL, markers=None):
    post = post if post is not None else FakePost()
    markers = markers if markers is not None else FakeMarkers()
    return WebhookDriver(ActuatorSettings("webhook", url, secret), post=post, clock=lambda: NOW,
                         read_marker=markers), post


def call(fn, *args):
    with call_context(CTX):
        return fn(*args)


def verify(sent, secret=SECRET):
    expected = "sha256=" + hmac.new(secret.encode(), sent["data"], hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sent["headers"]["X-Phoenix-Signature"])


def webhook_doc_path(tmp_path, **actuator):
    doc = copy.deepcopy(DOC)
    doc["actuator"] = {"driver": "webhook", "url": URL, "secret_env": "PHOENIX_ACTUATOR_SECRET", **actuator}
    path = tmp_path / "phoenix.yaml"
    path.write_text(yaml.safe_dump(doc))
    return path


# --- the request --------------------------------------------------------------

def test_a_redeploy_carries_service_action_marker_incident_and_timestamp():
    d, post = driver()

    call(d.redeploy, "orders", "m-42")

    (sent,) = post.calls
    assert sent["url"] == URL
    assert json.loads(sent["data"]) == {
        "service": "orders", "action": "redeploy", "image": IMAGE, "marker_id": "m-42", "incident_id": 7,
        "action_id": "a" * 32, "timestamp": int(NOW.timestamp()),
    }
    assert sent["headers"]["Content-Type"] == "application/json"


def test_the_image_is_read_from_the_marker_of_that_service_and_is_signed():
    markers = FakeMarkers()
    d, post = driver(markers=markers)

    call(d.keep, "orders", "m-42")

    assert markers.asked == [("orders", "m-42")]
    assert json.loads(post.calls[0]["data"])["image"] == IMAGE and verify(post.calls[0])


def test_restart_carries_no_image_and_reads_no_marker():
    markers = FakeMarkers()
    d, post = driver(markers=markers)

    call(d.restart, "orders")

    assert "image" not in json.loads(post.calls[0]["data"]) and markers.asked == []


@pytest.mark.parametrize("markers", [
    FakeMarkers(row=None),
    FakeMarkers(row={"id": 42, "service": "web", "image": IMAGE, "state": "good"}),
    FakeMarkers(row={"id": 42, "service": "orders", "image": "", "state": "good"}),
    FakeMarkers(row={"id": 42, "service": "orders", "image": "   ", "state": "good"}),
    FakeMarkers(row={"id": 42, "service": "orders", "image": None, "state": "good"}),
    FakeMarkers(row={"id": 42, "service": "orders", "state": "good"}),
    FakeMarkers(row="not a row"),
    FakeMarkers(raises=RuntimeError("store down")),
])
@pytest.mark.parametrize("action", ["redeploy", "keep"])
def test_an_unresolvable_marker_refuses_the_call_and_sends_nothing(markers, action):
    d, post = driver(markers=markers)

    with pytest.raises(DriverUnavailable, match="marker"):
        call(getattr(d, action), "orders", "m-42")

    assert post.calls == []


def test_restart_and_keep_are_carried_and_set_config_is_refused():
    d, post = driver()

    call(d.restart, "orders")
    call(d.keep, "orders", "m-1")

    assert [json.loads(c["data"])["action"] for c in post.calls] == ["restart", "keep"]
    assert "marker_id" not in json.loads(post.calls[0]["data"])
    with pytest.raises(DriverUnavailable, match="set_config"):
        call(d.set_config, "orders", "POOL_SIZE", "5")
    assert len(post.calls) == 2


def test_a_call_outside_an_actuator_call_is_refused_and_sends_nothing():
    d, post = driver()

    with pytest.raises(DriverUnavailable, match="incident"):
        d.redeploy("orders", "m-1")

    assert post.calls == []


# --- the signature ------------------------------------------------------------

def test_the_body_is_signed_with_hmac_sha256_in_a_header():
    d, post = driver()

    call(d.redeploy, "orders", "m-42")

    (sent,) = post.calls
    assert sent["headers"]["X-Phoenix-Signature"].startswith("sha256=")
    assert verify(sent)
    # an independent reference value, computed here and not by the driver
    reference = {"data": b'{"a":1}',
                 "headers": {"X-Phoenix-Signature": "sha256=" + hmac.new(b"k", b'{"a":1}', hashlib.sha256).hexdigest()}}
    assert verify(reference, "k") and not verify(reference, "other")


def test_the_timestamp_is_inside_the_signed_body_so_it_cannot_be_swapped():
    d, post = driver()
    call(d.redeploy, "orders", "m-42")
    (sent,) = post.calls

    body = json.loads(sent["data"])
    assert body["timestamp"] == int(NOW.timestamp())
    body["timestamp"] += 1
    tampered = {"data": json.dumps(body, sort_keys=True, separators=(",", ":")).encode(), "headers": sent["headers"]}

    assert verify(sent) and not verify(tampered)


def test_a_tampered_body_fails_verification():
    d, post = driver()
    call(d.redeploy, "orders", "m-42")
    (sent,) = post.calls

    tampered = {"data": sent["data"].replace(b"m-42", b"m-41"), "headers": sent["headers"]}

    assert tampered["data"] != sent["data"]
    assert not verify(tampered)


def test_the_wrong_secret_fails_verification():
    d, post = driver()
    call(d.restart, "orders")

    assert not verify(post.calls[0], "not-the-secret")


# --- the secret ---------------------------------------------------------------

@pytest.mark.parametrize("secret", ["", "   ", None])
def test_a_missing_or_blank_secret_refuses_the_call_and_sends_nothing(secret):
    d, post = driver(secret=secret)

    with pytest.raises(DriverUnavailable, match="secret"):
        call(d.restart, "orders")

    assert post.calls == []


def test_the_secret_comes_from_the_variable_named_in_config(tmp_path):
    loaded = load_settings(webhook_doc_path(tmp_path), {**ENV, "PHOENIX_ACTUATOR_SECRET": "from-the-env"})

    assert loaded.actuator.secret == "from-the-env"


def test_a_blank_secret_variable_stops_startup(tmp_path):
    with pytest.raises(ConfigError):
        load_settings(webhook_doc_path(tmp_path), {**ENV, "PHOENIX_ACTUATOR_SECRET": "  "})


# --- the URL ------------------------------------------------------------------

BAD_URLS = [
    "ftp://hooks.example.com/x", "file:///etc/passwd", "javascript:alert(1)", "//hooks.example.com/x",
    "https://user:pw@hooks.example.com/x", "https://user@hooks.example.com/x", "https:///x",
    "https://:443/x", "", "  ", "https://hooks.example.com/x y", "https://hooks.example.com/\nx",
    "https://hooks.example.com:notaport/x", "https://hooks.example.com/x#frag", None,
]


@pytest.mark.parametrize("url", BAD_URLS)
def test_an_invalid_url_is_rejected_by_the_validator_and_the_driver(url):
    assert webhook_url_problem(url)
    d, post = driver(url=url)

    with pytest.raises(DriverUnavailable, match="url"):
        call(d.restart, "orders")

    assert post.calls == []


def test_config_rejects_a_bad_webhook_url(tmp_path):
    with pytest.raises(ConfigError, match="url"):
        load_settings(webhook_doc_path(tmp_path, url="https://u:p@hooks.example.com/x"), ENV)


@pytest.mark.parametrize("url", ["https://hooks.example.com/x", "http://pipeline:8080/hook",
                                 "http://127.0.0.1:9000/h?t=1"])
def test_a_valid_url_is_accepted(url):
    assert webhook_url_problem(url) is None


# --- outcomes -----------------------------------------------------------------

def test_a_success_response_is_returned_without_claiming_the_state_changed():
    d, _ = driver(FakePost(202))

    assert call(d.redeploy, "orders", "m-1") == {"status_code": 202}


@pytest.mark.parametrize("status", [199, 301, 302, 400, 401, 403, 404, 500, 503])
def test_a_non_success_response_raises_and_is_not_followed_or_retried(status):
    d, post = driver(FakePost(status))

    with pytest.raises(DriverUnavailable, match=str(status)):
        call(d.restart, "orders")

    assert len(post.calls) == 1


def test_a_timeout_raises_once_without_a_retry_and_a_timeout_is_set():
    d, post = driver(FakePost(raises=requests.Timeout("slow")))

    with pytest.raises(DriverUnavailable, match="timed out"):
        call(d.restart, "orders")

    assert len(post.calls) == 1 and post.calls[0]["timeout"] > 0


def test_a_connection_error_raises_once():
    d, post = driver(FakePost(raises=requests.ConnectionError("refused")))

    with pytest.raises(DriverUnavailable):
        call(d.restart, "orders")

    assert len(post.calls) == 1


@pytest.mark.parametrize("fake", [FakePost(500), FakePost(raises=requests.Timeout(SECRET)),
                                  FakePost(raises=RuntimeError(SECRET))])
def test_no_error_message_contains_the_secret_or_the_signature(fake):
    d, post = driver(fake)

    with pytest.raises(Exception) as caught:
        call(d.restart, "orders")

    sig = post.calls[0]["headers"]["X-Phoenix-Signature"]
    assert SECRET not in str(caught.value) and sig not in str(caught.value)


# --- through the Actuator -----------------------------------------------------

def actuator_with(post, tmp_path):
    loaded = load_settings(webhook_doc_path(tmp_path), ENV)
    audit = FakeAudit()
    act = actuator_module.build_actuator(loaded, audit, read_state=lambda s: None)  # the real driver table
    act._driver._post = post
    act._driver._read_marker = FakeMarkers()
    return act, audit


def test_the_real_table_builds_a_webhook_driver(tmp_path):
    act, _ = actuator_with(FakePost(), tmp_path)

    assert isinstance(act._driver, WebhookDriver)


def test_a_redeploy_through_the_actuator_carries_its_incident_and_action_id(tmp_path):
    post = FakePost()
    act, audit = actuator_with(post, tmp_path)

    outcome = act.redeploy(12, "orders", "m-9")

    body = json.loads(post.calls[0]["data"])
    assert outcome.ok and body["incident_id"] == 12 and body["action_id"] == outcome.action_id
    assert verify(post.calls[0], ENV["PHOENIX_ACTUATOR_SECRET"])
    assert audit.types() == [actuator_module.STARTED, actuator_module.FINISHED]


@pytest.mark.parametrize("make_fake", [lambda: FakePost(500), lambda: FakePost(raises=requests.Timeout("t"))])
def test_a_failure_is_recorded_once_and_reported_not_ok(make_fake, tmp_path):
    fake = make_fake()
    act, audit = actuator_with(fake, tmp_path)

    outcome = act.restart(3, "orders")

    assert outcome.ok is False and len(fake.calls) == 1
    assert audit.types() == [actuator_module.STARTED, actuator_module.FINISHED]
    assert audit.rows[1][2]["ok"] is False and audit.rows[1][2]["error"]


def test_an_accepted_request_is_not_a_verified_result(tmp_path):
    act, audit = actuator_with(FakePost(200), tmp_path)

    outcome = act.restart(3, "orders")

    assert outcome.ok
    assert "verified" not in json.dumps(outcome.result) and "verified" not in json.dumps(audit.rows[1][2])


def test_recovery_reads_the_real_state_and_never_calls_the_webhook(tmp_path):
    post = FakePost()
    act, audit = actuator_with(post, tmp_path)
    audit.append(3, actuator_module.STARTED, {"action_id": "x", "operation": "restart", "service": "orders",
                                              "requested_at": NOW.isoformat()})
    act._read_state = lambda service: {"State": {"Running": True, "StartedAt": "2027-01-01T13:00:00Z"}}

    (recovered,) = act.recover()

    assert post.calls == []
    assert recovered.outcome == "verified"  # by the container's own state, not by the webhook's word


def test_recovery_escalates_when_the_real_state_does_not_bear_it_out(tmp_path):
    post = FakePost()
    act, audit = actuator_with(post, tmp_path)
    audit.append(3, actuator_module.STARTED, {"action_id": "x", "operation": "restart", "service": "orders",
                                              "requested_at": NOW.isoformat()})
    act._read_state = lambda service: {"State": {"Running": True, "StartedAt": "2027-01-01T11:00:00Z"}}

    (recovered,) = act.recover()

    assert post.calls == [] and recovered.outcome == "escalated"
