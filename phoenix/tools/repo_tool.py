"""Read-only repository access for the Tier 3 code investigator.

Two tools, both scoped to one service's clone and nothing outside it:
search_repository (find candidate files/lines) and read_file (inspect one).
The clone and the service's source folder come from the service's repo block in
phoenix.yaml, as a RepoScope; the tools hold no root of their own, so Phoenix's
own checkout can never be what they read. Neither tool can escape the clone --
every path is resolved and checked against it before anything is opened -- and
neither can run a shell command. This is the whole of Tier 3's filesystem
reach; there is no third tool that writes.

Why resolve-then-check rather than a prefix string comparison: a prefix check
on the unresolved string passes "../../etc/passwd".startswith("D:/Agentic")
trivially (it doesn't, but a cleverer traversal can be built to), while
Path.resolve() collapses ".." segments before the comparison ever runs, so
the check is against where the path actually lands, not how it was spelled.
"""

from __future__ import annotations

import difflib
import os
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Mapping

from phoenix import config

# Directories no investigation should ever read into: version control
# internals, virtualenvs/dependencies, and caches. Excluding them is what
# keeps search_repository's results about the application, not about every
# third-party package a venv happens to vendor.
EXCLUDED_DIR_NAMES = {
    ".git", "agentic", "node_modules", "__pycache__", ".pytest_cache",
    ".phoenix_worktrees", "venv", ".venv", "dist", "build", ".mypy_cache",
}

# Files that hold credentials or the repository's own bookkeeping. EXCLUDED_DIR_NAMES
# already keeps .git out of search results, but read_file is given a path and opens
# it, so nothing stopped it reading .env, .git/config (which can embed a remote
# URL with a token) or a private key. Both tools now share this one rule, applied
# to where the path actually lands after resolution, so a symlink or a ".." segment
# is judged by its target and not by how it was spelled. Matching is case-insensitive:
# the repo is also checked out on Windows, where ".ENV" is the same file as ".env".
SECRET_NAME_PREFIXES = (".env", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
SECRET_DIR_NAMES = {".git"}

MAX_READ_LINES = 400
MAX_SEARCH_RESULTS = 30
MAX_MATCHES_PER_FILE = 5
# Binary/media extensions search_repository never opens -- a repo of any
# size has images and compiled artifacts, and decoding one as text either
# raises or returns noise no investigation can use.
SKIPPED_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".zip", ".pyc", ".so",
    ".dll", ".exe", ".db", ".sqlite", ".woff", ".woff2", ".ttf",
}


def _looks_absolute(text: str) -> bool:
    """True for anything that names a place by itself rather than relative to a folder.

    Path.is_absolute() alone is not enough on Windows, where "/etc" has no drive and so is
    "relative" to the current drive; a leading slash or a drive is refused on every host.
    """
    return (
        Path(text).is_absolute()
        or text.startswith(("/", "\\"))
        or bool(PureWindowsPath(text).drive)
    )


@dataclass(frozen=True)
class RepoScope:
    """One service's clone and the source folder inside it. Every tool path is judged against `root`.

    Building one checks that both exist and that the source folder, once symlinks and ".."
    segments are resolved, lies inside the clone; anything else raises ValueError, so a scope that
    exists is a scope the tools can trust. `source_dir` is kept as a forward-slash path relative
    to `root` ("." when the service's code is the whole clone).
    """

    root: Path
    source_dir: str
    # What Tier 3 needs beyond where the code is, all from the service's repo block. A scope built
    # by hand (the read tools' tests) has no commands, and the write and test tools refuse one.
    base_branch: str = "main"
    # The commands are settings, not identity: two scopes on the same clone and folder are equal.
    install_command: str | None = field(default=None, compare=False)
    test_command: str | None = field(default=None, compare=False)
    lint_command: str | None = field(default=None, compare=False)

    def __post_init__(self):
        try:
            root = Path(self.root).resolve(strict=True)
        except (OSError, ValueError) as exc:
            raise ValueError(f"the repository path {str(self.root)!r} does not exist") from exc
        if not root.is_dir():
            raise ValueError(f"the repository path {str(root)!r} is not a directory")
        folder = self.source_dir
        if not isinstance(folder, str) or not folder.strip() or _looks_absolute(folder):
            raise ValueError(f"the source folder {folder!r} must be a path inside the repository")
        try:
            source = (root / folder).resolve(strict=True)
            relative = source.relative_to(root)
        except (OSError, ValueError) as exc:
            raise ValueError(f"the source folder {folder!r} is not a folder inside the repository") from exc
        if not source.is_dir():
            raise ValueError(f"the source folder {folder!r} is not a folder")
        object.__setattr__(self, "root", root)
        object.__setattr__(self, "source_dir", relative.as_posix())

    @property
    def source_path(self) -> Path:
        return self.root / self.source_dir


