"""P49: the ONE place that answers "who is the current leader, which leadership epoch is this" and "who may read this progress".

* ``teams.version`` is the leadership epoch. It moves ONLY when the formal leader (or the team's activation) really changes, so
  re-selecting the same person is idempotent. Both setup paths (``administration.configure_from_event`` and the legacy trusted
  seed ``TeamStore.configure_team``) call ``change_leader``; nothing else writes ``teams.leader_user_id``.
* A real TRANSFER (an active team whose leader becomes somebody else) retires the old authority: unfinished or confirmed-but-
  UNAPPLIED leader drafts and every unfinished/unapplied progress draft are superseded (history is kept, never deleted), the old
  leader's source-carrying private answers stop being model context (``invalidated_at``), and unsent leader deliveries stop.
  Applied settings and recorded progress are history: their proofs are never touched.
* Progress visibility (``progress_visible``) reads the authenticated draft proof written by TOOL07 (``DRAFT_PROOF``): a fresh
  update carries ``audience_policy=task_current_leader_v1`` (owner + the CURRENT leader); a row without that marker is a legacy
  consent that stays bound to the audience it was confirmed for. Nothing here widens a legacy audience.
"""
import json

from .common import StorageError, digest, utc
from .membership import require_member

DRAFT_PROOF = 'task_progress_draft_v1'        # operation_requests proof that TOOL07's service created a progress_share draft
PROGRESS_POLICY = 'task_current_leader_v1'    # owner + CURRENT leader (live source ACL still applies on every read)
UNFINISHED = ('needs_clarification', 'awaiting_confirmation')


# ------------------------------------------------------------------------------------------------ role / epoch

def leader_epoch(c, team):
    row = c.execute('SELECT version FROM teams WHERE id=?', (team,)).fetchone()
    return row[0] if row else None


def current_leader(c, team):
    row = c.execute("SELECT leader_user_id FROM teams WHERE id=? AND state='active'", (team,)).fetchone()
    return row[0] if row and row[0] else None


def is_current_leader(c, team, user):
    leader = current_leader(c, team)
    return leader is not None and leader == str(user)


def require_leader(c, team, actor):
    """Active member AND the current formal leader, else ROLE_REQUIRED (the check ``TeamStore.leader`` always made)."""
    require_member(c, team, actor)
    if not is_current_leader(c, team, actor):
        raise StorageError('ROLE_REQUIRED')


def task_reader(c, team, actor, task_id):
    """TOOL08 role: the current leader, or the live owner of THIS task. -> the task row. A non-leader never learns whether a
    task they do not own exists (ROLE_REQUIRED either way)."""
    require_member(c, team, actor)
    leader = is_current_leader(c, team, actor)
    task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (task_id, team)).fetchone()
    if not leader and (task is None or task['owner_user_id'] != str(actor)):
        raise StorageError('ROLE_REQUIRED')
    if task is None:
        raise StorageError('NOT_FOUND')
    return task


# ------------------------------------------------------------------------------------------------ progress audience

def verified_draft_proof(c, team, pending_id, actor, pending):
    """The operation-ledger proof that TOOL07's service created ``pending`` for ``actor`` (self-digest, owner, payload and
    task all agree), or None. A legacy/foreign draft has none."""
    row = c.execute("SELECT actor_id,request_digest,result_json FROM operation_requests WHERE team_id=? AND idempotency_key=? "
                    "AND tool_name=? AND state='completed'", (team, 'task-progress-draft:' + pending_id, DRAFT_PROOF)).fetchone()
    if not row or row['actor_id'] != actor or not row['result_json']:
        return None
    try:
        proof = json.loads(row['result_json'])
        if (row['request_digest'] != digest(proof) or proof.get('pending_id') != pending_id or proof.get('actor') != actor
                or proof.get('payload_digest') != pending['payload_digest'] or proof.get('task_id') != pending['task_id']
                or proof.get('base_version') != pending['base_version']):
            return None
    except (ValueError, TypeError, AttributeError):
        return None
    return proof


