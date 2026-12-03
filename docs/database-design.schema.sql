-- Runtime schema v1. spec v1.2 plus user decisions on 2026-12-02.
CREATE TABLE teams (
    id TEXT NOT NULL PRIMARY KEY,
    guild_id TEXT NOT NULL,
    leader_user_id TEXT,
    state TEXT NOT NULL DEFAULT 'unconfigured' CHECK(state IN ('unconfigured','active')),
    version INTEGER NOT NULL DEFAULT 1 CHECK(version > 0),
    created_at TEXT NOT NULL,
    CHECK(state <> 'active' OR leader_user_id IS NOT NULL)
);

CREATE TABLE team_members (
    team_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    membership_state TEXT NOT NULL CHECK(membership_state IN ('active','left')),
    joined_at TEXT NOT NULL,
    left_at TEXT,
    PRIMARY KEY(team_id,user_id),
    FOREIGN KEY(team_id) REFERENCES teams(id)
);

CREATE TABLE team_settings (
    team_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version > 0),
    confirmation_event_id TEXT NOT NULL UNIQUE,
    confirmed_by TEXT NOT NULL,
    effective_at TEXT NOT NULL,
    timezone TEXT NOT NULL,
    remind_before_minutes TEXT NOT NULL CHECK(json_valid(remind_before_minutes)),
    followup_interval_minutes INTEGER CHECK(followup_interval_minutes > 0),
    max_followups INTEGER NOT NULL CHECK(max_followups >= 0),
    leader_report_mode TEXT NOT NULL CHECK(leader_report_mode IN ('event','scheduled','both')),
    leader_report_events TEXT NOT NULL CHECK(json_valid(leader_report_events)),
    leader_report_schedule TEXT CHECK(leader_report_schedule IS NULL OR json_valid(leader_report_schedule)),
    no_response_report_after_minutes INTEGER CHECK(no_response_report_after_minutes > 0),
    contact_failed_after_minutes INTEGER CHECK(contact_failed_after_minutes > 0),
    daily_summary_time TEXT NOT NULL,
    delivery_windows TEXT NOT NULL CHECK(json_valid(delivery_windows)),
    confirmation_kind TEXT NOT NULL DEFAULT 'team_settings' CHECK(confirmation_kind = 'team_settings'),
    PRIMARY KEY(team_id,version),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(confirmation_event_id, team_id) REFERENCES confirmation_events(id, team_id),
    CHECK(leader_report_mode = 'event' OR leader_report_schedule IS NOT NULL),
    CHECK(max_followups = 0 OR followup_interval_minutes IS NOT NULL),
    FOREIGN KEY(confirmation_event_id,team_id,confirmed_by,confirmation_kind) REFERENCES confirmation_events(id,team_id,confirmer_user_id,action_kind)
);

CREATE TABLE sources (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    parent_channel_id TEXT,
    kind TEXT NOT NULL CHECK(kind IN ('text_channel','public_thread','private_thread')),
    availability TEXT NOT NULL CHECK(availability IN ('present','deleted','unknown')),
    created_at TEXT NOT NULL,
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    UNIQUE(team_id,channel_id),
    CHECK(kind = 'text_channel' OR parent_channel_id IS NOT NULL)
);

CREATE TABLE source_refs (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    message_id TEXT,
    author_id TEXT,
    captured_at TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    evidence_excerpt TEXT NOT NULL,
    edited_at_capture TEXT,
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(source_id, team_id) REFERENCES sources(id, team_id),
    UNIQUE(id,team_id,source_id),
    UNIQUE(id,team_id,author_id)
);

CREATE TABLE resources (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('meeting','task_proposal','task','task_change','pending_action','progress_update','artifact','conversation_input')),
    visibility TEXT NOT NULL CHECK(visibility IN ('source_readers','owner_only','owner_and_leader')),
    private_owner_user_id TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    CHECK(visibility = 'source_readers' OR private_owner_user_id IS NOT NULL),
    CHECK((kind IN ('meeting','task_proposal','task','task_change') AND visibility = 'source_readers') OR (kind IN ('pending_action','conversation_input') AND visibility = 'owner_only') OR (kind = 'progress_update' AND visibility = 'owner_and_leader') OR kind = 'artifact')
);

