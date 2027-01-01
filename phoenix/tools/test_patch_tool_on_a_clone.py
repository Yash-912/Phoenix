"""patch_tool works on the service's own clone, at its base branch, and on nothing else."""

import subprocess
from pathlib import Path

import pytest

import phoenix.tools.github_tool as github_tool
import phoenix.tools.patch_tool as patch_tool
import phoenix.tools.repo_tool as repo_tool
import phoenix.tools.test_runner_tool as test_runner_tool
import phoenix.tools.worktree_tool as worktree_tool

pytestmark = pytest.mark.usefixtures("sample_repo")

PAYMENT_APP = "services/payment-service/app.py"


def _git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
         "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    ).stdout


@pytest.mark.parametrize("module", [patch_tool, worktree_tool, github_tool, test_runner_tool])
def test_no_write_tool_holds_a_repository_root_of_its_own(module):
    """The tools are handed the service's scope; none can default to Phoenix's own checkout."""
    assert not hasattr(module, "REPO_ROOT")


def test_the_base_content_is_what_is_committed_on_the_base_branch_not_the_working_copy(sample_repo, sample_scope):
    committed = (sample_repo / PAYMENT_APP).read_text(encoding="utf-8")
    (sample_repo / PAYMENT_APP).write_text(committed + "\n# local edit nobody committed\n", encoding="utf-8", newline="\n")

    result = patch_tool.read_committed(sample_scope, PAYMENT_APP)

    assert result["status"] == "ok"
    assert result["content"].replace("\r\n", "\n") == committed.replace("\r\n", "\n")
    assert "local edit" not in result["content"]


def test_the_base_content_comes_from_the_base_branch_even_when_another_is_checked_out(sample_repo, sample_scope):
    on_main = patch_tool.read_committed(sample_scope, PAYMENT_APP)["content"]
    _git(sample_repo, "checkout", "-q", "-b", "other")
    (sample_repo / PAYMENT_APP).write_text(on_main + "\n# only on the other branch\n", encoding="utf-8", newline="\n")
    _git(sample_repo, "commit", "-q", "-am", "other branch change")

    assert patch_tool.read_committed(sample_scope, PAYMENT_APP)["content"] == on_main


def test_a_diff_is_computed_against_the_base_branch_so_a_local_edit_cannot_ride_along(sample_repo, sample_scope):
    committed = patch_tool.read_committed(sample_scope, PAYMENT_APP)["content"]
    (sample_repo / PAYMENT_APP).write_text(committed + "# unreviewed local edit\n", encoding="utf-8", newline="\n")

    result = patch_tool.generate_patch(sample_scope, PAYMENT_APP, committed.replace("SLOW_QUERY = False", "SLOW_QUERY = False  # x"))

    assert result["status"] == "ok"
    assert "unreviewed local edit" not in result["diff"]


@pytest.mark.parametrize("bad", ["/etc/passwd", "C:/Windows/win.ini", "C:\\x.py", "\\\\server\\share\\x.py", "", "../outside.py",
                                 "services/../../outside.py", ".git/config", ".env", "services/payment-service/.env"])
def test_read_and_diff_refuse_absolute_traversing_and_secret_paths(sample_repo, sample_scope, bad):
    (sample_repo / ".env").write_text("TOKEN=abc\n", encoding="utf-8")
    (sample_repo / "services" / "payment-service" / ".env").write_text("TOKEN=abc\n", encoding="utf-8")
    (sample_repo.parent / "outside.py").write_text("x = 1\n", encoding="utf-8")

    assert patch_tool.read_committed(sample_scope, bad)["status"] == "error"
    assert patch_tool.generate_patch(sample_scope, bad, "pwned = True\n")["status"] == "error"


def test_a_committed_credential_file_is_refused_even_though_git_has_it(sample_repo, sample_scope):
    (sample_repo / ".env").write_text("TOKEN=abc\n", encoding="utf-8")
    _git(sample_repo, "add", "-f", ".env")
    _git(sample_repo, "commit", "-q", "-m", "oops, the env file")

    assert patch_tool.read_committed(sample_scope, ".env")["status"] == "error"
    assert patch_tool.generate_patch(sample_scope, ".env", "TOKEN=other\n")["status"] == "error"


def test_a_link_out_of_the_clone_is_refused(tmp_path, sample_repo, sample_scope):
    outside = tmp_path / "outside_secret.py"
    outside.write_text("secret = 1\n", encoding="utf-8")
    link = sample_repo / "services" / "payment-service" / "escape.py"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")

    assert patch_tool.generate_patch(sample_scope, "services/payment-service/escape.py", "x = 1\n")["status"] == "error"
    assert patch_tool.read_committed(sample_scope, "services/payment-service/escape.py")["status"] == "error"


def test_a_base_branch_that_is_not_plain_never_reaches_git(monkeypatch, sample_repo):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("git ran")))
    scope = repo_tool.RepoScope(sample_repo, "services/payment-service", "--output=/tmp/x")

    assert patch_tool.read_committed(scope, PAYMENT_APP)["status"] == "error"


def test_a_file_the_base_branch_does_not_have_is_refused(sample_repo, sample_scope):
    """Untracked on the base branch: there is nothing to diff against, so nothing to patch."""
    (sample_repo / "services" / "payment-service" / "new_untracked.py").write_text("x = 1\n", encoding="utf-8")

    result = patch_tool.generate_patch(sample_scope, "services/payment-service/new_untracked.py", "x = 2\n")

    assert result["status"] == "error"
    assert "not tracked" in result["error"]


def test_the_clone_itself_is_never_written_by_patch_tool(sample_repo, sample_scope):
    before = _git(sample_repo, "status", "--porcelain")
    bytes_before = (sample_repo / PAYMENT_APP).read_bytes()
    current = patch_tool.read_committed(sample_scope, PAYMENT_APP)["content"]

    patch_tool.generate_patch(sample_scope, PAYMENT_APP, current.replace("SLOW_QUERY = False", "SLOW_QUERY = False  # y"))

    assert _git(sample_repo, "status", "--porcelain") == before
    assert (sample_repo / PAYMENT_APP).read_bytes() == bytes_before


def test_an_absolute_path_is_refused_even_when_it_names_a_real_file_inside_the_clone(sample_repo, sample_scope):
    inside = sample_repo / PAYMENT_APP

    for spelling in (str(inside), inside.as_posix()):
        assert patch_tool.read_committed(sample_scope, spelling)["status"] == "error"
        assert patch_tool.generate_patch(sample_scope, spelling, "x = 1\n")["status"] == "error"
