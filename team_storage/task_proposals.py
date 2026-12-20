"""Versioned task proposals (P29/P16 prerequisite, slice 1). No schema change.

A proposal is NEVER a formal task: no task, scheduled job, delivery or notification is
created here, whatever fields are complete. Only a later leader assignment may promote.

Authority comes from trusted inputs only:
* ``invocation`` is a WriteInvocation built by backend code (scope + bound operation +
  immutable provenance snapshot); private/DM-tainted snapshots are refused.
* ``evidence_id`` must be a project SourceRef captured in THIS execution (snapshot
  ``captured_ids``), authored by the actor, inside the scope and still current.

Revisions are append-by-convention rows in ``operation_requests`` (tool
``task_proposal_revision_v1``), one unique key per (proposal, version), sealed with the
store's keyed ``private_digest``. The seal detects accidental/partial edits by holders
of the DB file alone. It is NOT protection against an administrator who can write both
the DB and the key file; ordinary DB administrative access is trusted.
"""
import hmac
import json

from .common import StorageError, canonical, digest, identity, utc
from .evidence import ProjectSnapshot, validate_current_ref, validate_snapshot
from .membership import require_member
from .private_chat import private_digest

REVISION_TOOL = 'task_proposal_revision_v1'
COMMAND_TOOL = 'task_proposal_command_v1'
REVISION_PREFIX = 'task-proposal-revision:'
COMMAND_PREFIX = 'task-proposal-command:'
OPEN_STATES = ('needs_clarification', 'ready')
FIELDS = ('title', 'description', 'proposed_owner_user_id', 'proposed_due_at')
UPDATABLE = {'title', 'description', 'owner_user_id', 'due_at'}
TITLE_LIMIT, DESCRIPTION_LIMIT = 200, 2000


# ---------------------------------------------------------------- shared helpers

from dataclasses import dataclass


@dataclass(frozen=True)
class ProposalResolution:
    """Backend-built binding to the sealed P15 record that derived owner/deadline values."""
    slot: int
    origin: dict
    owner_reference: str
    deadline_text: str


def _guard_fields(store, c, scope, snap, resolution, owner, due):
    """Derived owner/due must equal the CURRENT sealed P15 parts; dependencies must be in provenance."""
    if resolution is None:
        return  # low-level trusted seed API (no derived values from a resolver)
    if not isinstance(resolution, ProposalResolution):
        raise StorageError('INVALID_ARGUMENT')
    from .task_resolution import verify_partial_for_write
    sealed_owner, sealed_due, deps = verify_partial_for_write(
        c, store, scope, resolution.slot, origin=resolution.origin,
        owner_reference=resolution.owner_reference, deadline_text=resolution.deadline_text)
    if (owner is not None and owner != sealed_owner) or (due is not None and due != sealed_due):
        raise StorageError('INVALID_EVIDENCE')
    if not set(deps.source_ids) <= set(snap.source_ids) or not set(deps.evidence_ids) <= set(snap.evidence_ids):
        raise StorageError('INVALID_EVIDENCE')

def command_key(team, source_id, message_id):
    """Canonical identity of one original command message, independent of ingress event."""
    return identity(team, 'task-command', source_id, str(message_id))


def _snapshot(invocation):
    scope, snap = getattr(invocation, 'execution', None), getattr(invocation, 'provenance', None)
    if (scope is None or scope.actor_kind != 'user' or not isinstance(snap, ProjectSnapshot)
            or snap.team_id != scope.team_id or getattr(invocation, 'operation', None) is None):
        raise StorageError('INVALID_EVIDENCE')
    if snap.private_owner_ids:
        # DM/private context may never become project proposal content (no private_control bypass).
        raise StorageError('INVALID_EVIDENCE')
    if not set(snap.source_ids).issubset(scope.source_ids):
        raise StorageError('INVALID_EVIDENCE')
    return scope, snap


def command_evidence_row(c, scope, snap, evidence_id):
    """Captured-in-this-execution, actor-authored, in-scope SourceRef (currentness NOT checked)."""
    if not isinstance(evidence_id, str) or evidence_id not in snap.captured_ids:
        raise StorageError('INVALID_EVIDENCE')
    row = c.execute('SELECT * FROM source_refs WHERE id=? AND team_id=?', (evidence_id, scope.team_id)).fetchone()
    if (not row or row['author_id'] != scope.actor_id or not row['message_id']
            or row['source_id'] not in scope.source_ids or row['source_id'] not in snap.source_ids):
        raise StorageError('INVALID_EVIDENCE')
    return row


