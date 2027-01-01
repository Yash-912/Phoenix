"""The default pytest run must not touch the live lab.

Live tests (they need the docker compose lab running) carry the `live`
marker and are deselected by default; `-m live` selects exactly them.
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIVE_FILES = [
    "examples/lab/chaos/test_live_memory_leak.py",
    "examples/lab/chaos/test_live_slow_query.py",
    "examples/lab/tests/test_tier3_e2e.py",
]


def _collect(*args):
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", *args],
        cwd=ROOT, capture_output=True, text=True, timeout=300,
    )
    return result.returncode, (result.stdout + result.stderr).replace("\\", "/")


def test_default_run_deselects_every_live_test():
    _, out = _collect(*LIVE_FILES)
    assert "deselected" in out
    assert "::test_" not in out


def test_live_marker_selects_every_live_file():
    code, out = _collect("-m", "live", *LIVE_FILES)
    assert code == 0, out
    for f in LIVE_FILES:
        assert f in out, f"{f} is not marked live"


def test_default_run_collects_no_test_from_a_live_file():
    _, out = _collect("phoenix", "examples/lab/chaos", "examples/lab/tests")
    for f in LIVE_FILES:
        assert f"{f}::" not in out
