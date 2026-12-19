"""P62: the shared PROACTIVE ASK broker (table ``question_asks``, migration 008). Source-agnostic: the source of a question is reached ONLY
through the adapter registered in ``question_sources`` (today: ``meeting``); this module never joins a meeting table.

The model alone decides the route and every meaning; this module only checks ids, roles, versions, scopes, freshness and receipts. It never
reads, matches or ranks wording, never guesses a person and never turns a clarification into a task or proposal.

Routes (all start only after the ORIGINAL post (the anchor delivery) was really delivered: ``finish_delivery`` ACK hook -> ``_on_anchor_acked``):

* ``speaker``: a private DM to the author of the cited line (role ``prompt``, with a structural ``decline`` button that also marks the message
  as an ask message for the Node layer). The member answers with a genuine Discord Reply to THAT delivered message (``capture_reply``); the exact
  text is previewed to them alone (role ``preview``) with two sealed buttons; only their ``share`` click on that exact version queues the same
  text to the named current leader (role ``forward``). A speaker who is also the leader is asked as ``leader`` (no relay).
* ``leader``: a private DM to the current leader (role ``leader``).
* ``team``: a private consent DM to the leader with the exact public text (role ``consent``); only the leader's ``publish`` click queues ONE
  public reply in the original source (role ``public``); ``cancel`` posts nothing.

Safety on every send, click and reply (``_live``): ask stage and expiry, leader + epoch, members, the anchor post still the ACKed, undeleted,
unsuperseded delivery, the adapter's subject facts (pending at its pinned version, evidence current, link unchanged), and the artifact text equal
to what is re-rendered from those facts. There is no public fallback for a private ask. A definite Discord rejection (50007) of the speaker prompt
(no unknown attempt) stops the speaker ask and tells the leader privately with a fixed text. The hooks run in SAVEPOINTS of their caller: a broken
or stale ask can never roll back a delivery ACK or a valid summary.
"""
import json

from . import question_sources as qs
from .common import StorageError, canonical, digest, identity
from .membership import require_member
from .tool_operations import ExecutionScope

KIND, FORMAT = 'question_ask', 1
TTL_SECONDS = 3 * 86400
MAX_REPLY = 1000
DEFINITE_REJECTION = 'DISCORD_REJECTED_50007'
ROUTES = ('speaker', 'leader', 'team')
FINAL = ('decided', 'asked', 'unreachable', 'cancelled')
ROLE_ROUTE = {'prompt': 'speaker', 'preview': 'speaker', 'forward': 'speaker', 'unreachable': 'speaker', 'leader': 'leader',
              'consent': 'team', 'public': 'team'}
STAGES = {'prompt': ('prompted',), 'preview': ('prompted',), 'forward': ('shared',), 'unreachable': ('unreachable',),
          'leader': ('prompted',), 'consent': ('prompted',), 'public': ('asked',)}
ACTIONS = {'prompt': ('decline',), 'preview': ('share', 'cancel'), 'forward': ('resolve', 'dismiss', 'defer'),
           'leader': ('resolve', 'dismiss', 'defer'), 'consent': ('publish', 'cancel')}
PROOF_FIELDS = {'kind', 'role', 'ask_id', 'draft_no', 'source_id', 'text_format'}

TEXT = {
    'shared': '已排入私訊給組長；沒有公開，也沒有改動任何任務。',
    'cancelled': '已取消；沒有分享或公開任何內容。',
    'resolved': '已標記為已解決；沒有改動任何任務。',
    'dismissed': '已略過這個問題；沒有改動任何任務。',
    'deferred': '好，先保留這個問題；之後可以在原頻道處理。',
    'asked': '已排入在原頻道發出這個問題。',
    'stale': '這個問題已失效（已處理、內容或權限已變更）；沒有任何動作。',
    'not_allowed': '這個操作不屬於你；沒有任何動作。',
    'denied': '目前無法確認你有這個來源的存取權；沒有任何動作。',
    'needs_channel': '這個問題連到待確認提案，請到原頻道處理；這裡不會改動提案。',
    'refused': '這則回覆無法處理：這個問題已失效、已處理，或你目前不能回答；沒有分享任何內容。',
    'ignored': '請直接「回覆」我最初傳給你的那則問題訊息；這則回覆沒有分享任何內容。',
    'unknown': '這則訊息目前無法確認（可能還沒送達完成或已失效）；沒有分享任何內容，請稍後再試。',
}


# ------------------------------------------------------------------------------------------------ small helpers

def _did(value):
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal() or int(value) <= 0:
        raise StorageError('INVALID_ARGUMENT')
    return value


def _fields(request, names):
    if not isinstance(request, dict) or set(request) != set(names):
        raise StorageError('INVALID_ARGUMENT')
    return [request[n] for n in names]


