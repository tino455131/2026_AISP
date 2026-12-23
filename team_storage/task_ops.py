"""Checked storage operations behind TOOL06/07/08/10 (update, progress, progress read, listing).

Everything here is a TRUSTED adapter API: the actor, team, sources, versions and confirmation come from the backend
``ExecutionScope`` and fresh live source grants (``allowed_source_ids``), never from model input. Each write is ONE
transaction. The low-level ``TaskMixin`` methods (update_task, record_progress, ...) keep their old behaviour; this
module only calls their in-transaction bodies after adding the checks the tools need.

Blind spots (see docs/task-tool-handoff.md): live Discord ACL cannot run inside a DB transaction, so the live grant is
taken just before the write and the write re-validates the pinned source history versions and the captured command; a
revocation between the two is not visible to storage. Nothing here schedules, replans or sends anything (P22 stays out).
"""
import base64
import hmac
import json
import re
from dataclasses import dataclass, replace

from .authority import (DRAFT_PROOF, PROGRESS_POLICY, current_leader, guard_progress_apply, is_current_leader, leader_epoch,
                        progress_visible, task_reader, verified_draft_proof)
from .common import StorageError, canonical, digest, identity, utc
from .evidence import ProjectSnapshot, validate_current_ref
from .membership import require_member
from .private_chat import private_digest
from .task_status import CLOSED, OPEN, STATUSES      # the single status policy (still exported from here)

CURSOR_DOMAIN = 'task-list-cursor-v1'     # separate HMAC domain: never confusable with other private_digest uses
CURSOR_MAX_CHARS = 400
MENTION = re.compile(r'<@!?([1-9][0-9]{0,19})>')
EVENT = re.compile(r'message:([1-9][0-9]*)')
DATA_KEYS = {'status', 'shared_text', 'blockers', 'estimated_completion_at'}
# RFC 3339 date-time: ASCII digits, 'T' separator, mandatory 'Z' or numeric offset. datetime.fromisoformat alone also accepts
# other separators, week dates, offset-less values and more, so the shape is checked first.
#  - clock fields are range-checked here (hour 00-23, minute/second 00-59; no leap second), offsets are 00..23:00..59;
#  - the fraction is at most 3 digits: the database stores MILLISECONDS, so a finer value would be silently truncated and a
#    strictly-later instant could compare as "equal". Sub-millisecond input is refused, never rounded (documented contract).
RFC3339 = re.compile(r'([0-9]{4}-[0-9]{2}-[0-9]{2})[Tt]([01][0-9]|2[0-3]):([0-5][0-9]):([0-5][0-9])(?:\.([0-9]{1,3}))?'
                     r'(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])')


def rfc3339(value):
    """Strict RFC 3339 instant with millisecond precision -> the canonical UTC string, or INVALID_ARGUMENT (never a lenient
    ISO 8601 guess, never an out-of-range offset normalized into another one, never an overflow past year 1..9999)."""
    match = RFC3339.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise StorageError('INVALID_ARGUMENT', 'Timestamp must be RFC 3339 date-time (millisecond precision) with Z or an offset')
    date, hour, minute, second, fraction = match.groups()
    zone = value[match.end(5) if fraction else match.end(4):].upper()
    text = f'{date}T{hour}:{minute}:{second}.{(fraction or "").ljust(3, "0")}{zone}'
    try:
        return utc(text)
    except OverflowError:
        raise StorageError('INVALID_ARGUMENT', 'Timestamp is outside the supported range') from None
PAYLOAD_KEYS = {'data', 'sources', 'destinations', 'task_id', 'base_version', 'source_versions'}


# ------------------------------------------------------------------------------------------------ cursor (TOOL10)

def _mac(store, bind, key):
    return private_digest(store, CURSOR_DOMAIN + '\x00' + canonical({'bind': bind, 'key': key}))


SORTS = ('due_asc', 'due_desc')
QUERY_VERSION = 2          # bumped with the filter set: a cursor / saved page of an older shape never matches (fails closed)


@dataclass(frozen=True)
class ListQuery:
    """ONE normalized TOOL10 query, shared by the channel listing, the source-free DM listing, the cursor binding, the saved
    page handoff and the rendered header. ``statuses`` None = no status filter (backend-internal scans for lookup/mutation only;
    the model-facing listing always resolves a non-empty set). ``owner`` is a trusted Discord id (never model input).
    ``snapshot`` is the sealed 'now' of an overdue query: it travels INSIDE the cursor (MAC'd), never in the bind."""
    list_scope: str = 'my_tasks'
    statuses: tuple | None = None
    owner: str | None = None
    due_after: str | None = None          # inclusive (>=)
    due_before: str | None = None         # exclusive (<)
    overdue: bool | None = None           # None = no overdue filter; True/False only ever over OPEN tasks
    sort: str = 'due_asc'
    snapshot: str | None = None

    def bind(self, scope):
        """What a cursor is bound to: team, actor and EVERY filter and the sort (never the page size, never the snapshot)."""
        return {'v': QUERY_VERSION, 'team': scope.team_id, 'actor': scope.actor_id, 'scope': self.list_scope,
                'statuses': None if self.statuses is None else list(self.statuses), 'owner': self.owner,
                'due_after': self.due_after, 'due_before': self.due_before, 'overdue': self.overdue, 'sort': self.sort}

    def filters(self):
        """The filters a model may re-send to continue a page. The owner is NEVER here: its u-ref is only valid in one request."""
        return {'list_scope': self.list_scope, 'statuses': None if self.statuses is None else list(self.statuses),
                'due_after': self.due_after, 'due_before': self.due_before, 'overdue': self.overdue, 'sort_by': self.sort}


