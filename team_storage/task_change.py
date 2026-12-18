"""P53: leader-reviewed change of an EXISTING task (channel only; stage -> delivered preview -> one signed decision).

A model (or later P28-C) may only STAGE a change; nothing is written to the task until the current leader presses the
approve button on the bot's own delivered preview. Everything here is structure, trusted ids and exact values:

* ``stage_change``   - one HMAC-sealed, immutable, expiring ``operation_requests`` row (tool ``task_change_stage_v1``) binding
  proposer, task id + version, action + exact values, leader id + leadership epoch, the sources (and their history versions) and
  the proposer's captured command evidence. Idempotent per trusted event. Never touches the task.
* ``bind_in_transaction`` - the trusted ``prepare_reply(bind=...)`` callback: seals delivery/artifact/channel to the stage
  (``task_change_preview_v1``) in the SAME transaction that inserts the reply (so the outbox can never claim an unbound
  preview; a refusal rolls the whole reply back), checking the artifact text is exactly the fixed rendering of the record.
* ``inspect_change`` / ``act_change`` - the button: the preview must be a really SENT bot message whose Discord id equals the
  clicked message, in the same channel; the clicker must be the leader of the SAME epoch; fresh Discord authorization over
  EXACTLY the sealed sources is supplied by the transport. ONE terminal ``task_change_decision_v1`` row per proposal
  (unique key) is written in the SAME transaction as the shared TOOL06 core (``task_ops.apply_checked_change``: CAS, owner
  clearance, invalidations). Reject / expiry / stale write only the decision; any tamper or mismatch fails closed.
  Disclosure: the current same-epoch leader is verified FIRST; only the first authorized click gets the task facts, a repeat
  or a pre-grant look gets the outcome only, anyone else nothing.
Nothing here reads message wording: the only text parsing is the exact ``<@id>`` mention check TOOL06 already makes."""
import hmac
import json
import re

from . import task_ops as ops
from .authority import current_leader, leader_epoch
from .common import StorageError, canonical, identity
from .evidence import ProjectSnapshot, validate_current_ref, validate_snapshot
from .membership import require_member
from .private_chat import private_digest
from .time_display import DisplayClock, clock_for

STAGE_TOOL, PREVIEW_TOOL, DECISION_TOOL = 'task_change_stage_v1', 'task_change_preview_v1', 'task_change_decision_v1'
STAGE_PREFIX, PREVIEW_PREFIX, DECISION_PREFIX = 'task-change-stage:', 'task-change-preview:', 'task-change-decision:'
TTL_SECONDS = 6 * 3600
ACTIONS = ('reassign', 'change_deadline', 'cancel', 'reopen')
STATES = ('applied', 'rejected', 'expired', 'stale')
DECISIONS = ('yes', 'no')
ACTION_TEXT = {'reassign': '改派', 'change_deadline': '調整截止時間', 'cancel': '取消任務', 'reopen': '重新開啟'}
STATUS_TEXT = {'in_progress': '進行中', 'blocked': '受阻', 'completed': '已完成', 'cancelled': '已取消'}
_ID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')


# ------------------------------------------------------------------------------------------------ sealing / rendering

def _seal(store, row_id, team, key, tool, actor, created_at, record):
    return private_digest(store, canonical({'id': row_id, 'team_id': team, 'idempotency_key': key, 'tool_name': tool,
                                            'actor_id': actor, 'created_at': created_at, 'result': record}))


def _put(store, c, team, key, tool, actor, record, resource_id):
    row_id, now = identity(team, key), store.now()
    store.insert(c, 'operation_requests', id=row_id, team_id=team, idempotency_key=key, tool_name=tool, actor_kind='user', actor_id=actor,
                 request_digest=_seal(store, row_id, team, key, tool, actor, now, record), state='completed', result_json=canonical(record),
                 result_resource_id=resource_id, resource_kind='task_change', created_at=now, completed_at=now)


