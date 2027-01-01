"""The builtin driver: Phoenix's side of the builtin actuator service.

The HTTP layer is a fake `post`, so what is asserted is what would have been sent and how
every answer is read. Anything but a clean success is a failure, and nothing is retried.
"""

import pytest
import requests

from phoenix import actuator as actuator_module
from phoenix.actuator import Actuator, build_actuator
from phoenix.builtin_driver import BuiltinDriver, BuiltinDriverError, build_builtin_driver
from phoenix.test_actuator import FakeAudit, settings

URL = "http://actuator:8080"
SECRET = "the-actuator-secret"


class FakeResponse:
    def __init__(self, status=200, body=None, text=None):
        self.status_code = status
        self._body = {"ok": True} if body is None else body
        self.text = text

    def json(self):
        if self.text is not None:
            raise ValueError("not json")
        return self._body


class FakePost:
    def __init__(self, response=None, raises=None):
        self.calls = []
        self.response = response or FakeResponse()
        self.raises = raises

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.raises:
            raise self.raises
        return self.response


def driver(post, secret=SECRET, url=URL):
    return BuiltinDriver(url, secret, post=post)


# --- what is sent ---------------------------------------------------------------


@pytest.mark.parametrize("call, path, body", [
    (lambda d: d.restart("orders"), "/restart", {"service": "orders"}),
    (lambda d: d.redeploy("orders", "7"), "/redeploy", {"service": "orders", "marker_id": "7"}),
    (lambda d: d.set_config("orders", "POOL_SIZE", "20"), "/set-config",
     {"service": "orders", "key": "POOL_SIZE", "value": "20"}),
    (lambda d: d.keep("orders", "7"), "/keep", {"service": "orders", "marker_id": "7"}),
])
def test_each_operation_posts_its_fixed_path_and_body_with_the_bearer_secret(call, path, body):
    post = FakePost()

    result = call(driver(post))

    assert len(post.calls) == 1
    url, kwargs = post.calls[0]
    assert url == URL + path
    assert kwargs["json"] == body
    assert kwargs["headers"]["Authorization"] == f"Bearer {SECRET}"
    assert kwargs["timeout"] > 0
    assert kwargs["allow_redirects"] is False
    assert result["ok"] is True


def test_a_trailing_slash_on_the_url_does_not_double_up():
    post = FakePost()

    driver(post, url=URL + "/").restart("orders")

    assert post.calls[0][0] == URL + "/restart"


def test_the_timeout_is_a_finite_number_and_can_be_set():
    post = FakePost()

    BuiltinDriver(URL, SECRET, post=post, timeout=5).restart("orders")

    assert post.calls[0][1]["timeout"] == 5


# --- no secret, no request ---------------------------------------------------------


@pytest.mark.parametrize("secret", ["", "   ", None])
def test_without_a_secret_every_operation_is_refused_and_nothing_is_sent(secret):
    post = FakePost()
    d = driver(post, secret=secret)

    for call in (lambda: d.restart("orders"), lambda: d.redeploy("orders", "7"),
                 lambda: d.set_config("orders", "K", "v"), lambda: d.keep("orders", "7")):
        with pytest.raises(BuiltinDriverError, match="secret"):
            call()

    assert post.calls == []


# --- every answer that is not a clean success is a failure ------------------------------


@pytest.mark.parametrize("response", [
    FakeResponse(401, {"ok": False, "error": "missing or wrong secret"}),
    FakeResponse(503, {"ok": False, "error": "no secret"}),
    FakeResponse(409, {"ok": False, "error": "the retained image is not present"}),
    FakeResponse(500, {"ok": True}),
    FakeResponse(302, {"ok": True}),
    FakeResponse(201, {"ok": True}),
    FakeResponse(200, {"ok": False, "error": "no"}),
    FakeResponse(200, {"ok": "true"}),
    FakeResponse(200, {"ok": 1}),
    FakeResponse(200, {}),
    FakeResponse(200, {"status": "ok"}),
    FakeResponse(200, ["ok"]),
    FakeResponse(200, None, text="<html>proxy error</html>"),
])
def test_a_non_success_or_malformed_answer_raises(response):
    with pytest.raises(BuiltinDriverError):
        driver(FakePost(response)).restart("orders")


def test_the_services_reason_is_kept_for_the_audit_trail():
    response = FakeResponse(409, {"ok": False, "error": "the retained image for marker 7 is not present locally"})

    with pytest.raises(BuiltinDriverError, match="retained image"):
        driver(FakePost(response)).redeploy("orders", "7")


@pytest.mark.parametrize("error", [requests.Timeout("slow"), requests.ConnectionError("down"), OSError("x")])
def test_a_timeout_or_connection_error_raises_once_and_is_not_retried(error):
    post = FakePost(raises=error)

    with pytest.raises(BuiltinDriverError):
        driver(post).restart("orders")

    assert len(post.calls) == 1


def test_an_error_never_carries_the_secret():
    post = FakePost(raises=requests.ConnectionError(f"failed with header Bearer {SECRET}"))

    with pytest.raises(BuiltinDriverError) as caught:
        driver(post).restart("orders")

    assert SECRET not in str(caught.value)


# --- the driver table and the audited wrapper --------------------------------------------


def test_the_builtin_entry_of_the_driver_table_is_the_real_driver():
    s = settings_for_builtin()

    built = actuator_module.DRIVER_FACTORIES["builtin"](s.actuator)

    assert isinstance(built, BuiltinDriver)
    assert built.url == "http://actuator:8080" and built.has_secret


def test_the_real_factory_reads_the_resolved_secret_from_the_settings():
    s = settings_for_builtin()

    built = build_builtin_driver(s.actuator, post=(post := FakePost()))
    built.restart("orders")

    assert post.calls[0][1]["headers"]["Authorization"] == "Bearer tok"


def test_through_the_actuator_a_success_is_ok_and_a_failure_is_recorded_once_without_retry(tmp_path):
    s = settings_for_builtin(tmp_path)
    good, bad = FakePost(), FakePost(FakeResponse(409, {"ok": False, "error": "no image"}))
    audit = FakeAudit()

    ok = Actuator(build_builtin_driver(s.actuator, post=good), audit, s.services).redeploy(1, "orders", "7")
    failed = Actuator(build_builtin_driver(s.actuator, post=bad), audit, s.services).redeploy(1, "orders", "8")

    assert ok.ok is True and len(good.calls) == 1
    assert failed.ok is False and "no image" in failed.error and len(bad.calls) == 1


def test_keep_through_the_actuator_is_audited_like_the_other_operations(tmp_path):
    s = settings_for_builtin(tmp_path)
    audit = FakeAudit()

    outcome = Actuator(build_builtin_driver(s.actuator, post=FakePost()), audit, s.services).keep(1, "orders", "7")

    assert outcome.ok is True
    assert audit.types() == [actuator_module.STARTED, actuator_module.FINISHED]


def settings_for_builtin(tmp_path=None):
    import tempfile
    from pathlib import Path

    return settings(tmp_path or Path(tempfile.mkdtemp()))
