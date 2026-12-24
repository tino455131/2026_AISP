"""P40 / TOOL12: the read-only answer to "what are our team's CURRENT settings?" for the CURRENT formal leader in a private DM.

Authority is never taken from the model or from the queueing moment. The model only names WHICH catalog fields it wants (the
structured ``settings_help(mode=current)`` choice, validated against the canonical catalog). Everything else is re-derived from the
database on every use:

* who may read: an active member who is the CURRENT formal leader (``authority.require_leader``) of the pinned leadership epoch;
* what is read: the latest HUMAN-CONFIRMED ``team_settings`` version that is effective NOW (``read_settings_proof(allow_future=True)``:
  a newer, merely scheduled version never hides it, and never replaces it). No draft, pending action, private evidence or payload
  is read, and nothing is written to settings or drafts;
* source lineage: settings confirmed through source-restricted context are listed only when the caller proved a live ACL for exactly
  those sources (they are then bound to the reply and re-checked by the transport); otherwise they are withheld, like the leader
  handover DM does.

The reply rides the existing durable DM outbox with a signed ``workflow_delivery_v1`` proof of kind ``settings_query``. At claim,
content and begin ``verify`` re-derives the recipient's membership/role, the leadership epoch, the effective version and the exact
text, so a handover or a newer effective version stops a queued/retried answer instead of sending a stale one. The answer is never
written to the DM conversation memory (no question/answer rows), so no model or retrieval path can reuse it on a follow-up.
"""
import json
import uuid

from .common import StorageError, canonical, digest, identity
from .leader_handover import _data
from .settings_glossary import ORDER
from .settings_presentation import LABELS, _value

KIND = 'settings_query'
MODEL = 'backend:settings-query'
KEYS = frozenset({'kind', 'leader', 'epoch', 'version', 'mode', 'fields', 'lineage', 'dm_channel_id', 'session', 'question_digest'})
MODES = frozenset({'values', 'withheld', 'none', 'pending', 'unverified'})
FOOTER = '這是已確認並生效的版本，不含任何草稿；這次沒有修改設定。'
SCHEDULED_NOTE = '另有已排定、尚未生效的新版本；生效前，以上仍是目前有效的設定。'
STATUS_TEXT = {
    'none': '目前團隊還沒有已確認並生效的偏好設定，所以沒有可顯示的設定值。',
    'pending': '目前已有排定但尚未生效的偏好設定，還沒有可顯示的生效版本。',
    'unverified': '團隊已有套用過的偏好，但目前無法在這裡確認並列出內容。',
}


def normalize_fields(fields):
    """Catalog order, de-duplicated; an empty selection is the whole catalog. Unknown keys fail closed."""
    if not isinstance(fields, (list, tuple)) or any(not isinstance(k, str) or k not in ORDER for k in fields):
        raise StorageError('INVALID_ARGUMENT')
    return [key for key in ORDER if key in fields] if fields else list(ORDER)


def _line(key, d, fields):
    """One value with an explicit unset / disabled / mode explanation (never an internal name).

    A note that depends on ANOTHER field is printed only when that controlling field is itself selected, so a narrow answer never
    discloses (or lets the reader derive) the value of a field that was not asked for."""
    value = d[key]
    mode = d['leader_report_mode'] if 'leader_report_mode' in fields else None
    events = (d['leader_report_events'] or []) if 'leader_report_events' in fields else None
    if key == 'followup_interval_minutes':
        quiet = 'max_followups' in fields and d['max_followups'] == 0
        if value is None:
            return '未設定（目前不追問，不需要間隔）' if quiet else '未設定'
        return _value(key, value) + ('（目前不追問，此間隔不啟用）' if quiet else '')
    if key == 'leader_report_schedule':
        if value is None:
            return '未設定（目前僅依事件通知，不需要固定彙報）' if mode == 'event' else '未設定'
        return _value(key, value) + ('（目前僅依事件通知，此排程不啟用）' if mode == 'event' else '')
    if key == 'leader_report_events':
        return _value(key, value) + ('（彙報方式目前為固定時間彙報，不依事件通知）' if mode == 'scheduled' and value else '')
    if key in ('no_response_report_after_minutes', 'contact_failed_after_minutes'):
        event = 'no_response' if key.startswith('no_response') else 'contact_failed'
        why = ('彙報方式目前為固定時間彙報' if mode == 'scheduled' else
               '未選此通知情況' if events is not None and event not in events else '')
        if value is None:
            return '未設定' + (f'（{why}，不啟用）' if why else '')
        return _value(key, value) + (f'（目前未啟用：{why}）' if why else '')
    if value is None:
        return '未設定'
    return _value(key, value)