CREATE TABLE resource_sources (
    resource_id TEXT NOT NULL,
    team_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    PRIMARY KEY(resource_id,team_id,source_id),
    FOREIGN KEY(resource_id, team_id) REFERENCES resources(id, team_id),
    FOREIGN KEY(source_id, team_id) REFERENCES sources(id, team_id)
);

CREATE TABLE resource_evidence (
    resource_id TEXT NOT NULL,
    team_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_ref_id TEXT NOT NULL,
    PRIMARY KEY(resource_id,source_ref_id),
    FOREIGN KEY(resource_id,team_id,source_id) REFERENCES resource_sources(resource_id,team_id,source_id),
    FOREIGN KEY(source_ref_id,team_id,source_id) REFERENCES source_refs(id,team_id,source_id)
);

CREATE TABLE meetings (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    started_by TEXT NOT NULL,
    ended_by TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    start_message_id TEXT NOT NULL,
    end_message_id TEXT,
    state TEXT NOT NULL CHECK(state IN ('active','ended','processing','summarized','retry_pending')),
    version INTEGER NOT NULL DEFAULT 1 CHECK(version > 0),
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(id, team_id) REFERENCES resources(id, team_id),
    FOREIGN KEY(source_id, team_id) REFERENCES sources(id, team_id),
    CHECK(ended_at IS NULL OR ended_at >= started_at)
);

CREATE TABLE meeting_inputs (
    team_id TEXT NOT NULL,
    meeting_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    author_id TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY(meeting_id,message_id),
    FOREIGN KEY(meeting_id, team_id) REFERENCES meetings(id, team_id)
);

CREATE TABLE task_proposals (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    meeting_id TEXT,
    title TEXT NOT NULL,
    proposed_owner_user_id TEXT,
    proposed_due_at TEXT,
    missing_fields TEXT NOT NULL CHECK(json_valid(missing_fields)),
    state TEXT NOT NULL CHECK(state IN ('needs_clarification','ready','assigned','dismissed')),
    proposed_by TEXT,
    candidate_key TEXT,
    version INTEGER NOT NULL DEFAULT 1 CHECK(version > 0),
    description TEXT,
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(id, team_id) REFERENCES resources(id, team_id),
    FOREIGN KEY(meeting_id, team_id) REFERENCES meetings(id, team_id),
    UNIQUE(team_id,candidate_key)
);

CREATE TABLE tasks (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    meeting_id TEXT,
    proposal_id TEXT,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    due_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('not_started','in_progress','blocked','completed','cancelled')),
    activation_state TEXT NOT NULL CHECK(activation_state IN ('active','awaiting_leader_decision')),
    activation_reason TEXT,
    assigned_by TEXT NOT NULL,
    assigned_at TEXT NOT NULL,
    completed_at TEXT,
    cancelled_at TEXT,
    version INTEGER NOT NULL DEFAULT 1 CHECK(version > 0),
    assignment_source_ref_id TEXT,
    assignment_event_key TEXT,
    assignment_evidence_id TEXT,
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(id, team_id) REFERENCES resources(id, team_id),
    FOREIGN KEY(meeting_id, team_id) REFERENCES meetings(id, team_id),
    FOREIGN KEY(proposal_id, team_id) REFERENCES task_proposals(id, team_id),
    FOREIGN KEY(team_id,owner_user_id) REFERENCES team_members(team_id,user_id),
    FOREIGN KEY(assignment_source_ref_id,team_id,assigned_by) REFERENCES source_refs(id,team_id,author_id),
    FOREIGN KEY(assignment_evidence_id,team_id,assigned_by) REFERENCES command_evidence(id,team_id,owner_id),
    CHECK(assignment_source_ref_id IS NOT NULL OR assignment_event_key IS NOT NULL OR assignment_evidence_id IS NOT NULL),
    CHECK(status <> 'completed' OR completed_at IS NOT NULL),
    CHECK(status <> 'cancelled' OR cancelled_at IS NOT NULL)
);

