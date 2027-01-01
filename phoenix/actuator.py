"""The Actuator: the one place Phoenix changes the project's running state.

Phoenix's code knows this interface and nothing behind it: restart, redeploy, set
config and keep. A driver (builtin or webhook, chosen in phoenix.yaml) is what
carries a call out; the driver is tickets 14 and 15, so until then a configured
driver name that has no implementation refuses every call (DriverUnavailable)
rather than doing nothing quietly.

Every call is audited around the driver:

1. a started row is written first. If it cannot be written the driver is not
   called: no trail, no action.
2. the driver is called exactly once. A failure is recorded and returned, never
   retried here; the caller escalates on `ok=False`.
3. a finished row is written. If that write fails the call is reported as not ok
   (the action may have run, and the trail cannot say so), and the started row
   stays open for recovery.

Recovery at startup (`recover`) finds started rows with no finished or recovered
row, reads the real state, records it and verifies or escalates. It never calls
the driver. A restart is verified when the container is running and started after
the action began; anything else, including every other operation for now, is an
escalation. The recovered row closes the action, so it is handled once.

Gates live here, outside the model: the service must be configured, a restart
needs `restart: true` for that service, and a config key must be listed for it.
Nothing is ever raised to the caller; a refusal is an `ok=False` outcome.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Protocol

from phoenix.config import ActuatorSettings, Settings

STARTED = "actuator_action_started"
FINISHED = "actuator_action_finished"
RECOVERED = "actuator_action_recovered"
NODE = "actuator"


class UnknownDriverError(ValueError):
    """The configured driver has no entry in the driver table. Phoenix refuses to start."""


class DriverUnavailable(RuntimeError):
    """The driver cannot carry the call out (for example, it is not implemented yet)."""


class NotConfiguredError(RuntimeError):
    """An action was requested before the actuator was configured."""

    def __init__(self):
        super().__init__("actuator is not configured: phoenix.yaml has not been loaded")


class Driver(Protocol):
    """What plugs in behind the interface. A driver raises, or returns {"ok": False, ...}, to fail."""

    def restart(self, service: str) -> Any: ...
    def redeploy(self, service: str, marker_id: str) -> Any: ...
    def set_config(self, service: str, key: str, value: str) -> Any: ...
    def keep(self, service: str, marker_id: str) -> Any: ...


@dataclass(frozen=True)
class CallContext:
    """What a driver may need to know about the call it is carrying out."""

    incident_id: int
    action_id: str
    requested_at: str


# Set by the Actuator for exactly the duration of the one driver call, so a driver
# that needs the incident (the webhook) can read it without the Driver protocol's
# signatures changing. A driver called outside an Actuator call sees None.
_call: ContextVar[CallContext | None] = ContextVar("actuator_call", default=None)


@contextmanager
def call_context(context: CallContext):
    token = _call.set(context)
    try:
        yield
    finally:
        _call.reset(token)


def current_call() -> CallContext | None:
    return _call.get()


class AuditStore(Protocol):
    """Where the rows go. append raises when the row is not durably written."""

    def append(self, incident_id: int, event_type: str, detail: dict) -> None: ...
    def unfinished_actions(self) -> list[tuple[int, dict]]: ...


@dataclass(frozen=True)
class ActionOutcome:
    ok: bool
    operation: str
    service: Any
    action_id: str | None = None
    error: str | None = None
    result: Any = None


@dataclass(frozen=True)
class Recovery:
    incident_id: int
    action_id: str
    operation: str
    service: str
    outcome: str  # "verified" or "escalated"
    reason: str
    observed_state: dict | None = None


class _UnimplementedDriver:
    def __init__(self, name: str):
        self._name = name

    def _refuse(self, *_args):
        raise DriverUnavailable(f"driver {self._name!r} is not implemented yet, so nothing was done")

    restart = redeploy = set_config = keep = _refuse


def _unimplemented(name: str) -> Callable[[ActuatorSettings], Driver]:
    return lambda _settings: _UnimplementedDriver(name)


def _webhook(settings: ActuatorSettings) -> Driver:
    from phoenix.webhook_driver import WebhookDriver

    return WebhookDriver(settings)


# Ticket 14 replaces the builtin entry with a real driver.
DRIVER_FACTORIES: dict[str, Callable[[ActuatorSettings], Driver]] = {
    "builtin": _unimplemented("builtin"),
    "webhook": _webhook,
}


def default_state_reader(service: str) -> dict | None:
    """The service's container inspect, read through the read-only Docker proxy."""
    from phoenix.tools import docker_tool

    return docker_tool.get_container_state(service)