def _row(c, ask_id, team):
    return c.execute('SELECT * FROM question_asks WHERE id=? AND team_id=?', (ask_id, team)).fetchone()


def _key(ask_id, role, n=0):
    return 'question-ask:%s:%s%s' % (ask_id, role, ':%d' % n if n else '')


def _ids(team, ask_id, role, n=0):
    rid = identity(team, 'workflow-artifact', _key(ask_id, role, n))
    return rid, identity(rid, 'delivery')


def _recipient(ask, role):
    return ask['speaker_id'] if role in ('prompt', 'preview') else ask['leader_id']


def _adapter(ask):
    return qs.adapter(ask['source_kind'])


def _guarded(c, fn, *args):
    """Run ``fn`` in its own SAVEPOINT. -> (True, value) or (False, None); a failure rolls back ONLY this step, never the caller."""
    c.execute('SAVEPOINT question_ask_step')
    try:
        value = (True, fn(*args))
    except Exception:
        try:
            c.execute('ROLLBACK TO SAVEPOINT question_ask_step')
        except Exception:
            pass
        value = (False, None)
    try:
        c.execute('RELEASE SAVEPOINT question_ask_step')
    except Exception:
        pass
    return value


def _proof(c, delivery):
    row = c.execute("SELECT result_json FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name='workflow_delivery_v1' "
                    "AND state='completed'", (delivery['team_id'], 'workflow-delivery:' + delivery['id'])).fetchone()
    if row is None:
        return None
    try:
        fixed = json.loads(row[0])
    except ValueError:
        return None
    return fixed if isinstance(fixed, dict) and fixed.get('kind') == KIND else None


# ------------------------------------------------------------------------------------------------ rendering (pure of the stored facts)

def _quote(text):
    return '\n'.join('> ' + line for line in text.split('\n'))


def _public_text(block):
    return '❓ **會議後的待釐清問題**\n\n%s\n\n請直接在這個頻道回覆；組長會依回覆決定後續。' % block


def _draft(c, ask, n, state):
    row = c.execute('SELECT * FROM question_ask_drafts WHERE ask_id=? AND team_id=? AND draft_no=?', (ask['id'], ask['team_id'], n)).fetchone()
    if row is None or row['state'] != state or not row['content']:
        raise StorageError('STALE_JOB')
    return row


def _how_to_decide(channel, who=''):
    """The leader's way to settle a question that hangs on a shared proposal: plain words in the original channel (P60/P61), no fixed wording."""
    return ('這個問題連到一項待確認提案：請到 %s 回覆會議整理貼文，用你自己的話說明決定%s，例如「確認這項工作，主責與期限照上面，並一併結案這個疑問」；'
            '系統會依你的說明處理，這裡不會改動提案。' % (channel, who))


def _render(store, c, ask, role, n=0):
    subject = _adapter(ask).subject(c, ask)
    block, channel, linked = subject['block'], '<#%s>' % subject['channel_id'], subject['linked']
    leader = '<@%s>' % ask['leader_id']
    if role == 'prompt':
        return ('💬 **會議後的一個確認**（只傳給你）\n\n%s 的會議整理中（組長是 %s），下面這個問題需要你說明（內容取自你的發言）：\n\n%s\n\n'
                '請用 Discord 的「回覆」功能回覆**這則訊息**。你的回覆會先預覽給你，由你按鈕確認後才私訊給組長；不想回答可按「不回答」。'
                % (channel, leader, block))
    if role == 'leader':
        tail = _how_to_decide(channel) if linked else '這是獨立的問題，你可以直接用下面的按鈕處理。'
        return '📌 **會議後待你決定**（只傳給你）\n\n%s 的會議整理有一個需要你決定的問題：\n\n%s\n\n%s' % (channel, block, tail)
    if role == 'consent':
        return ('📣 **要不要在原頻道詢問整個團隊？**（只傳給你）\n\n下面是將公開貼在 %s、回覆會議整理貼文的完整內容。'
                '按「發到原頻道」前不會有任何公開訊息；按「取消」則不會發出。\n\n%s' % (channel, _quote(_public_text(block))))
    if role == 'public':
        return _public_text(block)
    if role == 'unreachable':
        return ('⚠️ **無法私訊成員**（只傳給你）\n\n%s 會議整理的一個問題原本要先問 <@%s>，但 Discord 拒絕了這則私訊，所以沒有再嘗試，'
                '也沒有任何內容被傳出。這個問題仍列在會議整理中；需要時請在 %s 直接處理或詢問。' % (channel, ask['speaker_id'], channel))
    if role == 'preview':
        draft = _draft(c, ask, n, 'previewed')
        return ('📝 **請確認要分享的內容**（只傳給你）\n\n你的回覆原文（未經修改）：\n\n%s\n\n'
                '按「分享給組長」後，這份原文才會私訊給目前的組長 %s；不會公開，也不會寫入任何任務。你再回覆一次原問題會產生新的預覽。'
                % (_quote(draft['content']), leader))
    if role == 'forward':
        draft = _draft(c, ask, n, 'shared')
        tail = _how_to_decide(channel, '（可以引用下面的說明）') if linked else '你可以用下面的按鈕處理這個問題。'
        return ('📨 **成員的私下說明**（只傳給你）\n\n<@%s> 確認分享下面的原文，針對 %s 會議整理中的這個問題：\n\n%s\n\n'
                '原文（未經改寫）：\n%s\n\n這不會公開或自動套用到任何任務。%s'
                % (ask['speaker_id'], channel, block, _quote(draft['content']), tail))
    raise StorageError('INVALID_ARGUMENT')


