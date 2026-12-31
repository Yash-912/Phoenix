-- The soak rule: after a marker's soak window, the watcher checks Prometheus for alerts
-- on the service and makes a quiet marker good.
--
-- soak_result records what the last soak check found, so a marker that stays unverified
-- says why: alert_firing (an alert fired in the window, final), prometheus_unreachable
-- or prometheus_unreadable (no usable answer, tried again on the next pass) or quiet
-- (no alert fired, the marker was made good). It is NULL until a check has run.
--
-- This is the later rule 012 said would bring its own UPDATE grant. It is column-level
-- and as narrow as it can be: state (the soak rule sets good, and only from unverified
-- through a conditional UPDATE in code) and soak_result. No other column of the table
-- can be changed, and nothing can be deleted. The API never issues an UPDATE.
-- Runs on a fresh volume after 012 (alphabetical init order) and on an existing one
-- when applied by hand.
ALTER TABLE markers ADD COLUMN soak_result TEXT
    CHECK (soak_result IN ('quiet', 'alert_firing', 'prometheus_unreachable', 'prometheus_unreadable'));

GRANT UPDATE (state, soak_result) ON markers TO phoenix_app;