def command_evidence(c, scope, snap, evidence_id):
    """As command_evidence_row, plus the message must still be current."""
    row = command_evidence_row(c, scope, snap, evidence_id)
    validate_current_ref(c, scope.team_id, evidence_id, scope.actor_id)
    return row


def require_proposal_scope(store, c, scope, snap, proposal_id, *, require_evidence=True):
    """Before touching/returning a proposal: its lineage must lie inside the bound scope AND
    have been observed (current versions) by this execution. Restrictions never shrink."""
    validate_snapshot(c, scope.team_id, snap)
    sources = set(store.source_ids(c, proposal_id, scope.team_id))
    if not sources or not sources <= set(scope.source_ids) or not sources <= set(snap.source_ids):
        raise StorageError('INVALID_EVIDENCE')
    if require_evidence and not set(_evidence_ids(c, scope.team_id, proposal_id)) <= set(snap.evidence_ids):
        raise StorageError('INVALID_EVIDENCE')
    return sorted(sources)


def _leader(c, team):
    from .authority import current_leader                       # P49: the one shared role check
    leader = current_leader(c, team)
    if not leader:
        raise StorageError('ROLE_REQUIRED')
    return leader


def _active(c, team, user):
    return c.execute("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND membership_state='active'",
                     (team, str(user))).fetchone() is not None


def _text(value, limit, *, required=False):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise StorageError('INVALID_ARGUMENT')
    return value.strip()


def _owner(c, team, value):
    if value is None:
        return None
    value = str(value)
    if not value.isascii() or not value.isdecimal() or int(value) <= 0:
        raise StorageError('INVALID_ARGUMENT')
    if not _active(c, team, value):
        raise StorageError('INVALID_ARGUMENT', 'Proposed owner must be a current team member')
    return value


def _due(value):
    return None if value is None else utc(value)


def _missing(fields):
    return sorted(k for k, column in (('title', 'title'), ('owner', 'proposed_owner_user_id'),
                                      ('due_at', 'proposed_due_at')) if not fields.get(column))


def _fields(row):
    return {k: row[k] for k in FIELDS}


def _extend_sources(store, c, team, rid, snap):
    """Monotonic: prior sources/evidence stay; everything observed now is added."""
    refs = validate_snapshot(c, team, snap)
    for source in snap.source_ids:
        c.execute('INSERT OR IGNORE INTO resource_sources(resource_id,team_id,source_id) VALUES (?,?,?)', (rid, team, source))
    for source, eid in refs:
        c.execute('INSERT OR IGNORE INTO resource_evidence(resource_id,team_id,source_id,source_ref_id) VALUES (?,?,?,?)',
                  (rid, team, source, eid))


def _evidence_ids(c, team, rid):
    return [r[0] for r in c.execute('SELECT source_ref_id FROM resource_evidence WHERE resource_id=? AND team_id=? ORDER BY source_ref_id', (rid, team))]


# ---------------------------------------------------------------- revision ledger

def _seal(store, row_id, team, key, actor, created_at, record):
    return private_digest(store, canonical({'id': row_id, 'team_id': team, 'idempotency_key': key,
        'tool_name': REVISION_TOOL, 'actor_id': actor, 'created_at': created_at, 'result': record}))


def _record_revision(store, c, team, actor, before, after_row, *, reason, command, task_id=None):
    pid, version = after_row['id'], after_row['version']
    key = REVISION_PREFIX + pid + ':' + str(version)
    record = {'v': 1, 'proposal_id': pid, 'version': version, 'reason': reason, 'actor_id': str(actor),
              'state': after_row['state'], 'missing_fields': json.loads(after_row['missing_fields']),
              'before': before, 'after': _fields(after_row), 'command_key': command['key'],
              'command_ref_id': command['ref_id'], 'command_digest': command['digest'],
              'source_ids': store.source_ids(c, pid, team), 'evidence_ids': _evidence_ids(c, team, pid),
              'task_id': task_id}
    row_id, now = identity(team, key), store.now()
    # UNIQUE(team_id,idempotency_key): a version can be recorded exactly once.
    store.insert(c, 'operation_requests', id=row_id, team_id=team, idempotency_key=key, tool_name=REVISION_TOOL,
                 actor_kind='user', actor_id=str(actor), request_digest=_seal(store, row_id, team, key, str(actor), now, record),
                 state='completed', result_json=canonical(record), result_resource_id=pid, resource_kind='task_proposal',
                 created_at=now, completed_at=now)
    return record


