"""Project-wide test isolation for deployment history.

The lab's deployment tracker (under examples/lab) writes markers to
PHOENIX_DEPLOYMENTS_ROOT (default: the repository's own deployments/
directory -- the same one the live lab and a real investigation read from).
Several tests call apply_deployment/apply_config directly without mocking
write_deployment_marker (they mock subprocess.run and _inspect_container
instead, to prove the argv and environment are correct), so without this
fixture every test run writes real marker files into the repo's live
deployment history -- fabricated entries with a fake "sha256:abc" digest and a
literal "chaos/deploy.py" label, indistinguishable from genuine history to
rollback_target.py and correlation.py, and timestamped newer than anything
real. A live investigation run after `pytest` would make its Tier 2 decision
on test fixtures.

Redirecting every test to a fresh temp directory is the fix, not auditing each
test for whether it happens to mock write_deployment_marker today: a future
test that calls apply_deployment/apply_config and forgets to mock it would
reintroduce the same leak silently.
"""

import pytest


@pytest.fixture(autouse=True)
def _isolated_deployment_history(tmp_path, monkeypatch):
    monkeypatch.setenv("PHOENIX_DEPLOYMENTS_ROOT", str(tmp_path / "deployments"))


@pytest.fixture(autouse=True)
def _reset_incident_onset():
    """Clear the incident onset that a graph run leaves in deploy_tool.

    nodes.py sets deploy_tool's module-level incident start time on every
    run, and nothing clears it. A test that runs a graph would otherwise
    leak its onset into a later test that reads it (the latency window is
    anchored to it), so the result depended on test order.
    """
    from phoenix.tools import deploy_tool

    deploy_tool.set_incident_started_at(None)
    yield
    deploy_tool.set_incident_started_at(None)


@pytest.fixture(autouse=True)
def _no_database_url_leak(monkeypatch):
    """Keep a placeholder DATABASE_URL from leaking into graph tests.

    Some api test modules os.environ.setdefault a DATABASE_URL pointing at a
    closed port at import time (they need it for phoenix.api.db). Collection
    imports every module first, so that placeholder is then set for the whole
    process, and every graph test that writes a trail waits out a connection
    pool timeout against it: the offline suite went from about a second per
    graph test to about sixteen. Tests that want a database set their own.
    """
    monkeypatch.delenv("DATABASE_URL", raising=False)


# ---- a throwaway repository for the tests of the repository tools ----------------------------
#
# Every Tier 3 tool works on the clone named by a service's repo block. Their tests used to read
# the lab's services/ directory from Phoenix's own checkout. The lab now lives under examples/ and
# is unmaintained, so those tests build their own small repository instead: a copy of
# phoenix/tools/sample_repo (three small service apps) with a few commits and two test files.

import shutil
import subprocess
from pathlib import Path

SAMPLE_REPO_FILES = Path(__file__).resolve().parent / "phoenix" / "tools" / "sample_repo"

_SAMPLE_TEST_FILES = {
    "phoenix/test_ledger_service_charge.py": (
        '"""Sample test that names the ledger service file."""\n'
        "from pathlib import Path\n\n"
        'APP_PATH = Path(__file__).resolve().parents[1] / "services" / "ledger-service" / "app.py"\n\n\n'
        "def test_the_app_file_exists():\n"
        '    assert APP_PATH.name == "app.py"\n'
    ),
    "phoenix/test_courier_service_cache.py": (
        '"""Sample test that names the courier service file."""\n'
        "from pathlib import Path\n\n"
        'APP_PATH = Path(__file__).resolve().parents[1] / "services" / "courier-service" / "app.py"\n\n\n'
        "def test_the_app_file_exists():\n"
        '    assert APP_PATH.name == "app.py"\n'
    ),
}


def _run_git(repo, *args):
    subprocess.run(
        ["git", "-c", "user.name=sample", "-c", "user.email=sample@example.invalid",
         "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    )


@pytest.fixture(scope="session")
def _sample_repo_template(tmp_path_factory):
    repo = tmp_path_factory.mktemp("sample_repo_template")
    shutil.copytree(SAMPLE_REPO_FILES, repo, dirs_exist_ok=True)
    for rel, text in _SAMPLE_TEST_FILES.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    _run_git(repo, "init", "-q", "-b", "main")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-q", "-m", "add the sample services")
    (repo / "README.md").write_text("Sample repository for the tool tests.\n", encoding="utf-8")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-q", "-m", "add a readme")
    (repo / "README.md").write_text("Sample repository for the tool tests.\nTwo services.\n", encoding="utf-8")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-q", "-m", "describe the sample")
    return repo


@pytest.fixture
def write_phoenix_config(tmp_path, monkeypatch):
    """Write a phoenix.yaml listing the given services and point PHOENIX_CONFIG at it.

    `services` maps a service name to its repo block (a dict) or None for a service with no
    repo block. The file is otherwise the smallest valid one, so a test can say which services
    exist and where their code is without restating the rest of the schema.
    """
    import yaml

    def write(services):
        entries = []
        for name, repo in services.items():
            entry = {"name": name}
            if repo is not None:
                entry["repo"] = {"install_command": "pip install -r requirements.txt",
                                 "test_command": "pytest", **repo}
            entries.append(entry)
        doc = {
            "backends": {
                "prometheus": "http://prometheus:9090",
                "loki": "http://loki:3100",
                "compose": {"project": "shop", "file": "/compose/docker-compose.yml"},
            },
            "services": entries,
            "actuator": {"driver": "builtin", "url": "http://actuator:8080", "token_env": "PHOENIX_ACTUATOR_TOKEN"},
        }
        path = tmp_path / "config" / "phoenix.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(doc), encoding="utf-8")
        monkeypatch.setenv("PHOENIX_CONFIG", str(path))
        monkeypatch.setenv("PHOENIX_ACTUATOR_TOKEN", "test-token")
        return path

    return write


@pytest.fixture
def sample_repo(_sample_repo_template, tmp_path, monkeypatch, write_phoenix_config):
    """A fresh repository standing in for a user's clone, with three services configured against it.

    Every Tier 3 tool (read and write) takes its clone from the service's repo block, so
    phoenix.yaml lists ledger-service, courier-service and passport-service, each with its own folder
    under services/ as the source folder. Nothing is pointed at the clone by patching a module:
    the tools are handed a RepoScope (see the sample_scope fixture). Only the folder the worktrees
    are made in is redirected, to a temporary folder, so a test never leaves one in the real temp dir.
    """
    repo = (tmp_path / "repo").resolve()
    shutil.copytree(_sample_repo_template, repo)

    from phoenix.tools import worktree_tool

    monkeypatch.setattr(worktree_tool, "WORKTREE_PARENT", (tmp_path / "worktrees").resolve())
    write_phoenix_config({
        name: {"path": str(repo), "source_dir": f"services/{name}"}
        for name in ("ledger-service", "courier-service", "passport-service")
    })
    return repo


@pytest.fixture
def sample_scope(sample_repo):
    """The RepoScope of ledger-service on the sample clone, as the tools get it from phoenix.yaml."""
    from phoenix.tools import repo_tool

    scope = repo_tool.scope_for_service("ledger-service")
    assert scope is not None and scope.root == sample_repo
    return scope
