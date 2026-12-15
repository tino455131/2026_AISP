"""P38-C settings-draft lifecycle, derived from existing metadata (no schema change).

Authority and retention are separate:
* Confirmation authority still ends exactly at ``pending_actions.expires_at``; old
  previews/buttons stay dead and expiry is never extended or reversed.
* The structured, schema-limited ``team_settings`` payload of an *unfinished* draft stays
  readable after that deadline only while the draft remains eligible (same owner who is
  still the active leader in the same leader epoch, same formal base, live sources with
  unchanged history, a delivered preview, not rejected/superseded/input-invalidated).
  There is no extra timer: once eligibility ends the existing cleanup redacts it.
  Raw text, private excerpts, candidate ledgers and other pending kinds are unaffected.

Lifecycle states are computed, never stored: live, expired (resumable), expired_stale,
expired_unavailable (structured content already cleared, e.g. pre-P38-C drafts),
rejected (= cancelled) and superseded. Only a new trusted user event may create a new
draft from a resumable one; nothing here reads draft values.
"""
import json

from .common import StorageError, digest

LIVE = ('needs_clarification', 'awaiting_confirmation')
RESUME_MARKER = 'expired_v1'
RESUME_TOOL_KEY = 'settings-resume:'

_DELIVERED_PREVIEW = """EXISTS(SELECT 1 FROM operation_requests w
    JOIN deliveries d ON d.team_id=w.team_id AND w.idempotency_key='workflow-delivery:'||d.id
    JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id
    WHERE w.team_id=pending_actions.team_id AND w.tool_name='workflow_delivery_v1' AND w.state='completed'
    AND json_extract(w.result_json,'$.pending_action_id')=pending_actions.id
    AND d.state='sent' AND a.purpose='confirmation_preview' AND a.destination_kind='dm'
    AND a.destination_id=pending_actions.required_confirmer AND a.deleted_at IS NULL
    AND a.invalidated_at IS NULL AND a.superseded_at IS NULL AND a.redacted_at IS NULL)"""

# Eligibility predicate over the bare table name ``pending_actions`` (shared by cleanup
# and the lifecycle reader so both always agree).
RETAINED_SQL = """(pending_actions.kind='team_settings' AND pending_actions.state IN ('needs_clarification','awaiting_confirmation')
  AND EXISTS(SELECT 1 FROM teams t JOIN team_members tm ON tm.team_id=t.id AND tm.user_id=t.leader_user_id
      JOIN operation_requests op ON op.team_id=t.id
      WHERE t.id=pending_actions.team_id AND t.state='active' AND t.leader_user_id=pending_actions.required_confirmer
      AND tm.membership_state='active' AND op.tool_name='settings_draft_v1' AND op.state='completed'
      AND op.actor_id=pending_actions.required_confirmer AND op.result_resource_id=pending_actions.id
      AND json_extract(op.result_json,'$.reused') IS NULL
      AND json_extract(op.result_json,'$.inputs.dm_channel_id') IS NOT NULL
      AND json_extract(op.result_json,'$.inputs.leader_epoch')=t.version)
  AND pending_actions.base_version=(SELECT COALESCE(MAX(ts.version),0) FROM team_settings ts WHERE ts.team_id=pending_actions.team_id)
  AND NOT EXISTS(SELECT 1 FROM resource_sources rs JOIN sources s ON s.id=rs.source_id AND s.team_id=rs.team_id
      WHERE rs.resource_id=pending_actions.id AND rs.team_id=pending_actions.team_id AND s.availability<>'present')
  AND NOT EXISTS(SELECT 1 FROM operation_requests w2 JOIN json_each(w2.result_json,'$.source_versions') j
      JOIN sources s ON s.id=json_extract(j.value,'$[0]') AND s.team_id=w2.team_id
      WHERE w2.team_id=pending_actions.team_id AND w2.tool_name='workflow_delivery_v1'
      AND json_extract(w2.result_json,'$.pending_action_id')=pending_actions.id
      AND s.history_version IS NOT json_extract(j.value,'$[1]'))
  AND """ + _DELIVERED_PREVIEW + ')'