def progress_policy(c, team, update):
    """PROGRESS_POLICY when this recorded update was confirmed under the fresh-policy draft, else None (legacy consent)."""
    ce = c.execute('SELECT pending_action_id FROM confirmation_events WHERE id=? AND team_id=?',
                   (update['confirmation_event_id'], team)).fetchone()
    pending = c.execute('SELECT * FROM pending_actions WHERE id=? AND team_id=?', (ce['pending_action_id'], team)).fetchone() if ce else None
    proof = verified_draft_proof(c, team, pending['id'], update['owner_id'], pending) if pending else None
    return PROGRESS_POLICY if proof and proof.get('audience_policy') == PROGRESS_POLICY else None


def progress_visible(c, team, update, task, reader):
    """May ``reader`` be shown this recorded update NOW? (Live source ACL is a separate, caller-side gate.)
    * only the report of the task's CURRENT owner is ever shown (a former owner's text is not the assignee's);
    * fresh policy: that owner, or whoever is the CURRENT leader (a leader may report - and read - their own task);
    * legacy consent: only the audience it was confirmed for (a DM to exactly this reader, who is still the leader and not the
      author), plus the author reading their own report. Never widened."""
    reader = str(reader)
    if task is None or task['owner_user_id'] != update['owner_id']:
        return False
    leader = is_current_leader(c, team, reader)
    if progress_policy(c, team, update) == PROGRESS_POLICY:
        return leader or reader == update['owner_id']
    if reader == update['owner_id']:
        return not leader
    if not leader:
        return False
    audience = {(r['kind'], r['destination_id']) for r in c.execute(
        'SELECT d.kind,d.destination_id FROM confirmation_events e JOIN pending_action_destinations d '
        'ON d.pending_action_id=e.pending_action_id AND d.team_id=e.team_id WHERE e.id=? AND e.team_id=?',
        (update['confirmation_event_id'], team))}
    return audience == {('dm', reader)}


def guard_progress_apply(c, team, pending):
    """Write-side guard for EVERY path that records a confirmed progress_share (service and low-level TeamStore): a draft the
    transfer retired, or a fresh-policy draft made in another leadership epoch, can never be applied."""
    if pending['state'] == 'superseded':
        raise StorageError('CONFIRMATION_REQUIRED')
    proof = verified_draft_proof(c, team, pending['id'], pending['required_confirmer'], pending)
    if proof and proof.get('audience_policy') == PROGRESS_POLICY and (
            proof.get('leader_epoch') != leader_epoch(c, team) or current_leader(c, team) is None):
        raise StorageError('CONFIRMATION_REQUIRED')
    return proof


# ------------------------------------------------------------------------------------------------ leader change

def change_leader(store, c, team, guild, leader, now):
    """The single writer of teams.leader_user_id/version. -> {'version','changed','old','transferred'}."""
    previous = c.execute('SELECT * FROM teams WHERE id=?', (team,)).fetchone()
    old = previous['leader_user_id'] if previous else None
    active = bool(previous) and previous['state'] == 'active'
    changed = not active or old != leader
    version = (previous['version'] + 1 if previous else 1) if changed else previous['version']
    c.execute("INSERT INTO teams(id,guild_id,leader_user_id,state,version,created_at) VALUES(?,?,?,'active',?,?) "
              "ON CONFLICT(id) DO UPDATE SET leader_user_id=excluded.leader_user_id,state='active',version=excluded.version",
              (team, guild, leader, version, now))
    c.execute("INSERT INTO team_members(team_id,user_id,membership_state,joined_at) VALUES(?,?,'active',?) "
              "ON CONFLICT(team_id,user_id) DO UPDATE SET membership_state='active',left_at=NULL", (team, leader, now))
    transferred = active and bool(old) and old != leader
    if transferred:
        _retire_authority(c, team, old, now)
    if changed:
        # P25: when this epoch began, in the same transaction as the change (leader event reports never reach back before it)
        c.execute('INSERT OR IGNORE INTO leader_epochs(team_id,version,leader_user_id,started_at) VALUES (?,?,?,?)',
                  (team, version, leader, utc(now)))
        _invalidate_identity_answers(c, team, now)
    return {'version': version, 'changed': changed, 'old': old, 'transferred': transferred}


