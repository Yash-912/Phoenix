"""The actuator's four endpoints.

POST /restart, /redeploy, /set-config and /keep, each behind a bearer secret. Nothing
else is served (no docs, no schema, no health route). The secret is compared in constant
time and is checked before the body is read; with no secret configured every call is
refused. Every field is a strict-pattern string and unknown fields are refused, so an
image, a command or a path cannot be sent.

Run it with: uvicorn --factory phoenix.actuator_service.app:create_app_from_env
"""

from __future__ import annotations

import hmac
import logging
import os

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from phoenix.actuator_service.config import ServiceConfig, load_config
from phoenix.actuator_service.runner import run_command
from phoenix.actuator_service.service import ActuatorService, Refused, Runner

log = logging.getLogger("phoenix.actuator_service")

_NAME = r"^[A-Za-z0-9][A-Za-z0-9_.-]*$"
_KEY = r"^[A-Za-z_][A-Za-z0-9_]*$"
_MARKER = r"^[0-9]{1,18}$"
_VALUE = r"^[A-Za-z0-9_.,:/@+=-]{1,256}$"


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ServiceCall(_Body):
    service: str = Field(pattern=_NAME, max_length=128)


class MarkerCall(ServiceCall):
    marker_id: str = Field(pattern=_MARKER)


class SetConfigCall(ServiceCall):
    key: str = Field(pattern=_KEY, max_length=128)
    value: str = Field(pattern=_VALUE)


def create_app(config: ServiceConfig, runner: Runner, secret: str | None) -> FastAPI:
    service = ActuatorService(config, runner)
    expected = f"Bearer {secret}".encode() if secret and secret.strip() else None

    def require_secret(authorization: str | None = Header(default=None)) -> None:
        if expected is None:
            raise HTTPException(status_code=503, detail="the actuator has no secret configured")
        given = (authorization or "").encode("utf-8", "replace")
        if not hmac.compare_digest(given, expected):
            raise HTTPException(status_code=401, detail="missing or wrong secret")

    app = FastAPI(title="Phoenix actuator", docs_url=None, redoc_url=None, openapi_url=None,
                  dependencies=[Depends(require_secret)])

    @app.exception_handler(RequestValidationError)
    async def _invalid(_request: Request, exc: RequestValidationError):
        # Only where the problem is, never what was sent: a value can be a secret.
        fields = sorted({".".join(str(p) for p in e.get("loc", ())[1:]) or "body" for e in exc.errors()})
        return JSONResponse({"ok": False, "error": f"invalid request: {', '.join(fields)}"}, status_code=422)

    @app.exception_handler(HTTPException)
    async def _http(_request: Request, exc: HTTPException):
        return JSONResponse({"ok": False, "error": str(exc.detail)}, status_code=exc.status_code)

    def answer(action: str, call):
        try:
            result = call()
        except Refused as refusal:
            log.warning("%s refused (%s): %s", action, refusal.status, refusal.message)
            return JSONResponse({"ok": False, "error": refusal.message}, status_code=refusal.status)
        except Exception as exc:  # noqa: BLE001 - never a traceback to the caller
            log.error("%s failed: %s", action, type(exc).__name__)
            return JSONResponse({"ok": False, "error": "the action failed"}, status_code=500)
        log.info("%s ok", action)
        return result

    # Plain `def` on purpose: FastAPI runs these in a worker thread, and the service
    # serialises the actions with its own lock. Values are never logged.
    @app.post("/restart")
    def restart(body: ServiceCall):
        return answer(f"restart {body.service}", lambda: service.restart(body.service))

    @app.post("/redeploy")
    def redeploy(body: MarkerCall):
        return answer(f"redeploy {body.service} {body.marker_id}",
                      lambda: service.redeploy(body.service, body.marker_id))

    @app.post("/set-config")
    def set_config(body: SetConfigCall):
        return answer(f"set-config {body.service} {body.key}",
                      lambda: service.set_config(body.service, body.key, body.value))

    @app.post("/keep")
    def keep(body: MarkerCall):
        return answer(f"keep {body.service} {body.marker_id}", lambda: service.keep(body.service, body.marker_id))

    return app


def create_app_from_env() -> FastAPI:
    """The process entry point: phoenix.yaml, the override folder and the secret's variable, from the environment."""
    config, secret = load_config(
        os.environ.get("PHOENIX_CONFIG", "/etc/phoenix/phoenix.yaml"),
        os.environ.get("ACTUATOR_OVERRIDE_DIR", "/overrides"),
        os.environ,
    )
    return create_app(config, run_command, secret)