def scope_for_service(service_name: str, env: Mapping[str, str] = os.environ) -> RepoScope | None:
    """The clone and source folder from the service's repo block in phoenix.yaml, or None.

    None means Tier 3 has nothing to read for this service: it is not listed, it has no repo
    block, the clone or its source folder is missing or escapes, or the file cannot be loaded.
    Every one of those fails closed to "not eligible" rather than to some other directory.
    """
    try:
        settings = config.load_settings(config.config_path(env), env)
    except config.ConfigError:
        return None
    for service in settings.services:
        if service.name == service_name:
            if service.repo is None:
                return None
            try:
                repo = service.repo
                return RepoScope(
                    Path(repo.path), repo.source_dir, repo.base_branch,
                    repo.install_command, repo.test_command, repo.lint_command,
                )
            except ValueError:
                return None
    return None


def _resolve_in_repo(scope: RepoScope, rel_path: str) -> Path | None:
    """`rel_path` resolved under the clone, or None if it escapes or is absolute.

    An absolute path is refused outright rather than joined: Path(a) / b
    discards `a` entirely when `b` is itself absolute (POSIX) or drive-rooted
    (Windows), so joining would silently let an absolute `rel_path` resolve to
    itself regardless of the clone, defeating the check that follows it.
    """
    if not rel_path or not isinstance(rel_path, str) or _looks_absolute(rel_path):
        return None
    try:
        candidate = (scope.root / rel_path).resolve()
    except (OSError, ValueError):
        return None
    try:
        candidate.relative_to(scope.root)
    except ValueError:
        return None
    return candidate


def is_secret_path(scope: RepoScope, path: Path) -> bool:
    """True if `path` is a credential file or lies inside version-control internals.

    `path` may be absolute under the clone or relative to it; a symlink is judged
    by what it points at as well as by its own name.
    """
    candidates = [path]
    try:
        if path.is_symlink():
            candidates.append(path.resolve())
    except OSError:
        return True
    for candidate in candidates:
        try:
            parts = candidate.relative_to(scope.root).parts if candidate.is_absolute() else candidate.parts
        except ValueError:
            parts = candidate.parts
        lowered = [part.lower() for part in parts]
        if any(part in SECRET_DIR_NAMES for part in lowered):
            return True
        name = lowered[-1] if lowered else ""
        if name.startswith(SECRET_NAME_PREFIXES) or name.endswith(SECRET_SUFFIXES):
            return True
    return False


def _inside_clone(scope: RepoScope, path: Path) -> bool:
    """True if `path` lands inside the clone once symlinks are followed."""
    try:
        path.resolve().relative_to(scope.root)
    except (OSError, ValueError):
        return False
    return True


def _iter_source_files(scope: RepoScope, start: Path):
    for path in start.rglob("*"):
        if not path.is_file():
            continue
        if any(part in EXCLUDED_DIR_NAMES for part in path.relative_to(scope.root).parts):
            continue
        # A link whose target is outside the clone is a way out of it, whatever it is named.
        if not _inside_clone(scope, path):
            continue
        if is_secret_path(scope, path):
            continue
        if path.suffix.lower() in SKIPPED_EXTENSIONS:
            continue
        yield path