def _retire_authority(c, team, old, now):
    # unsent deliveries that only the OLD leader may receive
    c.execute("""UPDATE deliveries SET processing_state='stopped',hold_reason='stale'
        WHERE team_id=? AND state<>'sent' AND artifact_id IN (
          SELECT a.id FROM artifacts a JOIN resources r ON r.id=a.id
          LEFT JOIN pending_actions p ON p.id=a.pending_action_id
          WHERE a.team_id=? AND ((a.purpose='leader_report' AND a.destination_kind='dm' AND a.destination_id=?)
            OR (r.visibility='owner_and_leader' AND a.destination_kind='dm' AND a.destination_id=?)
            OR (p.kind IN ('team_settings','announcement') AND p.required_confirmer=?)))""", (team, team, old, old, old))
    # the old leader's leader drafts: unfinished ones, and confirmed ones that were never APPLIED (an applied settings
    # version keeps its confirmed pending: that row is the proof read_settings_proof relies on)
    c.execute("""UPDATE pending_actions SET state='superseded' WHERE team_id=? AND required_confirmer=?
        AND kind IN ('team_settings','announcement') AND (state IN ('needs_clarification','awaiting_confirmation')
          OR (state='confirmed' AND (kind='announcement' OR NOT EXISTS(SELECT 1 FROM confirmation_events ce
              JOIN team_settings ts ON ts.confirmation_event_id=ce.id AND ts.team_id=ce.team_id
              WHERE ce.pending_action_id=pending_actions.id AND ce.team_id=pending_actions.team_id))))""", (team, old))
    # progress drafts (legacy AND fresh policy): none that is unfinished or confirmed-but-UNRECORDED survives a transfer, so a
    # later A->B->A can never revive an old consent. Recorded updates are history and stay.
    c.execute("""UPDATE pending_actions SET state='superseded' WHERE team_id=? AND kind='progress_share'
        AND (state IN ('needs_clarification','awaiting_confirmation')
          OR (state='confirmed' AND NOT EXISTS(SELECT 1 FROM confirmation_events ce
              JOIN progress_updates pu ON pu.confirmation_event_id=ce.id AND pu.team_id=ce.team_id
              WHERE ce.pending_action_id=pending_actions.id AND ce.team_id=pending_actions.team_id)))""", (team,))
    # answers the OLD leader received that carry sources may embed leader-gated task/progress data: they stop being model
    # context (invalidated, not deleted). Source-free answers cannot (every gated read needs sources) and stay.
    c.execute("""UPDATE artifacts SET invalidated_at=COALESCE(invalidated_at,?),invalidation_reason=COALESCE(invalidation_reason,'leader_authority_changed')
        WHERE team_id=? AND purpose='query_answer' AND destination_kind='dm' AND destination_id=?
        AND EXISTS(SELECT 1 FROM resource_sources rs WHERE rs.resource_id=artifacts.id AND rs.team_id=artifacts.team_id)""",
              (now, team, old))
    c.execute("""UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE team_id=? AND state<>'sent'
        AND artifact_id IN (SELECT id FROM artifacts WHERE team_id=? AND invalidation_reason='leader_authority_changed')""", (team, team))


def _invalidate_identity_answers(c, team, now):
    from .team_identity import BACKEND_MODEL
    c.execute("UPDATE artifacts SET invalidated_at=COALESCE(invalidated_at,?),invalidation_reason=COALESCE(invalidation_reason,'team_identity_changed') "
              "WHERE team_id=? AND purpose='query_answer' AND (model_id=? OR prompt_version LIKE '%+team-identity')",
              (now, team, BACKEND_MODEL))
    c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE team_id=? AND state<>'sent' AND artifact_id IN "
              "(SELECT id FROM artifacts WHERE team_id=? AND (model_id=? OR prompt_version LIKE '%+team-identity') AND invalidated_at IS NOT NULL)",
              (team, team, BACKEND_MODEL))
