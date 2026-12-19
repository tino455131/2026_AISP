-- v4: persistent task reminder planner (P22). Additive only: v1-v3 objects keep their meaning, nothing here sends or queues anything by itself.
-- Plan facts live on the job row, so a job never needs to be re-derived from text.
ALTER TABLE scheduled_jobs ADD COLUMN owner_user_id TEXT;
ALTER TABLE scheduled_jobs ADD COLUMN due_at TEXT;
ALTER TABLE scheduled_jobs ADD COLUMN offsets_json TEXT;
ALTER TABLE scheduled_jobs ADD COLUMN expires_at TEXT;
ALTER TABLE scheduled_jobs ADD COLUMN dispatched_at TEXT;
-- The one-time launch. Until a row exists the planner plans nothing. Tasks that existed at that instant are frozen into scheduler_prelaunch_tasks (an anti-join by task id, never by timestamp), so a prelaunch task stays excluded even when it is later activated, edited or reopened.
CREATE TABLE scheduler_launch (id INTEGER NOT NULL PRIMARY KEY CHECK(id = 1), launched_at TEXT NOT NULL);
CREATE TABLE scheduler_prelaunch_tasks (task_id TEXT NOT NULL PRIMARY KEY, team_id TEXT NOT NULL);
CREATE TRIGGER scheduler_launch_no_update BEFORE UPDATE ON scheduler_launch BEGIN SELECT RAISE(ABORT,'scheduler launch is immutable'); END;
CREATE TRIGGER scheduler_launch_no_delete BEFORE DELETE ON scheduler_launch BEGIN SELECT RAISE(ABORT,'scheduler launch is immutable'); END;
CREATE TRIGGER scheduler_prelaunch_no_update BEFORE UPDATE ON scheduler_prelaunch_tasks BEGIN SELECT RAISE(ABORT,'prelaunch set is immutable'); END;
CREATE TRIGGER scheduler_prelaunch_no_delete BEFORE DELETE ON scheduler_prelaunch_tasks BEGIN SELECT RAISE(ABORT,'prelaunch set is immutable'); END;
-- One row per (task, owner, due): the first plan of an assignment. Only a NEW occurrence may merge already-missed offsets into one immediate reminder.
CREATE TABLE scheduler_occurrences (
    team_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    due_at TEXT NOT NULL,
    planned_at TEXT NOT NULL,
    PRIMARY KEY(team_id, task_id, owner_user_id, due_at),
    FOREIGN KEY(task_id, team_id) REFERENCES tasks(id, team_id)
);
-- A consumed slot (task, owner, due, offset) is never planned again, whatever the task/settings version does later.
CREATE TABLE scheduler_slots (
    team_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    due_at TEXT NOT NULL,
    offset_minutes INTEGER NOT NULL CHECK(offset_minutes >= 0),
    outcome TEXT NOT NULL CHECK(outcome IN ('dispatched','skipped_progress','expired')),
    job_id TEXT NOT NULL,
    consumed_at TEXT NOT NULL,
    PRIMARY KEY(team_id, task_id, owner_user_id, due_at, offset_minutes),
    FOREIGN KEY(task_id, team_id) REFERENCES tasks(id, team_id),
    FOREIGN KEY(job_id, team_id) REFERENCES scheduled_jobs(id, team_id)
);
CREATE INDEX scheduler_jobs_due ON scheduled_jobs(state, scheduled_at) WHERE offsets_json IS NOT NULL;