def resolve_query(args, *, owner=None):
    """Model arguments (``ListTasksArgs`` shape; missing new keys are tolerated) -> ``ListQuery``. Pure normalization, no text is
    read. Statuses: ``statuses``, else the legacy single ``status`` alias (both must agree), else the DEFAULT open work
    (in_progress + blocked); closed history only when asked for explicitly. An overdue filter only ever covers OPEN tasks (a
    purely closed selection with it is contradictory -> INVALID_ARGUMENT). ``owner`` is the already-redeemed trusted id."""
    status, statuses = getattr(args, 'status', None), getattr(args, 'statuses', None)
    if status is not None and statuses is not None and set(statuses) != {status}:
        raise StorageError('INVALID_ARGUMENT')
    chosen = list(statuses) if statuses is not None else [status] if status is not None else list(OPEN)
    overdue = getattr(args, 'overdue', None)
    if not chosen or any(s not in STATUSES for s in chosen) or (overdue is not None and type(overdue) is not bool):
        raise StorageError('INVALID_ARGUMENT')
    if overdue is not None:
        chosen = [s for s in chosen if s in OPEN]
        if not chosen:
            raise StorageError('INVALID_ARGUMENT')
    due_after = getattr(args, 'due_after', None)
    due_before = getattr(args, 'due_before', None)
    after = rfc3339(due_after) if due_after is not None else None
    before = rfc3339(due_before) if due_before is not None else None
    if after is not None and before is not None and after >= before:
        raise StorageError('INVALID_ARGUMENT', 'due_after must be earlier than due_before')
    sort = getattr(args, 'sort_by', None) or 'due_asc'
    if sort not in SORTS:
        raise StorageError('INVALID_ARGUMENT')
    return ListQuery(getattr(args, 'list_scope', None) or 'my_tasks', tuple(sorted(set(chosen))), None if owner is None else str(owner),
                     after, before, overdue, sort)


def cursor_bind(scope, query):
    return query.bind(scope)


def seal_cursor(store, bind, key, snapshot=None):
    mac_key = [key[0], key[1]] + ([snapshot] if snapshot is not None else [])
    body = {'k': [key[0], key[1]], 'm': _mac(store, bind, mac_key)}
    if snapshot is not None:
        body['s'] = snapshot
    return base64.urlsafe_b64encode(canonical(body).encode('utf-8')).decode('ascii').rstrip('=')


CURSOR_ALPHABET = re.compile(r'[A-Za-z0-9_-]{1,%d}' % CURSOR_MAX_CHARS)


def open_cursor(store, bind, token):
    """-> (due_at, task_id); see ``open_cursor_full``."""
    return open_cursor_full(store, bind, token)[0]


def open_page(store, scope, query, token):
    """-> (query with its overdue snapshot, keyset position | None). The snapshot of an overdue query is taken ONCE on the first
    page and then only read back from the sealed cursor, so the boundary never moves between pages. A cursor of an overdue query
    without a snapshot is refused."""
    key, snap = (None, None) if token is None else open_cursor_full(store, query.bind(scope), token)
    if query.overdue is None:
        snap = None
    elif token is None:
        snap = store.now()
    elif snap is None:
        raise StorageError('INVALID_ARGUMENT')
    return replace(query, snapshot=snap), key


def open_cursor_full(store, bind, token):
    """-> ((due_at, task_id), snapshot | None). Only the CANONICAL encoding of a token this service sealed is accepted: strict
    URL-safe alphabet (no padding, no stray characters), the exact re-encoding of its bytes (no alternative trailing bits), the
    exact canonical JSON of its body, and a valid keyed MAC (over the bind, the key and the snapshot). Anything else is
    INVALID_ARGUMENT, never partial data."""
    try:
        if not isinstance(token, str) or not CURSOR_ALPHABET.fullmatch(token):
            raise ValueError
        raw = base64.urlsafe_b64decode(token + '=' * (-len(token) % 4))
        if base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=') != token:
            raise ValueError
        body = json.loads(raw)
        if not isinstance(body, dict) or canonical(body).encode('utf-8') != raw:
            raise ValueError
        key, mac, snap = body['k'], body['m'], body.get('s')
        if (set(body) not in ({'k', 'm'}, {'k', 'm', 's'}) or not isinstance(key, list) or len(key) != 2
                or any(not isinstance(part, str) or not part for part in key) or not isinstance(mac, str)
                or ('s' in body and (not isinstance(snap, str) or not snap))):
            raise ValueError
        if not hmac.compare_digest(mac, _mac(store, bind, key + ([snap] if snap is not None else []))):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise StorageError('INVALID_ARGUMENT') from None
    return (key[0], key[1]), snap


# ------------------------------------------------------------------------------------------------ listing (TOOL10)

def _role(c, store, scope, list_scope):
    require_member(c, scope.team_id, scope.actor_id)
    if list_scope == 'team_tasks':
        store.leader(c, scope.team_id, scope.actor_id)
    elif list_scope != 'my_tasks':
        raise StorageError('INVALID_ARGUMENT')


def _query(list_scope, status, due_before, query):
    """The ``ListQuery`` of a call: the given one, or the legacy (list_scope, single status, due_before) keywords that the
    backend-internal all-status scans (title lookup, choices) still use."""
    if query is not None:
        return query
    return ListQuery(list_scope or 'my_tasks', None if status is None else (status,),
                     due_before=rfc3339(due_before) if due_before is not None else None)


def _filters(scope, q, after):
    if q.statuses is not None and (not q.statuses or any(s not in STATUSES for s in q.statuses)):
        raise StorageError('INVALID_ARGUMENT')
    if q.overdue is not None and not q.snapshot:
        raise StorageError('INVALID_ARGUMENT')
    where, args = ['t.team_id=?'], [scope.team_id]
    if q.list_scope == 'my_tasks':
        where.append('(t.owner_user_id=? OR EXISTS (SELECT 1 FROM task_collaborators k WHERE k.task_id=t.id AND k.team_id=t.team_id AND k.user_id=?))')
        args += [scope.actor_id, scope.actor_id]
    if q.owner is not None:
        where.append('t.owner_user_id=?'); args.append(q.owner)          # only ever NARROWS the already authorized set
    if q.statuses is not None:
        where.append('t.status IN (' + ','.join('?' for _ in q.statuses) + ')'); args += list(q.statuses)
    if q.overdue is not None:                                           # statuses are already OPEN only (resolve_query)
        where.append('t.due_at<?' if q.overdue else 't.due_at>=?'); args.append(q.snapshot)
    if q.due_after is not None:
        where.append('t.due_at>=?'); args.append(q.due_after)            # inclusive
    if q.due_before is not None:
        where.append('t.due_at<?'); args.append(q.due_before)            # strictly earlier: a task due exactly then is excluded
    if after is not None:
        sign = '<' if q.sort == 'due_desc' else '>'
        where.append(f'(t.due_at{sign}? OR (t.due_at=? AND t.id{sign}?))'); args += [after[0], after[0], after[1]]
    return where, args


