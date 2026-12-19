"""P61: the transactions behind the native proposal management (update / approve / dismiss), and the ledger they leave.

Nothing here reads a word. The model chose an action for a ref; the backend turned the ref into a pinned proposal id and version
(``conversation_context.WorkPins``) and everything below is structure: roles, versions, the leadership epoch, evidence currency,
exact identifiers, instants and sealed resolutions. It adds NO task system:

* the update is ``task_proposals.apply_update`` and the dismissal ``apply_dismiss`` (the very writers of the legacy commands);
* the task of an approval is ``task_origin.commit_proposal_assignment`` (the shared tail of ``commit_assignment``: one origin rule,
  one task writer) followed by ``task_proposals.promote_in_transaction``;
* one ACTION = one transaction. An approval with fields is atomic: the fields, the task, the promotion and the closure of the linked
  questions commit together or not at all (a refusal raises, the connection rolls back). Actions of one message are independent.

Time: a due instant (the proposal's own, or newly set) must be in the future against ``store.now()`` INSIDE the transaction, so a
proposal that aged past its deadline can never become an overdue task, whatever was checked earlier.

Questions: a proposal with a still-open linked question (``meeting_questions.blocker_rows``, proved here from the database, never from
what a bounded context showed) is approved ONLY when the caller's scoped confirmation names exactly those questions at exactly their
pinned versions; they are then closed in the same transaction by the shared CAS (``answer_in_transaction``). A dismissal closes them as
dismissed. No boolean can bypass, and nothing about a blocking question is disclosed.

Idempotency: the key of an action is ``<command message key>:<proposal id>`` (``task_proposals._prepare(slot=...)``). The FIRST committed
action also binds the whole batch of the command (a digest of every resolved proposal, action and value): a concurrent or later
processing of the same message with a DIFFERENT batch is refused, so one message can never act on other proposals. ``recorded`` hands the
ingress the saved results BEFORE any model call; the task identity is the proposal's own origin, never the leader's message.
"""
import json

from . import meeting_questions as mq, task_origin as origin, task_proposals as tp
from .authority import leader_epoch
from .common import StorageError, canonical, digest, identity
from .membership import require_member
from .task_resolution import parse_instant

ACTIONS = ('update', 'approve', 'dismiss')
BATCH_TOOL = 'proposal_batch_v1'
_CODES = {'role': 'ROLE_REQUIRED'}


class Refused(StorageError):
    """A typed refusal of ONE action (its transaction rolled back, nothing of it persists). ``reason`` is a fixed key; ``task`` the
    task that already exists for the origin; ``missing`` the fields an approval still lacks; ``count`` how many open questions block."""

    def __init__(self, reason, *, task=None, missing=(), count=0):
        super().__init__(_CODES.get(reason, 'VERSION_CONFLICT'), reason)
        self.reason, self.task, self.missing, self.count = reason, task, tuple(missing), count


def peek(store, scope, proposal_id):
    """The current row + sources + missing fields of ONE proposal (DB only), for the ingress to plan the live checks. Authority comes
    from the pinned ref the caller already resolved; this decides nothing."""
    with store.connection() as c:
        row = c.execute('SELECT * FROM task_proposals WHERE id=? AND team_id=?', (proposal_id, scope.team_id)).fetchone()
        if row is None:
            raise StorageError('NOT_FOUND')
        return {**dict(row), 'source_ids': store.source_ids(c, proposal_id, scope.team_id), 'missing': json.loads(row['missing_fields'])}


def _result(row, action, ordinal, **extra):
    return {**tp._result(row), 'action': action, 'n': ordinal, 'title': row['title'], 'owner': row['proposed_owner_user_id'],
            'due': row['proposed_due_at'], **extra}


def _future(store, instant):
    """True when ``instant`` is strictly after the database's own clock NOW (the one the transaction runs on)."""
    return instant is not None and parse_instant(instant) > parse_instant(store.now())


def _bind_batch(store, c, team, actor, base_key, batch, proposal_id, *, leader, epoch):
    """The first committed action of a command binds its whole batch AND the authority it was made under (was the actor the current
    leader, in which leadership epoch); any other batch of the same command is refused. The record is immutable once written."""
    key = tp.COMMAND_PREFIX + base_key + ':batch'
    row = c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=?', (team, key)).fetchone()
    if row is not None:
        if row['actor_id'] != actor or json.loads(row['result_json']).get('digest') != batch['digest']:
            raise Refused('stale')
        return
    bound = {'digest': batch['digest'], 'count': batch['count'], 'leader': bool(leader), 'epoch': epoch}
    store.insert(c, 'operation_requests', id=identity(team, key), team_id=team, idempotency_key=key, tool_name=BATCH_TOOL, actor_kind='user',
                 actor_id=actor, request_digest=batch['digest'], state='completed', result_json=canonical(bound),
                 result_resource_id=proposal_id, resource_kind='task_proposal', created_at=store.now(), completed_at=store.now())