def load_revisions(store, c, team, proposal_id):
    """Verify every sealed revision 1..current; any gap, mismatch or bad seal fails closed."""
    current = c.execute('SELECT * FROM task_proposals WHERE id=? AND team_id=?', (proposal_id, team)).fetchone()
    if not current:
        raise StorageError('NOT_FOUND')
    rows = c.execute('SELECT * FROM operation_requests WHERE team_id=? AND tool_name=? AND result_resource_id=?',
                     (team, REVISION_TOOL, proposal_id)).fetchall()
    out = {}
    try:
        for row in rows:
            record = json.loads(row['result_json'])
            expected = _seal(store, row['id'], team, row['idempotency_key'], row['actor_id'], row['created_at'], record)
            if (not hmac.compare_digest(str(row['request_digest']), expected)
                    or row['idempotency_key'] != REVISION_PREFIX + proposal_id + ':' + str(record['version'])
                    or row['id'] != identity(team, row['idempotency_key']) or record['proposal_id'] != proposal_id
                    or record['actor_id'] != row['actor_id'] or record['version'] in out):
                raise StorageError('INVALID_EVIDENCE')
            out[record['version']] = record
    except (ValueError, TypeError, KeyError):
        raise StorageError('INVALID_EVIDENCE') from None
    if sorted(out) != list(range(1, current['version'] + 1)) or out[current['version']]['after'] != _fields(current) \
            or out[current['version']]['state'] != current['state']:
        raise StorageError('INVALID_EVIDENCE')
    return [out[v] for v in sorted(out)]


def load_proposal(store, scope, snap, proposal_id):
    """Read for a trusted execution that has already observed the proposal resource."""
    if scope is None or scope.actor_kind != 'user' or not isinstance(snap, ProjectSnapshot) or snap.team_id != scope.team_id:
        raise StorageError('INVALID_EVIDENCE')
    team = scope.team_id
    with store.connection() as c:
        require_member(c, team, scope.actor_id)
        if not c.execute('SELECT 1 FROM task_proposals WHERE id=? AND team_id=?', (proposal_id, team)).fetchone():
            raise StorageError('NOT_FOUND')
        require_proposal_scope(store, c, scope, snap, proposal_id)
        revisions = load_revisions(store, c, team, proposal_id)
        row = c.execute('SELECT * FROM task_proposals WHERE id=? AND team_id=?', (proposal_id, team)).fetchone()
        return {'proposal': dict(row), 'missing_fields': json.loads(row['missing_fields']),
                'source_ids': store.source_ids(c, proposal_id, team), 'revisions': revisions}


# ---------------------------------------------------------------- command idempotency

def _replay(c, team, actor, key, request_digest):
    row = c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=?', (team, key)).fetchone()
    if not row:
        return None
    if row['tool_name'] != COMMAND_TOOL or row['actor_id'] != str(actor) or row['request_digest'] != request_digest:
        raise StorageError('VERSION_CONFLICT')  # same original command, different semantics
    return {**json.loads(row['result_json']), 'replayed': True}


def _complete(store, c, team, actor, key, request_digest, result):
    store.insert(c, 'operation_requests', id=identity(team, key), team_id=team, idempotency_key=key, tool_name=COMMAND_TOOL,
                 actor_kind='user', actor_id=str(actor), request_digest=request_digest, state='completed',
                 result_json=canonical(result), result_resource_id=result['proposal_id'], resource_kind='task_proposal',
                 created_at=store.now(), completed_at=store.now())
    return {**result, 'replayed': False}