# ------------------------------------------------------------------------------------------------ liveness (every use)

def _anchor_ok(c, ask):
    """The ORIGINAL post (anchor delivery) is still the ACKed, undeleted, unsuperseded message the ask was bound to."""
    row = c.execute('SELECT d.state,d.provider_message_id,a.invalidated_at,a.deleted_at,a.redacted_at,a.superseded_at FROM deliveries d '
                    'JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id WHERE d.id=? AND d.team_id=?',
                    (ask['anchor_delivery_id'], ask['team_id'])).fetchone()
    return (row is not None and row['state'] == 'sent' and bool(ask['anchor_message_id']) and row['provider_message_id'] == ask['anchor_message_id']
            and not (row['invalidated_at'] or row['deleted_at'] or row['redacted_at'] or row['superseded_at']))


def _live(store, c, ask, stages, *, speaker=True):
    """``STALE_JOB`` unless EVERY fact still holds (stage, expiry, leader + epoch, members, source, the anchor post, the adapter's subject)."""
    team = ask['team_id']
    if ask['stage'] not in stages or store.now() >= ask['expires_at']:
        raise StorageError('STALE_JOB')
    head = c.execute('SELECT leader_user_id,version,state FROM teams WHERE id=?', (team,)).fetchone()
    if head is None or head['state'] != 'active' or head['leader_user_id'] != ask['leader_id'] or head['version'] != ask['leader_epoch']:
        raise StorageError('STALE_JOB')
    try:
        require_member(c, team, ask['leader_id'])
        if speaker and ask['route'] == 'speaker':
            require_member(c, team, ask['speaker_id'])
    except StorageError:
        raise StorageError('STALE_JOB') from None
    source = c.execute('SELECT availability FROM sources WHERE id=? AND team_id=?', (ask['source_id'], team)).fetchone()
    if source is None or source['availability'] != 'present' or not _anchor_ok(c, ask):
        raise StorageError('STALE_JOB')
    _adapter(ask).live(c, store, ask, head['version'])


# ------------------------------------------------------------------------------------------------ plan (original post commit)

def plan_in_transaction(store, c, *, team, source_kind, source_id, anchor_delivery_id, leader, epoch, asks):
    """Record the model's routes on the caller's write transaction (the post's job). Nothing is sent yet: an ask starts only when the anchor
    delivery is ACKed. A ``speaker`` who is the leader becomes a ``leader`` ask. Each ask is ``{subject_id, route, speaker_id, speaker_ref_id,
    context}`` (``context`` is opaque to the broker: the adapter's own reference). -> the ask ids."""
    adapter, ids = qs.adapter(source_kind), []
    for want in asks:
        route = want['route']
        if route not in ROUTES:
            raise StorageError('INVALID_ARGUMENT')
        speaker = ref = None
        if route == 'speaker':
            if str(want['speaker_id']) == str(leader):
                route = 'leader'                        # the leader is the genuine speaker: clarify with that leader directly
            else:
                speaker, ref = str(want['speaker_id']), want['speaker_ref_id']
        bound = adapter.plan(c, team, {**want, 'source_id': source_id, 'speaker_id': speaker, 'speaker_ref_id': ref})
        aid = identity(team, 'question-ask', source_kind, want['subject_id'])
        if not _row(c, aid, team):
            now = store.now()
            store.insert(c, 'question_asks', id=aid, team_id=team, source_kind=source_kind, subject_id=want['subject_id'], source_id=source_id,
                         anchor_delivery_id=anchor_delivery_id, leader_id=str(leader), leader_epoch=epoch, route=route, speaker_id=speaker,
                         speaker_ref_id=ref, stage='planned', version=1, expires_at=store.later(TTL_SECONDS), created_at=now, updated_at=now,
                         **bound)
        ids.append(aid)
    return ids


# ------------------------------------------------------------------------------------------------ queue (existing outbox path)

