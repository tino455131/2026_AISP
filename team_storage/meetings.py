"""P27: durable text-meeting lifecycle (start / end) on the existing ``meetings`` table, plus the bounded input query P28 will use.

Nothing here reads, parses or judges any wording. The caller (a trusted Discord ingress) hands over a typed action chosen by the
MODEL, the verified event scope (one ``message:<snowflake>`` event, one source) and the message ID of that same event; this module
validates the typed facts and executes inside ONE ``BEGIN IMMEDIATE`` transaction:

* actor = the CURRENT ``teams.leader_user_id`` (active member), read inside the transaction (never a cached role);
* guild / team / source row (present, a text channel or a thread: a thread is its own source with its own parent, never its parent's);
* the boundary is the event's own message: its stored human row (if any) must belong to that actor and source, be neither
  edited nor deleted, and its snowflake gives the pinned time (``event_instant``) - no wall clock;
* currentness: a start must be newer than every start/end already recorded for the source, an end newer than the live start,
  so an older redelivered message can never reopen or close a different meeting;
* one live meeting per (team, source) is enforced by the existing ``one_active_meeting`` unique index; sources are independent;
* idempotency: ONE ``operation_requests`` row per Discord event (key ``text-meeting:<event>``), written in the same transaction
  as the meeting change, holding a sealed record (actor, scope, outcome, pinned meeting version). The exact event is answered
  from that record, also a no-op, and also when a later model call picks the OTHER action for the same event (no cross-action replay).

No task, summary, artifact or delivery row is written, and ``meeting_inputs`` is not used (message bodies are never copied). The ONLY
extra write is the optional P28 job row of a NEW meeting: when (and only when) the live path installed ``summarizing(hook)``, the
hook queues the durable summary job in the same transaction that ends the meeting (``meeting_summary_jobs.enqueue``).
"""
import contextlib
import contextvars
import json
from collections.abc import Mapping

from .access_policy import SourceAccessResult
from .authority import is_current_leader
from .common import StorageError, canonical, digest, identity, utc
from .task_resolution import event_instant
from .tool_operations import ExecutionScope

TOOL = 'text_meeting_v1'
ACTIONS = ('start', 'end')
# A thread is its own source. A private thread qualifies only as ITSELF (its own row, matching kind + parent, fresh actor+bot
# grant by the caller); a parent channel never reads its child's messages (history rows are keyed by the message's own channel).
SOURCE_KINDS = ('text_channel', 'public_thread', 'private_thread')
THREAD_KINDS = ('public_thread', 'private_thread')
ENDED_STATES = ('ended', 'processing', 'summarized', 'retry_pending')
INPUT_LIMIT = 2000
_BLANK = ' \t\r\n'
_PREFIX = 'text-meeting:message:'
# Trusted-backend pins taken BEFORE the model ran (see ``lookup``). Carried in the context (copied into ``to_thread``) so that
# ``control``'s signature stays the offline one; the live entry (meeting_runtime) always sets them, offline callers never do.
_PINS = contextvars.ContextVar('text_meeting_pins', default=None)
# P28: the durable summary-job hook of the LIVE end path. ``hook(store, c, scope, meeting_row) -> bool`` runs inside the SAME
# transaction that ends a NEW meeting (so a job can only ever exist for a meeting this very call ended); True = a job was queued.
# Unset everywhere else (every offline caller): ending a meeting then writes no job and the reply says nothing was queued.
_SUMMARY = contextvars.ContextVar('text_meeting_summary_hook', default=None)


@contextlib.contextmanager
def pinned(pins):
    token = _PINS.set(pins)
    try:
        yield
    finally:
        _PINS.reset(token)


@contextlib.contextmanager
def summarizing(hook):
    token = _SUMMARY.set(hook)
    try:
        yield
    finally:
        _SUMMARY.reset(token)


