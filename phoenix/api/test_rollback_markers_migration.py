"""The rollback-marker migration, read as text: one additive column, no new grant."""

import re
from pathlib import Path

INIT = Path(__file__).resolve().parents[1] / "db" / "init"
SQL = (INIT / "018_rollback_markers.sql").read_text(encoding="utf-8")


def _statements(text):
    without_comments = "\n".join(line for line in text.splitlines() if not line.strip().startswith("--"))
    return [re.sub(r"\s+", " ", part).strip() for part in without_comments.split(";") if part.strip()]


def test_it_adds_one_nullable_column_pointing_at_the_marker_rolled_back_from():
    assert _statements(SQL) == ["ALTER TABLE markers ADD COLUMN rolled_back_from_id BIGINT REFERENCES markers(id)"]


def test_it_grants_nothing_so_the_update_grant_stays_on_state_and_soak_result_only():
    assert not re.search(r"\bGRANT\b", "\n".join(_statements(SQL)), re.IGNORECASE)


def test_nothing_is_removed():
    for statement in _statements(SQL):
        assert not re.search(r"\b(DROP|DELETE|TRUNCATE)\b", statement, re.IGNORECASE), statement


def test_it_runs_after_the_markers_table_and_the_soak_column():
    names = sorted(p.name for p in INIT.glob("*.sql"))

    assert names.index("018_rollback_markers.sql") > names.index("013_marker_soak.sql")
