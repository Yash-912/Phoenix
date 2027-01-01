"""Applying a Tier 3 patch only ever happens inside a disposable worktree of the service's own
clone, never in the clone's working copy and never on Phoenix's checkout.

The clone, and the branch the worktree is cut from, come from the service's repo block (a
RepoScope); this module holds no repository root of its own. Mirrors the compose actuator's
discipline: every subprocess call is a fixed argv run with shell=False, every caller-supplied
value (branch name, file path) is validated against an allowlisted shape first, and nothing here
trusts a string enough to hand it to a shell. The one new risk this module introduces -- writing
LLM-authored content to disk -- is bounded by requiring the write to land inside a worktree this
module itself created, by the same path rules the read tools apply to the clone (no absolute
path, no traversal, no link, no credential file or repository internals).

The user's own hooks never run: they are the user's code, and they would run with Phoenix's
environment. The worktree is made outside the clone, so the clone's working copy, index and
checked-out branch are left exactly as they were.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from phoenix import config
from phoenix.tools import repo_tool
from phoenix.tools.repo_tool import RepoScope

# Worktrees are made here, outside every clone. Tests point it at a temporary folder.
WORKTREE_PARENT = Path(tempfile.gettempdir()) / "phoenix_worktrees"
GIT_TIMEOUT_SECONDS = 60

# Never a destination this module will create a worktree/branch for, and
# never a branch pr_opener is allowed to push to or open a PR against as its
# head. The protected-branch boundary is enforced here, independent of
# anything remediation_policy decides, so it holds even if a future caller
# gets the category routing wrong.
PROTECTED_BRANCHES = {"main", "master"}

# Every branch new_branch_name creates starts with this. delete_remote_branch will
# not touch a branch that does not, so the one remote deletion this module can do is
# confined to branches Phoenix's own Tier 3 runs create.
TIER3_BRANCH_PREFIX = "phoenix/tier3-"

# Revision syntax: a reflog selector, a parent or ancestor suffix. config refuses these in a
# base branch at startup, and the same rule is applied here so a scope built any other way is
# judged alike.
_REVISION_SYNTAX = re.compile(r"[\^~:?*\[\\@]")


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", f"core.hooksPath={os.devnull}", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT_SECONDS,
        shell=False,
    )


def _plain_branch(branch) -> bool:
    return config.is_safe_branch_name(branch) and not _REVISION_SYNTAX.search(branch)


def _safe_branch(branch: str) -> bool:
    return _plain_branch(branch) and branch not in PROTECTED_BRANCHES


def _owned_worktree(worktree_path: str) -> Path | None:
    """The resolved worktree folder if this module could have made it, else None.

    A worktree is a direct child of WORKTREE_PARENT. Anything else -- the user's clone, a path
    that merely looks like one -- is not a place this module writes to, commits in or pushes from.
    """
    try:
        path = Path(worktree_path).resolve()
        parent = WORKTREE_PARENT.resolve()
    except (OSError, ValueError):
        return None
    if path.parent != parent or not path.is_dir():
        return None
    return path


def new_branch_name(incident_id: int, service_name: str) -> str:
    """A unique, filesystem- and git-safe branch name for one Tier 3 attempt."""
    slug = re.sub(r"[^a-z0-9]+", "-", service_name.lower()).strip("-")
    return f"phoenix/tier3-incident-{incident_id}-{slug}-{int(time.time())}"


def create_worktree(scope: RepoScope, branch: str) -> dict:
    """`git worktree add -b <branch> <path> refs/heads/<base>` in the service's clone: a fresh
    checkout of the base branch, isolated from the clone's working copy.

    Refuses a branch name that is not safe, that names a protected branch or the base branch
    itself, or a base branch that is not a plain branch name or does not exist in the clone, all
    before anything is created.
    """
    if not _safe_branch(branch):
        return {"status": "error", "error": f"'{branch}' is not a safe/allowed branch name"}
    base = scope.base_branch
    if not _plain_branch(base):
        return {"status": "error", "error": f"the base branch {base!r} is not a plain branch name"}
    if branch == base:
        return {"status": "error", "error": "the worktree branch cannot be the base branch"}

    try:
        found = _run_git(["rev-parse", "--verify", "--quiet", f"refs/heads/{base}^{{commit}}"], cwd=scope.root)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    if found.returncode != 0:
        return {"status": "error", "error": f"the base branch '{base}' does not exist in the repository"}

    WORKTREE_PARENT.mkdir(parents=True, exist_ok=True)
    path = WORKTREE_PARENT / branch.replace("/", "__")

    try:
        result = _run_git(["worktree", "add", "-b", branch, str(path), f"refs/heads/{base}"], cwd=scope.root)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

    if result.returncode != 0:
        return {"status": "error", "error": result.stderr.strip() or "git worktree add failed"}

    return {"status": "ok", "path": str(path), "branch": branch}


def _checked_target(worktree: Path, file_path) -> tuple[Path | None, str | None]:
    """The file `file_path` names inside the worktree, or (None, why not)."""
    if not file_path or not isinstance(file_path, str):
        return None, f"'{file_path}' is not a path"
    if repo_tool._looks_absolute(file_path):
        return None, f"'{file_path}' is absolute and escapes the worktree"
    inside = RepoScope(worktree, ".")
    joined = Path(os.path.normpath(worktree / file_path))
    try:
        joined.relative_to(worktree)
    except ValueError:
        return None, f"'{file_path}' escapes the worktree"
    try:
        resolved = (worktree / file_path).resolve()
        resolved.relative_to(worktree)
    except (OSError, ValueError):
        return None, f"'{file_path}' escapes the worktree"
    if os.path.normcase(str(resolved)) != os.path.normcase(str(joined)):
        return None, f"'{file_path}' goes through a link, which is not followed"
    if repo_tool.is_secret_path(inside, joined) or repo_tool.is_secret_path(inside, Path(file_path)):
        return None, f"'{file_path}' is a protected file (credentials or repository internals)"
    return joined, None


def write_file_in_worktree(worktree_path: str, file_path: str, content: str) -> dict:
    """Write `content` to the existing file `file_path` inside the worktree -- and only inside it.

    The worktree has to be one this module made. `file_path` is refused if it is absolute, leaves
    the worktree once resolved, goes through a link, or names a credential file or repository
    internals.
    """
    worktree = _owned_worktree(worktree_path)
    if worktree is None:
        return {"status": "error", "error": f"'{worktree_path}' is not a worktree Phoenix created"}

    target, why = _checked_target(worktree, file_path)
    if target is None:
        return {"status": "error", "error": why}
    if not target.exists():
        return {"status": "error", "error": f"'{file_path}' does not exist in the worktree"}
    if not target.is_file():
        return {"status": "error", "error": f"'{file_path}' is not a file"}

    try:
        target.write_text(content, encoding="utf-8")
    except OSError as exc:
        return {"status": "error", "error": str(exc)}

    return {"status": "ok", "path": str(target.relative_to(worktree)).replace("\\", "/")}


def commit_patch(worktree_path: str, file_path: str, message: str) -> dict:
    """Stage exactly `file_path` and commit it inside the worktree.

    Staging the one named path rather than `git add -A` is itself a scope
    guard: nothing else the worktree happens to contain (an untracked file,
    a stray artifact) can ride along into the commit this becomes the diff
    for. The path is held to the same rules as a write.
    """
    worktree = _owned_worktree(worktree_path)
    if worktree is None:
        return {"status": "error", "error": f"'{worktree_path}' is not a worktree Phoenix created"}
    target, why = _checked_target(worktree, file_path)
    if target is None:
        return {"status": "error", "error": why}
    if not target.is_file():
        return {"status": "error", "error": f"'{file_path}' is not a file in the worktree"}

    add = _run_git(["add", "--", file_path], cwd=worktree)
    if add.returncode != 0:
        return {"status": "error", "error": add.stderr.strip() or "git add failed"}

    commit = _run_git(
        [
            "-c", "user.name=phoenix-tier3",
            "-c", "user.email=phoenix-tier3@localhost",
            "-c", "commit.gpgsign=false",
            "commit", "-m", message,
        ],
        cwd=worktree,
    )
    if commit.returncode != 0:
        return {"status": "error", "error": commit.stderr.strip() or commit.stdout.strip() or "git commit failed"}

    sha = _run_git(["rev-parse", "HEAD"], cwd=worktree)
    if sha.returncode != 0:
        return {"status": "error", "error": "commit succeeded but HEAD could not be resolved"}

    return {"status": "ok", "commit_sha": sha.stdout.strip()}


def diff_against_base(worktree_path: str, base: str = "HEAD~1") -> dict:
    """What the worktree's one commit actually changed, read back from git
    rather than trusted from the patch candidate -- this is the "inspect the
    final diff" step the validator re-checks scope against.
    """
    worktree = _owned_worktree(worktree_path)
    if worktree is None:
        return {"status": "error", "error": f"'{worktree_path}' is not a worktree Phoenix created"}
    result = _run_git(["diff", "--no-color", f"{base}..HEAD"], cwd=worktree)
    if result.returncode != 0:
        return {"status": "error", "error": result.stderr.strip() or "git diff failed"}
    files = _run_git(["diff", "--name-only", f"{base}..HEAD"], cwd=worktree)
    changed_files = [f for f in files.stdout.splitlines() if f.strip()] if files.returncode == 0 else []
    return {"status": "ok", "diff": result.stdout, "changed_files": changed_files}


def push_branch(worktree_path: str, branch: str) -> dict:
    """Push the worktree's branch to the clone's origin -- never to a protected branch,
    enforced here independently of whatever called this. A worktree shares its clone's
    remotes, so the remote is the user's, not Phoenix's."""
    if not _safe_branch(branch):
        return {"status": "error", "error": f"'{branch}' is not a safe/allowed branch name"}

    worktree = _owned_worktree(worktree_path)
    if worktree is None:
        return {"status": "error", "error": f"'{worktree_path}' is not a worktree Phoenix created"}
    result = _run_git(["push", "-u", "origin", f"HEAD:refs/heads/{branch}"], cwd=worktree)
    if result.returncode != 0:
        return {"status": "error", "error": result.stderr.strip() or "git push failed"}
    return {"status": "ok", "branch": branch}


def delete_remote_branch(scope: RepoScope, branch: str) -> dict:
    """Delete one branch from the clone's origin: exactly `refs/heads/<branch>`, nothing else.

    Only a branch this module's own naming could have produced (safe, not
    protected, and under TIER3_BRANCH_PREFIX) is accepted, and the ref is passed in
    full so no pattern or abbreviation can widen it. Whether it is safe to delete --
    that no open PR uses it and that this run is the one that pushed it -- is the
    caller's decision; this only refuses what is never deletable. A branch that is
    already gone is reported ok, since the goal state holds.
    """
    if not _safe_branch(branch) or not branch.startswith(TIER3_BRANCH_PREFIX):
        return {"status": "error", "error": f"'{branch}' is not a Tier 3 branch this module will delete"}

    try:
        result = _run_git(["push", "origin", "--delete", f"refs/heads/{branch}"], cwd=scope.root)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    if result.returncode != 0:
        stderr = result.stderr.strip()
        if "remote ref does not exist" in stderr:
            return {"status": "ok", "branch": branch, "already_gone": True}
        return {"status": "error", "error": stderr or "git push --delete failed"}
    return {"status": "ok", "branch": branch}


def discard_worktree(scope: RepoScope, worktree_path: str, branch: str | None = None) -> dict:
    """Remove the worktree and (best-effort) its local branch from the service's clone.

    Local only. A branch that was pushed is removed from origin separately, by
    delete_remote_branch, and only once the caller knows no PR uses it.

    Called on any Tier 3 failure path so a rejected or failed patch never
    lingers as stray state next to the clone. Best-effort: a worktree that is
    already gone, or a branch git refuses to delete, is reported rather than
    raised -- cleanup failing must not mask the validation failure that triggered it.
    Only a worktree this module made is removed.
    """
    errors = []
    worktree = _owned_worktree(worktree_path)
    if worktree is not None:
        result = _run_git(["worktree", "remove", "--force", str(worktree)], cwd=scope.root)
        if result.returncode != 0:
            errors.append(result.stderr.strip())
    elif Path(worktree_path).exists():
        errors.append(f"'{worktree_path}' is not a worktree Phoenix created; left alone")
    if branch and _safe_branch(branch):
        _run_git(["branch", "-D", branch], cwd=scope.root)  # best-effort, local only

    return {"status": "ok" if not errors else "error", "errors": errors}