def _prepare(c, scope, snap, evidence_id, op, semantic, slot=None):
    """``slot`` (P61, optional): one stable id per PROPOSAL (never model-chosen) so that ONE command message may carry one action for
    each of several proposals: the idempotency key becomes ``<command key>:<slot>``. None (every legacy caller) = the exact old key."""
    validate_snapshot(c, scope.team_id, snap)
    ref = command_evidence(c, scope, snap, evidence_id)
    ckey = command_key(scope.team_id, ref['source_id'], ref['message_id'])
    if slot is not None:
        ckey = ckey + ':' + str(slot)
    request = digest({'op': op, 'command_key': ckey, 'content_digest': ref['content_digest'], **semantic})
    return ref, ckey, request, {'key': ckey, 'ref_id': ref['id'], 'digest': request}


def _result(row):
    return {'proposal_id': row['id'], 'version': row['version'], 'state': row['state'],
            'missing_fields': json.loads(row['missing_fields'])}


# ---------------------------------------------------------------- public APIs

def create_proposal(store, invocation, *, evidence_id, title, description=None, owner_user_id=None, due_at=None,
                    resolution=None):
    """Any active member creates from their own captured project message. Never a task."""
    scope, snap = _snapshot(invocation)
    with store.connection(write=True) as c:
        return commit_proposal(store, c, scope, snap, evidence_id=evidence_id, title=title, description=description,
                               owner_user_id=owner_user_id, due_at=due_at, resolution=resolution)


def commit_proposal(store, c, scope, snap, *, evidence_id, title, description=None, owner_user_id=None, due_at=None,
                    resolution=None, meeting_id=None, slot=None):
    """The ONE persistence path of a versioned proposal, inside the CALLER'S write transaction ``c`` (shared by ``create_proposal``
    and the trusted P28 meeting entry; nothing here is model-facing).

    Unchanged rules: the actor is an active member, the primary evidence is a project message captured in this execution,
    AUTHORED BY THE ACTOR, inside the scope and still current; a private snapshot is refused; the command (origin message) is the
    idempotency identity, so a replay returns the stored result and a different meaning of the same origin is ``VERSION_CONFLICT``.
    ``meeting_id`` is an optional provenance LABEL (a meeting of this team and of the evidence's own source); it grants nothing."""
    if (scope is None or scope.actor_kind != 'user' or not isinstance(snap, ProjectSnapshot) or snap.team_id != scope.team_id
            or snap.private_owner_ids or not set(snap.source_ids).issubset(scope.source_ids)):
        raise StorageError('INVALID_EVIDENCE')
    team, actor = scope.team_id, scope.actor_id
    title = _text(title, TITLE_LIMIT, required=True)
    description = _text(description, DESCRIPTION_LIMIT)
    due = _due(due_at)
    semantic = {'title': title, 'description': description, 'owner': None if owner_user_id is None else str(owner_user_id), 'due': due}
    require_member(c, team, actor)
    _leader(c, team)
    ref, ckey, request, command = _prepare(c, scope, snap, evidence_id, 'create', semantic, slot=slot)
    replay = _replay(c, team, actor, COMMAND_PREFIX + ckey, request)
    if replay is not None:
        require_proposal_scope(store, c, scope, snap, replay['proposal_id'], require_evidence=False)
        return replay
    # P0-B: ``slot`` = a CHILD of a frozen batch origin (it must be a slot of the sealed manifest); no slot = the plain root, which a
    # frozen batch origin never accepts (single and batch never mix)
    from . import task_batch
    if slot is None:
        task_batch.assert_unbatched(store, c, team, ckey)
    else:
        task_batch.require_slot(store, c, team, ckey.partition(':')[0], slot)
    owner = _owner(c, team, owner_user_id)
    _guard_fields(store, c, scope, snap, resolution, owner, due)
    if meeting_id is not None and (not isinstance(meeting_id, str) or not c.execute(
            'SELECT 1 FROM meetings WHERE id=? AND team_id=? AND source_id=?', (meeting_id, team, ref['source_id'])).fetchone()):
        raise StorageError('INVALID_EVIDENCE')
    pid = identity(team, 'task-proposal', ckey)
    if c.execute('SELECT 1 FROM task_proposals WHERE id=? OR (team_id=? AND candidate_key=?)', (pid, team, ckey)).fetchone():
        raise StorageError('VERSION_CONFLICT')
    values = {'title': title, 'description': description, 'proposed_owner_user_id': owner, 'proposed_due_at': due}
    missing = _missing(values)
    store.resource(c, pid, team, 'task_proposal', sources=snap.source_ids, provenance=snap)
    store.insert(c, 'task_proposals', id=pid, team_id=team, missing_fields=canonical(missing),
                 state='needs_clarification' if missing else 'ready', proposed_by=str(actor), candidate_key=ckey,
                 version=1, **({'meeting_id': meeting_id} if meeting_id is not None else {}), **values)
    row = c.execute('SELECT * FROM task_proposals WHERE id=?', (pid,)).fetchone()
    _record_revision(store, c, team, actor, None, row, reason='created', command=command)
    return _complete(store, c, team, actor, COMMAND_PREFIX + ckey, request, _result(row))