def _get(store, c, team, key, tool):
    """-> (row, record) of a sealed row, None when absent; a bad seal / id / shape is INVALID_EVIDENCE (tampered)."""
    row = c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name=?', (team, key, tool)).fetchone()
    if row is None:
        return None
    try:
        record = json.loads(row['result_json'])
        ok = (isinstance(record, dict) and row['id'] == identity(team, key) and row['state'] == 'completed'
              and hmac.compare_digest(str(row['request_digest']), _seal(store, row['id'], team, key, tool, row['actor_id'], row['created_at'], record)))
    except (ValueError, TypeError):
        ok = False
    if not ok:
        raise StorageError('INVALID_EVIDENCE')
    return row, record


def _inert(text):
    """A stored title as one inert line: whitespace collapsed, bounded, markdown escaped, every mention form broken."""
    text = ' '.join(str(text or '').split())[:200]
    for ch in '\\*_~`|':
        text = text.replace(ch, '\\' + ch)
    return text.replace('@', '@​').replace('<', '<​')


def _who(owner):
    owner = str(owner or '')
    return f'<@{owner}>' if owner.isascii() and owner.isdecimal() else '（未指定）'


def _facts(clock, values):
    return (f'負責人 {_who(values["owner"])}；狀態 {STATUS_TEXT.get(values["status"], values["status"])}；'
            f'截止時間 {clock.format(values["due_at"])}')


def render_preview(record, clock):
    """The ONE fixed traditional-Chinese rendering of a sealed stage record (facts only; owner mentions never ping; P51 times)."""
    return '\n'.join([
        '【待組長確認的任務變更】尚未修改任務；現任組長按「核准變更」才會生效，按「拒絕」則維持原樣。',
        f'任務：「{_inert(record["title"])}」',
        f'提案人：<@{record["proposer_id"]}>；提議：{ACTION_TEXT[record["action"]]}',
        f'目前：{_facts(clock, record["old"])}',
        f'變更後：{_facts(clock, record["new"])}',
        f'有效至：{clock.format(record["expires_at"])}',
    ])


def _decision_text(stage, decision, clock):
    state = decision['state']
    if state == 'rejected':
        return '已拒絕這項變更提案；任務維持原樣，沒有任何修改。'
    if state == 'expired':
        return '這項變更提案已過期；任務沒有修改。如仍需要，請重新提出。'
    if state == 'stale':
        return '任務、來源或提案資料已有變動，這項提案已失效；任務沒有修改。請重新提出。'
    done = decision['result']
    text = (f'已核准並套用：任務「{_inert(stage["title"])}」{ACTION_TEXT[stage["action"]]}。\n'
            f'{_facts(clock, done)}。')
    if done.get('paused'):
        text += '\n這項任務目前暫停：需要組長確認後才會恢復，暫時不會通知負責人或發出提醒。'
    return text


def _clock(stage):
    return DisplayClock.pinned(stage.get('display_zone'))


# ------------------------------------------------------------------------------------------------ stage

def _task_values(task):
    return {'owner': str(task['owner_user_id'] or ''), 'status': task['status'], 'due_at': task['due_at']}