def list_candidates(store, scope, *, list_scope=None, status=None, due_before=None, after=None, batch, query=None):
    """One READ-ONLY batch ordered by (due_at, task_id) (``query.sort``) strictly after ``after``. The role is checked before any
    row is read: a non-leader asking for team_tasks gets ROLE_REQUIRED and no data. Only formal tasks (never proposals/drafts)."""
    q = _query(list_scope, status, due_before, query)
    with store.connection() as c:
        _role(c, store, scope, q.list_scope)
        where, args = _filters(scope, q, after)
        order = 't.due_at DESC,t.id DESC' if q.sort == 'due_desc' else 't.due_at,t.id'
        rows = c.execute('SELECT t.id,t.title,t.status,t.due_at,t.version FROM tasks t WHERE ' + ' AND '.join(where)
                         + ' ORDER BY ' + order + ' LIMIT ?', (*args, batch)).fetchall()
        return [{'task_id': r['id'], 'title': r['title'], 'status': r['status'], 'due_at': r['due_at'], 'version': r['version'],
                 'sources': tuple(store.source_ids(c, r['id'], scope.team_id))} for r in rows], store.now()


def recheck_rows(store, scope, *, list_scope=None, status=None, due_before=None, rows, query=None):
    """After the live ACL awaits: ONE read snapshot re-verifies the role and, for every row about to be returned, that it
    still matches the filters AND is exactly what the scan saw (same version, due date and sources). Losing the role raises
    ROLE_REQUIRED. A row that moved or no longer qualifies is DROPPED from the result; the caller treats any drop as a stale
    scan and rescans from the original cursor -- a changed row is never returned in a position the scan did not give it."""
    q = _query(list_scope, status, due_before, query)
    with store.connection() as c:
        _role(c, store, scope, q.list_scope)
        if not rows:
            return [], store.now()
        where, args = _filters(scope, q, None)
        marks = ','.join('?' for _ in rows)
        fresh = {r['id']: r for r in c.execute('SELECT t.id,t.title,t.status,t.due_at,t.version,t.owner_user_id FROM tasks t WHERE '
                                               + ' AND '.join(where) + ' AND t.id IN (' + marks + ')',
                                               (*args, *[r['task_id'] for r in rows]))}
        out = []
        for row in rows:
            now_row = fresh.get(row['task_id'])
            if (now_row is None or now_row['version'] != row['version'] or now_row['due_at'] != row['due_at']
                    or tuple(store.source_ids(c, row['task_id'], scope.team_id)) != row['sources']):
                continue
            # owner + channel ids of THIS snapshot (P47 plain list rendering); backend-only, never a model argument
            channels = tuple(str(x[0]) for s in row['sources'] for x in c.execute(
                "SELECT channel_id FROM sources WHERE id=? AND team_id=? AND availability='present'", (s, scope.team_id)))
            out.append({**row, 'title': now_row['title'], 'status': now_row['status'], 'due_at': now_row['due_at'],
                        'version': now_row['version'], 'owner': now_row['owner_user_id'], 'channels': channels})
        return out, store.now()


# ------------------------------------------------------------------------------------------------ candidates (P45)

CANDIDATE_LIMIT = 25          # P52: visible scoped candidates handed to the model (was 5)
MAX_REF_SCAN = 5000


class CandidateRows(list):
    """The candidate rows plus ONE boolean: ``complete`` is False when a further VISIBLE task exists beyond the limit, or the
    scan itself was cut. It never counts or hints at hidden/out-of-scope tasks."""
    complete = True


def candidate_rows(store, scope, *, limit=None):
    """Rows for the P45 opt-in loader: tasks the actor may act on whose EVERY source lies inside the request scope.
    Leader: team tasks; member: own tasks. The viewer, version and primary source are pinned backend-side; owner and due
    date are the stored facts of the same rows (shown only for rows that are authorized for this actor and scope)."""
    limit = CANDIDATE_LIMIT if limit is None else limit
    team, actor = scope.team_id, scope.actor_id
    allowed = set(scope.source_ids)
    with store.connection() as c:
        require_member(c, team, actor)
        is_leader = is_current_leader(c, team, actor)
        rows = c.execute('SELECT id,title,status,version,due_at,owner_user_id FROM tasks WHERE team_id=?'
                         + ('' if is_leader else ' AND owner_user_id=?')
                         + " ORDER BY CASE WHEN status IN ('completed','cancelled') THEN 1 ELSE 0 END,due_at,id LIMIT ?",
                         (team, MAX_REF_SCAN + 1) if is_leader else (team, actor, MAX_REF_SCAN + 1)).fetchall()
        out = CandidateRows()
        if len(rows) > MAX_REF_SCAN:
            out.complete, rows = False, rows[:MAX_REF_SCAN]       # the scan itself was cut: say so, never pretend completeness
        for r in rows:
            sources = store.source_ids(c, r['id'], team)
            if not sources or not set(sources) <= allowed:
                continue
            if len(out) >= limit:
                out.complete = False                              # one more VISIBLE task exists (no hidden count is implied)
                break
            history = {sid: c.execute('SELECT history_version FROM sources WHERE id=? AND team_id=?', (sid, team)).fetchone()[0]
                       for sid in sources}
            out.append({'task_id': r['id'], 'title': r['title'], 'status': r['status'], 'version': r['version'],
                        'source_id': sources[0], 'history': history, 'owner_user_id': r['owner_user_id'], 'due_at': r['due_at']})
        return out


def reference_facts(store, scope, task_id, expected_version):
    """P52 read-only facts of ONE task for a backend receipt, in a single snapshot: the actor must be a member and (leader: any
    team task; member: own task), every source of the task lies inside the request scope, and the version is still the one
    the ref was issued for. An unreadable task is NOT_FOUND (no existence leak); a moved one is VERSION_CONFLICT. No write."""
    team, actor = scope.team_id, scope.actor_id
    with store.connection() as c:
        require_member(c, team, actor)
        row = c.execute('SELECT id,title,status,version,due_at,owner_user_id FROM tasks WHERE id=? AND team_id=?', (task_id, team)).fetchone()
        if row is None or (not is_current_leader(c, team, actor) and row['owner_user_id'] != actor):
            raise StorageError('NOT_FOUND')
        sources = tuple(store.source_ids(c, task_id, team))
        if not sources or not set(sources) <= set(scope.source_ids):
            raise StorageError('NOT_FOUND')
        if row['version'] != expected_version:
            raise StorageError('VERSION_CONFLICT')
        history = {sid: c.execute('SELECT history_version FROM sources WHERE id=? AND team_id=?', (sid, team)).fetchone()[0]
                   for sid in sources}
        return {'task_id': row['id'], 'title': row['title'], 'status': row['status'], 'version': row['version'],
                'due_at': row['due_at'], 'owner': row['owner_user_id'], 'sources': sources, 'history': history}


