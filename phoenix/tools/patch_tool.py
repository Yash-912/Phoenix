"""Turning a proposed file body into a diff, and deciding whether that diff is
safe to even attempt applying.

Two separate jobs on purpose. generate_patch is pure data transformation: old
content in, new content in, a unified diff out -- it never decides whether the
change is acceptable, only computes what changed. validate_patch_scope is the
deterministic gate the PRD calls for: every rejection reason it can return
(multi-file is structurally impossible here since one call is one file;
a test file; a chaos toggle; a lock file; a rename/delete masquerading as a
content change; too large to be "minimal") is checked here, in code the LLM
never runs, before anything touches a worktree.

Nothing in this module ever writes to the service's clone, and it holds no repository root of
its own: every function that reads is handed the service's RepoScope. generate_patch only reads
the file as committed on the base branch to diff against; the write happens later, inside an
isolated worktree, in phoenix.tools.worktree_tool.
"""

from __future__ import annotations

import ast
import copy
import difflib
import os
import re
import subprocess
from pathlib import Path, PurePosixPath

from phoenix import config
from phoenix.tools import repo_tool
from phoenix.tools.repo_tool import RepoScope

MAX_CHANGED_LINES = 60
MAX_HUNKS = 4

LOCK_FILE_NAMES = {
    "requirements.txt", "package-lock.json", "poetry.lock", "Pipfile.lock",
    "uv.lock", "package.json", "yarn.lock", "Cargo.lock",
}

BINARY_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".zip", ".pyc", ".so", ".dll", ".exe"}

# Chaos-mechanism identifiers across both real scenarios' services, named
# generically (flags, env toggle, the /chaos/ route prefix, the hard-kill
# call) rather than per-scenario, so the same check rejects a patch that
# "fixes" Scenario 2 by touching SLOW_QUERY and one that "fixes" Scenario 3 by
# touching LEAK_ENABLED -- and any future chaos toggle named the same way --
# without needing a new entry per scenario.
CHAOS_TOKEN_PATTERN = re.compile(
    r"CHAOS_ENABLED|SLOW_QUERY|LEAK_ENABLED|CPU_SPIKE|BLIP_UNTIL|/chaos/|os\._exit"
)


# What the patch generator is told it may not touch. They mirror what
# validate_patch_scope enforces, stated generically so the same list serves
# every defect: whichever function the investigation names is the target, and
# anything else -- including a dispatcher that merely selects between a good
# and a defective implementation -- is off limits unless it is the target.
FORBIDDEN_AREAS = (
    "every function other than the target function, including any dispatcher that selects between implementations",
    "feature flags and chaos toggles",
    "test files",
    "dependency and lock files",
    "any file other than the target file",
)


def _normalise_target(target: str | None) -> str:
    """'Store.put', 'put()' and 'put' all name the function `put`."""
    name = (target or "").strip().split("(", 1)[0].strip()
    return name.rsplit(".", 1)[-1].strip()


def same_target(declared: str | None, target: str | None) -> bool:
    """Whether two spellings name the same function (`Store.put`, `put()`, `put`)."""
    wanted = _normalise_target(target)
    return bool(wanted) and _normalise_target(declared) == wanted


def _functions(tree: ast.AST) -> dict[str, ast.AST]:
    """Every def in the module keyed by dotted qualified name, nested defs and
    class methods included."""
    found: dict[str, ast.AST] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualified = f"{prefix}{child.name}"
                found[qualified] = child
                visit(child, f"{qualified}.")
            elif isinstance(child, ast.ClassDef):
                visit(child, f"{prefix}{child.name}.")
            else:
                visit(child, prefix)

    visit(tree, "")
    return found


def function_exists(content: str, target_function: str | None) -> bool:
    name = _normalise_target(target_function)
    if not name:
        return False
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return False
    return any(q.rsplit(".", 1)[-1] == name for q in _functions(tree))


# The only module-level statements a fix may add. Anything else -- a class,
# arbitrary code -- is not a supporting declaration for a function body.
_ADDABLE = (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.Assign, ast.AnnAssign)


class _MaskTargets(ast.NodeTransformer):
    """Replace every def named `name` with `pass`, so what is left of the module
    is exactly the part a patch must not touch."""

    def __init__(self, name: str) -> None:
        self.name = name

    def visit_FunctionDef(self, node):
        return ast.Pass() if node.name == self.name else self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef


def _span(node: ast.AST) -> tuple[int, int]:
    first = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))])
    return first, node.end_lineno


def _bound_names(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Import):
        return {a.asname or a.name.split(".")[0] for a in node.names}
    if isinstance(node, ast.ImportFrom):
        return {a.asname or a.name for a in node.names}
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return {node.name}
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    return {n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name)}