def _queue(store, c, ask, role, n=0):
    """ONE signed workflow delivery for (ask, role[, draft]): private DM (purpose ``leader_report``, source-authorized owner-only resource) or the
    public reply (purpose ``announcement`` bound to the source, no pending action, no confirmation event). The proof kind ``question_ask`` is
    mandatory: ``delivery_authority`` re-derives every fact at claim / content / begin. -> delivery id."""
    from .workflow_delivery import _binding, delivery_authority
    team = ask['team_id']
    if ROLE_ROUTE[role] != ask['route']:
        raise StorageError('INVALID_ARGUMENT')
    rid, did = _ids(team, ask['id'], role, n)
    if c.execute('SELECT 1 FROM deliveries WHERE id=?', (did,)).fetchone():
        return did
    channel = c.execute("SELECT channel_id FROM sources WHERE id=? AND team_id=? AND availability='present'", (ask['source_id'], team)).fetchone()
    if channel is None:
        raise StorageError('INVALID_EVIDENCE')
    text = _render(store, c, ask, role, n)
    now, key, public = store.now(), _key(ask['id'], role, n), role == 'public'
    if public:
        recipient, destination, transport, reply_to = ask['leader_id'], ('channel', channel['channel_id']), 'reply', ask['anchor_message_id']
        store.resource(c, rid, team, 'artifact', visibility='source_readers', sources=[ask['source_id']])
    else:
        recipient = _recipient(ask, role)
        destination, transport, reply_to = ('dm', recipient), 'dm', None
        store.resource(c, rid, team, 'artifact', visibility='owner_only', owner=recipient, sources=[ask['source_id']])
    store.insert(c, 'artifacts', id=rid, team_id=team, purpose='announcement' if public else 'leader_report', content=text,
                 content_digest=digest(text), destination_kind=destination[0], destination_id=destination[1], expires_at=ask['expires_at'])
    store.insert(c, 'deliveries', id=did, team_id=team, artifact_id=rid, state='queued', available_at=now,
                 provider_nonce=identity(did, 'nonce').replace('-', '')[:24], dedupe_key='workflow:' + key, created_at=now,
                 transport_kind=transport, requester_user_id=recipient, reply_to_message_id=reply_to)
    fixed = {'kind': KIND, 'role': role, 'ask_id': ask['id'], 'draft_no': n, 'source_id': ask['source_id'], 'text_format': FORMAT}
    delivery = c.execute('SELECT * FROM deliveries WHERE id=?', (did,)).fetchone()
    store.insert(c, 'operation_requests', id=identity(did, 'authority'), team_id=team, idempotency_key='workflow-delivery:' + did,
                 tool_name='workflow_delivery_v1', actor_kind='user', actor_id=ask['leader_id'],
                 request_digest=digest({'binding': _binding(store, c, delivery), 'authority': fixed}), state='completed',
                 result_json=canonical(fixed), result_resource_id=rid, created_at=now, completed_at=now)
    delivery_authority(store, c, delivery)                # prove it now: a delivery that could not be sent is never left queued
    return did


def verify(store, c, delivery, a, fixed, sources):
    """``delivery_authority`` for proof kind ``question_ask`` -> 'project' (private DM) | 'service' (the one public reply)."""
    team = a['team_id']
    if (set(fixed) != PROOF_FIELDS or fixed['kind'] != KIND or fixed['text_format'] != FORMAT or fixed['role'] not in ROLE_ROUTE
            or type(fixed['draft_no']) is not int or not 0 <= fixed['draft_no'] <= 1000 or not isinstance(fixed['ask_id'], str)):
        raise StorageError('INVALID_EVIDENCE')
    role, n = fixed['role'], fixed['draft_no']
    if (n > 0) != (role in ('preview', 'forward')):
        raise StorageError('INVALID_EVIDENCE')
    ask = _row(c, fixed['ask_id'], team)
    if ask is None or ask['source_id'] != fixed['source_id'] or ask['route'] != ROLE_ROUTE[role] or list(sources) != [ask['source_id']]:
        raise StorageError('INVALID_EVIDENCE')
    key = _key(ask['id'], role, n)
    public = role == 'public'
    r = c.execute('SELECT visibility,private_owner_user_id FROM resources WHERE id=? AND team_id=?', (a['id'], team)).fetchone()
    recipient = ask['leader_id'] if public else _recipient(ask, role)
    channel = c.execute('SELECT channel_id FROM sources WHERE id=? AND team_id=?', (ask['source_id'], team)).fetchone()
    if (a['id'] != identity(team, 'workflow-artifact', key) or delivery['id'] != identity(a['id'], 'delivery')
            or delivery['dedupe_key'] != 'workflow:' + key or delivery['job_id'] or delivery['inquiry_id']
            or a['meeting_id'] or a['task_id'] or a['pending_action_id'] or a['confirmation_event_id'] or r is None or channel is None
            or str(delivery['requester_user_id']) != recipient):
        raise StorageError('INVALID_EVIDENCE')
    if public:
        if (a['purpose'] != 'announcement' or a['destination_kind'] != 'channel' or a['destination_id'] != channel['channel_id']
                or delivery['transport_kind'] != 'reply' or delivery['reply_to_message_id'] != ask['anchor_message_id']
                or r['visibility'] != 'source_readers' or r['private_owner_user_id']):
            raise StorageError('INVALID_EVIDENCE')
    elif (a['purpose'] != 'leader_report' or a['destination_kind'] != 'dm' or a['destination_id'] != recipient
          or delivery['transport_kind'] != 'dm' or delivery['reply_to_message_id'] or r['visibility'] != 'owner_only'
          or r['private_owner_user_id'] != recipient):
        raise StorageError('INVALID_EVIDENCE')
    _live(store, c, ask, STAGES[role], speaker=role != 'unreachable')
    if a['content'] != _render(store, c, ask, role, n):
        raise StorageError('INVALID_EVIDENCE')
    return 'service' if public else 'project'


