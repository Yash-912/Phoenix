"""The ignored-alerts table is its own table, apart from incidents, and the app role can use it.

Read as text, like the other migration tests; applying it to a real Postgres is a manual check.
"""

import re
from pathlib import Path

INIT = Path(__file__).resolve().parents[1] / "db" / "init"
SQL = (INIT / "011_ignored_alerts.sql").read_text(encoding="utf-8")


def statements():
    body = "\n".join(l for l in SQL.splitlines() if not l.strip().startswith("--"))
    return [re.sub(r"\s+", " ", s).strip() for s in body.split(";") if s.strip()]


def test_the_table_is_separate_from_incidents_and_keeps_the_reason():
    create = next(s for s in statements() if s.startswith("CREATE TABLE ignored_alerts"))
    assert "reason TEXT NOT NULL" in create
    assert "raw_payload JSONB NOT NULL" in create
    assert "service_name TEXT," in create  # nullable: an alert may carry no service
    assert "REFERENCES" not in create  # no link to incidents, so nothing can be investigated


def test_the_migration_does_not_touch_incidents():
    for s in statements():
        if s.startswith("GRANT"):
            continue
        assert not re.search(r"\b(ALTER|UPDATE|DELETE|DROP)\b", s, re.I), s
        assert not re.search(r"\bON incidents\b", s), s


def test_the_app_role_may_read_insert_and_update_only_its_own_table():
    grants = {s for s in statements() if s.startswith("GRANT")}
    assert "GRANT SELECT, INSERT, UPDATE ON ignored_alerts TO phoenix_app" in grants
    assert "GRANT USAGE, SELECT ON SEQUENCE ignored_alerts_id_seq TO phoenix_app" in grants
    assert len(grants) == 2