REF = re.compile(r't[0-9a-f]{12}')
REF_DOMAIN = 'task-ref-v1'


def task_ref(store, scope, task_id, version):
    """Opaque KEYED ref of ONE task at ONE version for ONE actor in ONE team (HMAC over a separate domain label). It is
    unforgeable without the store key, useless to anyone else, and dead as soon as the task changes. The P45 block and the
    listing hand it out; ``resolve_ref`` redeems it, and every tool still re-authorizes everything on use."""
    mac = private_digest(store, REF_DOMAIN + '\x00' + canonical([scope.team_id, scope.actor_id, task_id, version]))
    return 't' + mac.rsplit(':', 1)[-1][:12]


def resolve_ref(store, scope, ref):
    """Redeem a ref issued by the P45 block or the listing: -> pin {'root','version','source_id'} or None. Only tasks this
    actor may act on (leader: team tasks; member: own tasks) whose EVERY source lies inside the request scope, at their CURRENT
    version, are considered; an unknown, forged, foreign-actor, stale-version, out-of-scope or ambiguous ref gives None."""
    if not isinstance(ref, str) or not REF.fullmatch(ref):
        return None
    team, actor = scope.team_id, scope.actor_id
    with store.connection() as c:
        require_member(c, team, actor)
        mine = '' if is_current_leader(c, team, actor) else ' AND owner_user_id=?'
        rows = c.execute('SELECT id,version FROM tasks WHERE team_id=?' + mine + ' ORDER BY id LIMIT ?',
                         (team, MAX_REF_SCAN) if not mine else (team, actor, MAX_REF_SCAN)).fetchall()
        found = [r for r in rows if hmac.compare_digest(task_ref(store, scope, r['id'], r['version']), ref)]
        if len(found) != 1:
            return None
        sources = store.source_ids(c, found[0]['id'], team)
        if not sources or not set(sources) <= set(scope.source_ids):
            return None
        return {'root': found[0]['id'], 'version': found[0]['version'], 'source_id': sources[0]}


def task_state(store, scope, task_id):
    """-> (version, status, owner, sources) of a task in the actor's team, or None. Read-only helper for ``current`` checks."""
    with store.connection() as c:
        row = c.execute('SELECT version,status,owner_user_id FROM tasks WHERE id=? AND team_id=?', (task_id, scope.team_id)).fetchone()
        if not row:
            return None
        return row['version'], row['status'], row['owner_user_id'], tuple(store.source_ids(c, task_id, scope.team_id))


# ------------------------------------------------------------------------------------------------ TOOL06

def _message_id(scope):
    match = EVENT.fullmatch(scope.event_key or '')
    if scope.actor_kind != 'user' or not match:
        raise StorageError('INVALID_EVIDENCE')           # only a real guild message command can edit a task
    return match.group(1)


def event_source(store, scope):
    """The source whose archive holds THIS event's message (and which the request scope contains)."""
    mid = _message_id(scope)
    with store.connection() as c:
        row = c.execute('SELECT channel_id FROM messages WHERE message_id=? AND guild_id=?', (int(mid), int(scope.guild_id))).fetchone()
    source = identity(scope.team_id, 'channel', str(row[0])) if row else None
    if source is None or source not in scope.source_ids:
        raise StorageError('INVALID_EVIDENCE')
    return source


def command_text(store, scope, evidence_id):
    """-> (source_id, full text) of the captured command: actor-authored, THIS event's message, not truncated."""
    mid = _message_id(scope)
    with store.connection() as c:
        row = c.execute('SELECT source_id,message_id,author_id,evidence_excerpt FROM source_refs WHERE id=? AND team_id=?',
                        (evidence_id, scope.team_id)).fetchone()
    if (not row or row['message_id'] != mid or row['author_id'] != scope.actor_id or row['source_id'] not in scope.source_ids
            or not row['evidence_excerpt'] or len(row['evidence_excerpt']) >= 2000):
        raise StorageError('INVALID_EVIDENCE')
    return row['source_id'], row['evidence_excerpt']


def _future(store, value):
    due = rfc3339(value)                                  # strict RFC 3339 with an offset, or INVALID_ARGUMENT
    if due <= store.now():
        raise StorageError('INVALID_ARGUMENT', 'Deadline must be a future instant')
    return due


def _semantic(action, owner_user_id, due_at):
    if action == 'reassign':
        return {'owner_user_id': str(owner_user_id or '')}
    if action == 'change_deadline':
        return {'due_at': rfc3339(due_at)}
    if action == 'cancel':
        return {'status': 'cancelled'}
    if action == 'complete':
        return {'status': 'completed'}
    if action == 'reopen':
        return {'status': 'in_progress', 'due_at': rfc3339(due_at)}
    raise StorageError('INVALID_ARGUMENT')


COMPLETE_REASON = 'tool_update:complete:'          # + 'leader' | 'owner': the verified role of the actor who closed the task


def _completer_role(c, team, actor, task):
    """P55: who may close a task through TOOL06 ``complete``: the CURRENT leader (any task of the team) or the live owner of
    THIS task. Both are active members (the caller already proved membership). Anyone else -> ROLE_REQUIRED, never a
    difference between 'no such task' and 'not yours'."""
    if is_current_leader(c, team, actor):
        return 'leader'
    if task is not None and task['owner_user_id'] == str(actor):
        return 'owner'
    raise StorageError('ROLE_REQUIRED')