CREATE TABLE task_collaborators (
    team_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    PRIMARY KEY(task_id,user_id),
    FOREIGN KEY(task_id, team_id) REFERENCES tasks(id, team_id),
    FOREIGN KEY(team_id,user_id) REFERENCES team_members(team_id,user_id)
);

CREATE TABLE task_changes (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    old_version INTEGER NOT NULL,
    new_version INTEGER NOT NULL,
    actor_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    before_json TEXT NOT NULL CHECK(json_valid(before_json)),
    after_json TEXT NOT NULL CHECK(json_valid(after_json)),
    changed_at TEXT NOT NULL,
    confirmation_event_id TEXT,
    command_event_key TEXT,
    command_evidence_id TEXT,
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(id, team_id) REFERENCES resources(id, team_id),
    FOREIGN KEY(task_id, team_id) REFERENCES tasks(id, team_id),
    UNIQUE(task_id,new_version),
    CHECK(new_version = old_version + 1),
    FOREIGN KEY(confirmation_event_id, team_id) REFERENCES confirmation_events(id, team_id),
    FOREIGN KEY(command_evidence_id, team_id) REFERENCES command_evidence(id, team_id)
);

CREATE TABLE pending_actions (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('team_settings','progress_share','announcement')),
    task_id TEXT,
    immutable_payload TEXT CHECK(immutable_payload IS NULL OR json_valid(immutable_payload)),
    redacted_at TEXT,
    command_evidence_id TEXT,
    payload_digest TEXT NOT NULL,
    required_confirmer TEXT NOT NULL,
    base_version INTEGER NOT NULL CHECK(base_version >= 0),
    state TEXT NOT NULL CHECK(state IN ('needs_clarification','awaiting_confirmation','confirmed','expired','superseded','rejected')),
    expires_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1 CHECK(version > 0),
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(id, team_id) REFERENCES resources(id, team_id),
    FOREIGN KEY(task_id, team_id) REFERENCES tasks(id, team_id),
    CHECK((immutable_payload IS NULL AND redacted_at IS NOT NULL) OR (immutable_payload IS NOT NULL AND redacted_at IS NULL)),
    UNIQUE(id,team_id,version,payload_digest,required_confirmer,kind),
    FOREIGN KEY(command_evidence_id, team_id) REFERENCES command_evidence(id, team_id)
);

CREATE TABLE confirmation_events (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    pending_action_id TEXT NOT NULL UNIQUE,
    confirmer_user_id TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    pending_version INTEGER NOT NULL CHECK(pending_version > 0),
    event_key TEXT NOT NULL,
    confirmed_at TEXT NOT NULL,
    action_kind TEXT NOT NULL CHECK(action_kind IN ('team_settings','progress_share','announcement')),
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    UNIQUE(team_id,event_key),
    FOREIGN KEY(pending_action_id,team_id,pending_version,payload_digest,confirmer_user_id,action_kind) REFERENCES pending_actions(id,team_id,version,payload_digest,required_confirmer,kind),
    UNIQUE(id,team_id,pending_action_id),
    UNIQUE(id,team_id,confirmer_user_id,action_kind)
);

CREATE TABLE inquiries (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    task_version INTEGER NOT NULL,
    sent_at TEXT,
    reply_received_at TEXT,
    reply_event_key TEXT,
    state TEXT NOT NULL CHECK(state IN ('awaiting_reply','reply_received','closed')),
    followup_count INTEGER NOT NULL DEFAULT 0 CHECK(followup_count >= 0),
    version INTEGER NOT NULL DEFAULT 1 CHECK(version > 0),
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(task_id, team_id) REFERENCES tasks(id, team_id),
    CHECK(state <> 'reply_received' OR reply_received_at IS NOT NULL)
);

