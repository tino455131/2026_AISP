"""Task proposal preview binding + explicit-reply focus (P38-compatible, channel only, v1).

The preview is an ordinary source-bound QA reply (existing prepare_reply/outbox path) whose
text is a FIXED backend rendering of one sealed proposal revision. Right after prepare_reply
and before Node dispatches it, ``bind_proposal_preview`` seals delivery/artifact/proposal/
version/team/channel/source/requester into ``operation_requests``.

Focus is resolved ONLY from an explicit Discord reply whose referenced message is the
provider_message_id of that delivery after a real ``state='sent'`` ACK. There is no
"latest proposal" guess, no ordinary-message auto-focus, no DM focus and no reopening of
stale/dismissed/assigned proposals. Deferred seams: unique short-answer focus and private
DM proposal clarification (needs a private-sharing confirmation design).
"""
import hmac
import json

from .common import StorageError, canonical, identity
from .private_chat import private_digest
from . import task_proposals as tp

PREVIEW_TOOL = 'task_proposal_preview_v1'
PREVIEW_PREFIX = 'task-proposal-preview:'


def render_proposal_preview(revision):
    """Fixed template over one sealed revision record; owner mentions are sent with no pings."""
    after = revision['after']
    missing = revision['missing_fields']
    names = {'title': '工作', 'owner': '主責', 'due_at': '期限'}
    state = ('待補：' + '、'.join(names[m] for m in missing)) if missing else '欄位已齊，仍待組長明確指派'
    return '\n'.join([
        '【待確認任務提案 v' + str(revision['version']) + '】尚未成為正式任務，不會啟動提醒或通知。',
        '工作：' + (after['title'] or '待補'),
        '主責：' + ('<@' + after['proposed_owner_user_id'] + '>' if after['proposed_owner_user_id'] else '待補'),
        '期限：' + (after['proposed_due_at'] + '（UTC）' if after['proposed_due_at'] else '待補'),
        '狀態：' + state,
        '補充：請用 Discord「回覆」此則訊息，寫「主責：@成員」或「期限：…」。',
        '正式指派：須由組長回覆此則訊息，寫完整「指派：工作；主責：@成員；期限：…」。',
    ])


def _revision(store, c, team, proposal_id, version):
    for record in tp.load_revisions(store, c, team, proposal_id):
        if record['version'] == version:
            return record
    raise StorageError('INVALID_EVIDENCE')


def preview_text(store, team, proposal_id, version):
    with store.connection() as c:
        return render_proposal_preview(_revision(store, c, team, proposal_id, version))


def _seal(store, row_id, team, key, actor, created_at, record):
    return private_digest(store, canonical({'id': row_id, 'team_id': team, 'idempotency_key': key,
        'tool_name': PREVIEW_TOOL, 'actor_id': actor, 'created_at': created_at, 'result': record}))


def bind_proposal_preview(store, scope, *, channel_id, delivery_id, proposal_id, version):
    """Call after prepare_reply returned ``delivery_id`` and before the delivery is dispatched."""
    team, actor = scope.team_id, scope.actor_id
    key = PREVIEW_PREFIX + delivery_id
    with store.connection(write=True) as c:
        d = c.execute('SELECT * FROM deliveries WHERE id=? AND team_id=?', (delivery_id, team)).fetchone()
        if not d or d['requester_user_id'] != actor or d['transport_kind'] != 'reply':
            raise StorageError('INVALID_EVIDENCE')
        a = c.execute('SELECT * FROM artifacts WHERE id=? AND team_id=?', (d['artifact_id'], team)).fetchone()
        if (not a or a['purpose'] != 'query_answer' or a['destination_kind'] != 'channel' or a['destination_id'] != str(channel_id)
                or a['redacted_at'] or a['deleted_at'] or a['invalidated_at']):
            raise StorageError('INVALID_EVIDENCE')
        artifact_sources = set(store.source_ids(c, a['id'], team))
        proposal_sources = set(store.source_ids(c, proposal_id, team))
        if not proposal_sources or not proposal_sources <= artifact_sources or not artifact_sources <= set(scope.source_ids):
            raise StorageError('INVALID_EVIDENCE')
        revision = _revision(store, c, team, proposal_id, version)
        if a['content'] != render_proposal_preview(revision):
            raise StorageError('INVALID_EVIDENCE')
        record = {'v': 1, 'delivery_id': delivery_id, 'artifact_id': a['id'], 'content_digest': a['content_digest'],
                  'proposal_id': proposal_id, 'version': version, 'channel_id': str(channel_id), 'requester_id': actor,
                  'event_key': scope.event_key, 'source_ids': sorted(artifact_sources)}
        existing = c.execute('SELECT result_json FROM operation_requests WHERE team_id=? AND idempotency_key=?', (team, key)).fetchone()
        if existing:
            if json.loads(existing[0]) != record:
                raise StorageError('VERSION_CONFLICT')
            return record
        row_id, now = identity(team, key), store.now()
        store.insert(c, 'operation_requests', id=row_id, team_id=team, idempotency_key=key, tool_name=PREVIEW_TOOL,
                     actor_kind='user', actor_id=actor, request_digest=_seal(store, row_id, team, key, actor, now, record),
                     state='completed', result_json=canonical(record), result_resource_id=proposal_id,
                     resource_kind='task_proposal', created_at=now, completed_at=now)
        return record