def _apply_complete(store, c, *, team, actor, role, task, task_id, expected_version, sources, provenance, event_key, reason,
                    evidence_id):
    """The narrow P55 transition: an OPEN task (in_progress/blocked, overdue or not) -> completed, in the caller's write
    transaction (which already proved role, membership, evidence, lineage and the live grant). It changes ONLY status,
    completed_at and version: no owner, deadline, activation or source change (a paused task is not revived, a completion never
    grows the lineage). The owner may close only an ACTIVE assignment; the leader may also close a paused one. It writes no
    progress update and no inquiry reply: the change record and the operation row carry the real actor, role and command."""
    if task['version'] != expected_version:
        raise StorageError('VERSION_CONFLICT')
    if task['status'] not in OPEN or (role == 'owner' and task['activation_state'] != 'active'):
        raise StorageError('INVALID_ARGUMENT')
    now = store.now()
    done = c.execute("UPDATE tasks SET status='completed',completed_at=?,version=version+1 "
                     "WHERE id=? AND team_id=? AND version=? AND status IN ('in_progress','blocked')",
                     (now, task_id, team, expected_version))
    if done.rowcount != 1:
        raise StorageError('VERSION_CONFLICT')
    new = dict(c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (task_id, team)).fetchone())
    store._change(c, team, task_id, actor, expected_version, new['version'], dict(task), new, reason, sources,
                  provenance=provenance, command_event_key=event_key)
    request_digest = digest({'task_id': task_id, 'actor': str(actor), 'version': expected_version, 'changes': {'status': 'completed'},
                             'reason': reason})
    store.insert(c, 'operation_requests', id=identity(team, 'update-operation', event_key), team_id=team,
                 idempotency_key='update:' + event_key, tool_name='update_task', actor_kind='user', actor_id=str(actor),
                 request_digest=request_digest, state='completed', result_resource_id=task_id, resource_kind='task',
                 result_json=canonical({'action': 'complete', 'role': role, 'evidence_id': evidence_id, 'task_version': new['version']}),
                 created_at=now, completed_at=now)
    # what a completed task must stop: queued reminders/inquiry jobs, unsent deliveries, open inquiries (closed, NOT answered),
    # the owner's unconfirmed progress drafts. A pending P53 proposal on this task is stale by the version it sealed.
    c.execute("UPDATE scheduled_jobs SET state='cancelled' WHERE task_id=? AND state IN ('queued','retry_pending')", (task_id,))
    c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE state<>'sent' AND (artifact_id IN "
              "(SELECT id FROM artifacts WHERE task_id=?) OR job_id IN (SELECT id FROM scheduled_jobs WHERE task_id=?))", (task_id, task_id))
    c.execute("UPDATE inquiries SET state='closed',version=version+1 WHERE task_id=? AND state<>'closed'", (task_id,))
    c.execute("UPDATE pending_actions SET state='superseded' WHERE team_id=? AND task_id=? AND kind='progress_share' "
              "AND state IN ('awaiting_confirmation','needs_clarification')", (team, task_id))
    return {'replayed': False, 'version': new['version'], 'status': new['status'], 'due_at': new['due_at'], 'role': role}


def update_task_checked(store, scope, *, task_id, expected_version, action, evidence_id, provenance, allowed_source_ids,
                        owner_user_id=None, due_at=None, owner_access=None, owner_checked_sources=()):
    """Edit of an EXISTING task (never creates one), proven by the captured command of THIS event. reassign / change_deadline /
    cancel / reopen are LEADER-only. ``complete`` (P55) may also be done by the active owner of that very task and is a narrow
    transition (``_apply_complete``): no other argument is accepted and the lineage may not grow.

    One transaction: the role check (current leader; for ``complete`` also the live owner of this task), then, for a first application the captured evidence must be in the trusted snapshot,
    still current (edit/delete => refused), authored by the actor, THIS message, and (reassign) must literally mention the
    new owner. The lineage grows by the command's source and every project source the snapshot observed; the live grant and
    the owner check (new owner for reassign, current owner when the lineage grows) must both cover that full union, else the
    write is refused / the task pauses. The inner update stales queued/retry jobs, stops unsent deliveries
    and closes inquiries; owner's pending drafts are superseded. A replay of the same event returns the recorded result
    (same task, actor and values) without applying anything; the caller still takes the live grant first."""
    if type(expected_version) is not int or expected_version < 1:
        raise StorageError('INVALID_ARGUMENT')
    mid = _message_id(scope)
    team, actor = scope.team_id, scope.actor_id
    complete = action == 'complete'
    if complete and (owner_user_id is not None or due_at is not None or owner_access is not None or tuple(owner_checked_sources)):
        raise StorageError('INVALID_ARGUMENT')             # completion carries no other value: nothing to smuggle in
    event_key, reason = 'tool-update:' + scope.event_key, 'tool_update:' + action
    with store.connection(write=True) as c:
        task = None
        if complete:
            require_member(c, team, actor)                  # CURRENT active membership (also on a replay)
            task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (task_id, team)).fetchone()
            role = _completer_role(c, team, actor, task)    # CURRENT role: leader of the team or live owner of THIS task
            reason = COMPLETE_REASON + role
        else:
            store.leader(c, team, actor)
            task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (task_id, team)).fetchone()
        if not task:
            raise StorageError('NOT_FOUND')
        sources = store.source_ids(c, task_id, team)
        prior = c.execute('SELECT task_id,actor_id,reason,new_version,after_json FROM task_changes WHERE team_id=? AND command_event_key=?',
                          (team, event_key)).fetchone()
        if prior:
            after = json.loads(prior['after_json'])
            wanted = _semantic(action, owner_user_id, due_at)
            if (prior['task_id'] != task_id or prior['actor_id'] != actor or prior['reason'] != reason
                    or any(after.get(k) != v for k, v in wanted.items())):
                raise StorageError('VERSION_CONFLICT')   # same event with other task/action/values/role: never a replay
            if not sources or not set(sources) <= set(allowed_source_ids):
                raise StorageError('ACCESS_DENIED_USER')  # replay re-proves the CURRENT (possibly extended) lineage
            out = {'replayed': True, 'version': prior['new_version'], 'status': after['status'], 'due_at': after['due_at']}
            return {**out, 'role': role} if complete else out
        if not isinstance(provenance, ProjectSnapshot) or evidence_id not in provenance.captured_ids:
            raise StorageError('INVALID_EVIDENCE')
        validate_current_ref(c, team, evidence_id, actor)             # edited/deleted/foreign command => INVALID_EVIDENCE
        ref = c.execute('SELECT source_id,message_id,author_id,evidence_excerpt FROM source_refs WHERE id=? AND team_id=?',
                        (evidence_id, team)).fetchone()
        if (ref['message_id'] != mid or ref['author_id'] != actor or ref['source_id'] not in scope.source_ids
                or not ref['evidence_excerpt'] or len(ref['evidence_excerpt']) >= 2000 or ref['source_id'] not in dict(provenance.source_versions)):
            raise StorageError('INVALID_EVIDENCE')
        if not sources or not set(sources) <= set(scope.source_ids):
            raise StorageError('ACCESS_DENIED_USER')
        # Everything that entered this model run as PROJECT data (observed through the trusted readers, never merely authorized
        # scope sources) limits where the task may be delivered: lineage = task sources + the command's source + every observed
        # project source of the trusted snapshot. A source that appeared after the grant/owner check was taken is not covered
        # by them: ``allowed``/``owner_checked_sources`` no longer equal the union, so the write is refused.
        union = set(sources) | set(provenance.source_ids) | {ref['source_id']}
        if not union <= set(scope.source_ids) or not union <= set(allowed_source_ids):
            raise StorageError('ACCESS_DENIED_USER')
        if complete:
            if not union <= set(sources):              # P55: a completion never grows the lineage (command + every observed source)
                raise StorageError('ACCESS_DENIED_USER')
            return _apply_complete(store, c, team=team, actor=actor, role=role, task=task, task_id=task_id,
                                   expected_version=expected_version, sources=sources, provenance=provenance, event_key=event_key,
                                   reason=reason, evidence_id=evidence_id)
        owner_vouched = (action == 'reassign' and str(owner_user_id or '') in set(MENTION.findall(ref['evidence_excerpt'])))
        return apply_checked_change(store, c, team=team, actor=actor, task=task, task_id=task_id, expected_version=expected_version,
                                    action=action, owner_user_id=owner_user_id, due_at=due_at, owner_access=owner_access,
                                    owner_checked_sources=owner_checked_sources, sources=sources, union=union, provenance=provenance,
                                    event_key=event_key, reason=reason, owner_vouched=owner_vouched)