def apply(store, scope, snap, *, action, proposal_id, expected_version, epoch, evidence_id, batch, changes=None, resolution=None,
          owner_access=None, presence=None, confirmed_questions=(), ordinal=0):
    """Run ONE action in its own write transaction -> the result dict (``replayed`` says whether it was already recorded) or a typed
    ``StorageError`` / ``Refused`` (nothing persists). ``epoch``: the leadership epoch the pinned ref was issued under; ``batch``:
    ``{'digest', 'count'}`` of the command's whole resolved batch; ``changes``: the validated fields (bound to ``resolution``, the
    sealed P15 binding that derived owner / due); ``presence`` / ``owner_access``: the fresh live checks of the final owner (approve);
    ``confirmed_questions``: ``[(question id, pinned version)]`` the leader explicitly settled together with this action."""
    if action not in ACTIONS or type(expected_version) is not int or type(epoch) is not int or not isinstance(batch, dict):
        raise StorageError('INVALID_ARGUMENT')
    normalized = tp.normalize_changes(changes) if changes else None
    if (action == 'update' and not normalized) or (action == 'dismiss' and (normalized or confirmed_questions)):
        raise StorageError('INVALID_ARGUMENT')                  # update needs fields; dismiss takes no fields and no confirmation
    confirmed = tuple(sorted((str(i), int(v)) for i, v in confirmed_questions))
    team, actor = scope.team_id, str(scope.actor_id)
    semantic = {'action': action, 'proposal_id': proposal_id, 'expected_version': expected_version, 'epoch': epoch,
                'changes': normalized, 'confirmed': confirmed}
    with store.connection(write=True) as c:
        require_member(c, team, actor)
        leader = tp._leader(c, team)
        if action != 'update' and actor != leader:
            raise Refused('role')
        ref, ckey, request, command = tp._prepare(c, scope, snap, evidence_id, 'act:' + action, semantic, slot=proposal_id)
        key = tp.COMMAND_PREFIX + ckey
        stored = c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=?', (team, key)).fetchone()
        if stored is not None:                                    # this message already acted on this proposal: the record wins
            if stored['tool_name'] != tp.COMMAND_TOOL or stored['actor_id'] != actor:
                raise StorageError('VERSION_CONFLICT')
            row = c.execute('SELECT proposed_by FROM task_proposals WHERE id=? AND team_id=?', (proposal_id, team)).fetchone()
            if row is None or (actor != leader and row['proposed_by'] != actor):
                raise StorageError('ROLE_REQUIRED')               # a replay is shown only to someone who may still see it
            tp.require_proposal_scope(store, c, scope, snap, proposal_id, require_evidence=False)
            return {**json.loads(stored['result_json']), 'replayed': True}
        if leader_epoch(c, team) != epoch:
            raise Refused('stale')                                # the leadership changed since the ref was issued
        _bind_batch(store, c, team, actor, ckey[:-len(':' + proposal_id)], batch, proposal_id, leader=actor == leader, epoch=epoch)
        row = c.execute('SELECT * FROM task_proposals WHERE id=? AND team_id=?', (proposal_id, team)).fetchone()
        if row is None:
            raise StorageError('NOT_FOUND')
        if actor != leader and row['proposed_by'] != actor:
            raise StorageError('ROLE_REQUIRED')                   # an owner / proposer touches only their own proposal
        tp.require_proposal_scope(store, c, scope, snap, proposal_id)
        try:
            row = tp._open_for(c, team, actor, proposal_id, expected_version, leader_only=action != 'update')
        except StorageError as exc:
            raise Refused('stale') if exc.error_code == 'VERSION_CONFLICT' else exc
        if normalized and not (_future(store, normalized['due_at']) if normalized.get('due_at') else True):
            raise Refused('overdue')                              # a newly set deadline must still be in the future NOW
        if action == 'dismiss':
            result = _result(tp.apply_dismiss(store, c, scope, snap, row, command), action, ordinal)
            _close_questions(store, c, scope, proposal_id, epoch, 'dismissed', confirmed=None)
        else:
            new = tp.apply_update(store, c, scope, snap, row, normalized, resolution, command) if normalized else row
            if action == 'update':
                result = _result(new, action, ordinal)
            else:
                result = _approve(store, c, scope, snap, new, evidence_id=evidence_id, ref=ref, command=command, epoch=epoch,
                                  owner_access=owner_access, presence=presence, confirmed=confirmed, ordinal=ordinal,
                                  expected_owner=(normalized or {}).get('owner_user_id'))
        return tp._complete(store, c, team, actor, key, request, result)