# ------------------------------------------------------------------------------------------------ hooks (savepoint-guarded by the caller)

def on_delivery_finished(store, c, delivery_id, message_id, error_code):
    """Called by ``finish_delivery`` INSIDE a SAVEPOINT after the attempt was recorded. ``message_id`` set = Discord ACK."""
    d = c.execute('SELECT * FROM deliveries WHERE id=?', (delivery_id,)).fetchone()
    if d is None:
        return
    if message_id:
        _on_anchor_acked(store, c, d)
    elif error_code == DEFINITE_REJECTION:
        _on_prompt_rejected(store, c, d)


def _start(store, c, ask, message_id):
    changed = c.execute("UPDATE question_asks SET stage='prompted',anchor_message_id=?,version=version+1,updated_at=? "
                        "WHERE id=? AND team_id=? AND stage='planned' AND version=?",
                        (message_id, store.now(), ask['id'], ask['team_id'], ask['version'])).rowcount
    if changed != 1:
        raise StorageError('VERSION_CONFLICT')
    fresh = _row(c, ask['id'], ask['team_id'])
    _live(store, c, fresh, ('prompted',))
    _queue(store, c, fresh, {'speaker': 'prompt', 'leader': 'leader', 'team': 'consent'}[fresh['route']])


def _cancel_planned(store, c, ask):
    c.execute("UPDATE question_asks SET stage='cancelled',outcome='cancelled',version=version+1,updated_at=? "
              "WHERE id=? AND team_id=? AND stage='planned' AND version=?", (store.now(), ask['id'], ask['team_id'], ask['version']))


def _on_anchor_acked(store, c, d):
    if not d['provider_message_id'] or d['state'] != 'sent':
        return
    for ask in c.execute("SELECT * FROM question_asks WHERE team_id=? AND anchor_delivery_id=? AND stage='planned' ORDER BY id",
                         (d['team_id'], d['id'])).fetchall():
        ok, _ = _guarded(c, _start, store, c, ask, str(d['provider_message_id']))
        if not ok:                                            # a broken ask is cancelled, quietly; the ACK and the original post stay
            _guarded(c, _cancel_planned, store, c, ask)


def _on_prompt_rejected(store, c, d):
    fixed = _proof(c, d)
    if (fixed is None or fixed.get('role') != 'prompt'
            or c.execute("SELECT 1 FROM delivery_attempts WHERE delivery_id=? AND team_id=? AND outcome IN ('delivery_unknown','started')",
                         (d['id'], d['team_id'])).fetchone()):
        return                                                # any unknown / in-flight attempt may have delivered: never claim failure
    ask = _row(c, fixed['ask_id'], d['team_id'])
    if ask is None or ask['stage'] != 'prompted':
        return
    c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='cancelled',lease_token=NULL,lease_until=NULL WHERE id=?", (d['id'],))
    changed = c.execute("UPDATE question_asks SET stage='unreachable',version=version+1,updated_at=? WHERE id=? AND team_id=? AND stage='prompted' "
                        "AND version=?", (store.now(), ask['id'], ask['team_id'], ask['version'])).rowcount
    if changed != 1:
        return
    fresh = _row(c, ask['id'], ask['team_id'])

    def alert():
        _live(store, c, fresh, ('unreachable',), speaker=False)
        _queue(store, c, fresh, 'unreachable')
    _guarded(c, alert)                                        # a stale alert is dropped; the speaker solicitation is stopped either way


def _cancel_ask(store, c, ask):
    if ask is not None and ask['stage'] == 'prompted':
        c.execute("UPDATE question_asks SET stage='cancelled',outcome='cancelled',version=version+1,updated_at=? WHERE id=? AND team_id=? "
                  "AND stage='prompted' AND version=?", (store.now(), ask['id'], ask['team_id'], ask['version']))


