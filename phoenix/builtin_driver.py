"""The builtin driver: Phoenix's side of the builtin actuator service.

It implements the Actuator's Driver protocol by calling the service's four fixed
endpoints over HTTP. Phoenix holds no Docker access; the service does.

- The bearer secret is the one phoenix.yaml names (token_env), already read when the
  configuration loaded. A blank secret means every call is refused before any request
  is made: nothing is ever sent unauthenticated.
- One request per call, with a timeout, no redirects and no retry. A failure raises and
  the audited wrapper in phoenix.actuator records it once.
- Only HTTP 200 with a JSON object whose "ok" is the boolean true is a success. Every
  other answer, and any error in reaching the service, is a failure. Error text never
  includes the secret or the request's headers.
"""

from __future__ import annotations

from typing import Any, Callable

import requests

from phoenix.config import ActuatorSettings

# The service runs up to two docker commands per call, each limited to 120 seconds.
DEFAULT_TIMEOUT_SECONDS = 300
MAX_REASON = 200


class BuiltinDriverError(RuntimeError):
    """The actuator service did not carry the call out."""


class BuiltinDriver:
    def __init__(self, url: str, secret: str | None, post: Callable[..., Any] = requests.post,
                 timeout: float = DEFAULT_TIMEOUT_SECONDS):
        self.url = url
        self._secret = secret
        self._post = post
        self._timeout = timeout

    @property
    def has_secret(self) -> bool:
        return isinstance(self._secret, str) and bool(self._secret.strip())

    # -- the Driver protocol -------------------------------------------------

    def restart(self, service: str) -> dict:
        return self._call("/restart", {"service": service})

    def redeploy(self, service: str, marker_id: str) -> dict:
        return self._call("/redeploy", {"service": service, "marker_id": marker_id})

    def set_config(self, service: str, key: str, value: str) -> dict:
        return self._call("/set-config", {"service": service, "key": key, "value": value})

    def keep(self, service: str, marker_id: str) -> dict:
        return self._call("/keep", {"service": service, "marker_id": marker_id})

    # -- one request ---------------------------------------------------------

    def _call(self, path: str, body: dict) -> dict:
        if not self.has_secret:
            raise BuiltinDriverError("the actuator secret is not set, so nothing was sent")
        try:
            response = self._post(
                self.url.rstrip("/") + path,
                json=body,
                headers={"Authorization": f"Bearer {self._secret}"},
                timeout=self._timeout,
                allow_redirects=False,
            )
        except Exception as exc:  # noqa: BLE001 - the exception text can echo request details
            raise BuiltinDriverError(f"the actuator could not be reached ({type(exc).__name__})") from None

        try:
            answer = response.json()
        except Exception:  # noqa: BLE001
            answer = None
        status = getattr(response, "status_code", None)
        if status == 200 and isinstance(answer, dict) and answer.get("ok") is True:
            return answer
        raise BuiltinDriverError(_failure(status, answer))


def _failure(status, answer) -> str:
    reason = answer.get("error") if isinstance(answer, dict) else None
    if isinstance(reason, str) and reason.strip():
        return f"the actuator refused or failed the call (HTTP {status}): {reason.strip()[:MAX_REASON]}"
    return f"the actuator gave an unusable answer (HTTP {status})"


def build_builtin_driver(settings: ActuatorSettings, post: Callable[..., Any] = requests.post) -> BuiltinDriver:
    return BuiltinDriver(settings.url, settings.secret, post=post)