def change_values(store, task, action, owner_user_id=None, due_at=None):
    """The ONE admissibility check of a TOOL06 change on a loaded task row -> the ``changes`` dict (no I/O beyond the clock).
    Shared by the direct leader command, the P53 staging of a proposal and the approved apply, so all three agree exactly:
    reassign needs a different owner on an open task; change_deadline a future instant on an open task; cancel an open task;
    reopen a closed task and an explicit future deadline (it always goes to in_progress)."""
    closed = task['status'] in CLOSED
    if action == 'reassign':
        owner = str(owner_user_id or '')
        if closed or not owner or owner == task['owner_user_id']:
            raise StorageError('INVALID_ARGUMENT')
        return {'owner_user_id': owner}
    if action == 'change_deadline':
        if closed or due_at is None:
            raise StorageError('INVALID_ARGUMENT')
        return {'due_at': _future(store, due_at)}
    if action == 'cancel':
        if closed:
            raise StorageError('INVALID_ARGUMENT')
        return {'status': 'cancelled'}
    if action == 'reopen':
        if not closed or due_at is None:
            raise StorageError('INVALID_ARGUMENT', 'Reopening requires an explicit new deadline')
        return {'status': 'in_progress', 'due_at': _future(store, due_at)}      # reopening always goes to in_progress
    raise StorageError('INVALID_ARGUMENT')


def apply_checked_change(store, c, *, team, actor, task, task_id, expected_version, action, owner_user_id, due_at, owner_access,
                         owner_checked_sources, sources, union, provenance, event_key, reason, owner_vouched):
    """The shared transactional TOOL06 core (caller owns the write transaction ``c`` and has proven the actor is the current
    leader, the evidence and ``union`` <= the live grant): CAS on the version, lineage expansion with the owner clearance it
    needs, the admissible values, the inner update (stales jobs/deliveries/inquiries) and the superseded progress drafts.
    ``owner_vouched`` = the caller proved the new owner id came from trusted evidence (the actor's captured command, or the
    sealed proposal of P53). Used by ``update_task_checked`` (direct) and ``task_change.act_change`` (approved)."""
    if task['version'] != expected_version:
        raise StorageError('VERSION_CONFLICT')
    expansion = union - set(sources)
    pause = None
    if action != 'reassign' and expansion:
        # The lineage grows although the owner stays: the CURRENT owner must be cleared on the full union, else the task
        # pauses until a leader decision (an already paused task stays paused; nothing here ever activates).
        if owner_access not in ('allow', 'deny', 'unknown') or set(owner_checked_sources) != union:
            raise StorageError('INVALID_EVIDENCE')
        pause = None if owner_access == 'allow' else ('ACCESS_DENIED_USER' if owner_access == 'deny' else 'PERMISSION_UNVERIFIED')
    if action == 'reassign' and (owner_access not in ('allow', 'deny', 'unknown') or set(owner_checked_sources) != union):
        raise StorageError('INVALID_ARGUMENT')
    changes = change_values(store, task, action, owner_user_id, due_at)
    if action == 'reassign' and not owner_vouched:
        raise StorageError('INVALID_EVIDENCE')               # the owner must come from trusted evidence, never the model
    # The durable change record cites the whole trusted snapshot (validated against the DB: source versions, evidence).
    new = store._update_task_in_transaction(c, team, task_id, actor, expected_version, changes, event_key=event_key,
                                            reason=reason, provenance=provenance,
                                            owner_access=owner_access if action == 'reassign' else None, pause_reason=pause)
    for source in sorted(expansion):                                 # monotonic union: observed sources are added, none removed
        c.execute('INSERT OR IGNORE INTO resource_sources(resource_id,team_id,source_id) VALUES (?,?,?)', (task_id, team, source))
    c.execute("UPDATE pending_actions SET state='superseded' WHERE team_id=? AND task_id=? AND kind='progress_share' "
              "AND state IN ('awaiting_confirmation','needs_clarification')", (team, task_id))
    return {'replayed': False, 'version': new['version'], 'status': new['status'], 'due_at': new['due_at']}


# ------------------------------------------------------------------------------------------------ TOOL07

def progress_data(status, shared_text, blockers, eta):
    """The ONLY content that can ever be shared: validated, normalized, and what the owner is asked to confirm."""
    if status not in OPEN + ('completed',) or not isinstance(shared_text, str) or not shared_text.strip() or len(shared_text) > 500:
        raise StorageError('INVALID_ARGUMENT')
    if blockers is not None and (not isinstance(blockers, str) or not blockers.strip() or len(blockers) > 500):
        raise StorageError('INVALID_ARGUMENT')
    return {'status': status, 'shared_text': shared_text.strip(), 'blockers': blockers.strip() if blockers else None,
            'estimated_completion_at': rfc3339(eta) if eta is not None else None}


def _draft_proof(c, team, pending_id, actor, pending):
    """The operation-ledger proof that THIS service created ``pending`` for ``actor``; a legacy/foreign draft has none."""
    proof = verified_draft_proof(c, team, pending_id, actor, pending)
    if proof is None:
        raise StorageError('CONFIRMATION_REQUIRED')
    return proof


