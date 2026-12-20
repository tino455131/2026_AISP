"""The shared TASK SERVICE core: origin identity + the ONE persistence path of a verified assignment (P50 TOOL04/05; the single
internal interface the future P28 meeting-sharing entry must use. P28 itself is NOT enabled and there is no public write here).

One underlying assignment = ONE primary origin: the single authoring message, identified by PRIVILEGED evidence (the team, the
source and the message id read from a captured, current, actor-authored ``source_refs`` row), never by a model title, a due date, a
model-supplied id or a list of ids. Every entry that can create a task from that message - the channel flow today, a trusted
meeting entry later, with or without a meeting label, also after the task was closed - derives the SAME identifiers:

* ``root``      ``task_proposals.command_key(team, source, message)``  (what the channel flow already roots its drafts at)
* ``event_key`` ``'directive:' + root``  the ``tasks.assignment_event_key`` / ``operation_requests`` idempotency key
* ``task_id``   ``identity(team, 'assignment', event_key)``  the persisted task id (ONE task row per origin, ever)

``commit_assignment`` is the only way an origin-bound task row is written, replayed or refused. Inside the CALLER'S transaction it

1. requires the current leader of the team and a scope that contains every source (``ROLE_REQUIRED`` / ``INVALID_EVIDENCE``);
2. derives the origin itself from the evidence ids it is given: the primary evidence must be captured in this execution, authored
   by the scope's actor, inside the scope, and CURRENT (unedited, undeleted); every supporting evidence id (the item's wider
   multi-message provenance) must be captured, same team, inside the scope and current. A TaskOrigin can only come from here, so
   a root that is unrelated to the evidence can not be claimed. The complete source set must contain every evidence source and
   the execution's own observed sources (never a loose list);
3. decides, before any duplicate-title rule and before any write, with exact verified identifiers only: ``applied`` (no task of
   this origin yet: ``TeamStore._assign_task_in_transaction`` writes it), ``replay`` (a task of this origin exists, open or
   closed, with the same owner id and due instant), ``conflict`` (it exists with a different owner or due instant), or
   ``ambiguous`` (the trusted caller reports more than one item under this origin: nothing is written, the caller must ask).
   Nothing here reads a title or any message text.

The caller owns everything around it in the same transaction (flow revisions, ledger rows, proposal promotion). ``meeting_id`` is an
optional LABEL: if given it must be a bounded printable string naming a meeting of the SAME team and source; it is never an
identity and grants no authority. Nothing here is model-facing.
"""
import sqlite3
from dataclasses import dataclass, replace

from .common import StorageError, identity
from .evidence import ProjectSnapshot, validate_current_ref, validate_snapshot
from .tool_operations import ExecutionScope
from . import task_batch, task_proposals as tp

EVENT_KEY_PREFIX = 'directive:'
MEETING_ID_LIMIT = 80
STATES = ('applied', 'replay', 'conflict', 'ambiguous')


def origin_root(team, source_id, message_id):
    """Canonical origin id of one authoring message, independent of the ingress entry and of the event."""
    return tp.command_key(team, source_id, message_id)


def assignment_event_key(root):
    return EVENT_KEY_PREFIX + root


def assignment_task_id(team, root):
    return identity(team, 'assignment', assignment_event_key(root))


@dataclass(frozen=True)
class TaskOrigin:
    """Produced ONLY by ``origin_from_evidence`` (never constructed from loose parameters by a caller)."""
    team_id: str
    source_id: str
    message_id: str
    root: str
    evidence_ids: tuple                  # primary evidence first, then the supporting (multi-message) evidence, unique
    source_ids: tuple                    # the sources of ALL those evidence rows, sorted, unique
    meeting_id: str | None = None        # optional validated label; never part of the identity

    @property
    def event_key(self):
        return assignment_event_key(self.root)

    @property
    def task_id(self):
        return assignment_task_id(self.team_id, self.root)