def _open_for(c, team, actor, proposal_id, expected_version, *, leader_only):
    row = c.execute('SELECT * FROM task_proposals WHERE id=? AND team_id=?', (proposal_id, team)).fetchone()
    if not row:
        raise StorageError('NOT_FOUND')
    leader = _leader(c, team)
    if str(actor) != leader and (leader_only or row['proposed_by'] != str(actor)):
        raise StorageError('ROLE_REQUIRED')
    if type(expected_version) is not int or row['version'] != expected_version or row['state'] not in OPEN_STATES:
        raise StorageError('VERSION_CONFLICT')
    return row


def _write_version(store, c, team, row, values, state, missing):
    sets = ','.join(k + '=?' for k in values)
    params = (*values.values(), state, canonical(missing), row['version'] + 1, row['id'], team, row['version'])
    changed = c.execute(f'UPDATE task_proposals SET {sets + "," if sets else ""}state=?,missing_fields=?,version=? '
                        'WHERE id=? AND team_id=? AND version=?', params).rowcount
    if changed != 1:
        raise StorageError('VERSION_CONFLICT')
    # Unsent previews of older versions must not be delivered as current (sent history untouched).
    c.execute("""UPDATE deliveries SET processing_state='stopped',hold_reason='stale'
        WHERE team_id=? AND state<>'sent' AND processing_state<>'stopped' AND id IN (
          SELECT json_extract(result_json,'$.delivery_id') FROM operation_requests
          WHERE team_id=? AND tool_name='task_proposal_preview_v1' AND result_resource_id=?)""", (team, team, row['id']))
    return c.execute('SELECT * FROM task_proposals WHERE id=?', (row['id'],)).fetchone()


def update_proposal(store, invocation, proposal_id, expected_version, *, evidence_id, changes, resolution=None, guard=None):
    """Creator or current leader; expected-version CAS; sources/evidence only grow. ``guard(c)``: implicit-addressing
    recheck (shared focus decision) inside this write transaction; an explicit Reply passes no guard."""
    scope, snap = _snapshot(invocation)
    team, actor = scope.team_id, scope.actor_id
    normalized = normalize_changes(changes)
    semantic = {'proposal_id': proposal_id, 'expected_version': expected_version, 'changes': normalized}
    with store.connection(write=True) as c:
        require_member(c, team, actor)
        _, ckey, request, command = _prepare(c, scope, snap, evidence_id, 'update', semantic)
        # Fresh role check happens before replay, so a demoted actor never gets a result.
        row = c.execute('SELECT proposed_by FROM task_proposals WHERE id=? AND team_id=?', (proposal_id, team)).fetchone()
        if not row:
            raise StorageError('NOT_FOUND')
        if str(actor) != _leader(c, team) and row['proposed_by'] != str(actor):
            raise StorageError('ROLE_REQUIRED')
        require_proposal_scope(store, c, scope, snap, proposal_id)
        replay = _replay(c, team, actor, COMMAND_PREFIX + ckey, request)
        if replay is not None:
            return replay
        if guard is not None:
            guard(c)
        row = _open_for(c, team, actor, proposal_id, expected_version, leader_only=False)
        new = apply_update(store, c, scope, snap, row, normalized, resolution, command)
        return _complete(store, c, team, actor, COMMAND_PREFIX + ckey, request, _result(new))


