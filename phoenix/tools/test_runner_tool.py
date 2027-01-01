"""Running the user's install and test commands against a patched worktree, in a fresh virtual
environment with credentials removed.

The patched code is LLM-generated and the commands are the user's, so none of it may see
Phoenix's secrets. Each run therefore:

  * makes a new virtual environment in a temporary folder and removes it afterwards;
  * builds the environment for every step from an allowlist of names (safe_env), never by
    filtering Phoenix's own: PATH and the few variables Python needs to start are copied, HOME
    and the temporary folders point at an empty folder made for the run (so ~/.netrc, ~/.ssh and
    friends are not there to read), and everything else -- GH_*, GITHUB_*, PHOENIX_*, DATABASE_URL,
    LLM_*, cloud keys, PYTHONPATH, VIRTUAL_ENV of Phoenix's own -- is simply not passed;
  * runs each command as an argument list with shell=False, so shell syntax in a command is only
    ever an argument.

Neither function simulates a result. They run the commands and report exactly the exit code and
output, so a failing install or test is a failed result and never a pass. The subprocess runner is
a parameter, so the tests never create a real environment or run the user's commands.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Mapping

from phoenix.tools import worktree_tool
from phoenix.tools.repo_tool import RepoScope

VENV_TIMEOUT_SECONDS = 180
INSTALL_TIMEOUT_SECONDS = 600
TEST_TIMEOUT_SECONDS = 600
LINT_TIMEOUT_SECONDS = 120
MAX_OUTPUT_CHARS = 4000

# Copied from Phoenix's environment when present. Nothing else is. The list is short on purpose:
# what a process needs to find programs and to start on Windows, and the locale.
_ENV_COPIED = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
)
# Set to folders made for the run, so a program that looks in the user's home finds nothing.
_ENV_SANDBOXED = ("HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR")
# Even an allowlisted name is dropped if it looks like a credential.
_ENV_DROP_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "DATABASE_URL", "LLM_", "GH_", "GITHUB_", "PHOENIX_")

Runner = Callable[..., subprocess.CompletedProcess]


def _run(argv: list[str], *, cwd, env, timeout) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, cwd=str(cwd), env=dict(env), capture_output=True, text=True,
        timeout=timeout, shell=False,
    )


def _venv_bin(venv_dir: Path) -> Path:
    return venv_dir / ("Scripts" if os.name == "nt" else "bin")


def _path_without_phoenixs_own_python(path: str) -> str:
    """Phoenix's own virtual environment is not on the path of the user's commands, so a
    program the user forgot to install is not found in Phoenix's packages instead. When Phoenix
    runs on the system Python there is no such folder to remove."""
    if sys.prefix == sys.base_prefix:
        return path
    own = {os.path.normcase(os.path.abspath(sys.prefix))}
    kept = []
    for entry in path.split(os.pathsep):
        normalised = os.path.normcase(os.path.abspath(entry)) if entry else entry
        if any(normalised == root or normalised.startswith(root + os.sep) for root in own):
            continue
        kept.append(entry)
    return os.pathsep.join(kept)


def safe_env(base: Mapping[str, str], *, home: str, venv_dir: str) -> dict[str, str]:
    """The environment for one step: allowlisted names only, sandboxed home, the new environment first.

    `base` is Phoenix's own environment. Only the names in _ENV_COPIED are read from it, and a
    name that looks like a credential is dropped even so.
    """
    env: dict[str, str] = {}
    for name in _ENV_COPIED:
        value = base.get(name)
        if value is None or any(marker in name.upper() for marker in _ENV_DROP_MARKERS):
            continue
        env[name] = value
    venv = Path(venv_dir)
    scripts = str(_venv_bin(venv))
    env["PATH"] = os.pathsep.join(p for p in (scripts, _path_without_phoenixs_own_python(env.get("PATH", ""))) if p)
    env["VIRTUAL_ENV"] = str(venv)
    for name in _ENV_SANDBOXED:
        env[name] = home
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PIP_NO_INPUT"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _split(command: str | None, what: str) -> tuple[list[str] | None, str | None]:
    """The command as an argument list, or (None, why not). Nothing is expanded or interpreted."""
    if not isinstance(command, str) or not command.strip():
        return None, f"no {what} is configured for this service"
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        return None, f"the {what} cannot be read as a command ({exc})"
    if not argv or any("\x00" in part for part in argv):
        return None, f"the {what} cannot be read as a command"
    return argv, None


def _resolve(argv: list[str], env: Mapping[str, str]) -> list[str]:
    """Find the program on the environment's own path (the new environment first), as an
    activated environment would; a program that is not there is left to fail by name."""
    found = shutil.which(argv[0], path=env.get("PATH"))
    return [found, *argv[1:]] if found else argv


def _tail(text: str | None) -> str:
    return (text or "")[-MAX_OUTPUT_CHARS:]


def _step(runner: Runner, argv: list[str], *, cwd, env, timeout) -> dict:
    """Run one command; `{"returncode", "stdout", "stderr"}` or the error envelope."""
    try:
        result = runner(_resolve(argv, env), cwd=cwd, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"status": "error", "error": f"{' '.join(argv[:3])} timed out after {timeout} seconds"}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    return {"returncode": result.returncode, "stdout": _tail(result.stdout), "stderr": _tail(result.stderr)}


def run_tests(scope: RepoScope, worktree_path: str, runner: Runner | None = None) -> dict:
    """Make a fresh virtual environment, then run the service's install command, its test
    command and (if it has one) its lint command in it, with the worktree as the working folder.

    Returns `{"status": "ok"}` only if every step exited 0. `"failed"` carries the step that
    failed (`stage`) and its real output; `"error"` means something could not be run at all (no
    command configured, a command that cannot be read, an environment that could not be made, a
    timeout) and is never a pass. Refuses, before anything runs, a worktree that Phoenix did not
    make and a scope that lacks either command.
    """
    runner = runner or _run
    worktree = worktree_tool._owned_worktree(worktree_path)
    if worktree is None:
        return {"status": "error", "error": f"'{worktree_path}' is not a worktree Phoenix created"}
    install, why = _split(scope.install_command, "install command")
    if install is None:
        return {"status": "error", "error": why}
    test, why = _split(scope.test_command, "test command")
    if test is None:
        return {"status": "error", "error": why}
    lint = None
    if scope.lint_command is not None:
        lint, why = _split(scope.lint_command, "lint command")
        if lint is None:
            return {"status": "error", "error": why}

    run_dir = Path(tempfile.mkdtemp(prefix="phoenix-run-"))
    try:
        home = run_dir / "home"
        home.mkdir()
        venv_dir = run_dir / "venv"
        env = safe_env(os.environ, home=str(home), venv_dir=str(venv_dir))

        made = _step(runner, [sys.executable, "-m", "venv", str(venv_dir)], cwd=run_dir, env=env, timeout=VENV_TIMEOUT_SECONDS)
        if "status" in made or made["returncode"] != 0:
            return {"status": "error", "error": made.get("error") or f"could not create the virtual environment: {made['stderr']}"}

        installed = _step(runner, install, cwd=worktree, env=env, timeout=INSTALL_TIMEOUT_SECONDS)
        if "status" in installed:
            return installed
        if installed["returncode"] != 0:
            return {"status": "failed", "stage": "install", "install_command": scope.install_command,
                    "tests_passed": False, "lint_passed": False, **installed}

        tested = _step(runner, test, cwd=worktree, env=env, timeout=TEST_TIMEOUT_SECONDS)
        if "status" in tested:
            return tested
        outcome = {
            "status": "ok" if tested["returncode"] == 0 else "failed",
            "stage": "test",
            "install_command": scope.install_command,
            "test_command": scope.test_command,
            "tests_passed": tested["returncode"] == 0,
            "lint_passed": lint is None,
            **tested,
        }
        if lint is not None and outcome["status"] == "ok":
            linted = _step(runner, lint, cwd=worktree, env=env, timeout=LINT_TIMEOUT_SECONDS)
            if "status" in linted:
                outcome["lint"] = linted
                outcome["status"] = "error"
                outcome["error"] = linted["error"]
            else:
                outcome["lint"] = {"status": "ok" if linted["returncode"] == 0 else "failed", "command": scope.lint_command, **linted}
                outcome["lint_passed"] = linted["returncode"] == 0
                if linted["returncode"] != 0:
                    outcome["status"] = "failed"
                    outcome["stage"] = "lint"
        elif lint is not None:
            outcome["lint"] = {"status": "skipped", "command": scope.lint_command}
        return outcome
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


def run_linter(scope: RepoScope, worktree_path: str, file_path: str, runner: Runner | None = None) -> dict:
    """Run pyflakes against the one patched file, for a service with no lint command of its own.

    pyflakes is dependency-free static analysis (undefined names, unused imports, syntax
    errors): it reads the file and never imports or runs it, so it needs no environment of the
    user's. It runs with the same allowlisted environment as every other step.
    """
    runner = runner or _run
    worktree = worktree_tool._owned_worktree(worktree_path)
    if worktree is None:
        return {"status": "error", "error": f"'{worktree_path}' is not a worktree Phoenix created"}
    target, why = worktree_tool._checked_target(worktree, file_path)
    if target is None:
        return {"status": "error", "error": why}
    if not target.is_file():
        return {"status": "error", "error": f"'{file_path}' does not exist in the worktree"}

    run_dir = Path(tempfile.mkdtemp(prefix="phoenix-lint-"))
    try:
        env = safe_env(os.environ, home=str(run_dir), venv_dir=str(run_dir / "venv"))
        # pyflakes belongs to Phoenix, not to the user's environment: it is run by Phoenix's own
        # interpreter, and only the allowlisted variables are passed to it.
        argv = [sys.executable, "-m", "pyflakes", file_path]
        try:
            result = runner(argv, cwd=worktree, env=env, timeout=LINT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            return {"status": "error", "error": "pyflakes timed out"}
        except (OSError, subprocess.SubprocessError) as exc:
            return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)

    # pyflakes: 0 = no warnings, 1 = warnings found, 2 = it couldn't run at all.
    if result.returncode not in (0, 1):
        return {"status": "error", "error": (result.stderr or "").strip() or "pyflakes could not run"}

    return {
        "status": "ok" if result.returncode == 0 else "failed",
        "returncode": result.returncode,
        "file_path": file_path,
        "stdout": _tail(result.stdout),
        "stderr": _tail(result.stderr),
    }