def stage_change(store, scope, *, task_id, expected_version, action, evidence_id, provenance, allowed_source_ids,
                 owner_user_id=None, due_at=None):
    """Seal ONE change proposal for the current leader to decide (TRUSTED caller: the task ref, evidence and live grant are
    already verified by the service; this re-proves them in one transaction). The proposer is the current leader or the
    OWNER of the task (nobody else can even learn it exists); the exact change is validated NOW with the same admissibility
    rules as the direct command (``task_ops.change_values``). One proposal per trusted event: the same event with the same
    values returns the same record, with other values VERSION_CONFLICT. -> the sealed record. Never writes the task."""
    if type(expected_version) is not int or expected_version < 1 or action not in ACTIONS:
        raise StorageError('INVALID_ARGUMENT')
    mid = ops._message_id(scope)
    team, actor = scope.team_id, scope.actor_id
    zone = clock_for(store, scope).zone                              # display only; sealed so the text is reproducible
    proposal_id = identity(team, 'task-change', scope.event_key)
    with store.connection(write=True) as c:
        require_member(c, team, actor)
        leader = current_leader(c, team)
        if leader is None:
            raise StorageError('ROLE_REQUIRED')
        task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (task_id, team)).fetchone()
        if not task or (leader != actor and task['owner_user_id'] != actor):
            raise StorageError('NOT_FOUND')                          # no existence leak to someone who may not act on it
        sources = store.source_ids(c, task_id, team)
        if not sources or not set(sources) <= set(scope.source_ids):
            raise StorageError('ACCESS_DENIED_USER')
        wanted = ops._semantic(action, owner_user_id, due_at)
        prior = _get(store, c, team, STAGE_PREFIX + proposal_id, STAGE_TOOL)
        if prior is not None:
            record = prior[1]
            same = (record['task_id'] == task_id and record['proposer_id'] == actor and record['action'] == action
                    and all(record['new'].get(k) == v for k, v in {'owner': wanted.get('owner_user_id'), 'due_at': wanted.get('due_at')}.items()
                            if v is not None))
            if not same:
                raise StorageError('VERSION_CONFLICT')               # one proposal per event: other values never replay
            if not set(record['source_ids']) <= set(allowed_source_ids):
                raise StorageError('ACCESS_DENIED_USER')
            return record
        if not isinstance(provenance, ProjectSnapshot) or evidence_id not in provenance.captured_ids:
            raise StorageError('INVALID_EVIDENCE')
        validate_current_ref(c, team, evidence_id, actor)           # an edited / deleted / foreign command is no evidence
        ref = c.execute('SELECT source_id,message_id,author_id,evidence_excerpt FROM source_refs WHERE id=? AND team_id=?',
                        (evidence_id, team)).fetchone()
        if (ref['message_id'] != mid or ref['author_id'] != actor or ref['source_id'] not in scope.source_ids
                or not ref['evidence_excerpt'] or len(ref['evidence_excerpt']) >= 2000 or ref['source_id'] not in dict(provenance.source_versions)):
            raise StorageError('INVALID_EVIDENCE')
        union = set(sources) | set(provenance.source_ids) | {ref['source_id']}
        if not union <= set(scope.source_ids) or not union <= set(allowed_source_ids):
            raise StorageError('ACCESS_DENIED_USER')
        if task['version'] != expected_version:
            raise StorageError('VERSION_CONFLICT')
        changes = ops.change_values(store, task, action, owner_user_id, due_at)
        if action == 'reassign':
            owner = changes['owner_user_id']
            if owner not in set(ops.MENTION.findall(ref['evidence_excerpt'])):
                raise StorageError('INVALID_EVIDENCE')               # the new owner id must be in the proposer's own command
            if not c.execute("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND membership_state='active'", (team, owner)).fetchone():
                raise StorageError('INVALID_ARGUMENT')
        validate_snapshot(c, team, provenance)                       # every observed source still at the observed version
        versions = {s: c.execute('SELECT history_version FROM sources WHERE id=? AND team_id=?', (s, team)).fetchone()[0] for s in sorted(union)}
        channel = c.execute('SELECT channel_id FROM sources WHERE id=? AND team_id=?', (ref['source_id'], team)).fetchone()
        old, new = _task_values(task), _task_values(task)
        new.update({'owner': changes.get('owner_user_id', old['owner']), 'status': changes.get('status', old['status']),
                    'due_at': changes.get('due_at', old['due_at'])})
        expansion = union - set(sources)
        now = store.now()
        record = {'v': 1, 'proposal_id': proposal_id, 'team_id': team, 'proposer_id': actor, 'leader_id': leader,
                  'epoch': leader_epoch(c, team), 'channel_id': str(channel[0]), 'event_key': scope.event_key, 'evidence_id': evidence_id,
                  'task_id': task_id, 'task_version': task['version'], 'title': task['title'], 'action': action,
                  'old': old, 'new': new, 'source_ids': sorted(union), 'task_source_ids': sorted(sources), 'source_versions': versions,
                  'owner_check': changes.get('owner_user_id') or (task['owner_user_id'] if expansion else None),
                  'created_at': now, 'expires_at': store.later(TTL_SECONDS), 'display_zone': zone}
        _put(store, c, team, STAGE_PREFIX + proposal_id, STAGE_TOOL, actor, record, task_id)
        return record