CREATE TABLE progress_updates (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    task_version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('not_started','in_progress','blocked','completed')),
    shared_text TEXT NOT NULL,
    blockers TEXT,
    estimated_completion_at TEXT,
    confirmation_event_id TEXT NOT NULL UNIQUE,
    confirmed_at TEXT NOT NULL,
    inquiry_id TEXT,
    confirmation_kind TEXT NOT NULL DEFAULT 'progress_share' CHECK(confirmation_kind = 'progress_share'),
    command_evidence_id TEXT,
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(id, team_id) REFERENCES resources(id, team_id),
    FOREIGN KEY(task_id, team_id) REFERENCES tasks(id, team_id),
    FOREIGN KEY(confirmation_event_id, team_id) REFERENCES confirmation_events(id, team_id),
    FOREIGN KEY(inquiry_id, team_id) REFERENCES inquiries(id, team_id),
    FOREIGN KEY(confirmation_event_id,team_id,owner_id,confirmation_kind) REFERENCES confirmation_events(id,team_id,confirmer_user_id,action_kind),
    FOREIGN KEY(command_evidence_id, team_id) REFERENCES command_evidence(id, team_id)
);

CREATE TABLE artifacts (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    purpose TEXT NOT NULL CHECK(purpose IN ('summary','task_notice','leader_report','announcement','query_answer','confirmation_preview')),
    task_id TEXT,
    meeting_id TEXT,
    pending_action_id TEXT,
    content TEXT,
    superseded_at TEXT,
    expires_at TEXT,
    redacted_at TEXT,
    destination_kind TEXT NOT NULL CHECK(destination_kind IN ('channel','dm')),
    destination_id TEXT NOT NULL,
    confirmation_event_id TEXT,
    content_digest TEXT NOT NULL,
    model_id TEXT,
    prompt_version TEXT,
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(id, team_id) REFERENCES resources(id, team_id),
    FOREIGN KEY(task_id, team_id) REFERENCES tasks(id, team_id),
    FOREIGN KEY(meeting_id, team_id) REFERENCES meetings(id, team_id),
    FOREIGN KEY(pending_action_id, team_id) REFERENCES pending_actions(id, team_id),
    FOREIGN KEY(confirmation_event_id, team_id) REFERENCES confirmation_events(id, team_id),
    CHECK((content IS NOT NULL AND redacted_at IS NULL) OR (content IS NULL AND redacted_at IS NOT NULL)),
    CHECK(purpose <> 'query_answer' OR expires_at IS NOT NULL),
    FOREIGN KEY(confirmation_event_id,team_id,pending_action_id) REFERENCES confirmation_events(id,team_id,pending_action_id),
    CHECK(confirmation_event_id IS NULL OR pending_action_id IS NOT NULL),
    FOREIGN KEY(pending_action_id,team_id,destination_kind,destination_id) REFERENCES pending_action_destinations(pending_action_id,team_id,kind,destination_id)
);

CREATE TABLE scheduled_jobs (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('reminder','progress_inquiry','followup','leader_report','daily_summary')),
    task_id TEXT,
    source_id TEXT,
    inquiry_id TEXT,
    settings_version INTEGER NOT NULL,
    task_version INTEGER,
    scheduled_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','running','completed','cancelled','stale','retry_pending')),
    dedupe_key TEXT NOT NULL,
    lease_token TEXT,
    lease_until TEXT,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    last_error_code TEXT,
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(task_id, team_id) REFERENCES tasks(id, team_id),
    FOREIGN KEY(source_id, team_id) REFERENCES sources(id, team_id),
    FOREIGN KEY(inquiry_id, team_id) REFERENCES inquiries(id, team_id),
    FOREIGN KEY(team_id,settings_version) REFERENCES team_settings(team_id,version),
    UNIQUE(team_id,dedupe_key),
    CHECK(task_id IS NULL OR task_version IS NOT NULL),
    CHECK(kind <> 'daily_summary' OR source_id IS NOT NULL),
    CHECK(kind <> 'followup' OR inquiry_id IS NOT NULL),
    CHECK(kind NOT IN ('reminder','progress_inquiry','followup') OR task_id IS NOT NULL)
);

