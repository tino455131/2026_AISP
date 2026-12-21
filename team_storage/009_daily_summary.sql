-- v9: P30 daily summary planning. Additive only: v1-v8 objects keep their meaning; nothing here posts, queues a delivery or calls a model.
-- Receipt ledger: ONE immutable row per human, non-empty guild message, written by the ingestion path in the SAME transaction as the message.
-- ``first_received_at`` (canonical UTC, stamped inside the write lock and never below an already planned window end) is the stable first
-- receipt: a window is "closed" for good once planned, so a late or backfilled message can only ever land in a LATER interval. No foreign
-- keys on purpose: a message can arrive before its ``sources`` row exists. Deleted / edited-to-empty state is read from ``messages``.
CREATE TABLE source_message_receipts (
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    author_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    first_received_at TEXT NOT NULL,
    origin TEXT NOT NULL CHECK(origin IN ('live','backfill','seed')),
    PRIMARY KEY(guild_id, message_id)
);
CREATE INDEX source_message_receipts_by_channel ON source_message_receipts(guild_id, channel_id, first_received_at);
CREATE INDEX source_message_receipts_by_time ON source_message_receipts(guild_id, first_received_at);
CREATE TRIGGER source_message_receipts_no_update BEFORE UPDATE ON source_message_receipts BEGIN SELECT RAISE(ABORT,'receipts are immutable'); END;
CREATE TRIGGER source_message_receipts_no_delete BEFORE DELETE ON source_message_receipts BEGIN SELECT RAISE(ABORT,'receipts are never deleted'); END;
-- The one-time launch (written only by the worker launch command at the P31 activation). Nothing is planned before it exists.
CREATE TABLE daily_summary_launch (id INTEGER NOT NULL PRIMARY KEY CHECK(id = 1), launched_at TEXT NOT NULL);
CREATE TRIGGER daily_summary_launch_no_update BEFORE UPDATE ON daily_summary_launch BEGIN SELECT RAISE(ABORT,'daily summary launch is immutable'); END;
CREATE TRIGGER daily_summary_launch_no_delete BEFORE DELETE ON daily_summary_launch BEGIN SELECT RAISE(ABORT,'daily summary launch is immutable'); END;
-- Per team, written once when its first interval is planned: ``floor_at`` is the first window start (the previous confirmed daily boundary
-- of the settings in force at ``reference_at``, or that settings version's effective time when later). Older history is never planned.
CREATE TABLE daily_summary_anchors (
    team_id TEXT NOT NULL PRIMARY KEY,
    floor_at TEXT NOT NULL,
    reference_at TEXT NOT NULL,
    settings_version INTEGER NOT NULL CHECK(settings_version > 0),
    seeded_messages INTEGER NOT NULL CHECK(seeded_messages >= 0),
    created_at TEXT NOT NULL,
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(team_id, settings_version) REFERENCES team_settings(team_id, version)
);
CREATE TRIGGER daily_summary_anchors_no_update BEFORE UPDATE ON daily_summary_anchors BEGIN SELECT RAISE(ABORT,'daily summary anchors are immutable'); END;
CREATE TRIGGER daily_summary_anchors_no_delete BEFORE DELETE ON daily_summary_anchors BEGIN SELECT RAISE(ABORT,'daily summary anchors are immutable'); END;