# Metadata only: never reads pending payload values or preview text. Every preview's
# pinned source_versions equal the payload's for the pending sources (the queue enforces
# it), so a history change is detected from the delivery proofs alone; the resume
# transaction re-checks the payload's own versions after live authorization.


def leader_epoch(c, team):
    row = c.execute('SELECT version FROM teams WHERE id=?', (team,)).fetchone()
    return row[0] if row else None


def creating_operation(c, team, owner, pending_id):
    """The non-reused settings_draft_v1 record that created this pending, or None."""
    rows = c.execute("""SELECT result_json,request_digest FROM operation_requests WHERE team_id=? AND actor_id=?
        AND tool_name='settings_draft_v1' AND result_resource_id=? AND state='completed' ORDER BY created_at,rowid""",
        (team, owner, pending_id)).fetchall()
    for row in rows:
        value = json.loads(row['result_json'])
        if digest(value) != row['request_digest']:
            raise StorageError('INVALID_EVIDENCE')
        if not value.get('reused'):
            return value
    return None


def classify_expired(c, team, owner, pending_id):
    """'resumable' | 'stale' | 'unavailable' for an expired live-state draft (metadata only)."""
    # redacted_at mirrors payload presence (schema CHECK), so the payload column is not read.
    row = c.execute(f"SELECT redacted_at IS NULL AS present,{RETAINED_SQL} AS eligible FROM pending_actions WHERE id=? AND team_id=?",
                    (pending_id, team)).fetchone()
    if not row or not row['present']:
        return 'unavailable'
    if row['eligible']:
        return 'resumable'
    op = creating_operation(c, team, owner, pending_id)
    if not op or op['inputs'].get('leader_epoch') is None or op['inputs'].get('dm_channel_id') is None:
        return 'unavailable'  # legacy drafts carry no trusted leader epoch
    return 'stale'


def _previews(c, team, owner, pending_id):
    return c.execute("""SELECT d.id AS delivery_id,d.provider_message_id,d.sent_at,a.id AS artifact_id,w.result_json
        FROM operation_requests w JOIN deliveries d ON d.team_id=w.team_id AND w.idempotency_key='workflow-delivery:'||d.id
        JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id
        WHERE w.team_id=? AND w.tool_name='workflow_delivery_v1' AND w.state='completed' AND w.actor_id=?
        AND json_extract(w.result_json,'$.pending_action_id')=? AND d.state='sent'
        AND a.purpose='confirmation_preview' AND a.destination_kind='dm' AND a.destination_id=?
        AND a.deleted_at IS NULL AND a.invalidated_at IS NULL AND a.superseded_at IS NULL AND a.redacted_at IS NULL
        ORDER BY d.sent_at DESC,d.rowid DESC""", (team, owner, pending_id, owner)).fetchall()


def _fields(fixed):
    return list(fixed.get('clarification_fields', [])) if fixed.get('preview_format') in (2, 3) else []


def _latest_draft(c, team, owner):
    row = c.execute("""SELECT result_resource_id FROM operation_requests WHERE team_id=? AND actor_id=?
        AND tool_name='settings_draft_v1' AND state='completed' AND json_extract(result_json,'$.reused') IS NULL
        ORDER BY created_at DESC,rowid DESC LIMIT 1""", (team, owner)).fetchone()
    return row[0] if row else None