def _used_names(nodes: list[ast.AST]) -> set[str]:
    return {n.id for node in nodes for n in ast.walk(node) if isinstance(n, ast.Name)}


def _import_time_effect(statement: ast.AST) -> str | None:
    """Why running this module-level statement at import time could do more
    than bind a name, or None if it cannot.

    A supporting declaration is imported before any test runs, so anything it
    executes runs during collection. Imports and literal constants are allowed.
    Assignments to anything but a plain name, or to a value that is not a
    literal, are not, and neither is a function whose decorators, defaults or
    annotations make a call when it is defined.
    """
    if isinstance(statement, (ast.Import, ast.ImportFrom)):
        return None
    if isinstance(statement, (ast.Assign, ast.AnnAssign)):
        targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
        if not all(isinstance(t, ast.Name) for t in targets):
            return "assigns to something other than a plain name"
        if statement.value is None:
            return None
        try:
            ast.literal_eval(statement.value)
        except (ValueError, TypeError, SyntaxError):
            return "assigns a value that is computed at import time, not a literal constant"
        return None
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
        header = [*statement.decorator_list, statement.args]
        if statement.returns is not None:
            header.append(statement.returns)
        if any(isinstance(n, ast.Call) for part in header for n in ast.walk(part)):
            return "calls something while the function is being defined"
        return None
    return "runs code when the module is imported"


def _outside_target_change(old_content, new_content, old_tree, new_tree, name, targets) -> str | None:
    """Why the patch changes something other than the target, or None.

    Every changed line has to be inside the target function, or inside a new
    import, constant or helper that the target (directly, or through another new
    declaration) actually uses. So a fix can bring along what it needs, and
    nothing else moves: not a docstring, not a comment, not whitespace, not an
    existing constant, class or import. The AST cannot see a comment or a blank
    line, which is why the final comparison is on lines; it is the AST that says
    which new statements count as additions and whether the fix uses them.
    """
    old_lines = old_content.splitlines()
    new_lines = new_content.splitlines()
    old_functions = _functions(old_tree)
    new_functions = _functions(new_tree)
    target_nodes = [new_functions[q] for q in targets]

    masked_old = [ast.dump(s) for s in _MaskTargets(name).visit(copy.deepcopy(old_tree)).body]
    masked_new = [ast.dump(s) for s in _MaskTargets(name).visit(copy.deepcopy(new_tree)).body]
    added = []
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, masked_old, masked_new, autojunk=False).get_opcodes():
        if tag == "insert":
            added.extend(new_tree.body[j1:j2])
    candidates = [s for s in added if isinstance(s, _ADDABLE)]

    needed = _used_names(target_nodes)
    kept: list[ast.AST] = []
    grew = True
    while grew:
        grew = False
        for statement in candidates:
            if statement not in kept and _bound_names(statement) & needed:
                kept.append(statement)
                needed |= _used_names([statement])
                grew = True
    unused = [s for s in candidates if s not in kept]
    if unused:
        names = ", ".join(sorted(n for s in unused for n in _bound_names(s)))
        return (
            f"patch adds module-level {names} that the target function '{name}' does not use; "
            f"only what the fix itself needs may be added"
        )
    for statement in kept:
        effect = _import_time_effect(statement)
        if effect is not None:
            names = ", ".join(sorted(_bound_names(statement))) or "a statement"
            return (
                f"patch adds module-level {names} that {effect}; supporting declarations "
                f"must be imports, literal constants or plain functions"
            )

    allowed_old = {n for q in targets for n in range(_span(old_functions[q])[0], _span(old_functions[q])[1] + 1)}
    allowed_new = {n for node in target_nodes for n in range(_span(node)[0], _span(node)[1] + 1)}
    for statement in kept:
        start, end = _span(statement)
        allowed_new.update(range(start, end + 1))
        row = start - 1
        while row >= 1 and not new_lines[row - 1].strip():
            allowed_new.add(row)
            row -= 1
        row = end + 1
        while row <= len(new_lines) and not new_lines[row - 1].strip():
            allowed_new.add(row)
            row += 1

    docstring = None
    first = old_tree.body[0] if old_tree.body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        docstring = (first.lineno, first.end_lineno)

    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        old_bad = [n for n in range(i1 + 1, i2 + 1) if n not in allowed_old]
        new_bad = [n for n in range(j1 + 1, j2 + 1) if n not in allowed_new]
        if not old_bad and not new_bad:
            continue
        line_no = new_bad[0] if new_bad else old_bad[0]
        text = (new_lines[line_no - 1] if new_bad else old_lines[line_no - 1]).strip() or "a blank line"
        in_docstring = docstring and any(docstring[0] <= n <= docstring[1] for n in old_bad)
        return (
            f"patch changes lines outside the target function '{name}': line {line_no} `{text[:80]}`"
            f"{' (the module docstring)' if in_docstring else ''}; only '{name}' may change, plus any "
            f"import, constant or helper it needs, added without altering anything else"
        )
    return None