def preview_text(record):
    return render_preview(record, _clock(record))


# ------------------------------------------------------------------------------------------------ preview binding

def bind_in_transaction(store, c, scope, *, channel_id, delivery_id, proposal_id):
    """Seal the just-inserted reply delivery to the stage INSIDE the transaction that inserts it (``prepare_reply(bind=...)``,
    a trusted callback, never request input): the delivery becomes claimable only together with its preview seal, and a refusal
    here rolls the whole reply back (no dead preview can ever be sent). The artifact must be the proposer's own same-channel
    reply whose text is EXACTLY the rendering of the sealed stage; one preview per proposal (an equal replay is a no-op)."""
    team, actor = scope.team_id, scope.actor_id
    got = _get(store, c, team, STAGE_PREFIX + proposal_id, STAGE_TOOL)
    d = c.execute('SELECT * FROM deliveries WHERE id=? AND team_id=?', (delivery_id, team)).fetchone()
    if got is None or not d or d['requester_user_id'] != actor or d['transport_kind'] != 'reply' or got[1]['proposer_id'] != actor:
        raise StorageError('INVALID_EVIDENCE')
    stage = got[1]
    a = c.execute('SELECT * FROM artifacts WHERE id=? AND team_id=?', (d['artifact_id'], team)).fetchone()
    if (not a or a['purpose'] != 'query_answer' or a['destination_kind'] != 'channel' or a['destination_id'] != str(channel_id)
            or stage['channel_id'] != str(channel_id) or a['redacted_at'] or a['deleted_at'] or a['invalidated_at']):
        raise StorageError('INVALID_EVIDENCE')
    artifact_sources = set(store.source_ids(c, a['id'], team))
    if not set(stage['source_ids']) <= artifact_sources or not artifact_sources <= set(scope.source_ids):
        raise StorageError('INVALID_EVIDENCE')
    if a['content'] != preview_text(stage):
        raise StorageError('INVALID_EVIDENCE')
    record = {'v': 1, 'delivery_id': delivery_id, 'artifact_id': a['id'], 'content_digest': a['content_digest'],
              'proposal_id': proposal_id, 'channel_id': str(channel_id), 'requester_id': actor, 'source_ids': sorted(artifact_sources),
              'event_key': scope.event_key}
    existing = _get(store, c, team, PREVIEW_PREFIX + proposal_id, PREVIEW_TOOL)
    if existing is not None:
        if existing[1] != record:
            raise StorageError('VERSION_CONFLICT')
        return record
    _put(store, c, team, PREVIEW_PREFIX + proposal_id, PREVIEW_TOOL, actor, record, stage['task_id'])
    return record


def change_controls(store, delivery_id, token):
    """Outbox ``content`` hook: the button data for the delivery being sent, or None. Only a leased delivery whose sealed preview
    is intact, undecided and unexpired gets buttons; anything else is sent as plain text (no authority is ever implied)."""
    with store.connection() as c:
        row = c.execute('SELECT team_id FROM deliveries WHERE id=? AND lease_token=?', (delivery_id, token)).fetchone()
        if not row:
            return None
        found = c.execute("SELECT idempotency_key FROM operation_requests WHERE team_id=? AND tool_name=? AND json_extract(result_json,'$.delivery_id')=?",
                          (row['team_id'], PREVIEW_TOOL, delivery_id)).fetchone()
        if not found or not found[0].startswith(PREVIEW_PREFIX):
            return None
        team, proposal_id = row['team_id'], found[0][len(PREVIEW_PREFIX):]
        prev = _get(store, c, team, found[0], PREVIEW_TOOL)
        stage = _get(store, c, team, STAGE_PREFIX + proposal_id, STAGE_TOOL)
        if prev is None or stage is None or prev[1]['delivery_id'] != delivery_id:
            raise StorageError('INVALID_EVIDENCE')
        if _get(store, c, team, DECISION_PREFIX + proposal_id, DECISION_TOOL) is not None or store.now() > stage[1]['expires_at']:
            return None
    store.delivery_content(delivery_id, token)                       # the lease/token is validated like every other control
    return {'kind': 'task_change', 'proposal_id': proposal_id, 'can_confirm': True, 'artifact_id': prev[1]['artifact_id']}


