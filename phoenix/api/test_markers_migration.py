"""The markers table, read as text. Applying it to a real Postgres is a separate, manual check.

These hold the facts the safety path depends on: three states and no others, a new
row starts unverified, the table is durable, and the application role can read and
insert but cannot rewrite or delete history.
"""

import re
from pathlib import Path

INIT = Path(__file__).resolve().parents[1] / "db" / "init"
SQL = (INIT / "012_deployment_markers.sql").read_text(encoding="utf-8")


def _statements(text: str) -> list[str]:
    without_comments = "\n".join(line for line in text.splitlines() if not line.strip().startswith("--"))
    return [re.sub(r"\s+", " ", part).strip() for part in without_comments.split(";") if part.strip()]


def _create() -> str:
    creates = [s for s in _statements(SQL) if s.startswith("CREATE TABLE")]
    assert len(creates) == 1
    return creates[0]


def test_the_table_is_a_plain_durable_table_named_markers():
    create = _create()

    assert create.startswith("CREATE TABLE markers (")
    assert not re.search(r"\b(UNLOGGED|TEMP|TEMPORARY)\b", create, re.IGNORECASE)


def test_the_state_is_one_of_unverified_good_or_bad_and_starts_unverified():
    create = _create()

    assert "state TEXT NOT NULL DEFAULT 'unverified'" in create
    assert "CHECK (state IN ('unverified', 'good', 'bad'))" in create


def test_a_marker_holds_what_a_rollback_needs():
    create = _create()

    assert "service TEXT NOT NULL" in create
    assert "image TEXT NOT NULL" in create
    assert re.search(r"git_ref TEXT[,)]", create)
    assert "config JSONB NOT NULL DEFAULT '{}'" in create
    assert "recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()" in create
    assert "replaces_id BIGINT REFERENCES markers(id)" in create


def test_listing_a_service_newest_first_has_an_index():
    assert any(
        s.startswith("CREATE INDEX") and "ON markers (service, recorded_at DESC, id DESC)" in s
        for s in _statements(SQL)
    )


def test_the_app_role_may_read_and_insert_but_not_update_or_delete():
    grants = [s for s in _statements(SQL) if s.startswith("GRANT")]

    assert "GRANT SELECT, INSERT ON markers TO phoenix_app" in grants
    assert "GRANT USAGE, SELECT ON SEQUENCE markers_id_seq TO phoenix_app" in grants
    for statement in grants:
        assert not re.search(r"\b(UPDATE|DELETE|ALL)\b", statement), statement
