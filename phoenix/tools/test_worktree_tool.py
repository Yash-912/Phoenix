"""Unit tests for worktree_tool: real git worktrees made from a throwaway clone (the sample_repo
fixture, which is not Phoenix's repository), each one created and discarded within its own test.
push_branch and delete_remote_branch are exercised with a recording fake for git: a unit test
must never push to a remote.
"""

import os
import subprocess
import uuid
from pathlib import Path

import pytest

import phoenix.tools.repo_tool as repo_tool
import phoenix.tools.worktree_tool as worktree_tool

pytestmark = pytest.mark.usefixtures("sample_repo")

PAYMENT_APP = "services/payment-service/app.py"


def _throwaway_branch() -> str:
    return f"phoenix/test-{uuid.uuid4().hex[:12]}"


def _git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
         "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    ).stdout


@pytest.fixture
def worktree(sample_scope):
    branch = _throwaway_branch()
    created = worktree_tool.create_worktree(sample_scope, branch)
    assert created["status"] == "ok", created
    yield created["path"], branch
    worktree_tool.discard_worktree(sample_scope, created["path"], branch)


def test_create_worktree_rejects_an_unsafe_branch_name(sample_scope):
    result = worktree_tool.create_worktree(sample_scope, "not a valid branch; rm -rf /")

    assert result["status"] == "error"


def test_create_worktree_rejects_a_protected_branch_name(sample_scope):
    result = worktree_tool.create_worktree(sample_scope, "main")

    assert result["status"] == "error"


def test_push_branch_rejects_a_protected_branch_name():
    result = worktree_tool.push_branch(".", "main")

    assert result["status"] == "error"


def test_create_worktree_actually_creates_a_real_checkout(worktree):
    path, branch = worktree

    assert (Path(path) / "phoenix").is_dir()
    assert (Path(path) / "services" / "payment-service" / "app.py").is_file()


def test_write_file_in_worktree_rejects_a_path_that_escapes_it(worktree):
    path, _branch = worktree

    result = worktree_tool.write_file_in_worktree(path, "../outside.txt", "x")

    assert result["status"] == "error"
    assert "escapes" in result["error"]


def test_write_file_in_worktree_rejects_a_nonexistent_target(worktree):
    path, _branch = worktree

    result = worktree_tool.write_file_in_worktree(path, "does/not/exist.py", "x")

    assert result["status"] == "error"


def test_write_commit_and_diff_round_trip_through_a_real_worktree(worktree):
    path, _branch = worktree
    target = "services/payment-service/app.py"

    original = (Path(path) / target).read_text(encoding="utf-8")
    new_content = original.replace("SLOW_QUERY = False", "SLOW_QUERY = False  # unit-test marker")

    written = worktree_tool.write_file_in_worktree(path, target, new_content)
    assert written["status"] == "ok"

    committed = worktree_tool.commit_patch(path, target, "test: unit-test marker")
    assert committed["status"] == "ok"
    assert len(committed["commit_sha"]) == 40

    diff = worktree_tool.diff_against_base(path, base="HEAD~1")
    assert diff["status"] == "ok"
    assert diff["changed_files"] == [target]
    assert "unit-test marker" in diff["diff"]


def test_discard_worktree_actually_removes_the_checkout(sample_scope):
    branch = _throwaway_branch()
    created = worktree_tool.create_worktree(sample_scope, branch)
    assert created["status"] == "ok"

    assert Path(created["path"]).exists()

    worktree_tool.discard_worktree(sample_scope, created["path"], branch)

    assert not Path(created["path"]).exists()


# ---- the worktree comes from the user's clone at the base branch --------------------------


