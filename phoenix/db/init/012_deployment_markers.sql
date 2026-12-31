-- Deployment markers: one row per deployment a user's deploy step reports.
--
-- A marker records intent (what was deployed, when, what it replaced). It is never
-- proof of what is running; Phoenix reads the container for that. Markers replace
-- the files the lab's scripts used to write, and live here so the history survives
-- a restart and is shared by the API and the observer.
--
-- state is unverified, good or bad. A row starts unverified, and the API's INSERT
-- never names the column, so nothing that records a deployment can mark it good.
-- Only a later, separate rule (the soak window, a rollback, an approver's override)
-- may change it, and that rule will bring its own UPDATE grant. This file grants
-- the application role SELECT and INSERT only: history is not edited or deleted.
--
-- replaces_id is the marker this one followed for the same service, set by the
-- INSERT itself so the order of deployments is explicit.
-- This file runs on a fresh volume after 003 (alphabetical init order) and on an
-- existing one when applied by hand, so the grants live here, not in 003.
CREATE TABLE markers (
    id BIGSERIAL PRIMARY KEY,
    service TEXT NOT NULL,
    image TEXT NOT NULL,
    git_ref TEXT,
    config JSONB NOT NULL DEFAULT '{}',
    state TEXT NOT NULL DEFAULT 'unverified' CHECK (state IN ('unverified', 'good', 'bad')),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    replaces_id BIGINT REFERENCES markers(id)
);

CREATE INDEX idx_markers_service_recent
    ON markers (service, recorded_at DESC, id DESC);

GRANT SELECT, INSERT ON markers TO phoenix_app;
GRANT USAGE, SELECT ON SEQUENCE markers_id_seq TO phoenix_app;
