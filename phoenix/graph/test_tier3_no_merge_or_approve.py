"""Tier 3 stops at a pull request: there is no code path that merges or approves one.

A source scan, not a behaviour test: the absence is the guarantee, so it is checked in the code
itself. Three things are scanned. No function or class in the Tier 3 modules is named for merging
or approving. Every `gh` command any Phoenix module builds is one of the four the pull request
step needs. No command list Phoenix builds for `gh` or `git` carries a word that merges,
approves, auto-merges, bypasses protection or force-pushes.
"""

import ast
import re
from pathlib import Path

import pytest

PHOENIX = Path(__file__).resolve().parents[1]
TIER3_MODULES = [
    "tools/github_tool.py", "tools/worktree_tool.py", "tools/test_runner_tool.py", "tools/patch_tool.py",
    "tools/repo_tool.py", "tools/git_tool.py", "graph/tier3_nodes.py",
]
ALLOWED_GH = {("pr", "create"), ("pr", "list"), ("pr", "diff"), ("pr", "comment")}
FORBIDDEN_WORDS = {
    "merge", "--merge", "--squash", "--rebase", "--admin", "--auto", "--approve", "approve", "review",
    "--force", "-f", "--force-with-lease", "--delete-branch", "api", "rebase", "close", "reopen", "ready",
}
MERGE_OR_APPROVE = re.compile(r"merge|approv", re.IGNORECASE)


def _sources():
    """Every Phoenix module that is not a test."""
    for path in sorted(PHOENIX.rglob("*.py")):
        if path.name.startswith("test_") or path.name == "conftest.py":
            continue
        yield path, ast.parse(path.read_text(encoding="utf-8"))


def _command_lists(tree):
    """Every list or tuple literal that starts like a command: its first element is gh or git."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
            first = node.elts[0]
            if isinstance(first, ast.Constant) and first.value in ("gh", "git"):
                yield node, [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]


def test_the_scan_sees_the_commands_it_is_meant_to_police():
    """A scan that finds nothing would pass for the wrong reason."""
    seen = {tuple(words[1:3]) for path, tree in _sources() for _n, words in _command_lists(tree) if words[0] == "gh"}

    assert ALLOWED_GH <= seen


def test_no_function_or_class_in_the_tier_3_modules_is_named_for_merging_or_approving():
    offenders = []
    for relative in TIER3_MODULES:
        tree = ast.parse((PHOENIX / relative).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and MERGE_OR_APPROVE.search(node.name):
                offenders.append(f"{relative}: {node.name}")
    assert offenders == []


def test_no_tier_3_module_calls_something_named_for_merging_or_approving():
    offenders = []
    for relative in TIER3_MODULES:
        tree = ast.parse((PHOENIX / relative).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                target = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if MERGE_OR_APPROVE.search(target):
                    offenders.append(f"{relative}:{node.lineno} {target}")
    assert offenders == []


def test_every_gh_command_phoenix_builds_is_one_of_the_four_the_pull_request_step_needs():
    offenders = []
    for path, tree in _sources():
        for node, words in _command_lists(tree):
            if words[0] == "gh" and tuple(words[1:3]) not in ALLOWED_GH:
                offenders.append(f"{path.relative_to(PHOENIX)}:{node.lineno} {words}")
    assert offenders == []


@pytest.mark.parametrize("word", sorted(FORBIDDEN_WORDS))
def test_no_command_phoenix_builds_for_gh_or_git_carries_a_word_that_merges_approves_or_forces(word):
    offenders = []
    for path, tree in _sources():
        for node, words in _command_lists(tree):
            if word in words:
                offenders.append(f"{path.relative_to(PHOENIX)}:{node.lineno} {words}")
    assert offenders == []


def test_the_only_github_actions_the_tier_3_policy_allows_are_open_and_comment():
    from phoenix.graph import safety_policy

    assert safety_policy.TIER3_ALLOWED_ACTIONS == {"open_pull_request", "comment_on_pull_request"}
    for action in ("merge_pull_request", "approve_pull_request", "push_to_main", "delete_branch"):
        with pytest.raises(PermissionError):
            safety_policy.assert_tier3_action(action)


def test_no_tier_3_module_talks_to_the_github_api_directly():
    """Everything goes through `gh` with a fixed argument list; there is no HTTP client to merge with."""
    offenders = []
    for relative in TIER3_MODULES:
        tree = ast.parse((PHOENIX / relative).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] + ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
                offenders += [f"{relative}: {n}" for n in names if n.split(".")[0] in {"requests", "httpx", "urllib", "http", "github", "aiohttp"}]
    assert offenders == []