def expired_candidates(store, c, team, owner, dm):
    """Expired, unfinished drafts of this owner/DM with a really delivered preview."""
    from .conversation_focus import _belongs_to_dm
    leader = c.execute('SELECT leader_user_id,state FROM teams WHERE id=?', (team,)).fetchone()
    if not leader or leader['leader_user_id'] != owner or leader['state'] != 'active':
        return []
    rows = c.execute("""SELECT p.id,p.version FROM pending_actions p JOIN resources r ON r.id=p.id AND r.team_id=p.team_id
        WHERE p.team_id=? AND p.required_confirmer=? AND p.kind='team_settings'
        AND p.state IN ('needs_clarification','awaiting_confirmation') AND p.expires_at<=?
        AND r.visibility='owner_only' AND r.private_owner_user_id=?""", (team, owner, store.now(), owner)).fetchall()
    found = []
    for p in rows:
        if not _belongs_to_dm(c, team, owner, dm, p['id']):
            continue
        previews = _previews(c, team, owner, p['id'])
        if not previews:
            continue
        preview = previews[0]
        fixed = json.loads(preview['result_json'])
        restricted = bool(store.source_ids(c, p['id'], team) or store.source_ids(c, preview['artifact_id'], team))
        found.append({'pending_id': p['id'], 'pending_version': p['version'], 'message_id': preview['provider_message_id'],
                      'status': classify_expired(c, team, owner, p['id']), 'restricted': restricted, 'fields': _fields(fixed)})
    return found


def expired_focus(store, c, team, owner, dm):
    """Focus for a DM without a live candidate; never selects by latest/first among resumables."""
    found = expired_candidates(store, c, team, owner, dm)
    resumable = [item for item in found if item['status'] == 'resumable']
    if len(resumable) > 1 or (resumable and resumable[0]['restricted']):
        return {'state': 'selection_required'}
    if resumable:
        item = resumable[0]
        return {'state': 'expired', 'expired_pending_id': item['pending_id'], 'expired_pending_version': item['pending_version'],
                'expired_message_id': item['message_id'], 'expired_fields': item['fields']}
    latest = _latest_draft(c, team, owner)
    for item in found:
        if item['pending_id'] == latest:
            return {'state': 'expired_' + item['status'], 'expired_fields': item['fields']}
    return None


def has_resumable(store, c, team, owner, dm):
    return any(item['status'] == 'resumable' for item in expired_candidates(store, c, team, owner, dm))


def expired_reply_selection(store, c, team, owner, dm, message_id):
    """Explicit reply to a preview of an *expired* unfinished draft.

    Returns None when the preview is not such a draft (the existing live path then
    decides, e.g. superseded/old previews stay SETTINGS_DRAFT_STALE). Expiry is
    tolerated for selection only; every other preview proof must still hold.
    """
    rows = c.execute(f"""SELECT {','.join('d.' + k for k in _DELIVERY_KEYS)},{','.join('a.' + k + ' AS a_' + k for k in _ARTIFACT_KEYS)},
        a.deleted_at AS a_deleted,a.invalidated_at AS a_invalidated,a.redacted_at AS a_redacted,a.superseded_at AS a_superseded
        FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id
        WHERE d.team_id=? AND d.provider_message_id=? AND d.state='sent' AND a.destination_kind='dm'
        AND a.destination_id=? AND a.purpose='confirmation_preview'""", (team, str(message_id), owner)).fetchall()
    if len(rows) != 1:
        return None
    d = rows[0]
    proof = c.execute("""SELECT actor_id,request_digest,result_json FROM operation_requests WHERE team_id=? AND idempotency_key=?
        AND tool_name='workflow_delivery_v1' AND state='completed'""", (team, 'workflow-delivery:' + d['id'])).fetchone()
    if not proof or not proof['result_json']:
        return None
    fixed = json.loads(proof['result_json'])
    p = c.execute("""SELECT id,version,state,expires_at,required_confirmer FROM pending_actions
        WHERE id=? AND team_id=? AND kind='team_settings'""", (fixed.get('pending_action_id'), team)).fetchone()
    if not p or p['state'] not in LIVE or p['expires_at'] > store.now():
        return None
    from .conversation_focus import _belongs_to_dm
    r = c.execute('SELECT visibility,private_owner_user_id FROM resources WHERE id=? AND team_id=?', (d['a_id'], team)).fetchone()
    if (p['required_confirmer'] != owner or fixed.get('kind') != 'control' or proof['actor_id'] != owner
            or d['a_deleted'] or d['a_invalidated'] or d['a_redacted'] or d['a_superseded']
            or not r or r['visibility'] != 'owner_only' or r['private_owner_user_id'] != owner
            or proof['request_digest'] != digest({'binding': _metadata_binding(store, c, d, r), 'authority': fixed})
            or not _belongs_to_dm(c, team, owner, dm, p['id'])):
        raise StorageError('SETTINGS_DRAFT_STALE')
    versions = [[row['id'], row['history_version']] for row in c.execute("""SELECT s.id,s.history_version,s.availability FROM sources s
        JOIN resource_sources rs ON rs.source_id=s.id AND rs.team_id=s.team_id WHERE rs.resource_id=? AND s.team_id=? ORDER BY s.id""",
        (d['a_id'], team)) if row['availability'] == 'present']
    if versions != fixed.get('source_versions', []):
        raise StorageError('SETTINGS_DRAFT_STALE')
    return {'pending_id': p['id'], 'pending_version': p['version'], 'reply_to_message_id': str(message_id),
            'artifact_id': d['a_id'], 'status': classify_expired(c, team, owner, p['id']), 'fields': _fields(fixed)}