CREATE TABLE deliveries (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    job_id TEXT,
    inquiry_id TEXT,
    state TEXT NOT NULL CHECK(state IN ('queued','sent','delivery_failed','delivery_unknown')),
    retry_policy TEXT NOT NULL DEFAULT 'until_ack' CHECK(retry_policy = 'until_ack'),
    available_at TEXT NOT NULL,
    provider_nonce TEXT NOT NULL CHECK(length(provider_nonce) BETWEEN 1 AND 25),
    processing_state TEXT NOT NULL DEFAULT 'active' CHECK(processing_state IN ('active','paused','stopped')),
    hold_reason TEXT CHECK(hold_reason IN ('permission_unverified','access_denied','stale','cancelled','awaiting_leader_decision')),
    provider_message_id TEXT,
    sent_at TEXT,
    dedupe_key TEXT NOT NULL,
    last_error TEXT,
    lease_token TEXT,
    lease_until TEXT,
    created_at TEXT NOT NULL,
    transport_kind TEXT NOT NULL DEFAULT 'channel' CHECK(transport_kind IN ('reply','edit','dm','channel')),
    target_message_id TEXT,
    requester_user_id TEXT,
    reply_to_message_id TEXT,
    contact_failure_reported INTEGER NOT NULL DEFAULT 0 CHECK(contact_failure_reported IN (0,1)),
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(artifact_id, team_id) REFERENCES artifacts(id, team_id),
    FOREIGN KEY(job_id, team_id) REFERENCES scheduled_jobs(id, team_id),
    FOREIGN KEY(inquiry_id, team_id) REFERENCES inquiries(id, team_id),
    UNIQUE(team_id,dedupe_key),
    UNIQUE(team_id,provider_nonce),
    UNIQUE(id,team_id,artifact_id),
    CHECK(state <> 'sent' OR (provider_message_id IS NOT NULL AND sent_at IS NOT NULL))
);

CREATE TABLE delivery_attempts (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL CHECK(attempt_no > 0),
    worker_token TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    outcome TEXT NOT NULL CHECK(outcome IN ('started','sent','delivery_failed','delivery_unknown')),
    provider_message_id TEXT,
    error_code TEXT,
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(delivery_id, team_id) REFERENCES deliveries(id, team_id),
    UNIQUE(delivery_id,attempt_no)
);

CREATE TABLE daily_summary_windows (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    settings_version INTEGER NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','processing','retry_pending','no_activity','ready','published','superseded')),
    read_complete INTEGER NOT NULL DEFAULT 0 CHECK(read_complete IN (0,1)),
    artifact_id TEXT UNIQUE,
    delivery_id TEXT UNIQUE,
    last_error_code TEXT,
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(source_id, team_id) REFERENCES sources(id, team_id),
    FOREIGN KEY(artifact_id, team_id) REFERENCES artifacts(id, team_id),
    FOREIGN KEY(delivery_id, team_id) REFERENCES deliveries(id, team_id),
    FOREIGN KEY(team_id,settings_version) REFERENCES team_settings(team_id,version),
    UNIQUE(team_id,source_id,window_start,window_end),
    CHECK(window_end > window_start),
    CHECK(state NOT IN ('no_activity','published') OR read_complete = 1)
);

CREATE TABLE source_activity (
    team_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    last_member_message_id TEXT,
    last_member_message_at TEXT,
    scanned_through_at TEXT,
    PRIMARY KEY(team_id,source_id),
    FOREIGN KEY(source_id, team_id) REFERENCES sources(id, team_id)
);

