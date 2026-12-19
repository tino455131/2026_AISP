-- v5: P25 leader event DMs. Additive only: v1-v4 objects keep their meaning; nothing here sends or queues anything by itself.
-- The one-time launch of the event reports (written only by the worker's launch command). Nothing before this instant is ever reported.
CREATE TABLE leader_event_launch (id INTEGER NOT NULL PRIMARY KEY CHECK(id = 1), launched_at TEXT NOT NULL);
CREATE TRIGGER leader_event_launch_no_update BEFORE UPDATE ON leader_event_launch BEGIN SELECT RAISE(ABORT,'leader event launch is immutable'); END;
CREATE TRIGGER leader_event_launch_no_delete BEFORE DELETE ON leader_event_launch BEGIN SELECT RAISE(ABORT,'leader event launch is immutable'); END;
-- Leadership epoch log: ``teams.version`` is the epoch; this records WHEN each epoch began (written by authority.change_leader in the
-- same transaction as the change). Teams that already exist are logged at the migration instant: their real start is unknown, so
-- nothing older than the upgrade can ever be reported for them.
CREATE TABLE leader_epochs (
    team_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version > 0),
    leader_user_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    PRIMARY KEY(team_id, version),
    FOREIGN KEY(team_id) REFERENCES teams(id)
);
CREATE TRIGGER leader_epochs_no_update BEFORE UPDATE ON leader_epochs BEGIN SELECT RAISE(ABORT,'leader epoch log is append only'); END;
CREATE TRIGGER leader_epochs_no_delete BEFORE DELETE ON leader_epochs BEGIN SELECT RAISE(ABORT,'leader epoch log is append only'); END;
INSERT INTO leader_epochs(team_id, version, leader_user_id, started_at)
    SELECT id, version, leader_user_id, strftime('%Y-%m-%dT%H:%M:%fZ', 'now') FROM teams WHERE state = 'active' AND leader_user_id IS NOT NULL;
-- One row per underlying change that was reported (the dedupe ledger): the event key is built from exact ids only.
CREATE TABLE leader_events (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    event_key TEXT NOT NULL,
    task_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    leader_user_id TEXT NOT NULL,
    leader_epoch INTEGER NOT NULL CHECK(leader_epoch > 0),
    reasons_json TEXT NOT NULL CHECK(json_valid(reasons_json)),
    occurred_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(id, team_id),
    UNIQUE(team_id, event_key),
    UNIQUE(job_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(task_id, team_id) REFERENCES tasks(id, team_id),
    FOREIGN KEY(job_id, team_id) REFERENCES scheduled_jobs(id, team_id)
);
CREATE TRIGGER leader_events_no_update BEFORE UPDATE ON leader_events BEGIN SELECT RAISE(ABORT,'leader event ledger is append only'); END;
CREATE TRIGGER leader_events_no_delete BEFORE DELETE ON leader_events BEGIN SELECT RAISE(ABORT,'leader event ledger is append only'); END;
CREATE INDEX leader_events_progress_at ON progress_updates(team_id, confirmed_at);
CREATE INDEX leader_events_change_at ON task_changes(team_id, changed_at);
