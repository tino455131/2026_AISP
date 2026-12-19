-- v8: P62 proactive question ASKS. Additive only: v1-v7 objects keep their meaning, nothing is backfilled and no old question is ever asked.
-- A question (v7) still has NO addressee. The broker row below is the ASK of ONE subject: who is asked, in which stage, pinned to the subject's
-- version, the original (anchor) delivery and the leadership epoch. The broker is source-agnostic (``source_kind`` + ``subject_id``);
-- the one adapter today is ``meeting``, whose hard FKs are the nullable ``meeting_id`` / ``meeting_question_id`` columns. It never creates,
-- changes or retargets a task or proposal; delivery goes through the existing outbox (artifacts / deliveries with a signed ``question_ask``
-- workflow proof), decisions through the existing question CAS.
CREATE TABLE question_asks (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    source_kind TEXT NOT NULL CHECK(source_kind IN ('meeting')),
    subject_id TEXT NOT NULL,
    subject_version INTEGER NOT NULL CHECK(subject_version > 0),
    link_version INTEGER CHECK(link_version IS NULL OR link_version > 0),
    source_id TEXT NOT NULL,
    anchor_delivery_id TEXT NOT NULL,
    anchor_message_id TEXT,
    meeting_id TEXT,
    meeting_question_id TEXT,
    leader_id TEXT NOT NULL,
    leader_epoch INTEGER NOT NULL CHECK(leader_epoch > 0),
    route TEXT NOT NULL CHECK(route IN ('speaker','leader','team')),
    speaker_id TEXT,
    speaker_ref_id TEXT,
    stage TEXT NOT NULL CHECK(stage IN ('planned','prompted','shared','decided','asked','unreachable','cancelled')),
    outcome TEXT CHECK(outcome IS NULL OR outcome IN ('resolved','dismissed','deferred','asked','cancelled')),
    version INTEGER NOT NULL DEFAULT 1 CHECK(version > 0),
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(id, team_id),
    UNIQUE(team_id, source_kind, subject_id),
    CHECK((route = 'speaker') = (speaker_id IS NOT NULL AND speaker_ref_id IS NOT NULL)),
    CHECK((source_kind = 'meeting') = (meeting_id IS NOT NULL AND meeting_question_id IS NOT NULL AND meeting_question_id = subject_id)),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(source_id, team_id) REFERENCES sources(id, team_id),
    FOREIGN KEY(anchor_delivery_id, team_id) REFERENCES deliveries(id, team_id),
    FOREIGN KEY(meeting_question_id, team_id) REFERENCES meeting_questions(id, team_id),
    FOREIGN KEY(meeting_id, team_id) REFERENCES meetings(id, team_id)
);
-- the speaker's exact private Reply, kept verbatim while it is previewed or shared (a shared row keeps the text as the proof of what was
-- consented to); the text is blanked when the draft is cancelled or invalidated (edit, delete, superseded, declined)
CREATE TABLE question_ask_drafts (
    id TEXT NOT NULL PRIMARY KEY,
    ask_id TEXT NOT NULL,
    team_id TEXT NOT NULL,
    draft_no INTEGER NOT NULL CHECK(draft_no > 0),
    prompt_delivery_id TEXT NOT NULL,
    reply_message_id TEXT NOT NULL,
    dm_channel_id TEXT NOT NULL,
    content TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('previewed','shared','cancelled','invalidated')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(id, team_id),
    UNIQUE(ask_id, draft_no),
    UNIQUE(team_id, reply_message_id),
    FOREIGN KEY(ask_id, team_id) REFERENCES question_asks(id, team_id)
);
-- gateway-observed edit / delete of a DM message (the tombstone outlives the race: a Reply observed AFTER its own edit / delete is refused)
CREATE TABLE question_ask_dm_changes (
    team_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('edited','deleted')),
    observed_at TEXT NOT NULL,
    PRIMARY KEY(team_id, message_id),
    FOREIGN KEY(team_id) REFERENCES teams(id)
);
CREATE INDEX question_asks_by_anchor ON question_asks(team_id, anchor_delivery_id, stage);
CREATE INDEX question_ask_drafts_by_ask ON question_ask_drafts(ask_id, state);
CREATE TRIGGER question_asks_no_delete BEFORE DELETE ON question_asks BEGIN SELECT RAISE(ABORT,'question asks are never deleted'); END;
CREATE TRIGGER question_ask_drafts_no_delete BEFORE DELETE ON question_ask_drafts BEGIN SELECT RAISE(ABORT,'question ask drafts are never deleted'); END;
CREATE TRIGGER question_ask_dm_changes_no_delete BEFORE DELETE ON question_ask_dm_changes BEGIN SELECT RAISE(ABORT,'question ask dm changes are never deleted'); END;
CREATE TRIGGER question_ask_dm_changes_no_update BEFORE UPDATE ON question_ask_dm_changes BEGIN SELECT RAISE(ABORT,'question ask dm changes are immutable'); END;
CREATE TRIGGER question_asks_identity BEFORE UPDATE ON question_asks
    WHEN NEW.id <> OLD.id OR NEW.team_id <> OLD.team_id OR NEW.source_kind <> OLD.source_kind OR NEW.subject_id <> OLD.subject_id
      OR NEW.subject_version <> OLD.subject_version OR COALESCE(NEW.link_version,0) <> COALESCE(OLD.link_version,0)
      OR NEW.source_id <> OLD.source_id OR NEW.anchor_delivery_id <> OLD.anchor_delivery_id
      OR COALESCE(NEW.meeting_id,'') <> COALESCE(OLD.meeting_id,'') OR COALESCE(NEW.meeting_question_id,'') <> COALESCE(OLD.meeting_question_id,'')
      OR NEW.leader_id <> OLD.leader_id OR NEW.leader_epoch <> OLD.leader_epoch OR NEW.route <> OLD.route
      OR COALESCE(NEW.speaker_id,'') <> COALESCE(OLD.speaker_id,'') OR COALESCE(NEW.speaker_ref_id,'') <> COALESCE(OLD.speaker_ref_id,'')
      OR NEW.expires_at <> OLD.expires_at OR NEW.created_at <> OLD.created_at
    BEGIN SELECT RAISE(ABORT,'question ask identity is immutable'); END;
