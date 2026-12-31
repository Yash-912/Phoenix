"""The Tier 3 read tools work on a service's own clone and source folder.

Every test here builds a small repository that has nothing to do with Phoenix (a notes
app with an `app/` source folder, a `docs/` folder beside it, a committed `.env` and a file
outside the clone) and runs the tools against it. Phoenix's own checkout is never named.
"""

import os
import subprocess

import pytest

import phoenix.tools.git_tool as git_tool
import phoenix.tools.repo_tool as repo_tool

SECRET = "TOPSECRET_VALUE_12345"
OUTSIDE = "OUTSIDE_THE_CLONE_67890"


def _git(repo, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.autocrlf=false",
         "-c", "commit.gpgsign=false", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    )


def _commit(repo, message, files):
    for rel, text in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


@pytest.fixture
def notes_repo(tmp_path):
    """A clone of a notes app that is not Phoenix: source in app/, docs beside it."""
    repo = (tmp_path / "clone").resolve()
    repo.mkdir()
    (tmp_path / "outside.txt").write_text(OUTSIDE, encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, "start the notes app", {
        "app/main.py": "def save_note(text):\n    return needle_store(text)\n",
        "docs/guide.md": "the needle is described in the guide\n",
    })
    _commit(repo, "write the guide", {"docs/guide.md": "the needle is described in the guide\nmore words\n"})
    _commit(repo, "add the settings file", {".env": f"TOKEN={SECRET}\n", "app/util.py": "def helper():\n    return 1\n"})
    _commit(repo, "rotate the token", {".env": f"TOKEN={SECRET}_NEW\n"})
    return repo


@pytest.fixture
def scope(notes_repo):
    return repo_tool.RepoScope(notes_repo, "app")


def _symlink(link, target):
    """Make `link` point at `target`; on Windows without symlink rights a folder gets a junction."""
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
        return
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt" and target.is_dir():
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
        if made.returncode == 0:
            return
    pytest.skip("symlinks are not available here")


# ---- repository search and file read use the clone and the source folder -------------------


def test_a_search_with_no_path_looks_in_the_source_folder_only(scope):
    result = repo_tool.search_repository(scope, "needle")

    assert result["status"] == "ok"
    assert {m["file"] for m in result["matches"]} == {"app/main.py"}


def test_a_search_can_be_pointed_at_another_folder_of_the_same_clone(scope):
    result = repo_tool.search_repository(scope, "needle", path="docs")

    assert {m["file"] for m in result["matches"]} == {"docs/guide.md"}


def test_search_results_name_files_relative_to_the_clone(scope):
    files = {m["file"] for m in repo_tool.search_repository(scope, "def")["matches"]}

    assert files == {"app/main.py", "app/util.py"}


def test_a_file_is_read_from_the_clone_not_from_phoenix(scope):
    result = repo_tool.read_file(scope, "app/main.py")

    assert result["status"] == "ok"
    assert "def save_note" in result["content"]
    assert result["path"] == "app/main.py"


def test_a_phoenix_file_cannot_be_read_through_a_clone(scope):
    assert repo_tool.read_file(scope, "phoenix/tools/repo_tool.py")["status"] == "error"
    assert repo_tool.search_repository(scope, "def read_file", path="phoenix")["status"] == "error"
    assert repo_tool.search_repository(scope, "def read_file")["matches"] == []


def test_the_context_describes_the_clone_and_its_source_folder(scope):
    ctx = repo_tool.repo_context(scope)

    assert ctx["service_dir"] == "app"
    assert ctx["service_files"] == ["app/main.py", "app/util.py"]
    assert "docs/" in ctx["top_level"] and "app/" in ctx["top_level"]


def test_a_source_folder_of_dot_means_the_whole_clone(notes_repo):
    scope = repo_tool.RepoScope(notes_repo, ".")

    assert {m["file"] for m in repo_tool.search_repository(scope, "needle")["matches"]} == {"app/main.py", "docs/guide.md"}


# ---- a path outside the clone is refused ---------------------------------------------------


@pytest.mark.parametrize("path", [
    "../outside.txt",
    "app/../../outside.txt",
    "docs/../../../outside.txt",
    "..",
])
def test_a_traversal_out_of_the_clone_is_refused(scope, path):
    result = repo_tool.read_file(scope, path)

    assert result["status"] == "error"
    assert OUTSIDE not in str(result)
    assert repo_tool.search_repository(scope, OUTSIDE, path=path)["status"] == "error"


def test_an_absolute_path_is_refused_even_when_it_points_inside_the_clone(scope, notes_repo, tmp_path):
    for absolute in (str(tmp_path / "outside.txt"), str(notes_repo / "app" / "main.py")):
        assert repo_tool.read_file(scope, absolute)["status"] == "error"
        assert repo_tool.search_repository(scope, "def", path=absolute)["status"] == "error"


def test_a_symlinked_file_pointing_outside_the_clone_is_not_readable_or_searchable(scope, notes_repo, tmp_path):
    _symlink(notes_repo / "app" / "link.txt", tmp_path / "outside.txt")

    assert repo_tool.read_file(scope, "app/link.txt")["status"] == "error"
    assert OUTSIDE not in str(repo_tool.read_file(scope, "app/link.txt"))
    assert repo_tool.search_repository(scope, OUTSIDE)["matches"] == []
    assert repo_tool.search_repository(scope, OUTSIDE, path="app/link.txt").get("matches") in (None, [])