def _parse_time(value) -> datetime | None:
    """Docker's RFC 3339 times carry nanoseconds; datetime takes six digits."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if "." in text:
        head, _, rest = text.partition(".")
        digits = ""
        for ch in rest:
            if not ch.isdigit():
                break
            digits += ch
        text = f"{head}.{digits[:6]}{rest[len(digits):]}"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _nonempty_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


class Actuator:
    def __init__(self, driver: Driver, audit: AuditStore, services: Iterable,
                 read_state: Callable[[str], Any] = default_state_reader,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self._driver = driver
        self._audit = audit
        self._services = {s.name: s for s in services}
        self._read_state = read_state
        self._clock = clock

    # -- the interface -------------------------------------------------------

    def restart(self, incident_id: int, service: str) -> ActionOutcome:
        refusal = self._refuse_service("restart", service)
        if refusal is None and not self._services[service].restart:
            refusal = f"restart is not allowed for service {service!r} in phoenix.yaml"
        return self._run("restart", incident_id, service, refusal, {}, lambda: self._driver.restart(service))

    def redeploy(self, incident_id: int, service: str, marker_id: str) -> ActionOutcome:
        refusal = self._refuse_service("redeploy", service) or self._refuse_text("marker_id", marker_id)
        return self._run("redeploy", incident_id, service, refusal, {"marker_id": marker_id},
                         lambda: self._driver.redeploy(service, marker_id))

    def set_config(self, incident_id: int, service: str, key: str, value: str) -> ActionOutcome:
        refusal = self._refuse_service("set_config", service) or self._refuse_text("key", key) \
            or self._refuse_text("value", value)
        if refusal is None and key not in self._services[service].config_keys:
            refusal = f"config key {key!r} is not listed for service {service!r} in phoenix.yaml"
        # The value is never written to the audit row: the trail is not the place to learn a secret.
        return self._run("set_config", incident_id, service, refusal, {"key": key},
                         lambda: self._driver.set_config(service, key, value))

    def keep(self, incident_id: int, service: str, marker_id: str) -> ActionOutcome:
        refusal = self._refuse_service("keep", service) or self._refuse_text("marker_id", marker_id)
        return self._run("keep", incident_id, service, refusal, {"marker_id": marker_id},
                         lambda: self._driver.keep(service, marker_id))

    # -- gates ---------------------------------------------------------------

    def _refuse_service(self, operation: str, service) -> str | None:
        if not isinstance(service, str) or service not in self._services:
            return f"{operation}: service {service!r} is not listed in phoenix.yaml"
        return None

    @staticmethod
    def _refuse_text(name: str, value) -> str | None:
        return None if _nonempty_text(value) else f"{name} must be non-empty text"

    # -- one audited call ----------------------------------------------------

    def _run(self, operation, incident_id, service, refusal, extra, call) -> ActionOutcome:
        if refusal is not None:
            return ActionOutcome(False, operation, service, error=refusal)
        action_id = uuid.uuid4().hex
        started_at = self._clock().isoformat()
        try:
            self._audit.append(incident_id, STARTED, {
                "action_id": action_id, "operation": operation, "service": service,
                "requested_at": started_at, **extra,
            })
        except Exception as exc:  # noqa: BLE001 - no trail, no action
            return ActionOutcome(False, operation, service, action_id,
                                 f"audit store unavailable, so nothing was done: {type(exc).__name__}: {exc}")

        error, result = None, None
        try:
            with call_context(CallContext(incident_id, action_id, started_at)):
                result = call()
            if isinstance(result, Mapping) and (result.get("ok") is False or result.get("status") == "error"):
                error = str(result.get("error") or "the driver reported failure")
        except Exception as exc:  # noqa: BLE001 - one attempt, recorded, never retried here
            error = f"{type(exc).__name__}: {exc}"

        ok = error is None
        finished = {"action_id": action_id, "operation": operation, "service": service, "ok": ok}
        if not ok:
            finished["error"] = error
        try:
            self._audit.append(incident_id, FINISHED, finished)
        except Exception as exc:  # noqa: BLE001
            note = f"audit store unavailable after the call; the action is left unfinished for recovery: {exc}"
            return ActionOutcome(False, operation, service, action_id, f"{error}; {note}" if error else note, result)
        return ActionOutcome(ok, operation, service, action_id, error, result)

    # -- recovery ------------------------------------------------------------

    def recover(self) -> list[Recovery]:
        """Settle every action that started and never finished. Never calls the driver."""
        recovered = []
        for incident_id, started in self._audit.unfinished_actions():
            recovered.append(self._recover_one(incident_id, started))
        return recovered

    def _recover_one(self, incident_id: int, started: dict) -> Recovery:
        operation, service = started.get("operation"), started.get("service")
        observed = self._observe(service)
        outcome, reason = self._verdict(operation, started, observed)
        recovery = Recovery(incident_id, started.get("action_id"), operation, service, outcome, reason, observed)
        try:
            self._audit.append(incident_id, RECOVERED, {
                "action_id": recovery.action_id, "operation": operation, "service": service,
                "outcome": outcome, "reason": reason, "observed_state": observed,
            })
        except Exception as exc:  # noqa: BLE001 - stays unfinished and is looked at again next start
            return Recovery(incident_id, recovery.action_id, operation, service, "escalated",
                            f"{reason}; the recovery row could not be written: {exc}", observed)
        return recovery

    def _observe(self, service) -> dict | None:
        """The State block of the real container, or None when it cannot be read."""
        try:
            raw = self._read_state(service)
        except Exception:  # noqa: BLE001
            return None
        state = raw.get("State") if isinstance(raw, Mapping) else None
        if not isinstance(state, Mapping):
            return None
        return {k: state[k] for k in ("Status", "Running", "Restarting", "ExitCode", "StartedAt", "FinishedAt")
                if k in state}

    def _verdict(self, operation, started, observed) -> tuple[str, str]:
        if observed is None:
            return "escalated", "the real state could not be read"
        if operation != "restart":
            return "escalated", f"no independent check exists yet for an interrupted {operation}"
        if observed.get("Running") is not True:
            return "escalated", "the container is not running"
        began, since = _parse_time(started.get("requested_at")), _parse_time(observed.get("StartedAt"))
        if began is None or since is None:
            return "escalated", "the restart time could not be compared with the action's start"
        if since < began:
            return "escalated", "the container has not restarted since the action began"
        return "verified", "the container is running and started after the action began"


# -- building one from configuration ------------------------------------------


def build_actuator(settings: Settings, audit: AuditStore, read_state: Callable[[str], Any] = default_state_reader,
                   factories: Mapping[str, Any] | None = None) -> Actuator:
    """The Actuator for the configured driver, or UnknownDriverError so startup stops."""
    table = DRIVER_FACTORIES if factories is None else factories
    factory = table.get(settings.actuator.driver)
    if factory is None:
        raise UnknownDriverError(
            f"actuator driver {settings.actuator.driver!r} is not one of: {', '.join(sorted(k for k, v in table.items() if v))}"
        )
    return Actuator(factory(settings.actuator), audit, settings.services, read_state=read_state)


class DatabaseAudit:
    """The real store: strict writes to audit_log (see persist.write_audit_strict)."""

    def append(self, incident_id: int, event_type: str, detail: dict) -> None:
        from phoenix.graph import persist

        persist.write_audit_strict(incident_id, NODE, event_type, detail, f"{event_type} {detail.get('operation', '')}".strip())

    def unfinished_actions(self) -> list[tuple[int, dict]]:
        from phoenix.graph import persist

        return persist.list_unfinished_actions(STARTED, (FINISHED, RECOVERED))


_active: Actuator | None = None


def configure(settings: Settings, audit: AuditStore | None = None, **kwargs) -> Actuator:
    global _active
    _active = build_actuator(settings, audit if audit is not None else DatabaseAudit(), **kwargs)
    return _active


def active() -> Actuator:
    if _active is None:
        raise NotConfiguredError()
    return _active


def reset() -> None:
    global _active
    _active = None
