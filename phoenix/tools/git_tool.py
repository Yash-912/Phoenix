"""Read-only git history for the Tier 3 code investigator.

Both functions shell out to the real `git` binary against one service's clone
(a repo_tool.RepoScope built from the service's repo block) -- nothing here
fabricates a commit or a diff, and nothing here knows where Phoenix itself is
checked out. History and diffs default to the service's source folder. The same discipline
the compose actuator uses for compose applies here: a fixed argv, shell=False,
and every caller-supplied value validated against an allowlisted shape before
it reaches the subprocess, so there is no string path from a hypothesis or an
LLM's free text to an arbitrary git/shell flag.

Refs are validated with _SAFE_REF rather than passed through: git treats an
argument starting with "-" as a flag (ref="--upload-pack=touch x" would try to
run an arbitrary command if it ever reached `git log`), so any ref that could
be mistaken for an option is refused before subprocess.run ever sees it.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from phoenix.tools.repo_tool import RepoScope, _resolve_in_repo, is_secret_path

GIT_TIMEOUT_SECONDS = 20

# Deliberately conservative: short SHAs, branch/tag names, and the relative
# forms (~, ^) git actually uses. Nothing here can start with "-", so a ref
# cannot be mistaken for a flag by git itself.
_SAFE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/~^-]{0,99}$")

MAX_COMMITS = 50
DEFAULT_COMMITS = 10
MAX_DIFF_CHARS = 20_000


def _safe_ref(ref: str) -> bool:
    return bool(ref) and bool(_SAFE_REF.match(ref))


# Secret files are left out of every diff, whatever the caller asked for: a committed .env or
# key would otherwise come back as the text of the diff. Matching is case-insensitive.
_SECRET_PATHSPECS = (
    ":(exclude,icase,glob)**/.env*",
    ":(exclude,icase,glob)**/id_rsa*",
    ":(exclude,icase,glob)**/id_ed25519*",
    ":(exclude,icase,glob)**/id_ecdsa*",
    ":(exclude,icase,glob)**/id_dsa*",
    ":(exclude,icase,glob)**/*.pem",
    ":(exclude,icase,glob)**/*.key",
    ":(exclude,icase,glob)**/*.p12",
    ":(exclude,icase,glob)**/*.pfx",
)


def _pathspec(scope: RepoScope, path: str | None) -> str | None:
    """The path to filter by, relative to the clone: `path` if given, else the source folder.

    None means `path` was refused: it is absolute, escapes the clone (by ".." or by a symlink)
    or names a secret file. Callers report that as "outside the repository".
    """
    if path is None:
        return scope.source_dir
    resolved = _resolve_in_repo(scope, path)
    if resolved is None or is_secret_path(scope, resolved) or is_secret_path(scope, Path(path)):
        return None
    return resolved.relative_to(scope.root).as_posix()


def _run_git(scope: RepoScope, args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(scope.root), *args],
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT_SECONDS,
        shell=False,
    )


def get_git_commits(scope: RepoScope, path: str | None = None, limit: int = DEFAULT_COMMITS) -> dict:
    """Recent real commit history of the service's source folder, or of one file/directory in the clone.

    Returns {"status": "ok", "commits": [{"sha", "author", "date", "subject"}]}
    newest-first (git log's own order), or the error envelope.
    """
    limit = max(1, min(int(limit or DEFAULT_COMMITS), MAX_COMMITS))

    scoped = _pathspec(scope, path)
    if scoped is None:
        return {"status": "error", "error": f"path '{path}' is outside the repository"}

    args = ["log", f"-n{limit}", "--date=iso-strict", "--pretty=format:%H%x1f%an%x1f%ad%x1f%s%x1e", "--", scoped]

    try:
        result = _run_git(scope, args)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

    if result.returncode != 0:
        return {"status": "error", "error": result.stderr.strip() or "git log failed"}

    commits = []
    for record in result.stdout.split("\x1e"):
        record = record.strip()
        if not record:
            continue
        parts = record.split("\x1f")
        if len(parts) != 4:
            continue
        sha, author, date, subject = parts
        commits.append({"sha": sha, "author": author, "date": date, "subject": subject})

    return {"status": "ok", "commits": commits}


def get_git_diff(scope: RepoScope, base: str = "HEAD~1", head: str = "HEAD", path: str | None = None) -> dict:
    """The real diff between two refs, for the service's source folder or one file/directory in the clone.

    Returns {"status": "ok", "diff": "<unified diff text>"} or the error
    envelope. The diff is truncated at MAX_DIFF_CHARS for the audit trail and
    the LLM's context; `truncated` says so rather than silently cutting it.
    """
    if not _safe_ref(base):
        return {"status": "error", "error": f"'{base}' is not a valid git ref"}
    if not _safe_ref(head):
        return {"status": "error", "error": f"'{head}' is not a valid git ref"}

    scoped = _pathspec(scope, path)
    if scoped is None:
        return {"status": "error", "error": f"path '{path}' is outside the repository"}

    args = ["diff", "--no-color", f"{base}..{head}", "--", scoped, *_SECRET_PATHSPECS]

    try:
        result = _run_git(scope, args)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

    if result.returncode != 0:
        return {"status": "error", "error": result.stderr.strip() or "git diff failed"}

    diff = result.stdout
    truncated = len(diff) > MAX_DIFF_CHARS
    return {
        "status": "ok",
        "base": base,
        "head": head,
        "diff": diff[:MAX_DIFF_CHARS],
        "truncated": truncated,
    }
