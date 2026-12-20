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
from .task_resolution import event_instant
from .time_display import DisplayClock, zone_at
from . import task_proposals as tp

PREVIEW_TOOL = 'task_proposal_preview_v1'
PREVIEW_PREFIX = 'task-proposal-preview:'
_UNSET = object()      # bind without a display zone = the historic (pre-P51) text and record shape


def _render(revision, guidance, clock=None):
    """``clock`` None = the exact historic text (raw UTC instant + '（UTC）'; byte-identical for previews sealed before P51).
    A DisplayClock = the P51 text: '2026/12/19 17:00' in the zone pinned with the sealed preview (UTC-labelled fallback)."""
    after = revision['after']
    missing = revision['missing_fields']
    names = {'title': '工作', 'owner': '主責', 'due_at': '期限'}
    state = ('待補：' + '、'.join(names[m] for m in missing)) if missing else '欄位已齊，仍待組長明確指派'
    due = after['proposed_due_at']
    if due and clock is not None:
        due = clock.format(due)
    elif due:
        due = due + '（UTC）'
    return '\n'.join([
        '【待確認任務提案 v' + str(revision['version']) + '】尚未成為正式任務，不會啟動提醒或通知。',
        '工作：' + (after['title'] or '待補'),
        '主責：' + ('<@' + after['proposed_owner_user_id'] + '>' if after['proposed_owner_user_id'] else '待補'),
        '期限：' + (due or '待補'),
        '狀態：' + state,
    ] + guidance)


def display_zone(store, scope):
    """The confirmed zone name to PIN into a new preview (None = UTC fallback, labelled in the text). Display only."""
    try:
        return zone_at(store, scope.team_id, event_instant(scope.event_key))
    except StorageError:
        return None


def render_proposal_preview(revision, clock=None):
    """CURRENT fixed template over one sealed revision record; owner mentions are sent with no pings.
    The guidance is plain natural language (no required labels or sentence format)."""
    return _render(revision, [
        '補充：請用 Discord「回覆」此則訊息，直接用自然語言說明主責或期限。',
        '正式指派：組長可以直接告訴 Bot 這項工作的主責與期限（回覆此則訊息可確保指到這則提案）。',
    ], clock)


def _legacy_preview(revision):
    """The EXACT earlier rendering, for READ-side validation of already sealed and sent previews ONLY.
    Never used to bind a new preview."""
    return _render(revision, [
        '補充：請用 Discord「回覆」此則訊息，寫「主責：@成員」或「期限：…」。',
        '正式指派：須由組長回覆此則訊息，寫完整「指派：工作；主責：@成員；期限：…」。',
    ])


def _revision(store, c, team, proposal_id, version):
    for record in tp.load_revisions(store, c, team, proposal_id):
        if record['version'] == version:
            return record
    raise StorageError('INVALID_EVIDENCE')


def preview_text(store, team, proposal_id, version, *, display_zone=_UNSET):
    """The preview text. ``display_zone`` (a zone name or None = labelled UTC fallback, from ``display_zone()``) must be the
    SAME value later passed to ``bind_proposal_preview``; omitted = the historic text."""
    with store.connection() as c:
        revision = _revision(store, c, team, proposal_id, version)
        return render_proposal_preview(revision, None if display_zone is _UNSET else DisplayClock.pinned(display_zone))


def _seal(store, row_id, team, key, actor, created_at, record):
    return private_digest(store, canonical({'id': row_id, 'team_id': team, 'idempotency_key': key,
        'tool_name': PREVIEW_TOOL, 'actor_id': actor, 'created_at': created_at, 'result': record}))


def bind_proposal_preview(store, scope, *, channel_id, delivery_id, proposal_id, version, display_zone=_UNSET):
    """Call after prepare_reply returned ``delivery_id`` and before the delivery is dispatched. A given ``display_zone`` is
    sealed inside the (HMAC-sealed) record, so the exact text is reproducible after the team zone changes."""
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
        if display_zone is not _UNSET and display_zone is not None and not isinstance(display_zone, str):
            raise StorageError('INVALID_ARGUMENT')
        clock = None if display_zone is _UNSET else DisplayClock.pinned(display_zone)
        if a['content'] != render_proposal_preview(revision, clock):
            raise StorageError('INVALID_EVIDENCE')
        record = {'v': 1, 'delivery_id': delivery_id, 'artifact_id': a['id'], 'content_digest': a['content_digest'],
                  'proposal_id': proposal_id, 'version': version, 'channel_id': str(channel_id), 'requester_id': actor,
                  'event_key': scope.event_key, 'source_ids': sorted(artifact_sources)}
        if display_zone is not _UNSET:
            record['display_zone'] = clock.zone       # None when the name was unusable: the labelled UTC fallback was shown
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
    with store.connection() as c:
        return reply_focus_in(store, c, scope, channel_id=channel_id, reply_to_message_id=reply_to_message_id)