CREATE TABLE operation_requests (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    actor_kind TEXT NOT NULL CHECK(actor_kind IN ('user','scheduler')),
    actor_id TEXT,
    job_id TEXT,
    request_digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('started','completed','failed')),
    result_resource_id TEXT,
    result_json TEXT CHECK(result_json IS NULL OR json_valid(result_json)),
    lease_token TEXT,
    lease_until TEXT,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    resource_kind TEXT,
    retryable INTEGER NOT NULL DEFAULT 0 CHECK(retryable IN (0,1)),
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    UNIQUE(team_id,idempotency_key),
    FOREIGN KEY(job_id, team_id) REFERENCES scheduled_jobs(id, team_id),
    CHECK((actor_kind = 'user' AND actor_id IS NOT NULL) OR (actor_kind = 'scheduler' AND job_id IS NOT NULL))
);

CREATE TABLE audit_events (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    actor_id TEXT,
    job_id TEXT,
    tool TEXT NOT NULL,
    resource_id TEXT,
    result_code TEXT NOT NULL,
    resource_version INTEGER,
    timestamp TEXT NOT NULL,
    resource_kind TEXT,
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id)
);

CREATE TABLE conversation_sessions (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    scope_kind TEXT NOT NULL CHECK(scope_kind IN ('channel','dm')),
    origin_channel_id TEXT NOT NULL,
    source_id TEXT,
    state TEXT NOT NULL CHECK(state IN ('active','closed')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(source_id, team_id) REFERENCES sources(id, team_id),
    UNIQUE(id,team_id,owner_user_id),
    CHECK((scope_kind = 'channel' AND source_id IS NOT NULL) OR (scope_kind = 'dm' AND source_id IS NULL)),
    CHECK(expires_at > created_at)
);

CREATE TABLE conversation_messages (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    sequence_no INTEGER NOT NULL CHECK(sequence_no > 0),
    role TEXT NOT NULL CHECK(role IN ('user','assistant')),
    author_user_id TEXT NOT NULL,
    event_key TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    user_content TEXT,
    artifact_id TEXT,
    delivery_id TEXT,
    in_reply_to_id TEXT,
    reply_to_provider_message_id TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    redacted_at TEXT,
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    FOREIGN KEY(conversation_id, team_id) REFERENCES conversation_sessions(id, team_id),
    FOREIGN KEY(resource_id, team_id) REFERENCES resources(id, team_id),
    FOREIGN KEY(artifact_id, team_id) REFERENCES artifacts(id, team_id),
    FOREIGN KEY(delivery_id,team_id,artifact_id) REFERENCES deliveries(id,team_id,artifact_id),
    UNIQUE(id,team_id,conversation_id),
    UNIQUE(conversation_id,sequence_no),
    UNIQUE(team_id,event_key),
    FOREIGN KEY(in_reply_to_id,team_id,conversation_id) REFERENCES conversation_messages(id,team_id,conversation_id),
    CHECK(expires_at > created_at),
    CHECK((role = 'user' AND artifact_id IS NULL AND delivery_id IS NULL AND ((user_content IS NOT NULL AND redacted_at IS NULL) OR (user_content IS NULL AND redacted_at IS NOT NULL))) OR (role = 'assistant' AND artifact_id IS NOT NULL AND delivery_id IS NOT NULL AND resource_id = artifact_id AND user_content IS NULL AND redacted_at IS NULL))
);

CREATE TABLE command_evidence (
    id TEXT NOT NULL PRIMARY KEY,
    team_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    event_key TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('dm','interaction')),
    content_digest TEXT NOT NULL,
    evidence_excerpt TEXT,
    captured_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    redacted_at TEXT,
    UNIQUE(id, team_id),
    FOREIGN KEY(team_id) REFERENCES teams(id),
    UNIQUE(team_id,event_key),
    UNIQUE(id,team_id,owner_id),
    CHECK((evidence_excerpt IS NULL AND redacted_at IS NOT NULL) OR (evidence_excerpt IS NOT NULL AND redacted_at IS NULL))
);

CREATE TABLE pending_action_destinations (
    pending_action_id TEXT NOT NULL,
    team_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('channel','dm')),
    destination_id TEXT NOT NULL,
    PRIMARY KEY(pending_action_id,team_id,kind,destination_id),
    FOREIGN KEY(pending_action_id, team_id) REFERENCES pending_actions(id, team_id)
);