def test_a_symlinked_folder_pointing_outside_the_clone_is_not_followed(scope, notes_repo, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "notes.txt").write_text(OUTSIDE, encoding="utf-8")
    _symlink(notes_repo / "app" / "shared", elsewhere)

    assert repo_tool.read_file(scope, "app/shared/notes.txt")["status"] == "error"
    assert repo_tool.search_repository(scope, "app/shared", path="app/shared")["status"] == "error"
    assert repo_tool.search_repository(scope, OUTSIDE)["matches"] == []
    assert not any("shared" in f for f in repo_tool.repo_context(scope)["service_files"])


def test_a_source_folder_that_is_a_symlink_out_of_the_clone_is_not_a_scope(notes_repo, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _symlink(notes_repo / "linked", elsewhere)

    with pytest.raises(ValueError):
        repo_tool.RepoScope(notes_repo, "linked")


# ---- secret files stay excluded -------------------------------------------------------------


def test_a_committed_env_file_is_neither_readable_nor_searchable(notes_repo):
    scope = repo_tool.RepoScope(notes_repo, ".")

    assert repo_tool.read_file(scope, ".env")["status"] == "error"
    assert SECRET not in str(repo_tool.search_repository(scope, "TOKEN"))
    assert repo_tool.read_file(scope, ".git/config")["status"] == "error"


# ---- git history uses the clone and the source folder --------------------------------------


def test_history_with_no_path_is_the_source_folders(scope):
    result = git_tool.get_git_commits(scope)

    assert result["status"] == "ok"
    assert [c["subject"] for c in result["commits"]] == ["add the settings file", "start the notes app"]


def test_history_can_be_narrowed_to_a_file_in_the_clone(scope):
    result = git_tool.get_git_commits(scope, path="docs/guide.md")

    assert [c["subject"] for c in result["commits"]] == ["write the guide", "start the notes app"]


def test_the_diff_with_no_path_is_the_source_folders(scope):
    result = git_tool.get_git_diff(scope, base="HEAD~3", head="HEAD")

    assert result["status"] == "ok"
    assert "app/util.py" in result["diff"]
    assert "guide.md" not in result["diff"]


def test_a_diff_never_carries_a_secret_file(notes_repo):
    scope = repo_tool.RepoScope(notes_repo, ".")

    result = git_tool.get_git_diff(scope, base="HEAD~3", head="HEAD")

    assert result["status"] == "ok"
    assert SECRET not in result["diff"]
    assert "app/util.py" in result["diff"]


def test_history_of_a_secret_path_is_refused(scope):
    assert git_tool.get_git_commits(scope, path=".env")["status"] == "error"
    assert git_tool.get_git_diff(scope, base="HEAD~1", head="HEAD", path=".env")["status"] == "error"


@pytest.mark.parametrize("path", ["../outside.txt", "app/../../outside.txt", ".."])
def test_history_of_a_path_outside_the_clone_is_refused(scope, path):
    assert git_tool.get_git_commits(scope, path=path)["status"] == "error"
    assert git_tool.get_git_diff(scope, base="HEAD~1", head="HEAD", path=path)["status"] == "error"


def test_history_of_an_absolute_path_is_refused(scope, notes_repo):
    assert git_tool.get_git_commits(scope, path=str(notes_repo / "app" / "main.py"))["status"] == "error"


def test_history_through_a_symlink_out_of_the_clone_is_refused(scope, notes_repo, tmp_path):
    _symlink(notes_repo / "app" / "link.txt", tmp_path / "outside.txt")

    assert git_tool.get_git_commits(scope, path="app/link.txt")["status"] == "error"


def test_a_ref_that_looks_like_a_flag_still_never_reaches_git(scope):
    assert git_tool.get_git_diff(scope, base="--output=x")["status"] == "error"


# ---- the clone and source folder come from the service's repo block -----------------------


def test_a_service_with_a_repo_block_gets_its_clone_and_source_folder(notes_repo, write_phoenix_config):
    write_phoenix_config({"notes": {"path": str(notes_repo), "source_dir": "app"}})

    scope = repo_tool.scope_for_service("notes")

    assert scope == repo_tool.RepoScope(notes_repo, "app")


def test_a_service_with_no_repo_block_has_no_scope(notes_repo, write_phoenix_config):
    write_phoenix_config({"notes": {"path": str(notes_repo), "source_dir": "app"}, "billing": None})

    assert repo_tool.scope_for_service("billing") is None


def test_a_service_that_is_not_listed_has_no_scope(notes_repo, write_phoenix_config):
    write_phoenix_config({"notes": {"path": str(notes_repo), "source_dir": "app"}})

    assert repo_tool.scope_for_service("unlisted") is None


@pytest.mark.parametrize("source_dir", ["missing", "../elsewhere", "/etc"])
def test_a_repo_block_whose_source_folder_is_not_inside_the_clone_gives_no_scope(notes_repo, write_phoenix_config, source_dir):
    write_phoenix_config({"notes": {"path": str(notes_repo), "source_dir": source_dir}})

    assert repo_tool.scope_for_service("notes") is None


def test_a_repo_block_whose_clone_is_missing_gives_no_scope(tmp_path, write_phoenix_config):
    write_phoenix_config({"notes": {"path": str(tmp_path / "no-clone"), "source_dir": "app"}})

    assert repo_tool.scope_for_service("notes") is None


def test_an_unreadable_configuration_gives_no_scope(tmp_path):
    env = {"PHOENIX_CONFIG": str(tmp_path / "absent.yaml")}

    assert repo_tool.scope_for_service("notes", env) is None


# ---- Phoenix's own root is not used by these tools ------------------------------------------


@pytest.mark.parametrize("module", [repo_tool, git_tool])
def test_the_read_tools_hold_no_root_of_their_own(module):
    source = open(module.__file__, encoding="utf-8").read()

    assert not hasattr(module, "REPO_ROOT")
    assert "parents[" not in source
    assert "__file__" not in source