def test_the_worktree_is_cut_from_the_base_branch_not_from_whatever_the_clone_has_checked_out(sample_repo, sample_scope):
    """The user is on another branch with a different commit: the worktree still shows `main`."""
    on_main = (sample_repo / PAYMENT_APP).read_text(encoding="utf-8")
    _git(sample_repo, "checkout", "-q", "-b", "wip")
    (sample_repo / PAYMENT_APP).write_text(on_main + "\n# work in progress on another branch\n", encoding="utf-8", newline="\n")
    _git(sample_repo, "commit", "-q", "-am", "wip")

    created = worktree_tool.create_worktree(sample_scope, _throwaway_branch())
    assert created["status"] == "ok", created
    try:
        assert (Path(created["path"]) / PAYMENT_APP).read_text(encoding="utf-8") == on_main
    finally:
        worktree_tool.discard_worktree(sample_scope, created["path"], created["branch"])


def test_the_worktree_is_cut_from_the_configured_base_branch(sample_repo, write_phoenix_config):
    _git(sample_repo, "branch", "release")
    _git(sample_repo, "checkout", "-q", "release")
    (sample_repo / "RELEASE_NOTES.txt").write_text("v2\n", encoding="utf-8")
    _git(sample_repo, "add", "-A")
    _git(sample_repo, "commit", "-q", "-m", "release notes")
    _git(sample_repo, "checkout", "-q", "main")
    write_phoenix_config({"payment-service": {
        "path": str(sample_repo), "source_dir": "services/payment-service", "base_branch": "release",
    }})
    scope = repo_tool.scope_for_service("payment-service")

    created = worktree_tool.create_worktree(scope, _throwaway_branch())
    assert created["status"] == "ok", created
    try:
        assert (Path(created["path"]) / "RELEASE_NOTES.txt").is_file()
        assert not (sample_repo / "RELEASE_NOTES.txt").exists()
    finally:
        worktree_tool.discard_worktree(scope, created["path"], created["branch"])


def test_the_users_working_copy_is_never_touched(sample_repo, sample_scope):
    """Uncommitted edits stay exactly as they were through create, write, commit and discard."""
    app = sample_repo / PAYMENT_APP
    app.write_text(app.read_text(encoding="utf-8") + "\n# the user's unsaved local edit\n", encoding="utf-8", newline="\n")
    (sample_repo / "scratch.txt").write_text("untracked\n", encoding="utf-8")
    before_files = {"app": app.read_bytes(), "scratch": (sample_repo / "scratch.txt").read_bytes()}
    before_status = _git(sample_repo, "status", "--porcelain")
    before_head = _git(sample_repo, "rev-parse", "HEAD")

    branch = _throwaway_branch()
    created = worktree_tool.create_worktree(sample_scope, branch)
    assert created["status"] == "ok", created
    path = created["path"]
    base_text = (Path(path) / PAYMENT_APP).read_text(encoding="utf-8")
    assert "unsaved local edit" not in base_text
    assert worktree_tool.write_file_in_worktree(path, PAYMENT_APP, base_text + "# patched\n")["status"] == "ok"
    assert worktree_tool.commit_patch(path, PAYMENT_APP, "patch")["status"] == "ok"
    worktree_tool.discard_worktree(sample_scope, path, branch)

    assert app.read_bytes() == before_files["app"]
    assert (sample_repo / "scratch.txt").read_bytes() == before_files["scratch"]
    assert _git(sample_repo, "status", "--porcelain") == before_status
    assert _git(sample_repo, "rev-parse", "HEAD") == before_head


def test_the_worktree_lives_outside_the_users_clone(sample_repo, worktree):
    path, _branch = worktree

    assert sample_repo not in Path(path).resolve().parents
    assert (Path(path).resolve().parent == worktree_tool.WORKTREE_PARENT.resolve())


def test_a_base_branch_that_does_not_exist_is_refused(sample_repo):
    scope = repo_tool.RepoScope(sample_repo, "services/payment-service", "no-such-branch")

    result = worktree_tool.create_worktree(scope, _throwaway_branch())

    assert result["status"] == "error"
    assert "no-such-branch" in result["error"]


@pytest.mark.parametrize("base", ["--upload-pack=x", "-d", "main; rm -rf /", "a b", "../x", "", "HEAD~1", "main^", "x@{1}"])
def test_an_unsafe_base_branch_is_refused_before_git_runs(monkeypatch, sample_repo, base):
    monkeypatch.setattr(worktree_tool, "_run_git", lambda *a, **k: (_ for _ in ()).throw(AssertionError("git ran")))
    scope = repo_tool.RepoScope(sample_repo, "services/payment-service", base)

    assert worktree_tool.create_worktree(scope, _throwaway_branch())["status"] == "error"