# ------------------------------------------------------------------------------------------------ the button

def _verified(store, c, team, proposal_id, message_id, channel_id):
    """-> (stage, preview_row, preview) of a proposal whose delivered preview is exactly the clicked, ACKed bot message."""
    if not isinstance(proposal_id, str) or not _ID.fullmatch(proposal_id) or not str(message_id).isascii() or not str(message_id).isdecimal():
        raise StorageError('INVALID_EVIDENCE')
    stage_got = _get(store, c, team, STAGE_PREFIX + proposal_id, STAGE_TOOL)
    prev_got = _get(store, c, team, PREVIEW_PREFIX + proposal_id, PREVIEW_TOOL)
    if stage_got is None or prev_got is None:
        raise StorageError('INVALID_EVIDENCE')
    stage, (prev_row, prev) = stage_got[1], prev_got
    if (stage['proposal_id'] != proposal_id or prev['proposal_id'] != proposal_id or stage['team_id'] != team
            or prev['channel_id'] != str(channel_id) or stage['channel_id'] != str(channel_id)):
        raise StorageError('INVALID_EVIDENCE')
    d = c.execute('SELECT * FROM deliveries WHERE id=? AND team_id=?', (prev['delivery_id'], team)).fetchone()
    if (not d or d['state'] != 'sent' or not d['sent_at'] or d['provider_message_id'] != str(message_id)
            or d['requester_user_id'] != prev['requester_id'] or prev['requester_id'] != stage['proposer_id']):
        raise StorageError('INVALID_EVIDENCE')
    a = c.execute('SELECT * FROM artifacts WHERE id=? AND team_id=?', (d['artifact_id'], team)).fetchone()
    if (not a or a['id'] != prev['artifact_id'] or a['content_digest'] != prev['content_digest'] or a['destination_id'] != prev['channel_id']
            or a['redacted_at'] or a['deleted_at'] or a['invalidated_at'] or a['content'] != preview_text(stage)
            or set(store.source_ids(c, a['id'], team)) != set(prev['source_ids'])):
        raise StorageError('INVALID_EVIDENCE')
    return stage, prev_row, prev


ROLE_TEXT = {'not_leader': '只有提出時的現任組長可以決定這項變更。',
             'stale_leader': '組長已變更，這項提案已失效；任務沒有修改。請重新提出。'}
RECEIPT_TEXT = {'applied': '這項變更提案已經核准並處理完成；沒有重複套用。', 'rejected': '這項變更提案已被拒絕；任務沒有修改。',
                'expired': '這項變更提案已過期；任務沒有修改。', 'stale': '這項變更提案已失效；任務沒有修改。'}


def _role(c, team, stage, actor):
    """'ok' only for the CURRENT leader of the SAME leadership epoch the proposal was sealed in; else 'not_leader' |
    'stale_leader'. Checked before anything about the proposal or its decision is disclosed."""
    leader = current_leader(c, team)
    if leader is None or leader != stage['leader_id'] or leader_epoch(c, team) != stage['epoch']:
        return 'stale_leader'
    return 'ok' if actor == leader else 'not_leader'


def _receipt(record):
    """What a REPEAT click (or a pre-grant look) learns about a recorded decision: its outcome only, no task facts."""
    return {'state': record['state'], 'message': RECEIPT_TEXT[record['state']]}


