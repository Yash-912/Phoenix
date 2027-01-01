"""The API and the watcher images carry everything their entry point imports.

The API image used to copy seven flat modules and no phoenix package, so it could not
import phoenix.config. Nothing builds an image here, so these tests do what the build
would: follow every import from the entry point through the repository's own modules
(lazy imports inside functions included), then check that each file is copied into the
image at the path Python looks for it, and that each third-party package is in the
image's requirements.
"""

import ast
import fnmatch
import posixpath
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PHOENIX = ROOT / "phoenix"
API = PHOENIX / "api"
GRAPH = PHOENIX / "graph"

DISTRIBUTIONS = {"yaml": "PyYAML", "psycopg_pool": "psycopg", "psycopg": "psycopg"}


def _imports(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def _module_file(dotted: str, flat_root: Path | None) -> Path | None:
    parts = dotted.split(".")
    if parts[0] == "phoenix":
        base = ROOT
    elif flat_root is not None and (flat_root / f"{parts[0]}.py").is_file():
        base = flat_root
    else:
        return None
    as_file = base.joinpath(*parts).with_suffix(".py")
    as_package = base.joinpath(*parts, "__init__.py")
    return as_file if as_file.is_file() else as_package if as_package.is_file() else None


def _closure(entry: Path, flat_root: Path | None) -> tuple[set[Path], set[str]]:
    """Repository files reached from entry, and the third-party top-level names they import."""
    seen: set[Path] = set()
    third_party: set[str] = set()
    pending = [entry]
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        for dotted in _imports(path):
            found = _module_file(dotted, flat_root)
            if found is not None:
                pending.append(found)
                # importing phoenix.a.b imports the package files phoenix/__init__.py and phoenix/a/__init__.py
                for depth in range(1, len(dotted.split("."))):
                    init = ROOT.joinpath(*dotted.split(".")[:depth], "__init__.py")
                    if init.is_file() and dotted.startswith("phoenix"):
                        pending.append(init)
            else:
                top = dotted.split(".")[0]
                if top not in sys.stdlib_module_names and top != "phoenix" and not (
                    flat_root is not None and (flat_root / f"{top}.py").is_file()
                ) and not _is_phoenix_submodule_name(dotted):
                    third_party.add(top)
    return seen, third_party


def _is_phoenix_submodule_name(dotted: str) -> bool:
    """`from phoenix.x import name` also yields phoenix.x.name, which is a name, not a module."""
    parts = dotted.split(".")
    return parts[0] == "phoenix" and len(parts) > 1


def _requirements(path: Path) -> set[str]:
    names = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            names.add(re.split(r"[=<>\[ ]", line)[0].lower().replace("_", "-"))
    return names


def _stages(dockerfile: Path) -> list[str]:
    return [line.strip() for line in dockerfile.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")]


def _ignored(file: Path) -> bool:
    """Whether the root .dockerignore keeps this file out of the build context (last rule wins)."""
    relative = file.relative_to(ROOT).as_posix()
    ignored = False
    for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines():
        rule = line.strip()
        if not rule or rule.startswith("#"):
            continue
        negated = rule.startswith("!")
        rule = rule.lstrip("!")
        bare = rule[3:] if rule.startswith("**/") else rule
        if (fnmatch.fnmatch(relative, rule) or fnmatch.fnmatch(file.name, bare)
                or relative == bare or relative.startswith(bare.rstrip("/") + "/")
                or bare in relative.split("/")):
            ignored = not negated
    return ignored


def _copied(dockerfile: Path) -> dict[Path, str]:
    """Repository file -> where it lands in the image, from the COPY lines (no wildcards)."""
    workdir = "/app"
    landed: dict[Path, str] = {}
    for line in _stages(dockerfile):
        if line.startswith("WORKDIR "):
            workdir = line.split()[1]
        if not line.startswith("COPY ") or "--from" in line:
            continue
        *sources, dest = line.split()[1:]
        into_dir = dest.endswith("/") or dest == "." or len(sources) > 1
        dest = posixpath.normpath(dest if dest.startswith("/") else f"{workdir.rstrip('/')}/{dest}")
        for source in sources:
            source_path = ROOT / source.rstrip("/")
            if source_path.is_dir():
                for file in source_path.rglob("*"):
                    if file.is_file() and not _ignored(file):
                        landed[file] = f"{dest.rstrip('/')}/{file.relative_to(source_path).as_posix()}"
            elif source_path.is_file():
                landed[source_path] = f"{dest}/{source_path.name}" if into_dir else dest
    return landed


def test_the_api_image_copies_every_module_the_api_imports_to_where_python_finds_it():
    files, _ = _closure(API / "main.py", API)
    landed = _copied(API / "Dockerfile")
    missing = []
    for file in sorted(files):
        relative = file.relative_to(API) if API in file.parents else file.relative_to(ROOT)
        expected = f"/app/{relative.as_posix()}"
        if landed.get(file) != expected:
            missing.append(f"{file.relative_to(ROOT).as_posix()} -> {expected}")

    assert missing == []


def test_the_api_closure_reaches_the_new_modules_so_the_check_above_means_something():
    files, _ = _closure(API / "main.py", API)
    names = {f.relative_to(ROOT).as_posix() for f in files}

    assert {"phoenix/config.py", "phoenix/keep_on_record.py", "phoenix/actuator.py",
            "phoenix/registry.py", "phoenix/__init__.py"} <= names


def test_the_api_requirements_cover_every_third_party_import_in_the_closure():
    _, third_party = _closure(API / "main.py", API)
    have = _requirements(API / "requirements.txt")
    wanted = {DISTRIBUTIONS.get(name, name).lower() for name in third_party}

    assert wanted - have == set(), sorted(wanted - have)


def test_the_api_image_still_serves_the_dashboard_and_runs_the_app_as_an_ordinary_user():
    lines = _stages(API / "Dockerfile")
    landed = _copied(API / "Dockerfile")

    assert any(dest == "/app/dashboard/index.html" for dest in landed.values()) or any(
        dest.startswith("/app/dashboard/") for dest in landed.values()
    )
    user = next(i for i, line in enumerate(lines) if line.startswith("USER "))
    assert lines[user] != "USER root"
    assert user < next(i for i, line in enumerate(lines) if line.startswith("CMD "))
    assert "uvicorn" in lines[-1] and "main:app" in lines[-1]


def test_the_api_image_leaves_the_tests_and_the_config_out():
    landed = {f.relative_to(ROOT).as_posix() for f in _copied(API / "Dockerfile")}

    assert not any(Path(p).name.startswith("test_") for p in landed)
    assert not any(p.endswith("phoenix.yaml") or ".env" in p for p in landed)
    assert not any(p.startswith(("phoenix/api/dashboard/test/", "phoenix/api/fixtures/")) for p in landed)
    assert any(p.startswith("phoenix/api/dashboard/") for p in landed)


def test_the_watcher_image_copies_every_module_the_watcher_imports_to_where_python_finds_it():
    files, _ = _closure(GRAPH / "watcher.py", None)
    landed = _copied(GRAPH / "Dockerfile")
    missing = [
        f"{file.relative_to(ROOT).as_posix()}"
        for file in sorted(files)
        if landed.get(file) != f"/app/{file.relative_to(ROOT).as_posix()}"
    ]

    assert missing == []


def test_the_watcher_requirements_cover_every_third_party_import_in_the_closure():
    _, third_party = _closure(GRAPH / "watcher.py", None)
    have = _requirements(GRAPH / "requirements.txt")
    wanted = {DISTRIBUTIONS.get(name, name).lower() for name in third_party}

    assert wanted - have == set(), sorted(wanted - have)


def test_the_watcher_image_is_started_as_the_module_the_graph_already_documents():
    lines = _stages(GRAPH / "Dockerfile")

    assert lines[0] == "FROM python:3.12-slim"
    assert lines[-1] == 'CMD ["python", "-m", "phoenix.graph.watcher"]'
    assert "pip install --no-cache-dir -r" in "\n".join(lines)


def test_the_watcher_image_has_git_and_the_github_cli_because_tier_3_clones_and_opens_pull_requests():
    text = "\n".join(_stages(GRAPH / "Dockerfile"))

    assert re.search(r"apt-get install[^\n]*\bgit\b", text)
    assert re.search(r"apt-get install[^\n]*\bgh\b", text)
    assert "rm -rf /var/lib/apt/lists/*" in text


def test_the_watcher_image_runs_as_an_ordinary_user_who_may_use_the_mounted_clones():
    lines = _stages(GRAPH / "Dockerfile")

    user = next(i for i, line in enumerate(lines) if line.startswith("USER "))
    assert lines[user] != "USER root"
    assert user < next(i for i, line in enumerate(lines) if line.startswith("CMD "))
    assert any("safe.directory" in line for line in lines), "git refuses clones owned by another uid otherwise"


def test_the_watcher_image_carries_no_secret_no_lab_and_no_tests():
    landed = {f.relative_to(ROOT).as_posix() for f in _copied(GRAPH / "Dockerfile")}

    assert landed
    # test_runner_tool.py is the Tier 3 test runner, not a test.
    assert not any(Path(p).name.startswith("test_") for p in landed - {"phoenix/tools/test_runner_tool.py"})
    assert "phoenix/tools/test_runner_tool.py" in landed
    assert not any(p.startswith(("examples/", "chaos/")) or p.endswith(".env") for p in landed)
