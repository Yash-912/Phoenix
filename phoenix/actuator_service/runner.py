"""The one place a command is run: an argument list, no shell, a timeout, no input."""

from __future__ import annotations

import os
import subprocess
from typing import Sequence

from phoenix.actuator_service.service import CommandResult

TIMEOUT_SECONDS = 120
# What the docker CLI needs to find the daemon and its plugins; nothing else is passed on.
PASSED_ENV = ("PATH", "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY", "HOME")


def run_command(argv: Sequence[str]) -> CommandResult:
    if isinstance(argv, (str, bytes)) or not all(type(part) is str for part in argv):
        raise TypeError("a command is a list of strings, never a string")
    env = {name: os.environ[name] for name in PASSED_ENV if name in os.environ}
    try:
        done = subprocess.run(
            list(argv), shell=False, capture_output=True, text=True, timeout=TIMEOUT_SECONDS,
            stdin=subprocess.DEVNULL, env=env, check=False,
        )
    except subprocess.TimeoutExpired:
        return CommandResult(124, "", "the command timed out")
    except OSError as exc:
        return CommandResult(127, "", f"the command could not start: {type(exc).__name__}")
    return CommandResult(done.returncode, done.stdout, done.stderr)