def _snowflake(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise StorageError('INVALID_ARGUMENT')
    text = str(value)
    if not text.isascii() or not text.isdecimal() or int(text) <= 0:
        raise StorageError('INVALID_ARGUMENT')
    return int(text)


def _view(row):
    return {'id': row['id'], 'version': row['version'], 'started_at': row['started_at'], 'ended_at': row['ended_at'],
            'start_message_id': row['start_message_id'], 'end_message_id': row['end_message_id']}


def _mac(store, body):
    """Keyed seal (the store's existing ``private_digest``): a holder of only the DB file cannot forge a record."""
    from .private_chat import private_digest
    return private_digest(store, 'text-meeting-seal-v1\x00' + canonical(body))


def _record(store, scope, action, outcome, source, kind, epoch, at, meeting):
    body = {'v': 1, 'tool': TOOL, 'action': action, 'outcome': outcome, 'event': scope.event_key, 'actor': scope.actor_id,
            'team': scope.team_id, 'source': source, 'source_kind': kind, 'epoch': epoch, 'at': at, 'meeting': meeting}
    return {**body, 'seal': _mac(store, body)}


def _reuse(store, c, prior, scope, binding, source, kind, parent):
    """The exact event again: the sealed record is the answer. Anything that does not verify (seal, actor, scope, source
    still present with the same kind/parent, the referenced meeting still on that source) fails closed."""
    try:
        record = json.loads(prior['result_json'] or '')
    except ValueError:
        record = None
    if (not isinstance(record, dict) or prior['tool_name'] != TOOL or prior['state'] != 'completed'
            or prior['actor_id'] != scope.actor_id or prior['request_digest'] != binding
            or record.get('seal') != _mac(store, {k: v for k, v in record.items() if k != 'seal'})
            or record.get('event') != scope.event_key or record.get('actor') != scope.actor_id
            or record.get('team') != scope.team_id or record.get('source') != source
            or record.get('source_kind') != kind):
        raise StorageError('VERSION_CONFLICT')
    _source(c, scope, kind, parent)
    shown = record.get('meeting')
    if shown is not None and (not isinstance(shown, dict) or c.execute(
            'SELECT 1 FROM meetings WHERE id=? AND team_id=? AND source_id=?', (shown.get('id'), scope.team_id, source)).fetchone() is None):
        raise StorageError('INVALID_EVIDENCE')
    return {**record, 'replayed': True}


def _source(c, scope, kind, parent):
    """(teams row, sources row) of the request's one source: team in this guild, source present, kind exactly as declared,
    a thread only with its own parent."""
    team, source = scope.team_id, scope.source_ids[0]
    head = c.execute('SELECT guild_id,version,leader_user_id FROM teams WHERE id=?', (team,)).fetchone()
    src = c.execute('SELECT * FROM sources WHERE id=? AND team_id=?', (source, team)).fetchone()
    if (head is None or head['guild_id'] != scope.guild_id or src is None or src['availability'] != 'present'
            or src['kind'] not in SOURCE_KINDS or src['kind'] != kind
            or (src['kind'] in THREAD_KINDS and (not str(parent or '') or str(parent) != str(src['parent_channel_id'] or '')))):
        raise StorageError('INVALID_EVIDENCE')
    return head, src


def _answered(c, scope):
    """True when this event already has a prepared/delivered reply (a QA answer): it must never be turned into a meeting write."""
    return c.execute('SELECT 1 FROM deliveries WHERE id=? AND team_id=?',
                     (identity(scope.guild_id, 'reply', scope.event_key), scope.team_id)).fetchone() is not None


def _live(c, team, source):
    return c.execute("SELECT * FROM meetings WHERE team_id=? AND source_id=? AND state='active'", (team, source)).fetchone()


def lookup(store, scope, *, source_kind, parent_channel_id=None, expected_identity=None):
    """Light DB-only read BEFORE any model call (no network, no wording). -> ``{'prior', 'answered', 'pins'}``:

    * ``prior``: the verified sealed record when this event already has a meeting receipt (answer it, never call a model);
    * ``answered``: this event already has a non-meeting reply (no meeting mutation is ever allowed for it);
    * ``pins``: the leader epoch (from ``expected_identity`` = the identity the request already carries, re-checked equal to the
      current row) and the live meeting (id, version) or None, to be matched again inside the write transaction. None when the
      identity cannot be pinned (the live entry then offers no tool)."""
    if not isinstance(scope, ExecutionScope) or scope.actor_kind != 'user' or len(scope.source_ids) != 1:
        raise StorageError('INVALID_ARGUMENT')
    team, source = scope.team_id, scope.source_ids[0]
    key = 'text-meeting:' + scope.event_key
    binding = digest({'event': scope.event_key, 'actor': scope.actor_id, 'team': team, 'source': source})
    with store.connection() as c:
        prior = c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=?', (team, key)).fetchone()
        if prior is not None:
            return {'prior': _reuse(store, c, prior, scope, binding, source, source_kind, parent_channel_id), 'answered': False, 'pins': None}
        try:
            head, _ = _source(c, scope, source_kind, parent_channel_id)
        except StorageError:                    # an unusable source just means no meeting tool (never breaks ordinary QA)
            return {'prior': None, 'answered': False, 'pins': None}
        answered = _answered(c, scope)
        pin = expected_identity if isinstance(expected_identity, Mapping) else {}
        if (answered or pin.get('state') != 'active' or type(pin.get('version')) is not int
                or pin.get('leader_user_id') != head['leader_user_id'] or pin['version'] != head['version']):
            return {'prior': None, 'answered': answered, 'pins': None}
        live = _live(c, team, source)
        return {'prior': None, 'answered': False,
                'pins': {'leader': head['leader_user_id'], 'version': head['version'],
                         'live': None if live is None else [live['id'], live['version']]}}


def _pinned(pins, head, live):
    """Strict: the exact leader epoch and the exact live meeting the request was admitted under."""
    return (isinstance(pins, dict) and type(pins.get('version')) is int and pins.get('version') == head['version']
            and pins.get('leader') == head['leader_user_id']
            and pins.get('live') == (None if live is None else [live['id'], live['version']]))


def _noop_floor(c, team, source):
    """Newest event whose recorded outcome was a no-op end on this source (it left no meeting row, but an older start
    delivered after it must not reopen what that end already answered)."""
    return c.execute(
        "SELECT MAX(CAST(substr(idempotency_key,?) AS INTEGER)) FROM operation_requests WHERE team_id=? AND tool_name=? "
        "AND idempotency_key>=? AND idempotency_key<? AND json_extract(result_json,'$.source')=? "
        "AND json_extract(result_json,'$.outcome')='none_active'",
        (len(_PREFIX) + 1, team, TOOL, _PREFIX, _PREFIX[:-1] + ';', source)).fetchone()[0] or 0


def _boundary(c, guild, channel, actor, mid):
    """None = the event's own stored, live, unedited human row; else a reason. A row of another author/source is refused.
    Structural comparison of IDs and flags only."""
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'messages', 'deleted_messages'} <= tables:
        return 'unverified'
    row = c.execute('SELECT * FROM messages WHERE message_id=?', (mid,)).fetchone()
    if row is None:
        return 'unverified'
    if str(row['user_id']) != actor or str(row['channel_id']) != channel or str(row['guild_id']) != guild:
        raise StorageError('INVALID_EVIDENCE')
    columns = set(row.keys())
    if (('deleted_at' in columns and row['deleted_at'] is not None)
            or c.execute('SELECT 1 FROM deleted_messages WHERE guild_id=? AND message_id=?', (int(guild), mid)).fetchone()):
        return 'deleted'
    if row['edited_at'] is not None:
        return 'edited'
    return None


