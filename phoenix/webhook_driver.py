"""The webhook driver: hand the action to the user's own pipeline with a signed request.

Phoenix holds no Docker power with this driver. It POSTs one JSON body to the
configured URL and the user's pipeline does the work with its own credentials.

The request (what a receiver implements):

- Body: canonical JSON (keys sorted, no spaces, ASCII) with service, action
  (restart, redeploy or keep), incident_id, action_id, timestamp (unix seconds when
  sent) and, for redeploy and keep, marker_id and image (the image the marker
  recorded for that service, read from the markers table; restart has no image).
- Header `X-Phoenix-Signature: sha256=<hex>`, the HMAC-SHA256 of the exact body bytes
  with the shared secret. The timestamp is inside the body, so it is signed.
  A receiver verifies over the raw bytes it received, with a constant-time compare,
  and should reject a timestamp outside a window it chooses.

One attempt, no retry. Any response that is not 2xx (redirects are not followed), a
timeout or a connection error raises DriverUnavailable, which the Actuator records
once as a failed outcome. A 2xx only means the pipeline accepted the request: this
driver never reports the state as changed, and the verifier reads the real state.

Fails closed: a blank secret, a URL that does not validate, or a call made outside an
Actuator call (no incident) sends nothing. The secret and the signature never appear
in an error message or a log.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

import requests

from phoenix.actuator import DriverUnavailable, current_call
from phoenix.config import ActuatorSettings, webhook_url_problem

SIGNATURE_HEADER = "X-Phoenix-Signature"
TIMEOUT_SECONDS = 10


def _post(url: str, data: bytes, headers: dict, timeout: float):
    return requests.post(url, data=data, headers=headers, timeout=timeout, allow_redirects=False)


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


class WebhookDriver:
    def __init__(self, settings: ActuatorSettings, post: Callable[..., Any] = _post,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 timeout: float = TIMEOUT_SECONDS,
                 read_marker: Callable[[str, str], Any] | None = None):
        self._read_marker = read_marker
        self._url = settings.url
        self._secret = settings.secret
        self._post = post
        self._clock = clock
        self._timeout = timeout

    def restart(self, service: str) -> Any:
        return self._send("restart", service)

    def redeploy(self, service: str, marker_id: str) -> Any:
        return self._send("redeploy", service, marker_id=marker_id)

    def keep(self, service: str, marker_id: str) -> Any:
        return self._send("keep", service, marker_id=marker_id)

    def _image_of(self, service: str, marker_id: str) -> str:
        """The image the marker recorded for this service. Anything less than that refuses the call."""
        reader = self._read_marker
        if reader is None:
            from phoenix.graph.marker_store import get_marker as reader
        try:
            marker = reader(service, marker_id)
        except Exception as exc:  # noqa: BLE001 - the message is the class name only
            raise DriverUnavailable(
                f"the marker could not be read ({type(exc).__name__}), so nothing was sent") from None
        if not isinstance(marker, Mapping) or marker.get("service") != service:
            raise DriverUnavailable("the marker does not exist for this service, so nothing was sent")
        image = marker.get("image")
        if not isinstance(image, str) or not image.strip():
            raise DriverUnavailable("the marker has no image, so nothing was sent")
        return image

    def set_config(self, service: str, key: str, value: str) -> Any:
        raise DriverUnavailable("the webhook driver does not carry set_config, so nothing was done")

    def _send(self, action: str, service: str, **extra) -> dict:
        problem = webhook_url_problem(self._url)
        if problem:
            raise DriverUnavailable(f"the webhook url is not usable ({problem}), so nothing was sent")
        if not isinstance(self._secret, str) or not self._secret.strip():
            raise DriverUnavailable("the webhook secret is missing or blank, so nothing was sent unsigned")
        context = current_call()
        if context is None:
            raise DriverUnavailable("no incident is attached to this call, so nothing was sent")

        if "marker_id" in extra:
            extra["image"] = self._image_of(service, extra["marker_id"])

        payload = {"service": service, "action": action, "incident_id": context.incident_id,
                   "action_id": context.action_id, "timestamp": int(self._clock().timestamp()), **extra}
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json", SIGNATURE_HEADER: sign(self._secret, body)}

        try:
            response = self._post(self._url, data=body, headers=headers, timeout=self._timeout)
        except requests.Timeout:
            raise DriverUnavailable(f"the webhook timed out after {self._timeout}s") from None
        except requests.RequestException as exc:
            raise DriverUnavailable(f"the webhook could not be reached: {type(exc).__name__}") from None
        except Exception as exc:  # noqa: BLE001 - the message is never the exception's text
            raise DriverUnavailable(f"the webhook call failed: {type(exc).__name__}") from None

        status = getattr(response, "status_code", None)
        if not isinstance(status, int) or not 200 <= status < 300:
            raise DriverUnavailable(f"the webhook answered {status}, so the action is not confirmed")
        return {"status_code": status}