def test_the_worktree_branch_cannot_be_the_base_branch(sample_scope):
    assert worktree_tool.create_worktree(sample_scope, sample_scope.base_branch)["status"] == "error"


# ---- writes land only inside the worktree --------------------------------------------------


def test_nothing_can_be_written_into_the_users_own_clone(sample_repo):
    """The clone is not a worktree this module made, so it is refused even for a valid file."""
    result = worktree_tool.write_file_in_worktree(str(sample_repo), PAYMENT_APP, "x = 1\n")

    assert result["status"] == "error"
    assert "x = 1" not in (sample_repo / PAYMENT_APP).read_text(encoding="utf-8")


def test_a_folder_that_is_not_one_of_our_worktrees_is_refused_for_write_commit_and_push(tmp_path, sample_repo):
    stranger = tmp_path / "stranger"
    stranger.mkdir()
    (stranger / "a.py").write_text("x = 1\n", encoding="utf-8")

    assert worktree_tool.write_file_in_worktree(str(stranger), "a.py", "y = 2\n")["status"] == "error"
    assert worktree_tool.commit_patch(str(stranger), "a.py", "m")["status"] == "error"
    assert worktree_tool.push_branch(str(stranger), "phoenix/tier3-x")["status"] == "error"
    assert (stranger / "a.py").read_text(encoding="utf-8") == "x = 1\n"


@pytest.mark.parametrize("bad", ["/etc/passwd", "C:/Windows/win.ini", "C:\\x.py", "\\\\server\\share\\x.py", "", "../escape.py",
                                 "services/../../escape.py", ".git/config", ".env", "services/payment-service/.env.local",
                                 "deploy/server.pem", "id_rsa"])
def test_write_refuses_absolute_traversing_and_secret_paths(worktree, bad):
    path, _branch = worktree
    (Path(path) / ".env").write_text("TOKEN=abc\n", encoding="utf-8")

    result = worktree_tool.write_file_in_worktree(path, bad, "pwned = True\n")

    assert result["status"] == "error"
    assert (Path(path) / ".env").read_text(encoding="utf-8") == "TOKEN=abc\n"
    assert not (Path(path).parent / "escape.py").exists()


def test_write_refuses_a_link_inside_the_worktree_even_when_it_points_back_inside(worktree):
    path, _branch = worktree
    link = Path(path) / "link.py"
    try:
        link.symlink_to(Path(path) / PAYMENT_APP)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")

    result = worktree_tool.write_file_in_worktree(path, "link.py", "x = 1\n")

    assert result["status"] == "error"


def test_write_refuses_a_link_that_points_outside_the_worktree(tmp_path, worktree):
    path, _branch = worktree
    outside = tmp_path / "outside_target.py"
    outside.write_text("safe = True\n", encoding="utf-8")
    link = Path(path) / "out.py"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")

    result = worktree_tool.write_file_in_worktree(path, "out.py", "pwned = True\n")

    assert result["status"] == "error"
    assert outside.read_text(encoding="utf-8") == "safe = True\n"


def test_write_refuses_an_absolute_path_even_when_it_names_a_real_file_inside_the_worktree(worktree):
    path, _branch = worktree
    inside = Path(path) / PAYMENT_APP
    before = inside.read_bytes()

    for spelling in (str(inside), inside.as_posix()):
        assert worktree_tool.write_file_in_worktree(path, spelling, "pwned = True\n")["status"] == "error"
        assert worktree_tool.commit_patch(path, spelling, "m")["status"] == "error"
    assert inside.read_bytes() == before


def test_write_refuses_a_directory(worktree):
    path, _branch = worktree

    assert worktree_tool.write_file_in_worktree(path, "services", "x")["status"] == "error"