def control(store, scope, action, *, message_id, source_kind, parent_channel_id=None):
    """Execute the model-chosen ``action`` for this one event. Returns the sealed record (``outcome`` tells what happened).

    Outcomes: started | ended | already_active | none_active | stale | role_denied (all recorded in the event ledger) and
    unverified | edited | deleted (nothing written, not recorded: the boundary message cannot be trusted as it is now) and
    answered | changed (nothing written, not recorded: the event already has a non-meeting reply / the leader epoch or live
    meeting differs from the pins the live entry took before the model ran; see ``pinned``).
    Typed refusals raise StorageError and roll everything back."""
    if (action not in ACTIONS or not isinstance(scope, ExecutionScope) or scope.actor_kind != 'user'
            or len(scope.source_ids) != 1):
        raise StorageError('INVALID_ARGUMENT')
    mid = _snowflake(message_id)
    if scope.event_key != 'message:%d' % mid:
        raise StorageError('INVALID_ARGUMENT')
    team, actor, source = scope.team_id, scope.actor_id, scope.source_ids[0]
    at = utc(event_instant(scope.event_key))
    key = 'text-meeting:' + scope.event_key
    binding = digest({'event': scope.event_key, 'actor': actor, 'team': team, 'source': source})
    with store.connection(write=True) as c:
        prior = c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=?', (team, key)).fetchone()
        if prior is not None:
            return _reuse(store, c, prior, scope, binding, source, source_kind, parent_channel_id)
        head, src = _source(c, scope, source_kind, parent_channel_id)
        live = _live(c, team, source)
        pins = _PINS.get()
        unrecorded = 'answered' if _answered(c, scope) else (
            'changed' if pins is not None and not _pinned(pins, head, live) else None)
        if unrecorded is None:
            unrecorded = _boundary(c, scope.guild_id, src['channel_id'], actor, mid)
        if unrecorded is not None:
            return {**_record(store, scope, action, unrecorded, source, src['kind'], head['version'], at, None), 'replayed': False}
        member = c.execute("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND membership_state='active'",
                           (team, actor)).fetchone()
        a, b = c.execute('SELECT MAX(CAST(start_message_id AS INTEGER)),MAX(CAST(end_message_id AS INTEGER)) FROM meetings '
                         'WHERE team_id=? AND source_id=?', (team, source)).fetchone()
        floor = max(a or 0, b or 0, _noop_floor(c, team, source))
        meeting = None
        queued = False
        if member is None or not is_current_leader(c, team, actor):
            outcome = 'role_denied'
        elif action == 'start':
            if mid <= floor:
                outcome, meeting = 'stale', live
            elif live is not None:
                outcome, meeting = 'already_active', live
            else:
                rid = identity(team, 'text-meeting', source, str(mid))
                store.resource(c, rid, team, 'meeting', sources=[source])
                store.insert(c, 'meetings', id=rid, team_id=team, source_id=source, started_by=actor, started_at=at,
                             start_message_id=str(mid), state='active', version=1)
                outcome, meeting = 'started', c.execute('SELECT * FROM meetings WHERE id=?', (rid,)).fetchone()
        elif live is None:
            outcome = 'none_active'
        elif mid <= int(live['start_message_id']):
            outcome, meeting = 'stale', live
        else:
            changed = c.execute("UPDATE meetings SET state='ended',ended_by=?,ended_at=?,end_message_id=?,version=version+1 "
                                "WHERE id=? AND team_id=? AND source_id=? AND state='active' AND version=?",
                                (actor, at, str(mid), live['id'], team, source, live['version'])).rowcount
            if changed != 1:
                raise StorageError('VERSION_CONFLICT')
            outcome, meeting = 'ended', c.execute('SELECT * FROM meetings WHERE id=?', (live['id'],)).fetchone()
            hook = _SUMMARY.get()
            queued = bool(hook is not None and hook(store, c, scope, meeting))
        view = _view(meeting) if meeting is not None else None
        if queued:
            view = {**view, 'summary': 'queued'}          # sealed with the record: a replayed reply stays truthful
        record = _record(store, scope, action, outcome, source, src['kind'], head['version'], at, view)
        now = store.now()
        store.insert(c, 'operation_requests', id=identity(team, key), team_id=team, idempotency_key=key, tool_name=TOOL,
                     actor_kind='user', actor_id=actor, request_digest=binding, state='completed',
                     result_resource_id=meeting['id'] if meeting is not None else None, result_json=canonical(record),
                     created_at=now, completed_at=now)
    return {**record, 'replayed': False}