# ---- where the code lives, and what a wrong path probably meant --------------------------
#
# The investigator used to be handed a deployment marker and nothing else, and a marker is
# a label: it appears in chaos tooling and deployment records, never in the service's own
# source. With no directory listing and no hint it guessed paths that did not exist. These
# give it the service's directory and the layout around it, and a wrong path gets the
# nearest real one back.

MAX_LAYOUT_FILES = 40
_MIN_SUBSTRING_LENGTH = 4
_SUGGESTION_CUTOFF = 0.75


def _relative(scope: RepoScope, path: Path) -> str:
    return str(path.relative_to(scope.root)).replace("\\", "/")


def _visible_children(parent: Path) -> list[Path]:
    try:
        entries = sorted(parent.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    return [e for e in entries if not e.name.startswith(".") and e.name not in EXCLUDED_DIR_NAMES]


def repo_context(scope: RepoScope) -> dict:
    """The clone's top-level layout and the source folder's files, for the prompt.

    Never raises: a layout that cannot be read is an emptier context, not a stopped
    investigation. File lists are capped, and say when they were.
    """
    top_level = [e.name + "/" if e.is_dir() else e.name for e in _visible_children(scope.root)][:MAX_LAYOUT_FILES]
    try:
        files = sorted(_relative(scope, p) for p in _iter_source_files(scope, scope.source_path))
    except OSError:
        files = []
    return {
        "top_level": top_level,
        "service_dir": scope.source_dir,
        "service_files": files[:MAX_LAYOUT_FILES],
        "service_files_truncated": len(files) > MAX_LAYOUT_FILES,
    }


def _normalise(name: str) -> str:
    return name.lower().replace("_", "-")


def _closest_child(parent: Path, name: str) -> Path | None:
    """The child of `parent` that `name` most plausibly meant, or None."""
    children = _visible_children(parent)
    wanted = _normalise(name)
    by_name = {_normalise(c.name): c for c in children}
    if wanted in by_name:
        return by_name[wanted]
    if len(wanted) >= _MIN_SUBSTRING_LENGTH:
        for norm, child in by_name.items():
            if wanted in norm:
                return child
    close = difflib.get_close_matches(wanted, list(by_name), n=1, cutoff=_SUGGESTION_CUTOFF)
    return by_name[close[0]] if close else None


def suggest_paths(scope: RepoScope, path: str, limit: int = 3) -> list[str]:
    """Existing paths a wrong `path` probably meant. Always real paths, never a guess.

    A segment that does not exist is matched against its real siblings (so
    `services/foo_bar/app.py` finds `services/foo-bar/app.py`); a name that
    matches nothing there is looked for one level down in every directory (so a bare
    `foo_bar` or `bar` finds `services/foo-bar` and `services/bar-service`).
    """
    parts = [p for p in Path(str(path).replace("\\", "/")).parts if p not in ("", ".", "/")]
    if not parts or ".." in parts:
        return []
    try:
        current = scope.root
        for index, part in enumerate(parts):
            if (current / part).exists():
                current = current / part
                continue
            rest = parts[index + 1:]
            sibling = _closest_child(current, part)
            if sibling is not None:
                corrected = sibling.joinpath(*rest) if rest else sibling
                return [_relative(scope, corrected if corrected.exists() else sibling)]
            wanted = _normalise(part)
            found = {}
            for top in _visible_children(scope.root):
                if not top.is_dir():
                    continue
                for child in _visible_children(top):
                    norm = _normalise(child.name)
                    if norm == wanted or (len(wanted) >= _MIN_SUBSTRING_LENGTH and wanted in norm):
                        corrected = child.joinpath(*rest) if rest else child
                        target = corrected if corrected.exists() else child
                        # A wrong path is nearly always a directory the caller meant to search or
                        # read inside, so directories rank ahead of files, an exact name ahead of
                        # a longer one that merely contains it, then the shorter name.
                        found[_relative(scope, target)] = (not target.is_dir(), norm != wanted, len(norm))
            return sorted(found, key=lambda p: (*found[p], p))[:limit]
    except OSError:
        return []
    return []


def _did_you_mean(scope: RepoScope, path: str) -> str:
    suggestions = suggest_paths(scope, path)
    return f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""


def search_repository(scope: RepoScope, query: str, path: str | None = None, max_results: int = MAX_SEARCH_RESULTS) -> dict:
    """Case-insensitive literal search for `query` across text files under
    `path` (default: the service's source folder), which must lie inside the clone.

    Returns {"status": "ok", "matches": [{"file", "line", "text"}, ...]} or
    the {"status": "error", "error": ...} envelope scoring._is_usable reads.
    Never raises: a file that cannot be decoded as UTF-8 is skipped, not
    fatal to the search.
    """
    if not query or not query.strip():
        return {"status": "error", "error": "query must be a non-empty string"}

    start = scope.source_path
    if path:
        resolved = _resolve_in_repo(scope, path)
        if resolved is None:
            return {"status": "error", "error": f"path '{path}' is outside the repository"}
        start = resolved

    if not start.exists():
        return {"status": "error", "error": f"path '{path or '.'}' does not exist.{_did_you_mean(scope, path) if path else ''}"}

    needle = query.lower()
    matches: list[dict] = []
    if start.is_file():
        files = [] if is_secret_path(scope, start) else [start]
    else:
        files = _iter_source_files(scope, start)

    for file_path in files:
        if len(matches) >= max_results:
            break
        try:
            text = file_path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        per_file = 0
        for lineno, line in enumerate(text.splitlines(), start=1):
            if needle in line.lower():
                matches.append({
                    "file": str(file_path.relative_to(scope.root)).replace("\\", "/"),
                    "line": lineno,
                    "text": line.strip()[:200],
                })
                per_file += 1
                if per_file >= MAX_MATCHES_PER_FILE or len(matches) >= max_results:
                    break

    return {"status": "ok", "query": query, "matches": matches, "truncated": len(matches) >= max_results}


def read_file(scope: RepoScope, path: str, start_line: int | None = None, end_line: int | None = None) -> dict:
    """The text of `path` (optionally one line range), inside the clone.

    Capped at MAX_READ_LINES per call so one read cannot pull an entire large
    file into the LLM's context; a caller that needs more pages through
    start_line/end_line across more than one call.
    """
    resolved = _resolve_in_repo(scope, path)
    if resolved is None:
        return {"status": "error", "error": f"path '{path}' is outside the repository"}
    # Before the existence check, so a protected path gets the same answer whether
    # or not the file is there.
    if is_secret_path(scope, resolved) or is_secret_path(scope, Path(path)):
        return {"status": "error", "error": f"'{path}' is a protected file (credentials or git internals) and is not readable"}
    if not resolved.exists():
        return {"status": "error", "error": f"'{path}' does not exist in the repository.{_did_you_mean(scope, path)}"}
    if not resolved.is_file():
        return {"status": "error", "error": f"'{path}' is not a file"}
    if resolved.suffix.lower() in SKIPPED_EXTENSIONS:
        return {"status": "error", "error": f"'{path}' is a binary/media file, not readable as text"}

    try:
        text = resolved.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return {"status": "error", "error": f"'{path}' is not valid UTF-8 text"}
    except OSError as exc:
        return {"status": "error", "error": str(exc)}

    lines = text.splitlines()
    total = len(lines)
    lo = max(1, start_line or 1)
    hi = min(total, end_line or total, lo + MAX_READ_LINES - 1)
    if lo > total:
        return {"status": "error", "error": f"start_line {lo} is past end of file ({total} lines)"}

    snippet = "\n".join(lines[lo - 1:hi])
    return {
        "status": "ok",
        "path": str(resolved.relative_to(scope.root)).replace("\\", "/"),
        "start_line": lo,
        "end_line": hi,
        "total_lines": total,
        "truncated": hi < (end_line or total),
        "content": snippet,
    }