@pytest.mark.parametrize("bad", ["../escape.py", "/etc/passwd", ".git/config", ".env", "--all", "-A", "", "services/../../x"])
def test_commit_stages_only_a_plain_file_inside_the_worktree(worktree, bad):
    path, _branch = worktree

    result = worktree_tool.commit_patch(path, bad, "message")

    assert result["status"] == "error"


def test_hooks_of_the_users_clone_do_not_run_for_the_commit(sample_repo, worktree):
    """The clone's hooks are the user's code and would run with Phoenix's environment."""
    path, _branch = worktree
    marker = sample_repo.parent / "hook_ran.txt"
    hook = sample_repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\necho ran > '{marker.as_posix()}'\nexit 1\n", encoding="utf-8", newline="\n")
    os.chmod(hook, 0o755)
    text = (Path(path) / PAYMENT_APP).read_text(encoding="utf-8")
    assert worktree_tool.write_file_in_worktree(path, PAYMENT_APP, text + "# patched\n")["status"] == "ok"

    committed = worktree_tool.commit_patch(path, PAYMENT_APP, "patch")

    assert committed["status"] == "ok", committed
    assert not marker.exists()


# ---- pushing and deleting go to the clone's own remote, through git, and are recorded ------


def _record_git(monkeypatch, returncode=0, stderr=""):
    calls = []

    def fake(args, cwd):
        calls.append((args, Path(cwd)))
        return subprocess.CompletedProcess(args, returncode, stdout="", stderr=stderr)

    monkeypatch.setattr(worktree_tool, "_run_git", fake)
    return calls


def test_push_branch_pushes_the_worktrees_branch_to_origin_and_nothing_else(monkeypatch, worktree):
    path, branch = worktree
    calls = _record_git(monkeypatch)

    result = worktree_tool.push_branch(path, branch)

    assert result == {"status": "ok", "branch": branch}
    assert calls == [(["push", "-u", "origin", f"HEAD:refs/heads/{branch}"], Path(path).resolve())]


def test_delete_remote_branch_deletes_exactly_the_named_ref_from_the_clones_remote(monkeypatch, sample_scope):
    calls = _record_git(monkeypatch)
    branch = "phoenix/tier3-incident-4-payment-service-1700000000"

    result = worktree_tool.delete_remote_branch(sample_scope, branch)

    assert result == {"status": "ok", "branch": branch}
    assert calls == [(["push", "origin", "--delete", f"refs/heads/{branch}"], sample_scope.root)]


@pytest.mark.parametrize("branch", [
    "main", "master", "", "phoenix/tier3-*", "phoenix/tier3-x y", "feature/someone-elses-work",
    "phoenix/test-abc", "../phoenix/tier3-x", "-d", "phoenix/tier3-x;rm",
])
def test_delete_remote_branch_refuses_anything_that_is_not_a_tier3_branch(monkeypatch, sample_scope, branch):
    calls = _record_git(monkeypatch)

    result = worktree_tool.delete_remote_branch(sample_scope, branch)

    assert result["status"] == "error"
    assert calls == []


def test_a_failed_remote_delete_is_reported_not_raised(monkeypatch, sample_scope):
    _record_git(monkeypatch, returncode=1, stderr="permission denied")

    result = worktree_tool.delete_remote_branch(sample_scope, "phoenix/tier3-incident-4-x-1")

    assert result["status"] == "error"
    assert "permission denied" in result["error"]


def test_a_remote_branch_that_is_already_gone_is_not_an_error(monkeypatch, sample_scope):
    _record_git(monkeypatch, returncode=1, stderr="error: unable to delete 'x': remote ref does not exist")

    result = worktree_tool.delete_remote_branch(sample_scope, "phoenix/tier3-incident-4-x-1")

    assert result["status"] == "ok"
    assert result.get("already_gone") is True


def test_git_runs_with_the_users_hooks_switched_off(monkeypatch, tmp_path):
    seen = []

    def fake_run(argv, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    worktree_tool._run_git(["status"], cwd=tmp_path)

    assert seen[0][:3] == ["git", "-c", f"core.hooksPath={os.devnull}"]
    assert seen[0][-1] == "status"