def meeting_inputs(store, scope, grant, meeting_id, *, bot_user_ids=(), limit=INPUT_LIMIT):
    """The ONLY bounded input contract for a later summary (P28): human-authored, non-deleted, non-empty text of ONE ended
    meeting's own source with ``start_message_id < id < end_message_id`` (strict, numeric). Bodies are read from the existing
    history table and are never copied.

    ``grant`` must be the caller's FRESH live ``SourceAccessResult`` (actor + bot) for exactly ``scope.source_ids``; this module
    does not talk to Discord. Bot outputs are excluded structurally: authors in ``bot_user_ids`` and every message ID the bot
    itself delivered. At most ``limit`` (<= INPUT_LIMIT) rows are returned; ``truncated`` says more exist in range.
    Legacy data note: history rows carry no thread flag; they are keyed by the message's OWN channel id, so a parent channel
    never reads its child thread's rows. A private thread is accepted only as itself (its own source row), under the caller's
    fresh actor+bot grant for exactly that source."""
    if (not isinstance(scope, ExecutionScope) or scope.actor_kind != 'user' or len(scope.source_ids) != 1
            or type(grant) is not SourceAccessResult or type(limit) is not int or not 1 <= limit <= INPUT_LIMIT
            or isinstance(bot_user_ids, (str, bytes))):
        raise StorageError('INVALID_ARGUMENT')
    grant.require(scope.source_ids)
    bots = tuple(_snowflake(b) for b in bot_user_ids)
    source = scope.source_ids[0]
    with store.connection() as c:
        meeting = c.execute('SELECT * FROM meetings WHERE id=? AND team_id=? AND source_id=?',
                            (meeting_id, scope.team_id, source)).fetchone()
        if meeting is None:
            raise StorageError('NOT_FOUND')
        src = c.execute("SELECT s.channel_id,s.kind FROM sources s JOIN teams t ON t.id=s.team_id WHERE s.id=? AND s.team_id=? "
                        "AND t.guild_id=? AND s.availability='present'", (source, scope.team_id, scope.guild_id)).fetchone()
        if (src is None or src['kind'] not in SOURCE_KINDS or meeting['state'] not in ENDED_STATES
                or not meeting['end_message_id']):
            raise StorageError('INVALID_EVIDENCE')
        start, end = int(meeting['start_message_id']), int(meeting['end_message_id'])
        if not 0 < start < end:
            raise StorageError('INVALID_EVIDENCE')
        if c.execute("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND membership_state='active'",
                     (scope.team_id, scope.actor_id)).fetchone() is None:
            raise StorageError('ROLE_REQUIRED')
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'messages', 'deleted_messages'} <= tables:
            raise StorageError('INVALID_EVIDENCE')
        columns = {r[1] for r in c.execute('PRAGMA table_info(messages)')}
        if 'deleted_at' not in columns:
            raise StorageError('INVALID_EVIDENCE')
        # Both boundary messages must still exist as the recorded actor's live, unedited rows of THIS source: an edited,
        # deleted, foreign or absent boundary makes the range untrustworthy (the live meeting itself is never affected).
        for boundary, who in ((start, meeting['started_by']), (end, meeting['ended_by'])):
            row = c.execute('SELECT user_id,channel_id,guild_id,edited_at,deleted_at FROM messages WHERE message_id=?', (boundary,)).fetchone()
            if (row is None or str(row['user_id']) != str(who) or int(row['channel_id']) != int(src['channel_id'])
                    or int(row['guild_id']) != int(scope.guild_id) or row['edited_at'] is not None or row['deleted_at'] is not None
                    or c.execute('SELECT 1 FROM deleted_messages WHERE guild_id=? AND message_id=?',
                                 (int(scope.guild_id), boundary)).fetchone()):
                raise StorageError('INVALID_EVIDENCE')
        marks = ','.join('?' for _ in bots)
        rows = c.execute(
            'SELECT m.message_id,m.user_id,m.content,m.created_at,m.edited_at FROM messages m '
            'WHERE m.guild_id=? AND m.channel_id=? AND m.message_id>? AND m.message_id<? AND m.deleted_at IS NULL '
            "AND length(trim(m.content,?))>0 "
            'AND NOT EXISTS(SELECT 1 FROM deleted_messages d WHERE d.guild_id=m.guild_id AND d.message_id=m.message_id) '
            'AND NOT EXISTS(SELECT 1 FROM deliveries dl WHERE dl.team_id=? AND dl.provider_message_id=CAST(m.message_id AS TEXT)) '
            + ('AND m.user_id NOT IN (%s) ' % marks if bots else '')
            + 'ORDER BY m.message_id LIMIT ?',
            (int(scope.guild_id), int(src['channel_id']), start, end, _BLANK, scope.team_id, *bots, limit + 1)).fetchall()
    kept = rows[:limit]
    return {'meeting_id': meeting_id, 'source_id': source, 'after_message_id': str(start), 'before_message_id': str(end),
            'messages': [{'message_id': str(r['message_id']), 'author_id': str(r['user_id']), 'content': r['content'],
                          'created_at': r['created_at'], 'edited_at': r['edited_at']} for r in kept],
            'truncated': len(rows) > limit}
