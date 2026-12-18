-- v3: formal tasks have four statuses only (in_progress,blocked,completed,cancelled). Assignment defaults to in_progress with NO progress report; reopening goes to in_progress. v1 CHECKs are immutable, so the retirement is enforced by triggers; historical rows (progress_updates, task_changes, evidence) are never rewritten.
-- Open progress drafts of an affected task, or whose confirmed payload would record not_started, can no longer be applied.
UPDATE pending_actions SET state='superseded'
WHERE kind='progress_share' AND state IN ('awaiting_confirmation','needs_clarification')
  AND (task_id IN (SELECT id FROM tasks WHERE status='not_started') OR json_extract(immutable_payload,'$.data.status')='not_started');
UPDATE pending_actions SET state='superseded'
WHERE kind='progress_share' AND state='confirmed'
  AND (task_id IN (SELECT id FROM tasks WHERE status='not_started') OR json_extract(immutable_payload,'$.data.status')='not_started')
  AND NOT EXISTS (SELECT 1 FROM confirmation_events e JOIN progress_updates p ON p.confirmation_event_id=e.id AND p.team_id=e.team_id WHERE e.pending_action_id=pending_actions.id AND e.team_id=pending_actions.team_id);
-- Queued work bound to the old task version must not run: same effect as any status edit.
UPDATE scheduled_jobs SET state='stale' WHERE state IN ('queued','retry_pending') AND task_id IN (SELECT id FROM tasks WHERE status='not_started');
UPDATE deliveries SET processing_state='stopped',hold_reason='stale'
WHERE state<>'sent' AND (artifact_id IN (SELECT id FROM artifacts WHERE task_id IN (SELECT id FROM tasks WHERE status='not_started'))
  OR job_id IN (SELECT id FROM scheduled_jobs WHERE task_id IN (SELECT id FROM tasks WHERE status='not_started')));
UPDATE inquiries SET state='closed',version=version+1 WHERE state<>'closed' AND task_id IN (SELECT id FROM tasks WHERE status='not_started');
-- Audit trail: one task_changes row per migrated task (old_version -> old_version+1), with the same sources as the task.
INSERT INTO resources(id,team_id,kind,visibility,private_owner_user_id,created_at)
SELECT 'migration-003:'||id||':'||(version+1),team_id,'task_change','source_readers',NULL,strftime('%Y-%m-%dT%H:%M:%fZ','now')
FROM tasks WHERE status='not_started';
INSERT INTO resource_sources(resource_id,team_id,source_id)
SELECT 'migration-003:'||t.id||':'||(t.version+1),t.team_id,s.source_id
FROM tasks t JOIN resource_sources s ON s.resource_id=t.id AND s.team_id=t.team_id WHERE t.status='not_started';
INSERT INTO task_changes(id,team_id,task_id,old_version,new_version,actor_id,reason,before_json,after_json,changed_at)
SELECT 'migration-003:'||t.id||':'||(t.version+1),t.team_id,t.id,t.version,t.version+1,'system:migration-003','migration_003_default_in_progress',
  json_object('id',t.id,'team_id',t.team_id,'meeting_id',t.meeting_id,'proposal_id',t.proposal_id,'title',t.title,'description',t.description,'owner_user_id',t.owner_user_id,'due_at',t.due_at,'status',t.status,'activation_state',t.activation_state,'activation_reason',t.activation_reason,'assigned_by',t.assigned_by,'assigned_at',t.assigned_at,'completed_at',t.completed_at,'cancelled_at',t.cancelled_at,'version',t.version,'assignment_source_ref_id',t.assignment_source_ref_id,'assignment_event_key',t.assignment_event_key,'assignment_evidence_id',t.assignment_evidence_id),
  json_object('id',t.id,'team_id',t.team_id,'meeting_id',t.meeting_id,'proposal_id',t.proposal_id,'title',t.title,'description',t.description,'owner_user_id',t.owner_user_id,'due_at',t.due_at,'status','in_progress','activation_state',t.activation_state,'activation_reason',t.activation_reason,'assigned_by',t.assigned_by,'assigned_at',t.assigned_at,'completed_at',t.completed_at,'cancelled_at',t.cancelled_at,'version',t.version+1,'assignment_source_ref_id',t.assignment_source_ref_id,'assignment_event_key',t.assignment_event_key,'assignment_evidence_id',t.assignment_evidence_id),
  strftime('%Y-%m-%dT%H:%M:%fZ','now')
FROM tasks t WHERE t.status='not_started';
UPDATE tasks SET status='in_progress',version=version+1 WHERE status='not_started';
CREATE TRIGGER tasks_no_not_started_insert BEFORE INSERT ON tasks
WHEN NEW.status='not_started'
BEGIN SELECT RAISE(ABORT,'INVALID_ARGUMENT: not_started is retired; tasks start in_progress'); END;
CREATE TRIGGER tasks_no_not_started_update BEFORE UPDATE ON tasks
WHEN NEW.status='not_started'
BEGIN SELECT RAISE(ABORT,'INVALID_ARGUMENT: not_started is retired'); END;
CREATE TRIGGER tasks_reopen_in_progress BEFORE UPDATE OF status ON tasks
WHEN OLD.status IN ('completed','cancelled') AND NEW.status NOT IN (OLD.status,'in_progress')
BEGIN SELECT RAISE(ABORT,'INVALID_ARGUMENT: a closed task reopens to in_progress only'); END;
CREATE TRIGGER progress_updates_no_not_started BEFORE INSERT ON progress_updates
WHEN NEW.status='not_started'
BEGIN SELECT RAISE(ABORT,'INVALID_ARGUMENT: not_started progress is retired'); END;
CREATE TRIGGER pending_progress_no_not_started BEFORE INSERT ON pending_actions
WHEN NEW.kind='progress_share' AND json_extract(NEW.immutable_payload,'$.data.status')='not_started'
BEGIN SELECT RAISE(ABORT,'INVALID_ARGUMENT: not_started progress is retired'); END;