def render_values(row, fields, scheduled):
    from .time_display import DisplayClock
    d = _data(row)
    if 'timezone' in fields:      # the zone / effective time are themselves settings facts: only when the zone was asked for
        when = DisplayClock.pinned(row['timezone']).format(row['effective_at'])
        head = f'團隊目前生效的偏好設定（版本 {row["version"]}，{when} 起生效；時間以{_value("timezone", row["timezone"])}顯示）：'
    else:
        head = f'團隊目前生效的偏好（版本 {row["version"]}）：'
    lines = [head]
    lines += [f'• {LABELS[key]}：{_line(key, d, fields)}' for key in fields]
    lines += ['', FOOTER] + ([SCHEDULED_NOTE] if scheduled else [])
    return '\n'.join(lines)


def current(c, store, team):
    """-> (row | None, lineage tuple, status, scheduled). status: 'ok' | 'none' | 'pending' | 'unverified'."""
    from .task_resolution import parse_instant, read_settings_proof
    now = parse_instant(store.now())
    proof = read_settings_proof(c, store, team, now, now=now, allow_future=True)
    if isinstance(proof, str):
        if not c.execute('SELECT 1 FROM team_settings WHERE team_id=? LIMIT 1', (team,)).fetchone():
            return None, (), 'none', False
        return None, (), 'pending' if proof == 'SETTINGS_TRANSITION_PENDING' else 'unverified', False
    row = c.execute('SELECT * FROM team_settings WHERE team_id=? AND version=?', (team, proof.version)).fetchone()
    scheduled = c.execute('SELECT 1 FROM team_settings WHERE team_id=? AND version>? LIMIT 1', (team, proof.version)).fetchone() is not None
    return row, tuple(proof.lineage_source_ids), 'ok', scheduled


def read(c, store, team, actor, fields, *, lineage_ok):
    """One consistent read inside the caller's transaction. Raises ROLE_REQUIRED unless ``actor`` is the current formal leader.
    -> {'epoch','version','mode','fields','lineage','text'}."""
    from .authority import leader_epoch, require_leader
    require_leader(c, team, actor)
    fields = normalize_fields(fields)
    epoch = leader_epoch(c, team)
    row, lineage, status, scheduled = current(c, store, team)
    if row is None:
        return {'epoch': epoch, 'version': 0, 'mode': status, 'fields': fields, 'lineage': [], 'text': STATUS_TEXT[status]}
    if lineage and not lineage_ok:
        text = (f'目前已有生效的團隊偏好（版本 {row["version"]}），但它是在特定頻道的對話中確認的，'
                '這裡無法確認你目前仍可讀取該頻道，所以不列出內容。')
        return {'epoch': epoch, 'version': row['version'], 'mode': 'withheld', 'fields': fields, 'lineage': list(lineage), 'text': text}
    return {'epoch': epoch, 'version': row['version'], 'mode': 'values', 'fields': fields, 'lineage': list(lineage),
            'text': render_values(row, fields, scheduled)}


def read_current(store, scope, fields, lineage_ok):
    """Hook-time read for the DM ingress: trusted user scope first, then the one transactional read."""
    from .tool_operations import _validate_scope
    if scope.actor_kind != 'user':
        raise StorageError('ROLE_REQUIRED')
    with store.connection() as c:
        _validate_scope(c, store, scope, write=True)
        return read(c, store, scope.team_id, scope.actor_id, fields, lineage_ok=lineage_ok)


def pin_of(info):
    return {k: info[k] for k in ('epoch', 'version', 'mode', 'fields', 'lineage')}