CREATE INDEX tasks_owner_state ON tasks(team_id,owner_user_id,status,due_at);
CREATE INDEX jobs_due ON scheduled_jobs(state,scheduled_at);
CREATE INDEX outbox_ready ON deliveries(processing_state,available_at) WHERE state <> 'sent';
CREATE INDEX progress_latest ON progress_updates(team_id,task_id,confirmed_at);
CREATE INDEX evidence_lookup ON source_refs(team_id,source_id,message_id);
CREATE INDEX audit_lookup ON audit_events(team_id,request_id,timestamp);
CREATE INDEX conversation_expiry ON conversation_sessions(expires_at);
CREATE INDEX conversation_answers ON artifacts(expires_at) WHERE purpose='query_answer';
CREATE UNIQUE INDEX one_open_delivery_attempt ON delivery_attempts(delivery_id) WHERE outcome='started';
CREATE UNIQUE INDEX one_active_meeting ON meetings(team_id,source_id) WHERE state='active';
CREATE UNIQUE INDEX one_assignment_per_proposal ON tasks(proposal_id) WHERE proposal_id IS NOT NULL;
CREATE UNIQUE INDEX one_meeting_summary ON artifacts(meeting_id) WHERE purpose='summary' AND meeting_id IS NOT NULL AND superseded_at IS NULL;
CREATE UNIQUE INDEX one_task_change_event ON task_changes(team_id,command_event_key) WHERE command_event_key IS NOT NULL;
CREATE UNIQUE INDEX one_active_inquiry ON inquiries(task_id) WHERE state <> 'closed';
CREATE UNIQUE INDEX one_confirmed_fanout ON artifacts(pending_action_id,destination_kind,destination_id) WHERE pending_action_id IS NOT NULL AND purpose <> 'confirmation_preview';
CREATE TRIGGER no_summary_overlap_insert BEFORE INSERT ON daily_summary_windows
WHEN NEW.state <> 'superseded' AND EXISTS (SELECT 1 FROM daily_summary_windows w WHERE w.team_id=NEW.team_id AND w.source_id=NEW.source_id AND w.state <> 'superseded' AND w.window_start<NEW.window_end AND w.window_end>NEW.window_start)
BEGIN SELECT RAISE(ABORT,'overlapping summary interval'); END;
CREATE TRIGGER no_summary_overlap_update BEFORE UPDATE ON daily_summary_windows
WHEN NEW.state <> 'superseded' AND EXISTS (SELECT 1 FROM daily_summary_windows w WHERE w.id<>NEW.id AND w.team_id=NEW.team_id AND w.source_id=NEW.source_id AND w.state <> 'superseded' AND w.window_start<NEW.window_end AND w.window_end>NEW.window_start)
BEGIN SELECT RAISE(ABORT,'overlapping summary interval'); END;
CREATE TRIGGER confirmation_events_append_only BEFORE UPDATE ON confirmation_events
BEGIN SELECT RAISE(ABORT,'confirmation events are append only'); END;
CREATE TRIGGER settings_append_only BEFORE UPDATE ON team_settings
BEGIN SELECT RAISE(ABORT,'settings are versioned append only'); END;
CREATE TRIGGER pending_fixed BEFORE UPDATE OF id,team_id,kind,task_id,payload_digest,required_confirmer,base_version,version,command_evidence_id ON pending_actions
BEGIN SELECT RAISE(ABORT,'pending payload identity is immutable'); END;
CREATE TRIGGER pending_redact_only BEFORE UPDATE OF immutable_payload ON pending_actions
WHEN NEW.immutable_payload IS NOT OLD.immutable_payload AND NOT(OLD.immutable_payload IS NOT NULL AND NEW.immutable_payload IS NULL AND NEW.redacted_at IS NOT NULL)
BEGIN SELECT RAISE(ABORT,'pending payload redact only'); END;
CREATE TRIGGER evidence_redact_only BEFORE UPDATE OF evidence_excerpt ON command_evidence
WHEN NEW.evidence_excerpt IS NOT OLD.evidence_excerpt AND NOT(OLD.evidence_excerpt IS NOT NULL AND NEW.evidence_excerpt IS NULL AND NEW.redacted_at IS NOT NULL)
BEGIN SELECT RAISE(ABORT,'private evidence redact only'); END;
CREATE TRIGGER artifact_content_redact_only BEFORE UPDATE OF content ON artifacts
WHEN NEW.content IS NOT OLD.content AND NOT(OLD.content IS NOT NULL AND NEW.content IS NULL AND NEW.redacted_at IS NOT NULL)
BEGIN SELECT RAISE(ABORT,'artifact content redact only'); END;
CREATE TRIGGER artifact_identity_fixed BEFORE UPDATE OF id,team_id,purpose,task_id,meeting_id,pending_action_id,destination_kind,destination_id,confirmation_event_id,content_digest ON artifacts
BEGIN SELECT RAISE(ABORT,'artifact identity is immutable'); END;
CREATE TRIGGER input_redact_only BEFORE UPDATE OF user_content ON conversation_messages
WHEN NEW.user_content IS NOT OLD.user_content AND NOT(OLD.user_content IS NOT NULL AND NEW.user_content IS NULL AND NEW.redacted_at IS NOT NULL)
BEGIN SELECT RAISE(ABORT,'conversation input redact only'); END;
CREATE TRIGGER fixed_destinations_update BEFORE UPDATE ON pending_action_destinations
BEGIN SELECT RAISE(ABORT,'destinations immutable'); END;
CREATE TRIGGER fixed_destinations_delete BEFORE DELETE ON pending_action_destinations
BEGIN SELECT RAISE(ABORT,'destinations immutable'); END;
CREATE TRIGGER fixed_destinations_insert BEFORE INSERT ON pending_action_destinations
WHEN EXISTS(SELECT 1 FROM confirmation_events WHERE pending_action_id=NEW.pending_action_id)
BEGIN SELECT RAISE(ABORT,'confirmed destinations immutable'); END;
CREATE TRIGGER tasks_version_bump BEFORE UPDATE ON tasks
WHEN NEW.version <> OLD.version+1 BEGIN SELECT RAISE(ABORT,'VERSION_CONFLICT'); END;
CREATE TRIGGER meetings_version_bump BEFORE UPDATE ON meetings
WHEN NEW.version <> OLD.version+1 BEGIN SELECT RAISE(ABORT,'VERSION_CONFLICT'); END;
CREATE TRIGGER task_proposals_version_bump BEFORE UPDATE ON task_proposals
WHEN NEW.version <> OLD.version+1 BEGIN SELECT RAISE(ABORT,'VERSION_CONFLICT'); END;
CREATE TRIGGER progress_updates_append_only BEFORE UPDATE ON progress_updates BEGIN SELECT RAISE(ABORT,'append only'); END;
CREATE TRIGGER task_changes_append_only BEFORE UPDATE ON task_changes BEGIN SELECT RAISE(ABORT,'append only'); END;

-- v2: archives are permanent; memory eligibility and delivery deadlines are independent.
ALTER TABLE conversation_sessions RENAME COLUMN expires_at TO memory_expires_at;
ALTER TABLE conversation_messages RENAME COLUMN expires_at TO memory_expires_at;
ALTER TABLE conversation_messages ADD COLUMN deleted_at TEXT;
ALTER TABLE artifacts ADD COLUMN deleted_at TEXT;
ALTER TABLE artifacts ADD COLUMN invalidated_at TEXT;
ALTER TABLE artifacts ADD COLUMN invalidation_reason TEXT;
ALTER TABLE sources ADD COLUMN history_version INTEGER NOT NULL DEFAULT 1 CHECK(history_version > 0);
CREATE INDEX artifact_validity ON artifacts(invalidated_at,deleted_at);
CREATE INDEX resource_sources_by_source ON resource_sources(source_id,resource_id);
CREATE INDEX delivery_provider_lookup ON deliveries(team_id,provider_message_id);