_DELIVERY_KEYS = ('id', 'team_id', 'artifact_id', 'job_id', 'requester_user_id', 'transport_kind', 'dedupe_key')
_ARTIFACT_KEYS = ('id', 'team_id', 'purpose', 'content_digest', 'destination_kind', 'destination_id',
                  'pending_action_id', 'confirmation_event_id', 'meeting_id', 'expires_at')


def _metadata_binding(store, c, d, r):
    """Same value as workflow_delivery._binding, built without reading artifact text.

    The binding pins content_digest, so the proof check needs no preview content
    before live authorization; the text itself is verified only inside the
    authorized resume transaction (verify_preview_content)."""
    return {'artifact': {k: d['a_' + k] for k in _ARTIFACT_KEYS},
            'visibility': r['visibility'], 'owner': r['private_owner_user_id'],
            'sources': store.source_ids(c, d['a_id'], d['a_team_id']),
            'delivery': {k: d[k] for k in ('id', 'job_id', 'requester_user_id', 'transport_kind', 'dedupe_key')}}


def verify_preview_content(c, team, artifact_id):
    """Post-authorization full-text proof for the selected preview."""
    row = c.execute('SELECT content,content_digest FROM artifacts WHERE id=? AND team_id=?', (artifact_id, team)).fetchone()
    if not row or row['content'] is None or digest(row['content']) != row['content_digest']:
        raise StorageError('SETTINGS_DRAFT_STALE')


def lineage_sources(store, c, team, selection):
    """All lineage the resumed draft must keep: parent pending plus the selected preview."""
    sources = set(store.source_ids(c, selection['pending_id'], team))
    if selection.get('artifact_id'):
        sources |= set(store.source_ids(c, selection['artifact_id'], team))
    return sorted(sources)


def resume_record(c, team, owner, event_key):
    """Same-event crash replay: the already committed resume for this exact event."""
    row = c.execute("""SELECT result_json,request_digest,actor_id FROM operation_requests WHERE team_id=? AND idempotency_key=?
        AND tool_name='settings_draft_v1' AND state='completed'""", (team, RESUME_TOOL_KEY + event_key)).fetchone()
    if not row:
        return None
    value = json.loads(row['result_json'])
    if row['actor_id'] != owner or digest(value) != row['request_digest'] or value['inputs'].get('resume') != RESUME_MARKER:
        raise StorageError('INVALID_EVIDENCE')
    return value