@dataclass(frozen=True)
class AssignmentFacts:
    """The already VERIFIED content of one assignment, assembled by trusted code (never from model arguments)."""
    title: str
    owner: str                           # verified member id
    due: str                             # canonical due instant
    fingerprint: str                     # digest of the caller's semantic binding (legacy idempotency compatibility)
    sources: tuple                       # the task's complete source set
    owner_source_access: str = 'unknown'
    description: str = ''
    proposal_id: str | None = None
    collaborators: tuple = ()


@dataclass(frozen=True)
class CommitOutcome:
    state: str                           # one of STATES
    task: dict | None                    # the persisted row (applied / replay / conflict; ambiguous: the existing one, if any)
    origin: TaskOrigin


def _ensure_current(c, team, evidence_id, current):
    if current is None:
        return
    row = c.execute('SELECT author_id FROM source_refs WHERE id=? AND team_id=?', (evidence_id, team)).fetchone()
    if not row:
        raise StorageError('INVALID_EVIDENCE')
    current(c, team, evidence_id, row['author_id'])


def origin_from_evidence(c, scope, snap, evidence_id, *, supporting=(), meeting_id=None, current=None):
    """The origin of an execution's own captured message (see the module docstring). ``current`` is the currentness probe
    ``(c, team, evidence_id, author)``; None = the real ``validate_current_ref`` looked up at call time. Only an offline fixture
    passes one: ``commit_assignment`` (the only write path) has no such parameter."""
    current = validate_current_ref if current is None else current
    row = tp.command_evidence_row(c, scope, snap, evidence_id)
    _ensure_current(c, scope.team_id, evidence_id, current)
    extra, sources = [], {row['source_id']}
    for other in supporting:
        if not isinstance(other, str) or other not in snap.captured_ids:
            raise StorageError('INVALID_EVIDENCE')
        ref = c.execute('SELECT team_id,source_id,message_id FROM source_refs WHERE id=?', (other,)).fetchone()
        if (not ref or ref['team_id'] != scope.team_id or ref['source_id'] not in scope.source_ids
                or ref['source_id'] not in snap.source_ids or not ref['message_id']):
            raise StorageError('INVALID_EVIDENCE')
        _ensure_current(c, scope.team_id, other, current)
        sources.add(ref['source_id'])
        if other != evidence_id and other not in extra:
            extra.append(other)
    if meeting_id is not None:
        if not (isinstance(meeting_id, str) and 0 < len(meeting_id) <= MEETING_ID_LIMIT and meeting_id.isprintable()):
            raise StorageError('INVALID_ARGUMENT')
        # a label is accepted only when it names a meeting of THIS team and THIS origin source (it grants nothing)
        if not c.execute('SELECT 1 FROM meetings WHERE id=? AND team_id=? AND source_id=?',
                         (meeting_id, scope.team_id, row['source_id'])).fetchone():
            raise StorageError('INVALID_EVIDENCE')
    return TaskOrigin(scope.team_id, row['source_id'], str(row['message_id']),
                      origin_root(scope.team_id, row['source_id'], row['message_id']), (evidence_id, *extra),
                      tuple(sorted(sources)), meeting_id)


def find_task(store, c, scope, root):
    """The persisted task of this origin in ANY status (closed ones included), or None. Disclosed only when every source of the
    task lies inside the caller's scope (the same rule as the channel replay); otherwise ``INVALID_EVIDENCE``."""
    task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?',
                     (assignment_task_id(scope.team_id, root), scope.team_id)).fetchone()
    if task is None:
        return None
    if not set(store.source_ids(c, task['id'], scope.team_id)) <= set(scope.source_ids):
        raise StorageError('INVALID_EVIDENCE')
    return dict(task)


def same_assignment(task, *, owner, due):
    """Exact verified identifiers only: the same owner id and the same due instant."""
    return str(task.get('owner_user_id')) == str(owner) and str(task.get('due_at')) == str(due)