def preview_progress(store, scope, *, task_id, expected_version, data, provenance):
    """Owner-only DM preview: ONE pending progress_share draft bound to the CURRENT task version and the task-owned audience
    policy (owner + the CURRENT leader, see ``authority``), plus a ledger proof (policy marker + leadership epoch) that this
    service made it. Replay of the same event returns the same draft; older open drafts are superseded. A draft made before
    P49 (legacy proof, explicit leader destination) keeps its original audience."""
    team, actor = scope.team_id, scope.actor_id
    # ONE draft per (team, actor, event): the task is NOT part of the identity, so replaying the event on another task (or with
    # other content) finds this draft and is refused instead of creating a second one.
    rid = identity(team, 'progress-draft', actor, scope.event_key)
    with store.connection(write=True) as c:
        require_member(c, team, actor)
        task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (task_id, team)).fetchone()
        if not task or task['owner_user_id'] != actor:
            raise StorageError('ROLE_REQUIRED')
        old = c.execute('SELECT * FROM pending_actions WHERE id=? AND team_id=?', (rid, team)).fetchone()
        if old:
            fixed = json.loads(old['immutable_payload']) if old['immutable_payload'] else None
            if not fixed or fixed['data'] != data or old['required_confirmer'] != actor or old['task_id'] != task_id:
                raise StorageError('VERSION_CONFLICT')
            old_proof = _draft_proof(c, team, rid, actor, old)
            # A replay may report the draft ONLY while it is still the live one for the CURRENT task state and audience:
            # never a superseded, confirmed, rejected or expired draft, a task that moved on, or a changed leadership epoch.
            if old['state'] == 'superseded':
                raise StorageError('VERSION_CONFLICT')
            if old['state'] != 'awaiting_confirmation' or old['expires_at'] <= store.now():
                raise StorageError('CONFIRMATION_REQUIRED')
            if old['base_version'] != task['version'] or task['status'] in CLOSED or task['activation_state'] != 'active':
                raise StorageError('VERSION_CONFLICT')
            leader = current_leader(c, team)
            audience = [[r['kind'], r['destination_id']] for r in c.execute(
                'SELECT kind,destination_id FROM pending_action_destinations WHERE pending_action_id=? AND team_id=? ORDER BY kind,destination_id',
                (rid, team))]
            if old_proof.get('audience_policy') == PROGRESS_POLICY:
                # task-owned draft: valid only in the epoch it was made in, with a leader in office, and nothing pinned to a person
                if (not leader or old_proof.get('leader_epoch') != leader_epoch(c, team) or audience or fixed['destinations'] != []
                        or old_proof['destinations'] != []):
                    raise StorageError('CONFIRMATION_REQUIRED')
            elif not leader or leader == actor or audience != [['dm', leader]] or fixed['destinations'] != audience:
                raise StorageError('CONFIRMATION_REQUIRED')       # legacy draft: still the audience it was shown
            return {'id': rid, 'version': old['version'], 'state': 'awaiting_confirmation', 'replayed': True}
        if task['version'] != expected_version:
            raise StorageError('VERSION_CONFLICT')
        if task['status'] in CLOSED or task['activation_state'] != 'active':
            raise StorageError('INVALID_ARGUMENT')
        if not current_leader(c, team):
            raise StorageError('ROLE_REQUIRED')               # no formal leader in office: refuse instead of an unowned report
        c.execute("UPDATE pending_actions SET state='superseded' WHERE team_id=? AND task_id=? AND kind='progress_share' "
                  "AND required_confirmer=? AND state IN ('awaiting_confirmation','needs_clarification')", (team, task_id, actor))
        # P49: the report belongs to the TASK (owner + the CURRENT leader, a leader may report their own task). No person is
        # pinned as audience; the authenticated proof below carries the policy marker and the leadership epoch of this draft.
        out = store._draft_action_in_transaction(c, team, actor, 'progress_share', data, destinations=(),
                                                 task_id=task_id, base_version=task['version'], provenance=provenance, rid=rid)
        proof = {'pending_id': rid, 'payload_digest': out['payload_digest'], 'task_id': task_id, 'actor': actor,
                 'base_version': task['version'], 'destinations': [], 'event_key': scope.event_key,
                 'audience_policy': PROGRESS_POLICY, 'leader_epoch': leader_epoch(c, team)}
        store.insert(c, 'operation_requests', id=identity(team, DRAFT_PROOF, rid), team_id=team,
                     idempotency_key='task-progress-draft:' + rid, tool_name=DRAFT_PROOF, actor_kind='user', actor_id=actor,
                     request_digest=digest(proof), state='completed', result_json=canonical(proof), result_resource_id=rid,
                     created_at=store.now(), completed_at=store.now())
        return {'id': out['id'], 'version': out['version'], 'state': 'awaiting_confirmation', 'replayed': False}


def apply_sources(store, scope):
    """Sources the confirmed draft depends on (its own and its task's), so the live grant is taken BEFORE the write."""
    ref = scope.confirmation
    if ref is None or ref.kind != 'progress_share':
        raise StorageError('CONFIRMATION_REQUIRED')
    with store.connection() as c:
        pending = c.execute('SELECT task_id FROM pending_actions WHERE id=? AND team_id=?', (ref.pending_id, scope.team_id)).fetchone()
        if not pending or not pending['task_id']:
            raise StorageError('CONFIRMATION_REQUIRED')
        return tuple(sorted(set(store.source_ids(c, ref.pending_id, scope.team_id))
                            | set(store.source_ids(c, pending['task_id'], scope.team_id))))