def check_target_function(file_path: str, old_content: str, new_content: str, target_function: str | None) -> tuple[bool, str]:
    """The patch must change the investigation's target function and no other
    function. Compared on the AST, not on text, so reformatting or comments
    cannot disguise a change and a cosmetic rewrite of some other function
    cannot pass as a fix. Only the target may change, and the one thing allowed
    alongside it is an addition the fix itself uses -- a new import, constant or
    helper function that the target (or another such addition) refers to. Every
    other line has to be exactly as it was: see _outside_target_change.
    """
    name = _normalise_target(target_function)
    if not name:
        return False, "no target function was identified, so the patch cannot be tied to the defect"
    if not file_path.lower().endswith(".py"):
        return False, f"the patch cannot be verified against target function '{name}': '{file_path}' is not a Python file"
    try:
        old_tree = ast.parse(old_content)
    except SyntaxError as exc:
        return False, f"'{file_path}' as committed does not parse as Python ({exc.msg}, line {exc.lineno})"
    try:
        new_tree = ast.parse(new_content)
    except SyntaxError as exc:
        return False, f"the patched '{file_path}' does not parse as Python ({exc.msg}, line {exc.lineno})"

    old_functions = _functions(old_tree)
    new_functions = _functions(new_tree)
    targets = [q for q in old_functions if q.rsplit(".", 1)[-1] == name]
    if not targets:
        return False, f"target function '{name}' is not defined in '{file_path}' as committed"

    target_changed = False
    for qualified in targets:
        if qualified not in new_functions:
            return False, f"patch removes or renames the target function '{name}'"
        if ast.dump(old_functions[qualified]) != ast.dump(new_functions[qualified]):
            target_changed = True

    target_set = set(targets)
    altered = [
        q for q in old_functions
        if q not in target_set
        and not any(t.startswith(f"{q}.") for t in target_set)
        and (q not in new_functions or ast.dump(old_functions[q]) != ast.dump(new_functions[q]))
    ]
    if not target_changed:
        instead = f"it changes {', '.join(altered)} instead" if altered else "it changes only code outside any function"
        return False, (
            f"patch does not modify the target function '{name}' ({instead}); "
            f"the fix has to be made inside '{name}' itself"
        )
    if altered:
        return False, (
            f"patch also changes code outside the target function '{name}': {', '.join(altered)}; "
            f"only '{name}' may be changed"
        )
    outside = _outside_target_change(old_content, new_content, old_tree, new_tree, name, targets)
    if outside is not None:
        return False, outside
    return True, f"only the target function '{name}' changed"


def _resolve_in_repo(scope: RepoScope, rel_path: str) -> Path | None:
    """`rel_path` inside the service's clone, or None if it is absolute, leaves the clone once
    resolved (a link out of it included), or names a credential file or repository internals.
    The same rules the read tools apply, so a path Tier 3 may not read is one it may not patch."""
    resolved = repo_tool._resolve_in_repo(scope, rel_path)
    if resolved is None:
        return None
    if repo_tool.is_secret_path(scope, resolved) or repo_tool.is_secret_path(scope, Path(rel_path)):
        return None
    return resolved


