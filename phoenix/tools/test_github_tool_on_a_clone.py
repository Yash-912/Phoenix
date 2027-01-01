"""github_tool opens, lists and comments on pull requests for the service's own clone, with the
user's GitHub credentials. The gh CLI is always a fake here: no test reaches GitHub."""

import os
import subprocess

import pytest

import phoenix.tools.github_tool as github_tool
import phoenix.tools.repo_tool as repo_tool

pytestmark = pytest.mark.usefixtures("sample_repo")

REAL_RUN = subprocess.run
USERS_REMOTE = "https://github.com/alice/notes-app.git"


def _recording_gh(monkeypatch, stdout="https://github.com/alice/notes-app/pull/7\n", returncode=0):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append({"argv": argv, **kwargs})
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def test_the_pull_request_is_opened_from_inside_the_users_clone(monkeypatch, sample_repo, sample_scope):
    calls = _recording_gh(monkeypatch)

    result = github_tool.open_pull_request(sample_scope, "phoenix/tier3-incident-1-x-1", "A title", "A body")

    assert result["status"] == "ok"
    assert len(calls) == 1
    assert calls[0]["argv"][:3] == ["gh", "pr", "create"]
    assert calls[0]["cwd"] == str(sample_repo)
    assert calls[0]["shell"] is False


def test_the_pull_request_targets_the_clones_base_branch(monkeypatch, sample_repo, write_phoenix_config):
    write_phoenix_config({"payment-service": {
        "path": str(sample_repo), "source_dir": "services/payment-service", "base_branch": "release/2",
    }})
    scope = repo_tool.scope_for_service("payment-service")
    calls = _recording_gh(monkeypatch)

    result = github_tool.open_pull_request(scope, "phoenix/tier3-incident-1-x-1", "A title", "A body")

    argv = calls[0]["argv"]
    assert argv[argv.index("--base") + 1] == "release/2"
    assert argv[argv.index("--head") + 1] == "phoenix/tier3-incident-1-x-1"
    assert result["base"] == "release/2"


def test_the_repository_gh_acts_on_is_the_clones_remote_never_phoenixs_own(monkeypatch, sample_repo, sample_scope):
    """gh picks the repository from the remote of the folder it runs in. Make the fake do exactly
    that, with real git, and check it lands on the clone's remote."""
    subprocess.run(["git", "-C", str(sample_repo), "remote", "add", "origin", USERS_REMOTE], check=True, capture_output=True)
    resolved = []

    def fake_gh(argv, **kwargs):
        remote = REAL_RUN(["git", "-C", kwargs["cwd"], "remote", "get-url", "origin"], capture_output=True, text=True).stdout.strip()
        resolved.append(remote)
        return subprocess.CompletedProcess(argv, 0, stdout="https://github.com/alice/notes-app/pull/7\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_gh)

    github_tool.open_pull_request(sample_scope, "phoenix/tier3-incident-1-x-1", "t", "b")
    github_tool.find_open_duplicate(sample_scope, "diff --git a/x b/x\n-a\n+b\n")
    github_tool.has_open_pull_request_for(sample_scope, "phoenix/tier3-incident-1-x-1")
    github_tool.comment_on_pull_request(sample_scope, 7, "again")

    assert resolved == [USERS_REMOTE] * 4


def test_every_gh_call_runs_in_the_clone(monkeypatch, sample_repo, sample_scope):
    calls = _recording_gh(monkeypatch, stdout="[]")

    github_tool.find_open_duplicate(sample_scope, "diff --git a/x b/x\n-a\n+b\n")
    github_tool.has_open_pull_request_for(sample_scope, "phoenix/tier3-x")
    github_tool.comment_on_pull_request(sample_scope, 7, "again")

    assert len(calls) == 3
    assert {c["cwd"] for c in calls} == {str(sample_repo)}


def test_gh_gets_the_users_credentials_but_cannot_be_pointed_at_another_repository(monkeypatch, sample_scope):
    monkeypatch.setenv("GH_TOKEN", "users-own-token")
    monkeypatch.setenv("GH_REPO", "someone/else")
    calls = _recording_gh(monkeypatch)

    github_tool.open_pull_request(sample_scope, "phoenix/tier3-incident-1-x-1", "t", "b")

    env = calls[0]["env"]
    assert env["GH_TOKEN"] == "users-own-token"
    assert "GH_REPO" not in env
    assert "GH_REPO" in os.environ


@pytest.mark.parametrize("branch", ["main", "master", "", "-x", "a b", "x;rm", "--base=main"])
def test_a_protected_or_malformed_head_is_refused_without_calling_gh(monkeypatch, sample_scope, branch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("gh ran")))

    assert github_tool.open_pull_request(sample_scope, branch, "t", "b")["status"] == "error"


def test_a_head_that_is_the_base_branch_is_refused(monkeypatch, sample_repo, write_phoenix_config):
    write_phoenix_config({"payment-service": {
        "path": str(sample_repo), "source_dir": "services/payment-service", "base_branch": "release",
    }})
    scope = repo_tool.scope_for_service("payment-service")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("gh ran")))

    assert github_tool.open_pull_request(scope, "release", "t", "b")["status"] == "error"


def test_the_tool_offers_nothing_to_call_without_a_scope():
    """No function has a default clone: every one takes the scope first."""
    import inspect

    for name in ("open_pull_request", "find_open_duplicate", "has_open_pull_request_for", "comment_on_pull_request"):
        first = next(iter(inspect.signature(getattr(github_tool, name)).parameters))
        assert first == "scope", name