def on_dm_message_changed(store, c, team, message_id, kind):
    """A DM message was edited / deleted (gateway-observed). (1) A TOMBSTONE is recorded first, so a Reply observed AFTER its own edit /
    delete (the event raced ahead of the capture) is refused. (2) Every draft built on exactly that message is invalidated (text blanked);
    an unsent preview / forward then fails ``verify``. (3) A deleted ask message of the bot is invalidated: its buttons stop, and a deleted
    prompt / consent ends that ask (never a fallback). -> the number of drafts invalidated."""
    if kind not in ('edited', 'deleted'):
        return 0
    mid, now = str(message_id), store.now()
    c.execute('INSERT OR IGNORE INTO question_ask_dm_changes(team_id,message_id,kind,observed_at) VALUES (?,?,?,?)', (team, mid, kind, now))
    count = c.execute("UPDATE question_ask_drafts SET state='invalidated',content='',updated_at=? WHERE team_id=? AND reply_message_id=? "
                      "AND state IN ('previewed','shared')", (now, team, mid)).rowcount
    if kind == 'deleted':
        for d in c.execute("SELECT * FROM deliveries WHERE team_id=? AND provider_message_id=? AND state='sent' AND transport_kind='dm'",
                           (team, mid)).fetchall():
            fixed = _proof(c, d)
            if fixed is None:
                continue
            c.execute("UPDATE artifacts SET invalidated_at=COALESCE(invalidated_at,?),deleted_at=COALESCE(deleted_at,?),"
                      "invalidation_reason=COALESCE(invalidation_reason,'ask_message_deleted') WHERE id=? AND team_id=?",
                      (now, now, d['artifact_id'], team))
            ask = _row(c, fixed['ask_id'], team)
            if fixed['role'] in ('prompt', 'consent'):
                _cancel_ask(store, c, ask)
            elif fixed['role'] == 'preview' and ask is not None:
                count += c.execute("UPDATE question_ask_drafts SET state='invalidated',content='',updated_at=? WHERE ask_id=? AND team_id=? "
                                   "AND draft_no=? AND state='previewed'", (now, ask['id'], team, fixed['draft_no'])).rowcount
    return count


# ------------------------------------------------------------------------------------------------ Node's first step

def inspect(store, request):
    """Read-only first step of a Reply / click: is this bot message (its ACKed provider id) an ask message DELIVERED TO this actor?
    -> ``{'state': 'none'}`` or ``{'state': 'ask', 'role', 'sources': [{'id','channel_id'}]}`` (exactly what the Node layer must prove fresh
    Discord access over). Several deliveries with one provider id, or none, is ``none`` (the Node layer fails closed for a marked message)."""
    guild, actor, message_id = _fields(request, ('guild_id', 'actor_id', 'message_id'))
    for value in (guild, actor, message_id):
        _did(value)
    team = identity('guild', guild)
    with store.connection() as c:
        rows = c.execute("SELECT * FROM deliveries WHERE team_id=? AND provider_message_id=? AND state='sent' AND transport_kind='dm'",
                         (team, message_id)).fetchall()
        if len(rows) != 1:
            return {'state': 'none'}
        fixed = _proof(c, rows[0])
        artifact = c.execute('SELECT destination_id FROM artifacts WHERE id=? AND team_id=?', (rows[0]['artifact_id'], team)).fetchone()
        ask = _row(c, str(fixed.get('ask_id')), team) if fixed else None
        if fixed is None or artifact is None or artifact['destination_id'] != actor or ask is None:
            return {'state': 'none'}
        source = c.execute('SELECT id,channel_id FROM sources WHERE id=? AND team_id=?', (ask['source_id'], team)).fetchone()
        if source is None:
            return {'state': 'none'}
        return {'state': 'ask', 'role': fixed.get('role'), 'sources': [{'id': source['id'], 'channel_id': source['channel_id']}]}


# ------------------------------------------------------------------------------------------------ the speaker's Reply