def _openness(store, c, team, stage, actor):
    """'open' or why this proposal can no longer be decided by ``actor``: 'not_leader' | 'stale_leader' (no write for either),
    'expired' | 'stale' (terminal). Role first: nobody else learns anything about the task."""
    role = _role(c, team, stage, actor)
    if role != 'ok':
        return role
    if store.now() > stage['expires_at']:
        return 'expired'
    if stage['action'] in ('change_deadline', 'reopen') and stage['new']['due_at'] <= store.now():
        return 'stale'                                           # the proposed deadline passed before anyone approved it
    task = c.execute('SELECT version FROM tasks WHERE id=? AND team_id=?', (stage['task_id'], team)).fetchone()
    if (not task or task['version'] != stage['task_version'] or sorted(store.source_ids(c, stage['task_id'], team)) != stage['task_source_ids']):
        return 'stale'
    for source, version in stage['source_versions'].items():
        row = c.execute('SELECT history_version,availability FROM sources WHERE id=? AND team_id=?', (source, team)).fetchone()
        if not row or row['availability'] != 'present' or row['history_version'] != version:
            return 'stale'
    try:
        validate_current_ref(c, team, stage['evidence_id'], stage['proposer_id'])        # the proposing command still as written
        require_member(c, team, stage['proposer_id'])
    except StorageError:
        return 'stale'
    return 'open'


def _fields(request, names):
    if not isinstance(request, dict) or set(request) != set(names):
        raise StorageError('INVALID_ARGUMENT')
    return [request[n] for n in names]


def _team(guild_id):
    if not isinstance(guild_id, str) or not guild_id.isascii() or not guild_id.isdecimal():
        raise StorageError('INVALID_ARGUMENT')
    return identity('guild', guild_id)


def inspect_change(store, request):
    """Read-only first step of a click: {'state': 'open', 'sources': [{id, channel_id}], 'owner_check', 'binding'} for the leader
    who may decide it now, or {'state', 'message'} (a recorded decision, or why it cannot be decided). Only strings in."""
    guild_id, actor, proposal_id, message_id, channel_id = _fields(request, ('guild_id', 'actor_id', 'proposal_id', 'message_id', 'channel_id'))
    team = _team(guild_id)
    with store.connection() as c:
        stage, prev_row, _ = _verified(store, c, team, proposal_id, message_id, channel_id)
        role = _role(c, team, stage, actor)
        if role != 'ok':
            return {'state': role, 'message': ROLE_TEXT[role]}      # role first: nothing about the proposal or its decision
        decided = _get(store, c, team, DECISION_PREFIX + proposal_id, DECISION_TOOL)
        if decided is not None:
            return _receipt(decided[1])                              # outcome only; the facts went to the first authorized click
        state = _openness(store, c, team, stage, actor)
        if state != 'open':
            return {'state': state, 'message': RECEIPT_TEXT[state]}
        rows = [c.execute('SELECT id,channel_id FROM sources WHERE id=? AND team_id=?', (s, team)).fetchone() for s in stage['source_ids']]
        if any(r is None for r in rows):
            raise StorageError('INVALID_EVIDENCE')
        return {'state': 'open', 'sources': [{'id': r['id'], 'channel_id': r['channel_id']} for r in rows],
                'owner_check': stage['owner_check'], 'binding': prev_row['request_digest']}


