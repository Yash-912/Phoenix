"""Phoenix and the lab are separate: nothing in Phoenix may reach the lab.

The lab (its services, chaos scripts, compose file and alert rules) lives under
examples/lab/ and is unmaintained. Two facts keep it from leaking back in:

1. No Phoenix module imports from the lab or names a lab file or path.
2. Phoenix's database initialisation creates only Phoenix's tables and roles.

The one remaining coupling is the chaos/lib package (deployment history and the
compose actuator). Three Phoenix modules still import it, and each entry in
CHAOS_LIB_ALLOWLIST names the ticket that removes it. The allowlist covers only
the chaos.lib reference, not any other lab reference, and it must shrink to
empty: a module that no longer references chaos.lib has to be taken off the list
(test_every_allowlist_entry_still_needs_its_exemption).
"""

import ast
import re
from pathlib import Path

PHOENIX = Path(__file__).resolve().parent
INIT = PHOENIX / "db" / "init"

# Module (path under phoenix/) -> the ticket that removes its chaos.lib dependency.
CHAOS_LIB_ALLOWLIST = {
    "tools/deploy_tool.py": "ticket 09 (deployment markers replace chaos.lib.deploy_tracker)",
    "graph/replay.py": "ticket 09 (deployment markers replace chaos.lib.deploy_tracker)",
    "tools/remediation_tool.py": "tickets 13-16 (actuator replaces chaos.lib.deployer), ticket 22 removes the constants",
}

# Paths under phoenix/ the reference scan skips: canned dashboard data and the sample repo the tool tests build, both replaced by ticket 22.
UNSCANNED_SAMPLE_DATA = ("api/fixtures/", "tools/sample_repo/")

LAB_PACKAGES ={"chaos", "examples"}
LAB_SERVICES = "api-gateway|auth-service|demo-checkout|payment-service|worker-service"

# What counts as "refers to the lab": a path or file that exists only because of
# the lab. Lab service names used as data are ticket 07 and 22 work, not covered.
CHAOS_LIB_REFERENCE = re.compile(r"\bchaos[./](?:lib\b|\w+\.py)|\bpython -m chaos\b|\bchaos\.\w+")
OTHER_LAB_REFERENCES = {
    "examples/lab": re.compile(r"examples[/.]lab"),
    "the lab compose file": re.compile(r"docker-compose\.ya?ml"),
    "the lab alert rules": re.compile(r"alert\.rules"),
    "a lab service directory": re.compile(rf"services/(?:{LAB_SERVICES})"),
    "the lab payment database": re.compile(r"005_charges|006_create_payment|payment_app|PAYMENT_APP"),
}


def _phoenix_sources():
    """Every non-test text file Phoenix ships, keyed by its path under phoenix/.

    api/fixtures/ and tools/sample_repo/ are left out on purpose. The fixtures are canned incident records for
    the dashboard dev server, and two of them quote lab file paths as sample data
    (services/payment-service/app.py in a sample diff). Replacing the sample data
    is ticket 22's contract work (remove lab constants), not a code reference.
    """
    for path in sorted(PHOENIX.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        rel = path.relative_to(PHOENIX).as_posix()
        if rel.startswith(UNSCANNED_SAMPLE_DATA):
            continue
        if path.name.startswith("test_") or "/test/" in f"/{rel}" or path.suffix in {".pyc", ".png", ".ico"}:
            continue
        try:
            yield rel, path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue


def _imported_top_level_packages(source):
    tree = ast.parse(source)
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module.split(".")[0])
    return found


def _imported_modules(source):
    tree = ast.parse(source)
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module)
    return found


def test_the_scan_sees_phoenix_modules():
    rels = {rel for rel, _ in _phoenix_sources()}
    assert "tools/deploy_tool.py" in rels and "graph/graph.py" in rels and "db/init/001_incidents.sql" in rels


def test_no_phoenix_module_imports_from_the_lab_outside_the_allowlist():
    offenders = {}
    for rel, text in _phoenix_sources():
        if not rel.endswith(".py") or rel in CHAOS_LIB_ALLOWLIST:
            continue
        hit = _imported_top_level_packages(text) & LAB_PACKAGES
        if hit:
            offenders[rel] = sorted(hit)
    assert offenders == {}


def test_allowlisted_modules_import_only_chaos_lib():
    for rel in CHAOS_LIB_ALLOWLIST:
        modules = _imported_modules((PHOENIX / rel).read_text(encoding="utf-8"))
        for module in modules:
            assert module.split(".")[0] != "examples", rel
            if module.split(".")[0] == "chaos":
                assert module.startswith("chaos.lib"), (rel, module)


def test_no_phoenix_file_refers_to_a_lab_path_or_file():
    offenders = {}
    for rel, text in _phoenix_sources():
        for label, pattern in OTHER_LAB_REFERENCES.items():
            match = pattern.search(text)
            if match:
                offenders.setdefault(rel, []).append(f"{label}: {match.group(0)}")
        if rel not in CHAOS_LIB_ALLOWLIST:
            match = CHAOS_LIB_REFERENCE.search(text)
            if match:
                offenders.setdefault(rel, []).append(f"chaos reference: {match.group(0)}")
    assert offenders == {}


def test_every_allowlist_entry_still_needs_its_exemption():
    stale = [
        rel
        for rel in CHAOS_LIB_ALLOWLIST
        if "chaos" not in _imported_top_level_packages((PHOENIX / rel).read_text(encoding="utf-8"))
    ]
    assert stale == [], f"remove from CHAOS_LIB_ALLOWLIST, its ticket has landed: {stale}"


# ---- Phoenix's database holds only Phoenix's tables and roles ----------------

LAB_TABLES = {"charges"}
LAB_ROLES = {"payment_app"}


def _init_scripts():
    return sorted(p for p in INIT.iterdir() if p.suffix in {".sql", ".sh"})


def _created(pattern):
    found = set()
    for script in _init_scripts():
        text = "\n".join(
            line for line in script.read_text(encoding="utf-8").splitlines() if not line.strip().startswith(("--", "#"))
        )
        found.update(m.group(1).lower() for m in re.finditer(pattern, text, re.IGNORECASE))
    return found


def test_the_init_scripts_create_phoenixs_own_tables_and_roles():
    assert {"incidents", "evidence", "approvals", "approval_notifications"} <= _created(
        r"CREATE TABLE (?:IF NOT EXISTS )?(\w+)"
    )
    assert {"phoenix_app", "slack_bridge"} <= _created(r"CREATE ROLE (\w+)")


def test_a_database_built_from_the_init_scripts_has_no_lab_table():
    assert _created(r"CREATE TABLE (?:IF NOT EXISTS )?(\w+)") & LAB_TABLES == set()


def test_a_database_built_from_the_init_scripts_has_no_lab_role():
    assert _created(r"CREATE ROLE (\w+)") & LAB_ROLES == set()


def test_no_init_script_grants_on_a_lab_table_or_reads_a_lab_password():
    for script in _init_scripts():
        text = script.read_text(encoding="utf-8")
        assert not re.search(r"\bON\s+charges\b", text, re.IGNORECASE), script.name
        assert "PAYMENT_APP_PASSWORD" not in text, script.name
        assert "payment_app" not in text, script.name
