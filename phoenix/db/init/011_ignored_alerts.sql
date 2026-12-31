-- Alerts Phoenix chose not to investigate, and why (alert intake).
--
-- An alert opens an incident only when its service is listed in phoenix.yaml and its
-- name is on the allowlist. Every other alert, including one with no service label, is
-- recorded here instead of in incidents, with the reason. There is deliberately no link
-- to incidents: nothing in this table can reach investigation.
--
-- Alertmanager repeats a firing alert, so a repeat of the same service, alert name and
-- reason updates one row (seen_count, last_seen_at) instead of adding a new one.
-- service_name and alertname are NULL when the alert carried none.
CREATE TABLE ignored_alerts (
    id BIGSERIAL PRIMARY KEY,
    service_name TEXT,
    alertname TEXT,
    severity TEXT NOT NULL,
    reason TEXT NOT NULL,
    seen_count INTEGER NOT NULL DEFAULT 1,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    raw_payload JSONB NOT NULL
);

CREATE UNIQUE INDEX idx_ignored_alerts_dedup
    ON ignored_alerts ((COALESCE(service_name, '')), (COALESCE(alertname, '')), reason);

GRANT SELECT, INSERT, UPDATE ON ignored_alerts TO phoenix_app;
GRANT USAGE, SELECT ON SEQUENCE ignored_alerts_id_seq TO phoenix_app;