def capture_reply(store, request):
    """A Discord Reply in the member's DM to a marked ask message -> a MATCHED outcome (``previewed`` | ``ignored`` | ``refused``) or
    ``{'state': 'none'}`` (the referenced message is not a delivered ask message: the Node layer fails closed, it was marked). The text is kept
    verbatim only in the draft row (not in chat memory, not given to any model, not logged). A Reply whose own edit / delete was already
    observed is refused."""
    guild, actor, dm, message_id, reference, content, authorized = _fields(
        request, ('guild_id', 'actor_id', 'dm_channel_id', 'message_id', 'reference_id', 'content', 'authorized_source_ids'))
    for value in (guild, actor, dm, message_id, reference):
        _did(value)
    if (not isinstance(content, str) or not isinstance(authorized, list) or any(not isinstance(s, str) for s in authorized)):
        raise StorageError('INVALID_ARGUMENT')
    team = identity('guild', guild)
    with store.connection(write=True) as c:
        rows = c.execute("SELECT * FROM deliveries WHERE team_id=? AND provider_message_id=? AND state='sent' AND transport_kind='dm'",
                         (team, reference)).fetchall()
        if len(rows) != 1:
            return {'state': 'none'}
        d = rows[0]
        fixed = _proof(c, d)
        artifact = c.execute('SELECT destination_id FROM artifacts WHERE id=? AND team_id=?', (d['artifact_id'], team)).fetchone()
        if fixed is None or artifact is None or artifact['destination_id'] != actor:
            return {'state': 'none'}
        if fixed.get('role') != 'prompt':
            return {'state': 'ignored', 'message': TEXT['ignored']}
        ask = _row(c, str(fixed.get('ask_id')), team)
        existing = c.execute('SELECT * FROM question_ask_drafts WHERE team_id=? AND reply_message_id=?', (team, message_id)).fetchone()
        if existing is not None:                              # the same Discord message again: the recorded outcome, no second draft
            if existing['ask_id'] == (ask['id'] if ask else None) and existing['state'] == 'previewed' and existing['dm_channel_id'] == dm:
                return {'state': 'previewed', 'delivery_id': _ids(team, ask['id'], 'preview', existing['draft_no'])[1],
                        'draft_no': existing['draft_no']}
            return {'state': 'refused', 'message': TEXT['refused']}
        try:
            if (ask is None or ask['route'] != 'speaker' or ask['speaker_id'] != actor or ask['source_id'] not in authorized
                    or not content.strip() or len(content) > MAX_REPLY or '\x00' in content
                    or c.execute('SELECT 1 FROM question_ask_dm_changes WHERE team_id=? AND message_id=?', (team, message_id)).fetchone()):
                raise StorageError('STALE_JOB')
            _live(store, c, ask, ('prompted',))
        except StorageError:
            return {'state': 'refused', 'message': TEXT['refused']}
        now = store.now()
        n = c.execute('SELECT COALESCE(MAX(draft_no),0) FROM question_ask_drafts WHERE ask_id=? AND team_id=?', (ask['id'], team)).fetchone()[0] + 1
        c.execute("UPDATE question_ask_drafts SET state='invalidated',content='',updated_at=? WHERE ask_id=? AND team_id=? AND state='previewed'",
                  (now, ask['id'], team))
        store.insert(c, 'question_ask_drafts', id=identity(ask['id'], 'draft', n), ask_id=ask['id'], team_id=team, draft_no=n,
                     prompt_delivery_id=d['id'], reply_message_id=message_id, dm_channel_id=dm, content=content,
                     content_digest=digest(content), state='previewed', created_at=now, updated_at=now)
        return {'state': 'previewed', 'delivery_id': _queue(store, c, ask, 'preview', n), 'draft_no': n}


# ------------------------------------------------------------------------------------------------ the buttons

def _receipt(c, ask, role, n):
    """What a REPEAT click learns about an already recorded decision (its outcome only), else None."""
    if role == 'preview':
        draft = c.execute('SELECT state FROM question_ask_drafts WHERE ask_id=? AND team_id=? AND draft_no=?', (ask['id'], ask['team_id'], n)).fetchone()
        return {'shared': 'shared', 'cancelled': 'cancelled', 'invalidated': 'stale'}.get(draft['state']) if draft else 'stale'
    if ask['stage'] in ('decided', 'asked', 'cancelled'):
        return ask['outcome'] or 'stale'
    if ask['stage'] == 'unreachable':
        return 'stale'
    return None


def _set_ask(store, c, ask, stage, outcome=None):
    changed = c.execute('UPDATE question_asks SET stage=?,outcome=?,version=version+1,updated_at=? WHERE id=? AND team_id=? AND version=? AND stage=?',
                        (stage, outcome, store.now(), ask['id'], ask['team_id'], ask['version'], ask['stage'])).rowcount
    if changed != 1:
        raise StorageError('VERSION_CONFLICT')
    return _row(c, ask['id'], ask['team_id'])