def apply_progress(store, scope, *, data):
    """Share-confirmed apply. Task, owner and base version come from the CONFIRMED pending row, never from the model. In one
    transaction: the trusted confirmation (pending id, version, payload digest, event, confirmer) matches this row; this
    service's draft proof matches it; the payload has exactly the shared fields and the model's content equals them; the
    audience policy still holds (fresh policy: same leadership epoch and a leader in office; legacy draft: the audience recorded
    at preview is STILL the current leader); then role, activation, base version and the confirmation lifecycle are enforced by
    the inner write. On success the now-redundant draft content is cleared (the confirmation event, digest and proofs stay); a
    replay then answers from the recorded update, which must still equal the confirmed content."""
    ref = scope.confirmation
    if ref is None or ref.kind != 'progress_share' or scope.actor_kind != 'user':
        raise StorageError('CONFIRMATION_REQUIRED')
    team, actor = scope.team_id, scope.actor_id
    with store.connection(write=True) as c:
        require_member(c, team, actor)
        pending = c.execute('SELECT * FROM pending_actions WHERE id=? AND team_id=?', (ref.pending_id, team)).fetchone()
        if (not pending or pending['kind'] != 'progress_share' or pending['required_confirmer'] != actor
                or pending['payload_digest'] != ref.payload_digest or pending['version'] != ref.pending_version
                or not pending['task_id']):
            raise StorageError('CONFIRMATION_REQUIRED')
        event = c.execute('SELECT pending_action_id,confirmer_user_id,payload_digest,pending_version FROM confirmation_events '
                          'WHERE id=? AND team_id=?', (ref.event_id, team)).fetchone()
        if (not event or event['pending_action_id'] != ref.pending_id or event['confirmer_user_id'] != actor
                or event['payload_digest'] != ref.payload_digest or event['pending_version'] != ref.pending_version):
            raise StorageError('CONFIRMATION_REQUIRED')
        proof = _draft_proof(c, team, ref.pending_id, actor, pending)
        done = c.execute('SELECT * FROM progress_updates WHERE confirmation_event_id=? AND team_id=?', (ref.event_id, team)).fetchone()
        if done:                                                      # replay: the draft content may already be cleared
            if (done['owner_id'] != actor or done['task_id'] != pending['task_id']
                    or {k: done[k] for k in DATA_KEYS} != data):
                raise StorageError('CONFIRMATION_REQUIRED' if done['owner_id'] != actor or done['task_id'] != pending['task_id'] else 'VERSION_CONFLICT')
            return {'progress_id': done['id'], 'task_id': done['task_id'], 'status': done['status'], 'replayed': True}
        if not pending['immutable_payload']:
            raise StorageError('CONFIRMATION_REQUIRED')
        fixed = json.loads(pending['immutable_payload'])
        if (set(fixed) != PAYLOAD_KEYS or set(fixed['data']) != DATA_KEYS or fixed['data'] != data
                or fixed['task_id'] != pending['task_id'] or fixed['base_version'] != pending['base_version']
                or fixed['destinations'] != proof['destinations']):
            raise StorageError('VERSION_CONFLICT' if fixed.get('data') != data else 'CONFIRMATION_REQUIRED')
        guard_progress_apply(c, team, pending)                         # transfer-retired draft / another epoch: refused
        leader = current_leader(c, team)
        if not leader:
            raise StorageError('CONFIRMATION_REQUIRED')
        if proof.get('audience_policy') != PROGRESS_POLICY and fixed['destinations'] != [['dm', leader]]:
            raise StorageError('CONFIRMATION_REQUIRED')          # legacy draft: the confirmed audience is no longer the current leader
        row = store._record_progress_in_transaction(c, team, pending['task_id'], actor, ref.event_id, strict=True)
        # the recorded update now holds the content; the draft copy is redundant. Redact it (the trigger allows exactly this).
        c.execute('UPDATE pending_actions SET immutable_payload=NULL,redacted_at=? WHERE id=? AND team_id=? AND immutable_payload IS NOT NULL',
                  (store.now(), pending['id'], team))
        return {'progress_id': row['id'], 'task_id': row['task_id'], 'status': row['status'], 'replayed': False}


# ------------------------------------------------------------------------------------------------ TOOL08

def actor_is_leader(store, scope):
    """Metadata only: is the (member) actor the CURRENT leader? Decides which task set a TOOL08 lookup scans (team vs own)."""
    with store.connection() as c:
        require_member(c, scope.team_id, scope.actor_id)
        return is_current_leader(c, scope.team_id, scope.actor_id)


def progress_sources(store, scope, task_id):
    """Sources a read of this task's progress needs: the task's and its LATEST confirmed progress update's. Readers: the current
    leader, or the live owner of this very task (``authority.task_reader``); anybody else gets ROLE_REQUIRED."""
    with store.connection() as c:
        task_reader(c, scope.team_id, scope.actor_id, task_id)
        need = set(store.source_ids(c, task_id, scope.team_id))
        latest = c.execute('SELECT id FROM progress_updates WHERE task_id=? AND team_id=? ORDER BY confirmed_at DESC,id DESC LIMIT 1',
                           (task_id, scope.team_id)).fetchone()
        if latest:
            need |= set(store.source_ids(c, latest['id'], scope.team_id))
        return tuple(sorted(need))


def progress_for_leader(store, scope, task_id, allowed_source_ids, *, expected_version):
    """Live read of the status and the LATEST confirmed shared progress, in ONE snapshot, for the current leader or the live owner
    of this task: the task must still be the pinned version, and both the task's and that update's sources must lie inside the
    fresh grant; an unreadable latest update is refused (never an older one). No update (or none this reader may see) = state
    'unknown'. Private draft text is never stored with the update."""
    with store.connection() as c:
        task = task_reader(c, scope.team_id, scope.actor_id, task_id)
        if task['version'] != expected_version:
            raise StorageError('VERSION_CONFLICT')
        allowed = set(allowed_source_ids)
        if not set(store.source_ids(c, task_id, scope.team_id)) <= allowed:
            raise StorageError('ACCESS_DENIED_USER')
        latest = c.execute('SELECT * FROM progress_updates WHERE task_id=? AND team_id=? ORDER BY confirmed_at DESC,id DESC LIMIT 1',
                           (task_id, scope.team_id)).fetchone()
        if latest and not set(store.source_ids(c, latest['id'], scope.team_id)) <= allowed:
            raise StorageError('ACCESS_DENIED_USER')
        # The LATEST report is shown only if THIS reader may see it (``authority.progress_visible``) and it still belongs to
        # the current assignee: a fresh-policy report is the task's (its owner and the CURRENT leader, also the leader's own);
        # a legacy consent stays exactly the audience it was confirmed for (a report confirmed for a previous leader is never
        # handed to a new one). Otherwise the answer is a plain "unknown". It never falls back to an older report.
        shown = latest if latest and progress_visible(c, scope.team_id, latest, task, scope.actor_id) else None
        progress = ({k: shown[k] for k in ('status', 'shared_text', 'blockers', 'estimated_completion_at', 'confirmed_at')}
                    if shown else None)
        return {'title': task['title'], 'task_status': task['status'], 'due_at': task['due_at'], 'progress': progress,
                'progress_id': shown['id'] if shown else None}
