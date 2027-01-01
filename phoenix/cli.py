"""`python -m phoenix <command>`: the one command-line entry for Phoenix.

COMMANDS maps a command name to a function (argv, env) -> exit code. A new command
registers itself with @command("name") in its own module and is added to _MODULES so
the dispatcher imports it; the dispatcher and the other commands are not edited.
"""

import importlib
import os
import sys
from typing import Callable, Mapping, Sequence

Command = Callable[[Sequence[str], Mapping[str, str]], int]

COMMANDS: dict[str, Command] = {}

# Modules that register commands when imported.
_MODULES = ("phoenix.check_config", "phoenix.baseline")


def command(name: str):
    def register(fn: Command) -> Command:
        COMMANDS[name] = fn
        return fn
    return register


def _load() -> None:
    for module in _MODULES:
        importlib.import_module(module)


def _usage() -> str:
    return "usage: python -m phoenix <command> [options]\ncommands: " + ", ".join(sorted(COMMANDS))


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    env = os.environ if env is None else env
    _load()
    if not argv:
        print(_usage(), file=sys.stderr)
        return 2
    name, rest = argv[0], argv[1:]
    if name not in COMMANDS:
        print(f"unknown command {name!r}\n{_usage()}", file=sys.stderr)
        return 2
    return COMMANDS[name](rest, env)
