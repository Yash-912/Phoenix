"""A RepoScope carries what Tier 3 needs beyond where the code is: the base branch and the
user's install, test and lint commands, all read from the service's repo block."""

import phoenix.tools.repo_tool as repo_tool


def _clone(tmp_path):
    clone = tmp_path / "clone"
    (clone / "app").mkdir(parents=True)
    return clone


def test_a_scope_carries_the_base_branch_and_the_users_commands(tmp_path, write_phoenix_config):
    clone = _clone(tmp_path)
    write_phoenix_config({"notes": {
        "path": str(clone), "source_dir": "app", "base_branch": "release/1",
        "install_command": "pip install -e .", "test_command": "pytest -q", "lint_command": "ruff check .",
    }})

    scope = repo_tool.scope_for_service("notes")

    assert scope.base_branch == "release/1"
    assert scope.install_command == "pip install -e ."
    assert scope.test_command == "pytest -q"
    assert scope.lint_command == "ruff check ."


def test_a_scope_without_a_lint_command_has_none_and_the_base_branch_defaults_to_main(tmp_path, write_phoenix_config):
    clone = _clone(tmp_path)
    write_phoenix_config({"notes": {"path": str(clone), "source_dir": "app"}})

    scope = repo_tool.scope_for_service("notes")

    assert scope.base_branch == "main" and scope.lint_command is None


def test_a_scope_built_by_hand_has_no_commands_and_so_cannot_run_any(tmp_path):
    scope = repo_tool.RepoScope(_clone(tmp_path), "app")

    assert scope.install_command is None and scope.test_command is None