def reply_focus_in(store, c, scope, *, channel_id, reply_to_message_id):
    """Same as resolve_reply_focus on an existing connection (usable inside a write transaction)."""
    reply = str(reply_to_message_id or '')
    if not reply.isascii() or not reply.isdecimal():
        return {'state': 'none'}
    matches = c.execute("""SELECT * FROM deliveries WHERE team_id=? AND provider_message_id=?""", (scope.team_id, reply)).fetchall()
    if len(matches) > 1:
        return {'state': 'ambiguous'}  # never pick one; caller blocks every task write
    return _delivery_focus(store, c, scope, channel_id, matches[0] if matches else None)


def reply_binding(store, scope, *, channel_id, reply_to_message_id):
    """P0-A: is this Reply bound to a proposal PREVIEW this bot sent, whoever the replier is? Binding is structural (the replied
    provider message id has a sealed preview row) and independent of authorization. ``none`` = not a proposal preview at all (an
    unrelated Reply is never touched); otherwise the ``reply_focus_in`` verdict, with every doubt (ambiguous id, broken seal, a
    preview that is not ACKed) reported as ``ambiguous`` / ``unverified`` instead of being dropped. Read-only, no ids beyond the
    verified proposal id + version of a ``proposal`` verdict."""
    with store.connection() as c:
        return reply_binding_in(store, c, scope, channel_id=channel_id, reply_to_message_id=reply_to_message_id)


def reply_binding_in(store, c, scope, *, channel_id, reply_to_message_id):
    reply = str(reply_to_message_id or '')
    if not reply.isascii() or not reply.isdecimal():
        return {'state': 'none'}
    team = scope.team_id
    matches = c.execute('SELECT * FROM deliveries WHERE team_id=? AND provider_message_id=?', (team, reply)).fetchall()
    previews = [d for d in matches if c.execute('SELECT 1 FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name=?',
                                                (team, PREVIEW_PREFIX + d['id'], PREVIEW_TOOL)).fetchone()]
    from . import task_batch
    receipts = [d for d in matches if task_batch.has_receipt(c, team, d['id'])]
    if receipts:                                # P0-B: a reply that reported SEVERAL independent objects is no single-proposal target
        if previews or len(matches) > 1:
            return {'state': 'ambiguous'}
        return task_batch.receipt_state(store, c, scope, channel_id, receipts[0])
    if not previews:
        # a reply of a batched origin whose receipt seal is missing (its binding failed) is still no ordinary Reply target
        return {'state': 'unverified'} if any(task_batch.unbound_receipt(store, c, scope, channel_id, d) for d in matches) else {'state': 'none'}
    if len(matches) > 1:
        return {'state': 'ambiguous'}
    try:
        focus = _delivery_focus(store, c, scope, channel_id, previews[0])
    except StorageError:
        return {'state': 'unverified'}      # broken / tampered seal or artifact: bound, but never a target
    return {'state': 'unverified'} if focus['state'] == 'none' else focus


def _delivery_focus(store, c, scope, channel_id, d):
    """Full validity of ONE preview delivery: ACK, seal, artifact, channel, sources, CAS, content, role."""
    team, actor = scope.team_id, scope.actor_id
    if not d or d['state'] != 'sent' or not d['sent_at'] or not d['provider_message_id']:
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
    if record['channel_id'] != str(channel_id):
        return {'state': 'restricted'}       # scope first: never inspect another channel's artifact
    a = c.execute('SELECT * FROM artifacts WHERE id=? AND team_id=?', (d['artifact_id'], team)).fetchone()
    if (not a or record['delivery_id'] != d['id'] or record['artifact_id'] != a['id']
            or record['content_digest'] != a['content_digest'] or a['destination_id'] != record['channel_id']
            or d['requester_user_id'] != record['requester_id'] or a['redacted_at'] or a['deleted_at'] or a['invalidated_at']):
        raise StorageError('INVALID_EVIDENCE')
    pid = record['proposal_id']
    sources = set(store.source_ids(c, pid, team))
    if (not sources <= set(scope.source_ids) or not set(store.source_ids(c, a['id'], team)) <= set(scope.source_ids)
            or set(record['source_ids']) != set(store.source_ids(c, a['id'], team))):
        return {'state': 'restricted'}
    p = c.execute('SELECT * FROM task_proposals WHERE id=? AND team_id=?', (pid, team)).fetchone()
    if not p or p['state'] not in tp.OPEN_STATES or p['version'] != record['version']:
        return {'state': 'stale'}
    revision = _revision(store, c, team, pid, record['version'])
    if 'display_zone' in record:             # P51 seal: exactly the text rendered in the zone pinned with it, whatever the team zone is now
        shown = (render_proposal_preview(revision, DisplayClock.pinned(record['display_zone'])),)
    else:                                    # sealed before P51: the exact earlier renderings, byte for byte
        shown = (render_proposal_preview(revision), _legacy_preview(revision))
    if a['content'] not in shown:
        return {'state': 'stale'}            # none of the exact renderings of this seal: not a target
    leader = c.execute("SELECT leader_user_id FROM teams WHERE id=? AND state='active'", (team,)).fetchone()
    is_leader = bool(leader and leader[0] == actor)
    if not is_leader and actor not in (p['proposed_by'], record['requester_id']):
        return {'state': 'not_allowed'}
    return {'state': 'proposal', 'proposal_id': pid, 'version': record['version'], 'is_leader': is_leader,
            'preview_delivery_id': d['id'], 'requester_id': record['requester_id'], 'sent_at': d['sent_at'],
            'event_key': record['event_key'],
            'missing_fields': json.loads(p['missing_fields'] or '[]')}