def _close_questions(store, c, scope, proposal_id, epoch, outcome, *, confirmed):
    """Close every open question linked to the proposal through the shared CAS, in THIS transaction. ``confirmed`` (approve): the
    scoped confirmation must equal the proven open set exactly (ids and versions); None (dismiss): the proposal itself is gone."""
    open_now = mq.blocker_rows(c, store, scope.team_id, proposal_id, epoch)
    if confirmed is not None and tuple(sorted(open_now)) != confirmed:
        raise Refused('blocked', count=len(open_now))             # hidden, stale, partial or boolean-only: nothing is approved
    for qid, version in open_now:
        mq.answer_in_transaction(store, c, scope, qid, version, outcome)


def _approve(store, c, scope, snap, row, *, evidence_id, ref, command, epoch, owner_access, presence, confirmed, ordinal, expected_owner):
    """The approval of ``row`` (already carrying its fields) inside the action transaction."""
    team, actor, pid = scope.team_id, str(scope.actor_id), row['id']
    missing = tp._missing({k: row[k] for k in tp.FIELDS})
    if missing:
        raise Refused('missing', missing=missing)                 # nothing half-applied: the whole action rolls back
    owner, due = row['proposed_owner_user_id'], row['proposed_due_at']
    if not _future(store, due):
        raise Refused('overdue')                                  # never a task that is already overdue (checked on the DB clock NOW)
    if expected_owner is not None and owner != expected_owner:
        raise Refused('stale')
    open_now = mq.blocker_rows(c, store, team, pid, epoch)
    if tuple(sorted(open_now)) != confirmed and (open_now or confirmed):
        raise Refused('blocked', count=len(open_now))
    if presence is None or not {owner, actor} <= set(presence.present):
        raise StorageError('PERMISSION_UNVERIFIED')               # a fresh human-member check of the FINAL owner, never the DB alone
    if owner_access is None:
        raise StorageError('TOOL_NOT_AVAILABLE')
    sources = tuple(sorted({*store.source_ids(c, pid, team), *snap.source_ids, ref['source_id']}))
    access = owner_access.decision if (owner_access.owner_user_id == owner and set(sources) <= set(owner_access.source_ids)) else 'unknown'
    fingerprint = digest({'v': 2, 'proposal': [pid, row['version']], 'owner': owner, 'due': due, 'title': row['title'], 'command': evidence_id})
    outcome = origin.commit_proposal_assignment(
        store, c, scope, snap, command_evidence_id=evidence_id, proposal=dict(row),
        facts=origin.AssignmentFacts(title=row['title'], owner=owner, due=due, fingerprint=fingerprint, sources=sources,
                                     owner_source_access=access, description=row['description'] or '', proposal_id=pid))
    if outcome.state != 'applied':                                # another entry already made this origin's task: never a second one
        raise Refused('existing_task' if outcome.state == 'replay' else 'origin_conflict', task=outcome.task)
    task = outcome.task
    promoted = tp.promote_in_transaction(store, c, team, actor, pid, row['version'], task_id=task['id'], command=command)
    for qid, version in open_now:                                 # the explicitly confirmed questions close WITH the approval
        mq.answer_in_transaction(store, c, scope, qid, version, 'resolved')
    return {**promoted, 'action': 'approve', 'n': ordinal, 'title': row['title'], 'owner': owner, 'due': due, 'task_id': task['id'],
            'closed_questions': len(open_now)}


def recorded(store, scope):
    """-> ``(results, batch)``: the results already recorded for THIS command message by THIS actor (ordered by action number) and
    the batch record the first committed action bound (``{'digest','count','leader','epoch'}``, None = unknown). DB only; the ingress
    replays them before any model call."""
    event = str(scope.event_key)
    if not event.startswith('message:') or len(scope.source_ids) != 1:
        return [], None
    base = tp.COMMAND_PREFIX + tp.command_key(scope.team_id, scope.source_ids[0], event.split(':', 1)[1])
    with store.connection() as c:
        rows = c.execute('SELECT result_json FROM operation_requests WHERE team_id=? AND tool_name=? AND actor_id=? AND instr(idempotency_key,?)=1',
                         (scope.team_id, tp.COMMAND_TOOL, str(scope.actor_id), base + ':')).fetchall()
        batch = c.execute('SELECT result_json FROM operation_requests WHERE team_id=? AND tool_name=? AND actor_id=? AND idempotency_key=?',
                          (scope.team_id, BATCH_TOOL, str(scope.actor_id), base + ':batch')).fetchone()
    found = []
    for row in rows:
        try:
            value = json.loads(row['result_json'])
        except ValueError:
            continue
        if isinstance(value, dict) and value.get('action') in ACTIONS:
            found.append(value)
    bound = None
    if batch is not None:
        try:
            bound = json.loads(batch['result_json'])
        except ValueError:
            bound = None
        if not isinstance(bound, dict):
            bound = None
    return sorted(found, key=lambda v: (v.get('n', 0), v.get('proposal_id', ''))), bound
