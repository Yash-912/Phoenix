"""The override migration, read as text: two additive columns and the narrowest grant."""

import re
from pathlib import Path

INIT = Path(__file__).resolve().parents[1] / "db" / "init"
SQL = (INIT / "016_marker_override.sql").read_text(encoding="utf-8")


def _statements(text):
    without_comments = "\n".join(line for line in text.splitlines() if not line.strip().startswith("--"))
    return [re.sub(r"\s+", " ", part).strip() for part in without_comments.split(";") if part.strip()]


def test_it_adds_a_nullable_name_and_time_and_nothing_else_to_the_table():
    alters = [s for s in _statements(SQL) if s.startswith("ALTER TABLE")]

    assert len(alters) == 1
    assert "ADD COLUMN overridden_by TEXT" in alters[0]
    assert "ADD COLUMN overridden_at TIMESTAMPTZ" in alters[0]
    assert "NOT NULL" not in alters[0]


def test_a_name_and_a_time_come_together():
    joined = " ".join(_statements(SQL))

    assert "CHECK ((overridden_by IS NULL) = (overridden_at IS NULL))" in joined


def test_the_only_grant_is_update_on_the_two_new_columns():
    grants = [s for s in _statements(SQL) if s.startswith("GRANT")]

    assert grants == ["GRANT UPDATE (overridden_by, overridden_at) ON markers TO phoenix_app"]


def test_nothing_is_dropped_or_deleted():
    for statement in _statements(SQL):
        assert not re.search(r"\b(DROP|DELETE|TRUNCATE)\b", statement, re.IGNORECASE), statement


def test_the_init_file_runs_after_the_soak_migration():
    names = sorted(p.name for p in INIT.glob("*.sql"))

    assert names.index("016_marker_override.sql") > names.index("013_marker_soak.sql")