def commit_assignment(store, c, scope, snap, *, evidence_id, facts, supporting=(), meeting_id=None, origin_items=1, slot=None):
    """Apply OR replay OR refuse one verified assignment inside the caller's transaction ``c`` (see the module docstring).

    The execution and the snapshot are validated FIRST, before any lookup, replay or write: a real user ``ExecutionScope`` with a
    scope, a real, CURRENT ``ProjectSnapshot`` of the same team inside that scope, and no private owner (private/DM content can
    never become project task content).

    ``origin_items``: how many distinct items the trusted caller found under this origin message in its batch (structure, never a
    guess). Anything but exactly one is ``ambiguous``: nothing is created."""
    facts_ok = _prologue(store, c, scope, snap, facts)
    if type(origin_items) is not int or origin_items < 1:
        raise StorageError('INVALID_ARGUMENT')
    origin = origin_from_evidence(c, scope, snap, evidence_id, supporting=supporting, meeting_id=meeting_id)
    if slot is not None:
        # P0-B: a CHILD of a frozen batch origin: its own root / event key / task id, only for a slot of the sealed manifest
        task_batch.require_slot(store, c, scope.team_id, origin.root, slot)
        origin = replace(origin, root=task_batch.child_root(origin.root, slot))
    return _finish(store, c, scope, snap, origin, facts_ok, origin_items=origin_items)


def _prologue(store, c, scope, snap, facts):
    """The checks every task commit starts with: a real user execution and a current snapshot inside its scope, no private owner, the
    CURRENT leader, and verified facts. -> ``facts``."""
    if (not isinstance(scope, ExecutionScope) or scope.actor_kind != 'user' or not scope.actor_id or not scope.source_ids
            or not isinstance(snap, ProjectSnapshot) or snap.team_id != scope.team_id or snap.private_owner_ids
            or not set(snap.source_ids) <= set(scope.source_ids)):
        raise StorageError('INVALID_EVIDENCE')
    validate_snapshot(c, scope.team_id, snap)                          # source versions / evidence rows are still current
    store.leader(c, scope.team_id, scope.actor_id)                     # ROLE_REQUIRED unless the current leader
    if not isinstance(facts, AssignmentFacts) or not facts.sources:
        raise StorageError('INVALID_ARGUMENT')
    return facts


def _finish(store, c, scope, snap, origin, facts, *, origin_items=1):
    """The ONE shared tail of ``commit_assignment`` and ``commit_proposal_assignment``: source containment, the exact-identifier
    duplicate rule of the ORIGIN (applied / replay / conflict / ambiguous), the single task writer and the evidence of the whole
    provenance. Nothing here reads a title or any text."""
    team, actor = scope.team_id, scope.actor_id
    sources = set(facts.sources)
    if not sources <= set(scope.source_ids) or not set(origin.source_ids) <= sources or not set(snap.source_ids) <= sources:
        raise StorageError('INVALID_EVIDENCE')
    base, slot = task_batch.split_root(origin.root)
    if slot is None and task_batch.read_manifest(store, c, team, base) is not None:
        return CommitOutcome('conflict', None, origin)      # P0-B: the plain root of a frozen batch origin: single and batch never mix
    existing = find_task(store, c, scope, origin.root)
    if origin_items != 1:
        return CommitOutcome('ambiguous', existing, origin)
    if existing is not None:
        same = same_assignment(existing, owner=facts.owner, due=facts.due)
        return CommitOutcome('replay' if same else 'conflict', existing, origin)
    try:
        task = store._assign_task_in_transaction(
            c, team, actor, facts.title, facts.description, facts.owner, facts.due, task_id=origin.task_id,
            fingerprint=facts.fingerprint, source_ids=tuple(sorted(sources)), assignment_event_key=origin.event_key,
            source_ref_id=origin.evidence_ids[0], private_evidence=None, collaborators=facts.collaborators,
            proposal_id=facts.proposal_id, owner_source_access=facts.owner_source_access, provenance=snap,
            private_evidence_ref=None, meeting_id=origin.meeting_id)        # P59: the verified label of a NEWLY created task only
    except sqlite3.IntegrityError:
        raise StorageError('VERSION_CONFLICT') from None                # e.g. one_assignment_per_proposal race
    for eid in origin.evidence_ids:                                     # the WHOLE multi-message provenance is represented
        source = c.execute('SELECT source_id FROM source_refs WHERE id=? AND team_id=?', (eid, team)).fetchone()['source_id']
        c.execute('INSERT OR IGNORE INTO resource_evidence(resource_id,team_id,source_id,source_ref_id) VALUES (?,?,?,?)',
                  (origin.task_id, team, source, eid))
    return CommitOutcome('applied', task, origin)