CREATE TRIGGER question_asks_final BEFORE UPDATE ON question_asks
    WHEN OLD.stage IN ('decided','asked','unreachable','cancelled')
    BEGIN SELECT RAISE(ABORT,'a finished question ask is immutable'); END;
CREATE TRIGGER question_asks_version_step BEFORE UPDATE ON question_asks
    WHEN NEW.version <> OLD.version + 1
    BEGIN SELECT RAISE(ABORT,'a question ask changes by exactly one version'); END;
CREATE TRIGGER question_ask_drafts_identity BEFORE UPDATE ON question_ask_drafts
    WHEN NEW.id <> OLD.id OR NEW.ask_id <> OLD.ask_id OR NEW.team_id <> OLD.team_id OR NEW.draft_no <> OLD.draft_no
      OR NEW.prompt_delivery_id <> OLD.prompt_delivery_id OR NEW.reply_message_id <> OLD.reply_message_id
      OR NEW.dm_channel_id <> OLD.dm_channel_id OR NEW.content_digest <> OLD.content_digest OR NEW.created_at <> OLD.created_at
    BEGIN SELECT RAISE(ABORT,'question ask draft identity is immutable'); END;
CREATE TRIGGER question_ask_drafts_final BEFORE UPDATE ON question_ask_drafts
    WHEN OLD.state IN ('shared','cancelled','invalidated') AND NOT (OLD.state = 'shared' AND NEW.state = 'invalidated')
    BEGIN SELECT RAISE(ABORT,'a finished question ask draft is immutable'); END;