def normalize_changes(changes):
    """The validated, canonical form of an update (INVALID_ARGUMENT otherwise); shared by ``update_proposal`` and the P61 actions."""
    if not isinstance(changes, dict) or not changes or set(changes) - UPDATABLE:
        raise StorageError('INVALID_ARGUMENT')
    normalized = {}
    if 'title' in changes: normalized['title'] = _text(changes['title'], TITLE_LIMIT, required=True)
    if 'description' in changes: normalized['description'] = _text(changes['description'], DESCRIPTION_LIMIT)
    if 'owner_user_id' in changes: normalized['owner_user_id'] = None if changes['owner_user_id'] is None else str(changes['owner_user_id'])
    if 'due_at' in changes: normalized['due_at'] = _due(changes['due_at'])
    return normalized


def apply_update(store, c, scope, snap, row, normalized, resolution, command):
    """The ONE write of a proposal update inside the caller's transaction (``row`` = the open, CAS-checked current row): fields,
    sealed-resolution guard, monotonic sources, the next version and its sealed revision. -> the new row."""
    team, actor, proposal_id = scope.team_id, scope.actor_id, row['id']
    values = {}
    if 'title' in normalized: values['title'] = normalized['title']
    if 'description' in normalized: values['description'] = normalized['description']
    if 'owner_user_id' in normalized: values['proposed_owner_user_id'] = _owner(c, team, normalized['owner_user_id'])
    if 'due_at' in normalized: values['proposed_due_at'] = normalized['due_at']
    _guard_fields(store, c, scope, snap, resolution, values.get('proposed_owner_user_id'), values.get('proposed_due_at'))
    merged = {**_fields(row), **values}
    missing = _missing(merged)
    _extend_sources(store, c, team, proposal_id, snap)
    new = _write_version(store, c, team, row, values, 'needs_clarification' if missing else 'ready', missing)
    _record_revision(store, c, team, actor, _fields(row), new, reason='updated', command=command)
    return new


def apply_dismiss(store, c, scope, snap, row, command):
    """The ONE write of a dismissal inside the caller's transaction (leader and CAS already checked). -> the new row."""
    team, actor = scope.team_id, scope.actor_id
    _extend_sources(store, c, team, row['id'], snap)
    new = _write_version(store, c, team, row, {}, 'dismissed', json.loads(row['missing_fields']))
    _record_revision(store, c, team, actor, _fields(row), new, reason='dismissed', command=command)
    return new


def dismiss_proposal(store, invocation, proposal_id, expected_version, *, evidence_id):
    """Current leader only."""
    scope, snap = _snapshot(invocation)
    team, actor = scope.team_id, scope.actor_id
    semantic = {'proposal_id': proposal_id, 'expected_version': expected_version}
    with store.connection(write=True) as c:
        require_member(c, team, actor)
        if str(actor) != _leader(c, team):
            raise StorageError('ROLE_REQUIRED')
        _, ckey, request, command = _prepare(c, scope, snap, evidence_id, 'dismiss', semantic)
        if not c.execute('SELECT 1 FROM task_proposals WHERE id=? AND team_id=?', (proposal_id, team)).fetchone():
            raise StorageError('NOT_FOUND')
        require_proposal_scope(store, c, scope, snap, proposal_id)
        replay = _replay(c, team, actor, COMMAND_PREFIX + ckey, request)
        if replay is not None:
            return replay
        row = _open_for(c, team, actor, proposal_id, expected_version, leader_only=True)
        new = apply_dismiss(store, c, scope, snap, row, command)
        return _complete(store, c, team, actor, COMMAND_PREFIX + ckey, request, _result(new))


def promote_in_transaction(store, c, team, actor, proposal_id, expected_version, *, task_id, command):
    """For the assignment slice: call INSIDE the same transaction that inserted the task.

    Caller has already verified the current leader and the original command evidence.
    ``tasks.one_assignment_per_proposal`` remains the final race guard.
    """
    row = _open_for(c, team, actor, proposal_id, expected_version, leader_only=True)
    task = c.execute('SELECT assigned_by FROM tasks WHERE id=? AND team_id=? AND proposal_id=?',
                     (task_id, team, proposal_id)).fetchone()
    if not task or task['assigned_by'] != str(actor):
        raise StorageError('INVALID_EVIDENCE')  # never an assigned proposal without its task
    new = _write_version(store, c, team, row, {}, 'assigned', json.loads(row['missing_fields']))
    _record_revision(store, c, team, actor, _fields(row), new, reason='assigned', command=command, task_id=task_id)
    return _result(new)