def proposal_origin(store, c, scope, snap, proposal, command_evidence_id):
    """P61: the origin of the task that APPROVING ``proposal`` creates. Unlike ``origin_from_evidence`` the origin message is the one
    the proposal itself was born from (its ``candidate_key`` IS that message's root, whoever wrote it: a member's message can be the
    origin of a proposal), while the COMMAND is the current leader's own, captured, current message of this execution
    (``command_evidence_id``): a member's evidence is never taken as a leader command, and the leader's command is never the origin.

    One proposal = one origin = one task id, forever (the same ``directive:<root>`` / ``assignment_task_id`` every other entry
    derives), so a later chat assignment or meeting summary from that very message replays/conflicts instead of creating a second
    task. Every proposal evidence row must still be a current message of a scope source. -> TaskOrigin (the command evidence is
    the primary evidence the task row is written with; the proposal's evidence follows)."""
    team = scope.team_id
    root = proposal['candidate_key']
    if not isinstance(root, str) or not root:
        raise StorageError('INVALID_EVIDENCE')
    # P0-B: the key is the message's root, or ``<root>:<slot>`` of ONE child of its frozen batch (a slot of the sealed manifest only)
    base, slot = task_batch.split_root(root)
    if slot is not None:
        task_batch.require_slot(store, c, team, base, slot)
    command = tp.command_evidence(c, scope, snap, command_evidence_id)
    refs = c.execute('SELECT r.id,r.author_id,r.source_id,r.message_id FROM resource_evidence e JOIN source_refs r ON r.id=e.source_ref_id '
                     'AND r.team_id=e.team_id WHERE e.resource_id=? AND e.team_id=? ORDER BY r.id', (proposal['id'], team)).fetchall()
    primary = [r for r in refs if r['message_id'] and tp.command_key(team, r['source_id'], r['message_id']) == base]
    if len(primary) != 1 or any(r['source_id'] not in scope.source_ids for r in refs):
        raise StorageError('INVALID_EVIDENCE')
    for r in refs:
        validate_current_ref(c, team, r['id'], r['author_id'])           # an edited / deleted origin or support message is no origin
    meeting_id = proposal['meeting_id']
    if meeting_id is not None and not c.execute('SELECT 1 FROM meetings WHERE id=? AND team_id=? AND source_id=?',
                                                (meeting_id, team, primary[0]['source_id'])).fetchone():
        raise StorageError('INVALID_EVIDENCE')                           # the verified label of THIS origin's source, or none
    sources = {command['source_id'], *(r['source_id'] for r in refs)}
    evidence = (command['id'], *[r['id'] for r in refs if r['id'] != command['id']])
    return TaskOrigin(team, primary[0]['source_id'], str(primary[0]['message_id']), root, evidence, tuple(sorted(sources)), meeting_id)


def commit_proposal_assignment(store, c, scope, snap, *, command_evidence_id, proposal, facts):
    """P61: apply OR replay OR refuse the task of ONE approved proposal inside the caller's transaction ``c``, through the same
    persistence path and the same exact-identifier duplicate rule as ``commit_assignment``: ``applied`` (no task of this origin
    yet), ``replay`` (a task of the origin exists, same owner id and due instant: nothing is written), ``conflict`` (it exists
    with another owner or due). The caller promotes the proposal ONLY for ``applied``. Current leader and scope are required
    exactly as in ``commit_assignment``; ``facts.proposal_id`` must be this proposal."""
    _prologue(store, c, scope, snap, facts)
    if facts.proposal_id != proposal['id']:
        raise StorageError('INVALID_ARGUMENT')
    origin = proposal_origin(store, c, scope, snap, proposal, command_evidence_id)
    return _finish(store, c, scope, snap, origin, facts)
