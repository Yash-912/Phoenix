"""A fresh Postgres volume gets every migration, in order.

The official postgres image runs what is in /docker-entrypoint-initdb.d, in name order,
once, on an empty data directory. Nothing else applies a migration, so the directory the
stack mounts there has to be phoenix/db/init as a whole and nothing may live anywhere else.

No database is needed. The init scripts are read as text and "applied" in the image's
order: each one may only change, reference or grant on a table or role an earlier one
created. Every table the code reads or writes must have been created by some script.
"""

import ast
import ast
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "docker-compose.yml"
INIT = ROOT / "phoenix" / "db" / "init"
SCRIPT_NAME = re.compile(r"^(\d{3})_[a-z0-9_]+\.(sql|sh)$")
# The modules that hold SQL. Numbering gaps are allowed (005 and 006 were the lab's payment
# database); a repeated or out-of-order number is not.
SQL_READERS = (
    "phoenix/api/db.py",
    "phoenix/graph/persist.py",
    "phoenix/graph/marker_store.py",
    "phoenix/graph/memory.py",
    "phoenix/graph/approvals.py",
    "phoenix/slack/store.py",
)


def _scripts() -> list[Path]:
    return sorted(p for p in INIT.iterdir() if p.is_file())


def _sql(path: Path) -> str:
    lines = path.read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.strip().startswith(("--", "#")))


def _postgres() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["postgres"]


def test_the_postgres_service_mounts_the_whole_init_directory_read_only():
    mounts = [v for v in _postgres()["volumes"] if v.endswith(":/docker-entrypoint-initdb.d:ro")]

    assert len(mounts) == 1
    source = mounts[0].split(":")[0]
    assert (ROOT / source).resolve() == INIT.resolve()


def test_no_migration_lives_anywhere_but_the_init_directory():
    elsewhere = [
        p.relative_to(ROOT).as_posix()
        for p in (ROOT / "phoenix").rglob("*.sql")
        if INIT not in p.parents and "__pycache__" not in p.parts
    ]

    assert elsewhere == []


def test_every_script_is_numbered_and_the_numbers_are_unique_and_increasing():
    names = [p.name for p in _scripts()]
    assert names, "the init directory is empty"
    bad = [n for n in names if not SCRIPT_NAME.match(n)]
    assert bad == []

    numbers = [int(SCRIPT_NAME.match(n).group(1)) for n in names]
    assert len(set(numbers)) == len(numbers), "two scripts share a number"
    assert numbers == sorted(numbers)
    assert names == sorted(names), "the image runs scripts in name order; it must be the numeric order"


def test_shell_scripts_have_unix_line_endings_so_the_image_can_run_them():
    for script in _scripts():
        if script.suffix == ".sh":
            data = script.read_bytes()
            assert data.startswith(b"#!"), script.name
            assert b"\r" not in data, script.name


def test_each_script_only_touches_tables_and_roles_an_earlier_script_created():
    tables: set[str] = set()
    roles: set[str] = set()
    for script in _scripts():
        text = _sql(script)
        created = {m.lower() for m in re.findall(r"CREATE TABLE (?:IF NOT EXISTS )?(\w+)", text, re.IGNORECASE)}
        tables |= created
        for role in re.findall(r"CREATE ROLE (\w+)", text, re.IGNORECASE):
            roles.add(role.lower())

        used = set()
        used |= {m.lower() for m in re.findall(r"ALTER TABLE (?:IF EXISTS )?(\w+)", text, re.IGNORECASE)}
        used |= {m.lower() for m in re.findall(r"REFERENCES (\w+)", text, re.IGNORECASE)}
        used |= {m.lower() for m in re.findall(r"CREATE (?:UNIQUE )?INDEX [^;]*? ON (\w+)", text, re.IGNORECASE)}
        for _, target in re.findall(r"GRANT [^;]*? ON (TABLE |SEQUENCE )?(\w+) TO", text, re.IGNORECASE):
            if target.lower() not in {"schema", "database", "all"}:
                used.add(re.sub(r"_id_seq$", "", target.lower()))
        missing = used - tables
        assert missing == set(), f"{script.name} uses {sorted(missing)} before any script creates it"

        for role in re.findall(r"\bTO (\w+)", text):
            if role.lower() not in {"public"}:
                assert role.lower() in roles, f"{script.name} grants to {role} before it exists"


def test_every_table_the_code_reads_or_writes_is_created_by_a_script():
    created = set()
    for script in _scripts():
        created |= {m.lower() for m in re.findall(r"CREATE TABLE (?:IF NOT EXISTS )?(\w+)", _sql(script), re.IGNORECASE)}

    used = {}
    for relative in SQL_READERS:
        tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
        statements = [
            node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and re.match(r"\s*(?:SELECT|INSERT|UPDATE|WITH|DELETE)\b", node.value)
        ]
        for statement in statements:
            for name in re.findall(r"\b(?:FROM|INTO|UPDATE|JOIN)\s+([a-z_][a-z0-9_]*)\b", statement):
                used.setdefault(name, relative)

    assert used, "no SQL was found in the modules that talk to the database"
    assert {n: f for n, f in used.items() if n not in created} == {}
