"""No lab service name, version, port, image repo or chaos library is written anywhere in Phoenix.

The lab (examples/lab/) is a sample target and is unmaintained; Phoenix knows nothing about
it. Every service, version and port Phoenix needs comes from phoenix.yaml, the deployment
markers or the configured actuator. This scan reads every text file Phoenix ships, tests
and fixtures included, and a hit means a lab constant has crept back in.

Tests use invented names (ledger-service, courier-service, ...), never the lab's.

Not scanned: examples/ (the lab itself), docs/ and the root Markdown files (the README is
ticket 23), and the files in SCAN_DEFINITIONS, which have to spell the lab's names to look for them.
"""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

# Where Phoenix's code lives: the package, plus the root-level files and folders that configure it.
SCANNED_ROOTS = ("phoenix", "conftest.py", "pytest.ini", "docker-compose.yml", "phoenix.example.yaml",
                 "observability", "infra", "chaos")

# File -> why it may spell a lab name. Nothing else is exempt.
SCAN_DEFINITIONS = {
    "phoenix/test_no_lab_constants_in_phoenix.py": "this scan: it spells the names it looks for",
    "phoenix/test_phoenix_is_isolated_from_the_lab.py": "the import and path scan: its LAB_SERVICES pattern spells the lab's directories",
    "phoenix/graph/test_no_lab_names_in_the_graph.py": "the graph scan: its LAB_SERVICES pattern spells the names it looks for",
}

TEXT_SUFFIXES = {".py", ".js", ".mjs", ".json", ".html", ".css", ".yml", ".yaml", ".sql", ".sh", ".ini",
                 ".txt", ".toml", ".template", ".cfg", ".md", ""}

LAB_SERVICE = re.compile(r"api[-_ ]?gateway|auth[-_ ]?service|demo[-_ ]?checkout|checkout[-_ ]?service"
                         r"|payment[-_ ]?service|worker[-_ ]?service", re.IGNORECASE)
LAB_PORT = re.compile(r"\b800[1-5]\b|\b9100\b|\b(?:CHECKOUT|AUTH|PAYMENT|WORKER|GATEWAY)_PORT\b")
LAB_VERSION = re.compile(r"\bv1[78]\b")
LAB_IMAGE_REPO = re.compile(r"\bphoenix-lab\b|\bKNOWN_VERSIONS\b|\bDEPLOYABLE_SERVICES\b|\bALLOWED_ROLLBACK_VERSIONS\b"
                            r"|\bCHECKOUT_VERSION\b")
CHAOS_LIBRARY = re.compile(r"\bchaos[./]lib\b|\bfrom chaos\b|\bimport chaos\b")


def _files():
    for name in SCANNED_ROOTS:
        root = REPO / name
        paths = [root] if root.is_file() else sorted(root.rglob("*")) if root.exists() else []
        for path in paths:
            rel = path.relative_to(REPO).as_posix()
            if not path.is_file() or "__pycache__" in path.parts or "node_modules" in path.parts:
                continue
            if rel in SCAN_DEFINITIONS or path.suffix not in TEXT_SUFFIXES:
                continue
            yield rel, path.read_text(encoding="utf-8", errors="replace")


def _offenders(pattern):
    hits = {rel: sorted(set(m.group(0) for m in pattern.finditer(text))) for rel, text in _files()}
    return {rel: found for rel, found in hits.items() if found}


def test_the_scan_sees_phoenix_and_the_definitions_exist():
    seen = {rel for rel, _ in _files()}
    assert "phoenix/graph/scoring.py" in seen and "phoenix/graph/remediation_policy.py" in seen
    assert "conftest.py" in seen and "phoenix/api/fixtures/resolved_rollback.json" in seen
    assert all((REPO / rel).is_file() for rel in SCAN_DEFINITIONS)


def test_no_lab_service_name_is_written_in_phoenix():
    assert _offenders(LAB_SERVICE) == {}


def test_no_lab_port_is_written_in_phoenix():
    assert _offenders(LAB_PORT) == {}


def test_no_lab_version_is_written_in_phoenix():
    assert _offenders(LAB_VERSION) == {}


def test_no_lab_image_repo_or_version_set_is_written_in_phoenix():
    assert _offenders(LAB_IMAGE_REPO) == {}


def test_no_phoenix_module_references_the_chaos_library():
    assert _offenders(CHAOS_LIBRARY) == {}
    assert not (REPO / "chaos").exists(), "the chaos library belongs to the lab (examples/lab/chaos)"


def test_the_lab_names_the_scan_looks_for_are_the_labs_real_ones():
    lab_services = {p.name for p in (REPO / "examples" / "lab" / "services").iterdir() if p.is_dir()}
    assert lab_services == {"api-gateway", "auth-service", "demo-checkout", "payment-service", "worker-service"}
    assert all(LAB_SERVICE.search(name) for name in lab_services)
