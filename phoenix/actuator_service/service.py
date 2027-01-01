"""The four actions, as fixed argument lists.

Every command is built here from a fixed template; only values that were validated
against a strict pattern, or that came from the configuration, fill its slots, and
none of them can begin with '-'. A runner executes a list with no shell. The user's
compose file is only ever named, never opened for writing: the service writes its own
override file, which sets image, environment and a no-pull policy and nothing else.

One action runs at a time. Command output is never returned: it can hold a value the
caller must not see, so a failure is reported as an exit code only.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from phoenix.actuator_service.config import CONFIG_KEY, ServiceConfig, ServiceEntry

MARKER_ID = re.compile(r"^[0-9]{1,18}$")
VALUE = re.compile(r"^[A-Za-z0-9_.,:/@+=-]{1,256}$")
IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
IMAGE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,254}$")
KEEP_PREFIX = "phoenix-keep"


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[Sequence[str]], CommandResult]


class Refused(Exception):
    """The call was not carried out. `status` is the HTTP status to answer with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def valid_marker_id(value) -> bool:
    return isinstance(value, str) and MARKER_ID.fullmatch(value) is not None


def valid_value(value) -> bool:
    return isinstance(value, str) and VALUE.fullmatch(value) is not None


class ActuatorService:
    def __init__(self, config: ServiceConfig, runner: Runner):
        self._config = config
        self._run = runner
        self._lock = threading.Lock()

    # -- the four actions ----------------------------------------------------

    def restart(self, service: str) -> dict:
        entry = self._service(service)
        if not entry.restart:
            raise Refused(403, f"restart is not allowed for service {service!r}")
        with self._lock:
            self._must(["docker", "restart", entry.container], "restart")
        return {"ok": True, "action": "restart", "service": service}

    def redeploy(self, service: str, marker_id: str) -> dict:
        entry = self._service(service)
        self._marker(marker_id)
        tag = f"{KEEP_PREFIX}/{entry.name}:{marker_id}"
        with self._lock:
            if self._run(["docker", "image", "inspect", tag]).returncode != 0:
                raise Refused(409, f"the retained image for marker {marker_id} is not present locally")
            document = self._read_override(entry)
            self._write_override(entry, tag, document["environment"])
            self._compose_up(entry)
        return {"ok": True, "action": "redeploy", "service": service, "marker_id": marker_id}

    def set_config(self, service: str, key: str, value: str) -> dict:
        entry = self._service(service)
        if not isinstance(key, str) or not CONFIG_KEY.fullmatch(key) or key not in entry.config_keys:
            raise Refused(403, f"config key is not listed for service {service!r}")
        if not valid_value(value):
            raise Refused(422, "the value does not match the allowed pattern")
        with self._lock:
            image = self._running(entry)["image"]
            environment = self._read_override(entry)["environment"]
            environment[key] = value
            self._write_override(entry, image, environment)
            self._compose_up(entry)
        return {"ok": True, "action": "set_config", "service": service, "key": key}

    def keep(self, service: str, marker_id: str) -> dict:
        entry = self._service(service)
        self._marker(marker_id)
        with self._lock:
            image_id = self._running(entry)["id"]
            self._must(["docker", "tag", image_id, f"{KEEP_PREFIX}/{entry.name}:{marker_id}"], "tagging the image")
        return {"ok": True, "action": "keep", "service": service, "marker_id": marker_id}

    # -- pieces --------------------------------------------------------------

    def _service(self, name) -> ServiceEntry:
        entry = self._config.services.get(name) if isinstance(name, str) else None
        if entry is None:
            raise Refused(404, f"service {name!r} is not listed")
        return entry

    @staticmethod
    def _marker(marker_id) -> None:
        if not valid_marker_id(marker_id):
            raise Refused(422, "marker_id must be digits only")

    def _must(self, argv: list[str], what: str) -> CommandResult:
        result = self._run(argv)
        if result.returncode != 0:
            raise Refused(502, f"{what} failed (exit {result.returncode})")
        return result

    def _running(self, entry: ServiceEntry) -> dict:
        """The image the service's container is running now: its id and the reference it was made from."""
        result = self._must(["docker", "inspect", "--type", "container", entry.container], "inspecting the container")
        try:
            item = json.loads(result.stdout)[0]
            image_id, reference = item["Image"], item["Config"]["Image"]
        except (ValueError, LookupError, TypeError):
            raise Refused(502, "the container's inspection could not be read") from None
        if not (isinstance(image_id, str) and IMAGE_ID.fullmatch(image_id)
                and isinstance(reference, str) and IMAGE_REF.fullmatch(reference)):
            raise Refused(502, "the container's inspection did not name an image")
        return {"id": image_id, "image": reference}

    def _override_path(self, entry: ServiceEntry) -> Path:
        return Path(self._config.override_dir) / f"{entry.name}.override.yml"

    def _read_override(self, entry: ServiceEntry) -> dict:
        """What this service's override holds now, so one change does not drop another."""
        path = self._override_path(entry)
        if not path.exists():
            return {"environment": {}}
        try:
            service = json.loads(path.read_text(encoding="utf-8"))["services"][entry.compose_service]
            environment = service["environment"]
            if not isinstance(environment, dict) or not all(
                    isinstance(k, str) and isinstance(v, str) for k, v in environment.items()):
                raise TypeError
        except (OSError, ValueError, LookupError, TypeError):
            raise Refused(500, "the existing override file cannot be read, so it was left alone") from None
        return {"environment": dict(environment)}

    def _write_override(self, entry: ServiceEntry, image: str, environment: dict) -> None:
        """Only image, environment and the no-pull policy. JSON is valid YAML, so nothing is interpolated."""
        document = {"services": {entry.compose_service: {
            "image": image, "environment": environment, "pull_policy": "never"}}}
        path = self._override_path(entry)
        try:
            fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".override-", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(document, handle)
            os.replace(temporary, path)
        except OSError:
            raise Refused(500, "the override file could not be written") from None

    def _compose_up(self, entry: ServiceEntry) -> None:
        self._must(
            ["docker", "compose", "-p", self._config.project, "-f", self._config.compose_file,
             "-f", str(self._override_path(entry)),
             "up", "-d", "--no-deps", "--no-build", "--pull", "never", entry.compose_service],
            "recreating the service",
        )