STOP_TOOL, STOP_PREFIX = 'task_proposal_focus_stop_v1', 'task-proposal-focus-stop:'


def stop_preview_focus(store, scope, *, delivery_id, guard=None):
    """The requester stops DEFAULT short-answer focus on their own preview. The proposal itself is
    unchanged (dismissal stays leader-only); an explicit reply still reaches it. ``guard(c)``: implicit-addressing
    recheck inside this write transaction (not needed when the stop came as an explicit Reply)."""
    team, actor = scope.team_id, scope.actor_id
    key = STOP_PREFIX + delivery_id
    with store.connection(write=True) as c:
        d = c.execute('SELECT requester_user_id FROM deliveries WHERE id=? AND team_id=?', (delivery_id, team)).fetchone()
        if not d or d['requester_user_id'] != actor:
            raise StorageError('INVALID_EVIDENCE')
        if guard is not None:
            guard(c)
        if c.execute('SELECT 1 FROM operation_requests WHERE team_id=? AND idempotency_key=?', (team, key)).fetchone():
            return
        record, row_id, now = {'v': 1, 'delivery_id': delivery_id, 'actor_id': actor, 'event_key': scope.event_key}, identity(team, key), store.now()
        store.insert(c, 'operation_requests', id=row_id, team_id=team, idempotency_key=key, tool_name=STOP_TOOL, actor_kind='user',
                     actor_id=actor, request_digest=private_digest(store, canonical({'id': row_id, 'result': record, 'at': now})),
                     state='completed', result_json=canonical(record), created_at=now, completed_at=now)


def unique_preview_candidates(store, c, scope, *, channel_id):
    """Back-compat: valid candidates only; any integrity failure raises (write paths)."""
    found, broken = preview_candidates(store, c, scope, channel_id=channel_id)
    if broken:
        raise StorageError('INVALID_EVIDENCE')
    return found


def preview_candidates(store, c, scope, *, channel_id, max_age_seconds=None):
    """(valid candidates, any_integrity_failure) over previews THIS actor requested in this
    channel/source, ACKed within ``max_age_seconds`` of sent_at. Callers decide uniqueness."""
    from datetime import timedelta
    from .task_resolution import parse_instant
    cutoff = None if max_age_seconds is None else parse_instant(store.now()) - timedelta(seconds=max_age_seconds)
    found, broken = {}, False
    # Discovery by the REAL outbox routing (requester + artifact destination), never by the bound
    # row's own JSON: a tampered preview row in THIS channel is still found and fails its seal below
    # (=> broken, callers fail closed); other channels' rows are never read. Not a defence against
    # arbitrary DB row deletion.
    for d in c.execute("""SELECT d.* FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id
            WHERE d.team_id=? AND d.requester_user_id=? AND a.destination_kind='channel' AND a.destination_id=?
              AND d.state='sent' AND d.sent_at IS NOT NULL
              AND EXISTS (SELECT 1 FROM operation_requests o WHERE o.team_id=d.team_id AND o.idempotency_key=?||d.id)
            ORDER BY d.id""", (scope.team_id, scope.actor_id, str(channel_id), PREVIEW_PREFIX)).fetchall():
        if not d['provider_message_id']:
            continue
        if cutoff is not None and parse_instant(d['sent_at']) < cutoff:
            continue        # default eligibility ended (history itself is untouched)
        if c.execute('SELECT 1 FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name=?',
                     (scope.team_id, STOP_PREFIX + d['id'], STOP_TOOL)).fetchone():
            continue        # requester stopped default focus on this preview
        twins = c.execute('SELECT count(*) FROM deliveries WHERE team_id=? AND provider_message_id=?',
                          (scope.team_id, d['provider_message_id'])).fetchone()[0]
        if twins != 1:
            continue        # ambiguous provider ID can never be a default target
        a = c.execute('SELECT redacted_at,deleted_at,invalidated_at FROM artifacts WHERE id=? AND team_id=?',
                      (d['artifact_id'], scope.team_id)).fetchone()
        if not a or a['redacted_at'] or a['deleted_at'] or a['invalidated_at']:
            continue        # dead preview: never a default target
        try:
            focus = _delivery_focus(store, c, scope, channel_id, d)
        except StorageError:
            broken = True   # reported to the caller: blocks default WRITES, not ordinary QA
            continue
        if focus['state'] == 'proposal' and focus['requester_id'] == scope.actor_id:
            found[(focus['proposal_id'], focus['version'])] = focus
    return list(found.values()), broken
