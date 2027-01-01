-- The approver's override: a person may mark an unverified marker good by hand.
--
-- overridden_by and overridden_at record who did it and when. Both are NULL for every
-- marker the soak rule or a baseline made good, and for every marker nobody overrode.
-- They are set together or not at all.
--
-- The grant is column-level and covers only these two columns. The state column already
-- carries an UPDATE grant from 013 (the soak rule); the override is one more writer of it,
-- and only ever through a conditional UPDATE (state = 'unverified') in phoenix/api/db.py,
-- so a bad marker, or one that is already good, is never touched. Nothing can be deleted.
-- Runs on a fresh volume after 013 (alphabetical init order) and on an existing one when
-- applied by hand.
ALTER TABLE markers
    ADD COLUMN overridden_by TEXT,
    ADD COLUMN overridden_at TIMESTAMPTZ,
    ADD CONSTRAINT markers_override_complete CHECK ((overridden_by IS NULL) = (overridden_at IS NULL));

GRANT UPDATE (overridden_by, overridden_at) ON markers TO phoenix_app;