def act_change(store, request):
    """The decision: ONE write transaction that re-verifies everything, then either records reject / expiry / stale, or applies
    the change through the shared TOOL06 core AND records 'applied' (so a task change and its decision are all-or-nothing).
    ``authorized_source_ids`` must equal the sealed sources exactly (the transport proved the clicker leader + bot there);
    ``owner_access`` / ``owner_checked_source_ids`` are the transport's live owner check over the same set. A repeated or
    concurrent click returns the first recorded decision and applies nothing. -> {'state', 'message'}."""
    (guild_id, actor, proposal_id, message_id, channel_id, event_id, decision, binding, authorized, owner_access,
     owner_checked) = _fields(request, ('guild_id', 'actor_id', 'proposal_id', 'message_id', 'channel_id', 'event_id', 'action', 'binding',
                                        'authorized_source_ids', 'owner_access', 'owner_checked_source_ids'))
    team = _team(guild_id)
    if (decision not in DECISIONS or not isinstance(event_id, str) or not event_id.isascii() or not event_id.isdecimal()
            or not isinstance(binding, str) or not isinstance(authorized, list) or not isinstance(owner_checked, list)
            or any(not isinstance(s, str) for s in (*authorized, *owner_checked)) or not isinstance(actor, str)):
        raise StorageError('INVALID_ARGUMENT')
    with store.connection(write=True) as c:
        stage, prev_row, _ = _verified(store, c, team, proposal_id, message_id, channel_id)
        if not hmac.compare_digest(str(prev_row['request_digest']), binding):
            raise StorageError('INVALID_EVIDENCE')
        if _role(c, team, stage, actor) != 'ok':
            raise StorageError('ROLE_REQUIRED')                      # before anything is disclosed, even for a decided proposal
        if sorted(set(authorized)) != stage['source_ids'] or len(set(authorized)) != len(authorized):
            raise StorageError('ACCESS_DENIED_USER')                 # no fresh proof over exactly the sealed lineage: no decision, no facts
        decided = _get(store, c, team, DECISION_PREFIX + proposal_id, DECISION_TOOL)
        if decided is not None:
            return _receipt(decided[1])                              # exactly one decision per proposal; a repeat applies nothing, tells no facts
        state = _openness(store, c, team, stage, actor)
        record = {'v': 1, 'proposal_id': proposal_id, 'state': state if state != 'open' else 'rejected', 'decided_by': actor,
                  'event_id': event_id, 'decided_at': store.now()}
        if state == 'open' and decision == 'yes':
            access = owner_access
            if stage['owner_check'] is not None:
                if access not in ('allow', 'deny', 'unknown') or sorted(set(owner_checked)) != stage['source_ids']:
                    raise StorageError('INVALID_EVIDENCE')
            elif access is not None or owner_checked:
                raise StorageError('INVALID_ARGUMENT')
            task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (stage['task_id'], team)).fetchone()
            ref = c.execute('SELECT evidence_excerpt FROM source_refs WHERE id=? AND team_id=?', (stage['evidence_id'], team)).fetchone()
            snapshot = ProjectSnapshot(team, tuple(sorted(stage['source_versions'].items())), (stage['evidence_id'],))
            owner = stage['new']['owner'] if stage['action'] == 'reassign' else None
            vouched = bool(owner and ref and owner in set(ops.MENTION.findall(ref['evidence_excerpt'] or '')))
            ops.apply_checked_change(store, c, team=team, actor=actor, task=task, task_id=stage['task_id'], expected_version=stage['task_version'],
                                     action=stage['action'], owner_user_id=owner,
                                     due_at=stage['new']['due_at'] if stage['action'] in ('change_deadline', 'reopen') else None,
                                     owner_access=access, owner_checked_sources=tuple(owner_checked), sources=stage['task_source_ids'],
                                     union=set(stage['source_ids']), provenance=snapshot, event_key='task-change:' + proposal_id,
                                     reason='change_approved:' + stage['action'], owner_vouched=vouched)
            row = c.execute('SELECT owner_user_id,status,due_at,activation_state FROM tasks WHERE id=? AND team_id=?',
                            (stage['task_id'], team)).fetchone()
            record.update({'state': 'applied', 'result': {'owner': str(row['owner_user_id'] or ''), 'status': row['status'],
                                                           'due_at': row['due_at'], 'paused': row['activation_state'] != 'active'}})
        _put(store, c, team, DECISION_PREFIX + proposal_id, DECISION_TOOL, actor, record, stage['task_id'])
        # the FIRST authorized click (the one that applied / recorded it, in this very transaction) alone receives the facts
        return {'state': record['state'], 'message': _decision_text(stage, record, _clock(stage))}
