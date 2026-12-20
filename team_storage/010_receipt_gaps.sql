-- v10: P30 review. Additive only: v1-v9 objects are untouched.
-- A receipt that could not be written (a database error inside the ingestion savepoint) leaves a transactional retry marker in the SAME
-- message transaction (if even the marker cannot be written the whole message transaction aborts: a failure is never silent). The planner
-- repairs the marker before it reads any window (the stable receipt time is ``noted_at``) and never calls a window "no activity" while one
-- is open. Markers are plain work items and may be deleted once repaired.
CREATE TABLE source_receipt_gaps (
    guild_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    origin TEXT NOT NULL CHECK(origin IN ('live','backfill')),
    noted_at TEXT NOT NULL,
    PRIMARY KEY(guild_id, message_id)
);
-- the idle worker tick and the per-message stamp guard only touch these indexes (no table scan)
CREATE INDEX daily_summary_windows_by_end ON daily_summary_windows(team_id, window_end);
CREATE INDEX daily_summary_windows_by_state ON daily_summary_windows(team_id, state);