def resolve_reply_focus(store, scope, *, channel_id, reply_to_message_id):
    """Return {'state': 'none'|'ambiguous'|'stale'|'restricted'|'not_allowed'|'proposal', ...}; no IDs leave
    this function unless the reply targets a valid, ACKed, sealed preview the actor may act on."""
    team, actor = scope.team_id, scope.actor_id
    reply = str(reply_to_message_id or '')
    if not reply.isascii() or not reply.isdecimal():
        return {'state': 'none'}
    with store.connection() as c:
        matches = c.execute("""SELECT * FROM deliveries WHERE team_id=? AND provider_message_id=?""", (team, reply)).fetchall()
        if len(matches) > 1:
            return {'state': 'ambiguous'}  # never pick one; caller blocks every task write
        d = matches[0] if matches else None
        if not d or d['state'] != 'sent' or not d['sent_at']:
            return {'state': 'none'}
        row = c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name=?',
                        (team, PREVIEW_PREFIX + d['id'], PREVIEW_TOOL)).fetchone()
        if not row:
            return {'state': 'none'}
        try:
            record = json.loads(row['result_json'])
            expected = _seal(store, row['id'], team, row['idempotency_key'], row['actor_id'], row['created_at'], record)
            ok = hmac.compare_digest(str(row['request_digest']), expected) and row['id'] == identity(team, row['idempotency_key'])
        except (ValueError, TypeError):
            ok = False
        if not ok:
            raise StorageError('INVALID_EVIDENCE')
        a = c.execute('SELECT * FROM artifacts WHERE id=? AND team_id=?', (d['artifact_id'], team)).fetchone()
        if (not a or record['delivery_id'] != d['id'] or record['artifact_id'] != a['id']
                or record['content_digest'] != a['content_digest'] or a['destination_id'] != record['channel_id']
                or d['requester_user_id'] != record['requester_id'] or a['redacted_at'] or a['deleted_at'] or a['invalidated_at']):
            raise StorageError('INVALID_EVIDENCE')
        if record['channel_id'] != str(channel_id):
            return {'state': 'restricted'}
        pid = record['proposal_id']
        p = c.execute('SELECT * FROM task_proposals WHERE id=? AND team_id=?', (pid, team)).fetchone()
        if not p or p['state'] not in tp.OPEN_STATES or p['version'] != record['version']:
            return {'state': 'stale'}
        sources = set(store.source_ids(c, pid, team))
        if (not sources <= set(scope.source_ids) or not set(store.source_ids(c, a['id'], team)) <= set(scope.source_ids)
                or set(record['source_ids']) != set(store.source_ids(c, a['id'], team))):
            return {'state': 'restricted'}
        if a['content'] != render_proposal_preview(_revision(store, c, team, pid, record['version'])):
            raise StorageError('INVALID_EVIDENCE')
        leader = c.execute("SELECT leader_user_id FROM teams WHERE id=? AND state='active'", (team,)).fetchone()
        is_leader = bool(leader and leader[0] == actor)
        if not is_leader and actor not in (p['proposed_by'], record['requester_id']):
            return {'state': 'not_allowed'}
        return {'state': 'proposal', 'proposal_id': pid, 'version': record['version'], 'is_leader': is_leader,
                'preview_delivery_id': d['id']}
