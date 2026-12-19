-- v7: P59 durable, scoped OPEN QUESTIONS of one meeting. Additive only: v1-v6 objects keep their meaning and no row is backfilled.
-- A question belongs to a team + meeting + source (never to a person: there is NO addressee / target column), keeps the model's
-- structured question and candidates as inert data (candidates are never applied automatically), its real captured evidence, and
-- an OPTIONAL exact link to a task proposal of the shared proposal system. It creates no task and no task state. Rows are written
-- only by ``meeting_questions.persist`` inside the transaction of the meeting summary job.
CREATE TABLE meeting_questions (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    meeting_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
    leader_epoch INTEGER NOT NULL CHECK(leader_epoch > 0),
    status TEXT NOT NULL CHECK(status IN ('pending','resolved','dismissed')),
    version INTEGER NOT NULL DEFAULT 1 CHECK(version > 0),
    descriptor_json TEXT NOT NULL CHECK(json_valid(descriptor_json)),
    parts_json TEXT NOT NULL CHECK(json_valid(parts_json)),
    candidates_json TEXT NOT NULL CHECK(json_valid(candidates_json)),
    proposal_id TEXT,
    content_digest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(id, team_id),
    UNIQUE(team_id, meeting_id, ordinal),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(meeting_id, team_id) REFERENCES meetings(id, team_id),
    FOREIGN KEY(source_id, team_id) REFERENCES sources(id, team_id),
    FOREIGN KEY(proposal_id, team_id) REFERENCES task_proposals(id, team_id)
);
CREATE TABLE meeting_question_evidence (
    question_id TEXT NOT NULL,
    team_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
    line INTEGER NOT NULL CHECK(line > 0),
    source_ref_id TEXT NOT NULL,
    author_id TEXT NOT NULL,
    PRIMARY KEY(question_id, ordinal),
    FOREIGN KEY(question_id, team_id) REFERENCES meeting_questions(id, team_id),
    FOREIGN KEY(source_ref_id, team_id, author_id) REFERENCES source_refs(id, team_id, author_id)
);
CREATE INDEX meeting_questions_by_meeting ON meeting_questions(team_id, meeting_id, status);
CREATE TRIGGER meeting_questions_no_delete BEFORE DELETE ON meeting_questions BEGIN SELECT RAISE(ABORT,'meeting questions are never deleted'); END;
CREATE TRIGGER meeting_question_evidence_no_delete BEFORE DELETE ON meeting_question_evidence BEGIN SELECT RAISE(ABORT,'meeting question evidence is never deleted'); END;
CREATE TRIGGER meeting_question_evidence_no_update BEFORE UPDATE ON meeting_question_evidence BEGIN SELECT RAISE(ABORT,'meeting question evidence is immutable'); END;
-- only status / descriptor / version / updated_at may change, a finished question is final, and every change is exactly one version step
CREATE TRIGGER meeting_questions_identity BEFORE UPDATE ON meeting_questions
    WHEN NEW.id <> OLD.id OR NEW.team_id <> OLD.team_id OR NEW.meeting_id <> OLD.meeting_id OR NEW.source_id <> OLD.source_id
      OR NEW.ordinal <> OLD.ordinal OR NEW.leader_epoch <> OLD.leader_epoch OR NEW.parts_json <> OLD.parts_json
      OR NEW.candidates_json <> OLD.candidates_json OR NEW.content_digest <> OLD.content_digest OR NEW.created_at <> OLD.created_at
      OR COALESCE(NEW.proposal_id,'') <> COALESCE(OLD.proposal_id,'')
    BEGIN SELECT RAISE(ABORT,'meeting question identity and content are immutable'); END;
CREATE TRIGGER meeting_questions_final BEFORE UPDATE ON meeting_questions
    WHEN OLD.status <> 'pending'
    BEGIN SELECT RAISE(ABORT,'a finished meeting question is immutable'); END;
CREATE TRIGGER meeting_questions_version_step BEFORE UPDATE ON meeting_questions
    WHEN NEW.version <> OLD.version + 1
    BEGIN SELECT RAISE(ABORT,'a meeting question changes by exactly one version'); END;
