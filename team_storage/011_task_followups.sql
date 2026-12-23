-- v11: P24 / TOOL09 unanswered-inquiry follow-ups. Additive only: v1-v10 objects keep their meaning; nothing here sends or queues anything by itself.
-- The one-time activation barrier. It is written ONLY by the worker's ``scheduler-launch`` command (request ``followups: true``), never by this
-- migration: an inquiry whose first Discord-accepted DM (``inquiries.sent_at``) is older than this instant (the demo inquiries that exist at
-- the upgrade) is never followed up, now or later.
CREATE TABLE followup_launch (id INTEGER NOT NULL PRIMARY KEY CHECK(id = 1), launched_at TEXT NOT NULL);
CREATE TRIGGER followup_launch_no_update BEFORE UPDATE ON followup_launch BEGIN SELECT RAISE(ABORT,'followup launch is immutable'); END;
CREATE TRIGGER followup_launch_no_delete BEFORE DELETE ON followup_launch BEGIN SELECT RAISE(ABORT,'followup launch is immutable'); END;
-- One row per logical follow-up (inquiry, seq = followup_count + 1, round). Its job and delivery ids are derived from the row id, so a retry of
-- the same pass can never create a second one. ``acked_at`` is set exactly once by the real Discord receipt and is the only thing that
-- increments ``inquiries.followup_count``. A round is retried only after the earlier one ended without an ACK (bounded by the module).
CREATE TABLE task_followups (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    inquiry_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    seq INTEGER NOT NULL CHECK(seq > 0),
    round INTEGER NOT NULL CHECK(round > 0),
    job_id TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    due_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','acked','ended')),
    ended_at TEXT,
    end_reason TEXT CHECK(end_reason IS NULL OR end_reason IN ('expired','stale','superseded','closed')),
    acked_at TEXT,
    UNIQUE(id, team_id),
    UNIQUE(inquiry_id, seq, round),
    UNIQUE(job_id),
    UNIQUE(delivery_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(inquiry_id, team_id) REFERENCES inquiries(id, team_id),
    FOREIGN KEY(task_id, team_id) REFERENCES tasks(id, team_id),
    FOREIGN KEY(job_id, team_id) REFERENCES scheduled_jobs(id, team_id),
    FOREIGN KEY(delivery_id, team_id) REFERENCES deliveries(id, team_id),
    CHECK((state = 'pending' AND ended_at IS NULL AND acked_at IS NULL AND end_reason IS NULL)
          OR (state = 'acked' AND acked_at IS NOT NULL)
          OR (state = 'ended' AND ended_at IS NOT NULL AND acked_at IS NULL AND end_reason IS NOT NULL))
);
-- At most ONE outstanding follow-up per inquiry (the one logical slot).
CREATE UNIQUE INDEX task_followups_one_pending ON task_followups(inquiry_id) WHERE state = 'pending';
CREATE INDEX task_followups_by_inquiry ON task_followups(inquiry_id, seq);
CREATE INDEX deliveries_by_inquiry ON deliveries(inquiry_id, state) WHERE inquiry_id IS NOT NULL;