def queue_reply(store, c, scope, request, snapshot, pin, *, session, question_digest, did, prompt_version):
    """Inside ``prepare_dm_reply``'s write transaction: re-read, compare with the pin the hook proved, and queue the ONE private,
    owner-only delivery with its signed proof. NO conversation question/answer rows are written (never model memory)."""
    from .workflow_delivery import _binding, delivery_authority
    if (not isinstance(pin, dict) or set(pin) != {'epoch', 'version', 'mode', 'fields', 'lineage'} or pin['mode'] not in MODES
            or scope.actor_kind != 'user'):
        raise StorageError('INVALID_ARGUMENT')
    fresh = read(c, store, scope.team_id, scope.actor_id, pin['fields'], lineage_ok=pin['mode'] == 'values')
    if pin_of(fresh) != pin:
        raise StorageError('HISTORY_CHANGED')                         # leader, epoch, effective version or lineage moved on
    sources = sorted(fresh['lineage']) if fresh['mode'] == 'values' else []
    if not set(snapshot.source_ids) <= set(sources) or not set(sources) <= set(scope.source_ids):
        raise StorageError('INVALID_EVIDENCE')
    artifact = identity(scope.team_id, 'dm-artifact', scope.event_key)
    store.resource(c, artifact, scope.team_id, 'artifact', visibility='owner_only', owner=scope.actor_id, sources=sources, provenance=snapshot)
    store.insert(c, 'artifacts', id=artifact, team_id=scope.team_id, purpose='query_answer', content=fresh['text'],
                 content_digest=digest(fresh['text']), destination_kind='dm', destination_id=scope.actor_id,
                 expires_at=store.later(86400), model_id=MODEL, prompt_version=prompt_version)
    store.insert(c, 'deliveries', id=did, team_id=scope.team_id, artifact_id=artifact, state='queued', available_at=store.now(),
                 provider_nonce=uuid.uuid4().hex[:24], dedupe_key='dm-answer:' + scope.event_key, created_at=store.now(),
                 transport_kind='dm', requester_user_id=scope.actor_id)
    delivery = c.execute('SELECT * FROM deliveries WHERE id=?', (did,)).fetchone()
    fixed = {'kind': KIND, 'leader': scope.actor_id, 'epoch': fresh['epoch'], 'version': fresh['version'], 'mode': fresh['mode'],
             'fields': fresh['fields'], 'lineage': fresh['lineage'], 'dm_channel_id': request['dm_channel_id'],
             'session': session, 'question_digest': question_digest}
    store.insert(c, 'operation_requests', id=identity(did, 'authority'), team_id=scope.team_id, idempotency_key='workflow-delivery:' + did,
                 tool_name='workflow_delivery_v1', actor_kind='user', actor_id=scope.actor_id,
                 request_digest=digest({'binding': _binding(store, c, delivery), 'authority': fixed}), state='completed',
                 result_json=canonical(fixed), result_resource_id=artifact, created_at=store.now(), completed_at=store.now())
    delivery_authority(store, c, delivery)                             # prove it now: an unprovable answer is never left queued
    return {'delivery_id': did}


def verify(store, c, delivery, a, proof, fixed, sources):
    """delivery_authority for kind 'settings_query' -> 'private_chat' (source-free) | 'project' (proven, bound lineage).
    Re-derived at claim, content and begin; any mismatch raises and the outbox stops the delivery."""
    team = a['team_id']
    leader = fixed.get('leader')
    if (set(fixed) != KEYS or fixed['kind'] != KIND or fixed['mode'] not in MODES or type(fixed['epoch']) is not int
            or type(fixed['version']) is not int or not isinstance(leader, str)
            or not isinstance(fixed['fields'], list) or not isinstance(fixed['lineage'], list)
            or proof['actor_kind'] != 'user' or proof['actor_id'] != leader or delivery['job_id']
            or delivery['requester_user_id'] != leader or a['purpose'] != 'query_answer' or a['model_id'] != MODEL
            or a['destination_kind'] != 'dm' or a['destination_id'] != leader
            or a['task_id'] or a['meeting_id'] or a['pending_action_id'] or a['confirmation_event_id']):
        raise StorageError('INVALID_EVIDENCE')
    r = c.execute('SELECT visibility,private_owner_user_id FROM resources WHERE id=? AND team_id=?', (a['id'], team)).fetchone()
    if not r or r['visibility'] != 'owner_only' or r['private_owner_user_id'] != leader:
        raise StorageError('INVALID_EVIDENCE')
    row = c.execute("SELECT leader_user_id,version FROM teams WHERE id=? AND state='active'", (team,)).fetchone()
    if not row or row['leader_user_id'] != leader or row['version'] != fixed['epoch']:
        raise StorageError('STALE_JOB')                                # leadership moved on: this answer is not for this person
    fresh = read(c, store, team, leader, fixed['fields'], lineage_ok=fixed['mode'] == 'values')     # membership + role
    wanted = sorted(fixed['lineage']) if fixed['mode'] == 'values' else []
    if (fixed['fields'] != fresh['fields'] or sorted(sources) != wanted or fresh['mode'] != fixed['mode']
            or fresh['version'] != fixed['version'] or fresh['lineage'] != fixed['lineage'] or fresh['text'] != a['content']):
        raise StorageError('STALE_JOB')                                # settings changed since queueing: never send a stale answer
    return 'project' if sources else 'private_chat'