def act(store, request):
    """ONE click of a sealed button -> ``{'state', 'message'}``. Bound to the ACKed bot message it came from, its recipient, the ask's current facts
    (every ``_live`` fact) and the exact rendered text; Node supplies the FRESH Discord access of the actor (``authorized_source_ids``). Anything
    else is a fixed receipt and no write."""
    guild, actor, ask_id, role, n, message_id, event_id, action, authorized = _fields(
        request, ('guild_id', 'actor_id', 'ask_id', 'role', 'draft_no', 'message_id', 'event_id', 'action', 'authorized_source_ids'))
    for value in (guild, actor, message_id, event_id):
        _did(value)
    if (role not in ACTIONS or action not in ACTIONS[role] or type(n) is not int or (n > 0) != (role in ('preview', 'forward'))
            or n > 1000 or not isinstance(ask_id, str) or not isinstance(authorized, list) or any(not isinstance(s, str) for s in authorized)):
        raise StorageError('INVALID_ARGUMENT')
    team = identity('guild', guild)

    def out(state):
        return {'state': state, 'message': TEXT[state]}
    with store.connection(write=True) as c:
        ask = _row(c, ask_id, team)
        if ask is None or ask['route'] != ROLE_ROUTE[role]:
            return out('stale')
        _rid, did = _ids(team, ask_id, role, n)
        d = c.execute('SELECT * FROM deliveries WHERE id=? AND team_id=?', (did, team)).fetchone()
        a = c.execute('SELECT * FROM artifacts WHERE id=? AND team_id=?', (d['artifact_id'], team)).fetchone() if d else None
        if (d is None or a is None or d['state'] != 'sent' or d['provider_message_id'] != message_id
                or a['destination_id'] != _recipient(ask, role) or a['redacted_at'] or a['deleted_at'] or a['invalidated_at']):
            return out('stale')
        if actor != _recipient(ask, role):
            return out('not_allowed')
        done = _receipt(c, ask, role, n)
        if done is not None:
            return out(done)
        if ask['source_id'] not in authorized:
            return out('denied')
        try:
            _live(store, c, ask, STAGES[role])
            if a['content'] != _render(store, c, ask, role, n) or a['content_digest'] != digest(a['content']):
                raise StorageError('STALE_JOB')
            linked = _adapter(ask).subject(c, ask)['linked']
        except StorageError:
            return out('stale')
        if role == 'prompt':                                  # decline: stop asking this member, tell nobody
            c.execute("UPDATE question_ask_drafts SET state='invalidated',content='',updated_at=? WHERE ask_id=? AND team_id=? AND state='previewed'",
                      (store.now(), ask_id, team))
            _set_ask(store, c, ask, 'cancelled', 'cancelled')
            return out('cancelled')
        if role == 'preview':
            if action == 'cancel':
                c.execute("UPDATE question_ask_drafts SET state='cancelled',content='',updated_at=? WHERE ask_id=? AND team_id=? AND draft_no=? "
                          "AND state='previewed'", (store.now(), ask_id, team, n))
                return out('cancelled')
            if c.execute("UPDATE question_ask_drafts SET state='shared',updated_at=? WHERE ask_id=? AND team_id=? AND draft_no=? AND state='previewed'",
                         (store.now(), ask_id, team, n)).rowcount != 1:
                return out('stale')
            fresh = _set_ask(store, c, ask, 'shared')
            _live(store, c, fresh, ('shared',))
            _queue(store, c, fresh, 'forward', n)
            return out('shared')
        if role in ('leader', 'forward'):
            if action in ('resolve', 'dismiss'):
                if linked:
                    return out('needs_channel')
                outcome = 'resolved' if action == 'resolve' else 'dismissed'
                scope = ExecutionScope(guild, team, 'user', actor, 'interaction:' + event_id, (ask['source_id'],))
                try:                                          # the shared CAS: a closed / re-versioned subject or a non-leader changes nothing
                    _adapter(ask).close(store, c, scope, ask, outcome)
                except StorageError:
                    return out('stale')
            else:
                outcome = 'deferred'
            _set_ask(store, c, ask, 'decided', outcome)
            return out(outcome)
        if action == 'cancel':                                # consent: cancel means no post at all
            _set_ask(store, c, ask, 'cancelled', 'cancelled')
            return out('cancelled')
        fresh = _set_ask(store, c, ask, 'asked', 'asked')
        _live(store, c, fresh, ('asked',))
        _queue(store, c, fresh, 'public')
        return out('asked')


def controls(store, delivery_id, token):
    """Outbox ``content`` hook: the button data of the leased delivery being sent, or None. Buttons only for an ask message whose proof and
    liveness hold right now (``delivery_content`` re-verifies them); a subject linked to a proposal offers ``defer`` only."""
    with store.connection() as c:
        d = c.execute('SELECT * FROM deliveries WHERE id=? AND lease_token=?', (delivery_id, token)).fetchone()
        fixed = _proof(c, d) if d else None
        if fixed is None or fixed.get('role') not in ACTIONS:
            return None
    store.delivery_content(delivery_id, token)
    with store.connection() as c:
        ask = _row(c, fixed['ask_id'], d['team_id'])
        if ask is None:
            return None
        linked = _adapter(ask).subject(c, ask)['linked']
        actions = ['defer'] if fixed['role'] in ('leader', 'forward') and linked else list(ACTIONS[fixed['role']])
        return {'kind': KIND, 'ask_id': ask['id'], 'role': fixed['role'], 'draft_no': fixed['draft_no'], 'actions': actions}