def read_committed(scope: RepoScope, file_path: str) -> dict:
    """The content of `file_path` as committed on the base branch, not as it sits in the
    working tree and not as whichever branch the clone has checked out.

    Tier 3 applies its patch inside a worktree cut from the base branch, so the diff
    has to be computed against that branch too. Diffing against the working tree
    would drag any uncommitted local edit into the "actual" committed diff
    (and into the PR), which is both wrong and a way for unreviewed local
    changes to ride along.
    """
    resolved = _resolve_in_repo(scope, file_path)
    if resolved is None:
        return {"status": "error", "error": f"'{file_path}' is outside the repository, or is a protected file"}
    base = scope.base_branch
    if not config.is_safe_branch_name(base):
        return {"status": "error", "error": f"the base branch {base!r} is not a plain branch name"}
    rel = resolved.relative_to(scope.root).as_posix()
    try:
        result = subprocess.run(
            ["git", "-c", f"core.hooksPath={os.devnull}", "-C", str(scope.root), "show", f"refs/heads/{base}:{rel}"],
            capture_output=True, text=True, encoding="utf-8", timeout=20, shell=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    if result.returncode != 0:
        return {"status": "error", "error": f"'{rel}' is not tracked on the base branch '{base}': {result.stderr.strip()}"}
    return {"status": "ok", "path": rel, "content": result.stdout}


def generate_patch(scope: RepoScope, file_path: str, new_content: str) -> dict:
    """Diff `new_content` against `file_path` as committed on the service's base branch.

    Refuses (as an error envelope, never raising) a path outside the clone or to a protected
    file, a path that doesn't already exist (Tier 3 modifies one existing file, never
    creates one), a binary file, or content identical to what's already
    there. Everything else about whether the change is *acceptable* is
    validate_patch_scope's job, not this function's.
    """
    resolved = _resolve_in_repo(scope, file_path)
    if resolved is None:
        return {"status": "error", "error": f"'{file_path}' is outside the repository, or is a protected file"}
    if not resolved.exists() or not resolved.is_file():
        return {"status": "error", "error": f"'{file_path}' does not exist as a file in the repository"}
    if resolved.suffix.lower() in BINARY_EXTENSIONS:
        return {"status": "error", "error": f"'{file_path}' is a binary file"}

    committed = read_committed(scope, file_path)
    if committed.get("status") != "ok":
        return committed
    old_content = committed["content"]

    if not isinstance(new_content, str) or not new_content.strip():
        return {"status": "error", "error": "new_content must be non-empty text"}
    if new_content == old_content:
        return {"status": "error", "error": "new_content is identical to the current file; nothing to patch"}

    rel = resolved.relative_to(scope.root).as_posix()
    diff_lines = list(difflib.unified_diff(
        old_content.splitlines(keepends=True),
        new_content.splitlines(keepends=True),
        fromfile=f"a/{rel}",
        tofile=f"b/{rel}",
    ))
    diff_text = "".join(diff_lines)
    changed = [l for l in diff_lines if l.startswith(("+", "-")) and not l.startswith(("+++", "---"))]
    hunks = sum(1 for l in diff_lines if l.startswith("@@"))

    return {
        "status": "ok",
        "file_path": rel,
        "old_content": old_content,
        "new_content": new_content,
        "diff": diff_text,
        "changed_lines": len(changed),
        "hunks": hunks,
    }


def validate_patch_scope(
    file_path: str,
    diff_text: str,
    changed_lines: int,
    hunks: int,
    *,
    target_function: str | None,
    old_content: str,
    new_content: str,
) -> tuple[bool, str]:
    """The deterministic gate. Returns (ok, reason) -- reason is always
    filled, whether the verdict is a pass or a specific rejection, so the
    audit trail never records a bare True/False.

    target_function, old_content and new_content are required, with no
    default, so a caller cannot skip the check that ties the patch to the
    function the investigation named. A missing target fails closed.
    """
    rel = PurePosixPath(file_path.replace("\\", "/"))
    name = rel.name
    parts = rel.parts

    if ".." in parts or rel.is_absolute():
        return False, f"patch path '{file_path}' escapes the repository"
    if name.startswith("test_") or name.endswith("_test.py") or "tests" in parts:
        return False, f"patch touches a test file ('{file_path}'), which Tier 3 must never modify"
    if name in LOCK_FILE_NAMES or name.endswith(".lock"):
        return False, f"patch touches a dependency/lock file ('{file_path}')"
    if Path(file_path).suffix.lower() in BINARY_EXTENSIONS:
        return False, f"patch touches a binary file ('{file_path}')"
    # Scanned against only the +/- changed lines, never the surrounding
    # unchanged context difflib includes by default: a real fix to
    # _find_charge_slow sits lines away from the SLOW_QUERY toggle it is
    # dispatched by, and that neighbour would land in the same 3-line context
    # window. Checking the whole diff_text would reject the real Scenario 2
    # fix for being textually near a toggle it never touches.
    changed_text = "\n".join(
        line for line in diff_text.splitlines()
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
    )
    chaos_lines = [line for line in changed_text.splitlines() if CHAOS_TOKEN_PATTERN.search(line)]
    if chaos_lines:
        quoted = " | ".join(f"`{line[1:].strip()}`" for line in chaos_lines[:4])
        return False, f"patch modifies a chaos toggle/flag rather than the application defect (changed lines: {quoted})"
    if changed_lines == 0:
        return False, "patch contains no changes"
    if changed_lines > MAX_CHANGED_LINES:
        return False, (
            f"patch changes {changed_lines} lines, over the {MAX_CHANGED_LINES}-line "
            f"minimal-patch cap for a single-file Tier 3 fix"
        )
    if hunks > MAX_HUNKS:
        return False, (
            f"patch touches {hunks} separate regions of the file, over the {MAX_HUNKS}-hunk "
            f"cap for a minimal, targeted fix"
        )

    target_ok, target_reason = check_target_function(file_path, old_content, new_content, target_function)
    if not target_ok:
        return False, target_reason

    return True, (
        f"patch to '{file_path}' changes {changed_lines} lines across {hunks} hunk(s), within scope "
        f"({target_reason})"
    )
