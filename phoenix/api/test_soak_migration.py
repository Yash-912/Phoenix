"""The soak migration, read as text: one additive column and the narrowest UPDATE grant."""

import re
from pathlib import Path

INIT = Path(__file__).resolve().parents[1] / "db" / "init"
SQL = (INIT / "013_marker_soak.sql").read_text(encoding="utf-8")


def _statements(text):
    without_comments = "\n".join(line for line in text.splitlines() if not line.strip().startswith("--"))
    return [re.sub(r"\s+", " ", part).strip() for part in without_comments.split(";") if part.strip()]


def test_it_adds_one_nullable_column_with_a_fixed_set_of_results():
    alters = [s for s in _statements(SQL) if s.startswith("ALTER TABLE")]

    assert len(alters) == 1
    alter = alters[0]
    assert alter.startswith("ALTER TABLE markers ADD COLUMN soak_result TEXT")
    assert "NOT NULL" not in alter
    assert "CHECK (soak_result IN ('quiet', 'alert_firing', 'prometheus_unreachable', 'prometheus_unreadable'))" in alter


def test_the_only_grant_is_update_on_the_state_and_result_columns():
    grants = [s for s in _statements(SQL) if s.startswith("GRANT")]

    assert grants == ["GRANT UPDATE (state, soak_result) ON markers TO phoenix_app"]


def test_nothing_else_is_altered_or_removed():
    for statement in _statements(SQL):
        assert not re.search(r"\b(DROP|DELETE|TRUNCATE)\b", statement, re.IGNORECASE), statement
        assert not re.search(r"\bGRANT (ALL|DELETE)\b", statement, re.IGNORECASE), statement


def test_the_init_files_stay_in_order_after_the_markers_table():
    names = sorted(p.name for p in INIT.glob("*.sql"))

    assert names.index("013_marker_soak.sql") > names.index("012_deployment_markers.sql")
