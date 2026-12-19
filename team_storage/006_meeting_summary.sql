-- v6: P28 TOOL03 durable meeting-summary jobs. Additive only: v1-v5 objects keep their meaning; nothing here sends, queues a
-- delivery or calls a model by itself. A row is written ONLY in the same transaction that ends a NEW meeting (never by a scan of
-- older meetings), so a restart or launch can not flood historic meetings.
CREATE TABLE meeting_summary_jobs (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    meeting_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    leader_user_id TEXT NOT NULL,
    leader_epoch INTEGER NOT NULL CHECK(leader_epoch > 0),
    state TEXT NOT NULL CHECK(state IN ('queued','running','retry_pending','completed','failed','stopped')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    available_at TEXT NOT NULL,
    lease_token TEXT,
    lease_until TEXT,
    last_error_code TEXT,
    result_json TEXT CHECK(result_json IS NULL OR json_valid(result_json)),
    delivery_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(id, team_id),
    UNIQUE(team_id, meeting_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(meeting_id, team_id) REFERENCES meetings(id, team_id),
    FOREIGN KEY(source_id, team_id) REFERENCES sources(id, team_id)
);
CREATE INDEX meeting_summary_jobs_due ON meeting_summary_jobs(state, available_at);
CREATE TRIGGER meeting_summary_jobs_no_delete BEFORE DELETE ON meeting_summary_jobs BEGIN SELECT RAISE(ABORT,'meeting summary jobs are never deleted'); END;
CREATE TRIGGER meeting_summary_jobs_identity BEFORE UPDATE ON meeting_summary_jobs
    WHEN NEW.id <> OLD.id OR NEW.team_id <> OLD.team_id OR NEW.meeting_id <> OLD.meeting_id OR NEW.source_id <> OLD.source_id
      OR NEW.leader_user_id <> OLD.leader_user_id OR NEW.leader_epoch <> OLD.leader_epoch OR NEW.created_at <> OLD.created_at
    BEGIN SELECT RAISE(ABORT,'meeting summary job identity is immutable'); END;
CREATE TRIGGER meeting_summary_jobs_terminal BEFORE UPDATE ON meeting_summary_jobs
    WHEN OLD.state IN ('completed','failed','stopped')
    BEGIN SELECT RAISE(ABORT,'a finished meeting summary job is immutable'); END;
