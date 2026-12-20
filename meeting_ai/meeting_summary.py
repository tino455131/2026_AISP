"""P28 TOOL03: run ONE durable meeting-summary job end to end (leased job -> analysis -> checks -> ONE atomic commit).

Who decides what
----------------
The MODEL alone interprets meaning (via the teammate's installed ``summarize_meeting`` and the strict structured schema of
``meeting_tools``); this module never reads, matches or judges any wording. It only enforces structure and verifiable facts:

* the job's leader is the CURRENT leader of the SAME leadership epoch that ended the meeting, and the cited authoring message of an
  explicit assignment was written by that leader inside that epoch (a mid-meeting transfer fails closed: older lines become review);
* a task is created only through the shared task service (``task_origin.commit_assignment``) from an ``assign`` item whose requester
  is that leader, with an active human owner (fresh Discord REST), a deadline resolved in the confirmed team zone, one origin
  message per item (more than one -> nothing written, clarification), and captured, current evidence;
* everything else is a versioned proposal (``task_proposals.commit_proposal``, actor = the author of the primary evidence) or a
  review entry; ``dismissed`` creates nothing; an existing origin / proposal / catalog ref is never duplicated; a change to an
  existing task is never edited here: it is LISTED, or (P63, ``Services.task_changes``) staged as the proposer's own P53 proposal whose
  preview is queued after the post's ACK and decided by the current leader's button (TOOL06 core);
* no network I/O happens inside the commit transaction: model, Discord ACL, owner access and presence are fetched before it, and
  the transaction re-validates the lease, the whole meeting snapshot (boundaries, lines, edits/deletes, task pins, bot policy),
  the leader and the epoch, then writes tasks, proposals, the public post (``queue_source_summary``), private notices and the job
  result together, or nothing.

The public post goes to the original source only through the outbox service path (``queue_source_summary``); the outbox
re-checks the live audience and the source versions before sending. Owner access problems are told to the leader privately only.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from functools import partial

from team_storage import meeting_summary_jobs as jobs
from team_storage import meeting_questions, meetings, question_asks, task_origin as origin, task_proposals as tp
from team_storage import task_assignment as ta, task_batch, task_change as tc
from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError, digest
from team_storage.evidence import ProjectSnapshot, ProvenanceTracker, capture_project_evidence, read_project_history
from team_storage.task_resolution import SettingsProof, event_instant, parse_instant, read_settings_proof
from team_storage.time_display import clock_for
from team_storage.tool_operations import ExecutionScope
from . import meeting_summary_render as render
from . import member_context as members_ctx
from .meeting_tools.contract import MeetingAnalysisError
from .meeting_tools.loader import load_fixed
from .meeting_tools.runtime import MeetingAnalysisRuntime
from .meeting_tools.snapshot import require_current
from .task_resolution import ConfirmedTimezone, resolve_deadline

RUN_BUDGET = 420.0            # whole job; the Node driver kills the process a little later; the lease (900 s) outlives both
ANALYSIS_TIMEOUT = 150.0      # per live grant and for the candidate's model calls (meeting_tools.runtime)
GRANT_TIMEOUT = 30.0
CHANGE_PROBES = 4             # P63: concurrent per-person proofs of a meeting's changes
MAX_CAPTURED = 150            # distinct cited messages captured as evidence (a deterministic bound)
PERMANENT = frozenset({'CANDIDATE_MISSING', 'CANDIDATE_INVALID', 'NOT_ENABLED', 'MEETING_TRUNCATED', 'SNAPSHOT_INVALID'})
ABORT = frozenset({'HISTORY_CHANGED', 'STALE_JOB', 'ROLE_REQUIRED'})      # per-item StorageErrors that abort the whole commit


class StopJob(Exception):
    """Finish the job WITHOUT a result and without any message (the authority it was queued under no longer holds)."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass
class Services:
    """The injected seams. Production builds them over Discord REST (``meeting_summary_worker``); offline checks inject fakes."""
    authorize: object                  # async (member_id, source_ids) -> SourceAccessResult  (live ACL of that member AND the bot)
    member: object                     # async (user_id) -> Member | None  (fresh guild member read; None = not a member)
    adapter: object                    # AnalysisAdapter (injected; the OpenAI Responses adapter in production)
    bot_user_id: str
    guild_id: str
    loader: object = load_fixed
    proactive: bool = False            # P62: issue the routed (v4) request and plan the proactive asks (off = byte-for-byte the P59 behaviour)
    task_changes: bool = False         # P63: stage each eligible change_existing_review as a P53 proposal (off = the change is only listed)
    member_context: bool = False       # shared Member Context + verified task-operation facts in the model input (off = byte-for-byte earlier)


@dataclass
class Prepared:
    scope: ExecutionScope
    meeting: dict
    channel_id: str
    epoch_start: object                # datetime | None


@dataclass
class Plan:
    index: int
    item: object
    route: str                         # assign | proposal | reference | change | change_clarify (P63) | collision
    primary: object = None             # the Evidence whose message is the origin of a write
    owner_id: str | None = None
    due_at: str | None = None
    access: str = 'unknown'
    reasons: list = field(default_factory=list)
    slot: str | None = None            # P0-B: the child slot of a split origin message (a unique verbatim anchor), else None


def _code(exc):
    """A fixed code only: never an exception message (it could carry provider or meeting text)."""
    code = getattr(exc, 'error_code', None) or getattr(exc, 'reason_code', None)
    if code is None and isinstance(exc, MeetingAnalysisError):
        code = exc.code
    return jobs.safe_code(code)


# ------------------------------------------------------------------------------------------------ prepare / plan

def _prepare(store, services, job):
    with store.connection() as c:
        team = c.execute('SELECT * FROM teams WHERE id=?', (job['team_id'],)).fetchone()
        meeting = c.execute('SELECT * FROM meetings WHERE id=? AND team_id=?', (job['meeting_id'], job['team_id'])).fetchone()
        source = c.execute('SELECT * FROM sources WHERE id=? AND team_id=?', (job['source_id'], job['team_id'])).fetchone()
        epoch = c.execute('SELECT started_at FROM leader_epochs WHERE team_id=? AND version=?',
                          (job['team_id'], job['leader_epoch'])).fetchone()
    if team is None or meeting is None or source is None or source['availability'] != 'present':
        raise StopJob('MEETING_INVALID')
    if str(team['guild_id']) != str(services.guild_id):
        raise StopJob('GUILD_MISMATCH')                       # restricted to the configured guild
    if team['state'] != 'active' or team['leader_user_id'] != job['leader_user_id'] or team['version'] != job['leader_epoch']:
        raise StopJob('LEADER_CHANGED')
    if (meeting['source_id'] != job['source_id'] or meeting['ended_by'] != job['leader_user_id'] or not meeting['end_message_id']
            or meeting['state'] not in meetings.ENDED_STATES):
        raise StopJob('MEETING_INVALID')
    scope = ExecutionScope(str(team['guild_id']), job['team_id'], 'user', job['leader_user_id'],
                           'message:' + str(meeting['end_message_id']), (job['source_id'],))
    try:
        started = parse_instant(epoch['started_at']) if epoch else None
    except StorageError:
        started = None
    return Prepared(scope, dict(meeting), str(source['channel_id']), started)


def _instant(text):
    try:
        return parse_instant(text)
    except StorageError:
        return None


def _plan(analysis, snapshot, prep, leader):
    """Pure structure over the validated analysis. Model text confers no authority: only exact ids, epochs and the item kind."""
    lines = snapshot.inputs.lines
    plans = []
    # P58: an item the MODEL linked to an open question (exact ``item_index``) is not settled. Only that exact index counts: no
    # question text, wording or similarity is read, and a question without a link blocks nothing.
    linked = {q.item_index for q in analysis.questions if q.item_index is not None}
    for index, item in enumerate(analysis.items):
        if item.kind == 'dismissed':
            continue                                           # a negation / rejection: nothing is created and nothing is posted
        if item.kind == 'reference_existing':
            plans.append(Plan(index, item, 'reference'))
            continue
        if item.kind == 'change_existing_review':
            plans.append(Plan(index, item, 'change'))
            continue
        plan = Plan(index, item, 'proposal', owner_id=item.owner_id)
        if item.kind == 'assign':
            primary = next((e for e in item.evidence if e.author_id == item.requested_by_id), None)
            written = _instant(lines[primary.line - 1].created_at) if primary is not None else None
            if item.commitment != 'explicit':
                # P58: the MODEL classified this as a volunteer / tentative / unclear commitment. Complete fields do not turn it into
                # a task: it stays a proposal (the exact enum value is the model's; the backend reads no wording)
                plan.reasons.append('NOT_EXPLICIT')
            elif index in linked:
                plan.reasons.append('OPEN_QUESTION')           # unresolved by the model's own account: a review proposal, never a task
            elif (item.requested_by_id == leader and primary is not None and prep.epoch_start is not None and written is not None
                    and written >= prep.epoch_start and item.owner_id is not None and item.deadline_local is not None):
                plan.route, plan.primary = 'assign', primary
            else:
                plan.reasons.append('NOT_AUTHORIZED')           # review only: never an automatic task
        plan.primary = plan.primary or item.evidence[0]
        plans.append(plan)
    origins = {}
    for plan in plans:
        if plan.route in ('assign', 'proposal'):
            origins.setdefault(plan.primary.message_id, []).append(plan)
    for group in origins.values():
        if len(group) > 1 and not _anchor_group(group, lines):  # two candidates under one origin message: ask, never guess
            for plan in group:
                plan.route = 'collision'
    return plans


def _anchor_group(group, lines):
    """P0-B: several candidates under ONE origin message may each be a child of that message only when every one has its own safe source
    anchor: its ``title`` occurs EXACTLY ONCE verbatim in the cited original, and the anchors are distinct and do not overlap (structure
    only: the MODEL decided the split, the backend compares offsets, never wording or similarity). All or nothing: ONE item without an
    anchor (or two sharing one) leaves the whole group a collision to clarify, so no first item is ever guessed. Sets ``plan.slot``."""
    slots = []
    for plan in group:
        content = lines[plan.primary.line - 1].content
        title = plan.item.title.strip() if isinstance(plan.item.title, str) else ''
        first = content.find(title) if title else -1
        if first < 0 or content.find(title, first + 1) >= 0:
            return False
        try:
            slots.append(task_batch.slot_of(first, first + len(title)))
        except StorageError:
            return False
    try:
        task_batch.check_slots(slots)
    except StorageError:
        return False
    if len(set(slots)) != len(slots):
        return False
    for plan, slot in zip(group, slots):
        plan.slot = slot
    return True


def _facts(store, prep, snapshot, plans, changes=False):
    """DB-only facts: confirmed-zone deadlines and active membership. Anything unverifiable degrades an item to review."""
    now = parse_instant(store.now())
    with store.connection() as c:
        proof = read_settings_proof(c, store, prep.scope.team_id, event_instant(prep.scope.event_key), now=now)
        wanted = {p.owner_id for p in plans if p.owner_id} | {p.primary.author_id for p in plans if p.route in ('assign', 'proposal')}
        active = {u for u in wanted if c.execute("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND membership_state='active'",
                                                 (prep.scope.team_id, u)).fetchone()}
    zone = (ConfirmedTimezone(prep.scope.guild_id, proof.timezone, proof.version)
            if isinstance(proof, SettingsProof) and snapshot.inputs.timezone_known and proof.timezone == snapshot.inputs.timezone else None)
    for p in plans:
        if p.route == 'change':                                # P63: only the STRUCTURED deadline is resolved (confirmed zone, existing helper)
            if changes and p.item.change and p.item.change.get('deadline_local') and zone is not None:
                got = resolve_deadline(p.item.change['deadline_local'], settings=zone, now=now)
                p.due_at = got.due_at if got.status == 'resolved' else None
            continue
        if p.route not in ('assign', 'proposal'):
            continue
        if p.owner_id and p.owner_id not in active:
            p.owner_id = None
            p.reasons.append('OWNER_NOT_MEMBER')
        if p.item.deadline_local and zone is not None:
            got = resolve_deadline(p.item.deadline_local, settings=zone, now=now)
            p.due_at = got.due_at if got.status == 'resolved' else None
        if p.route == 'assign' and (p.owner_id is None or p.due_at is None):
            p.route = 'proposal'
            p.reasons.append('NOT_VERIFIED')
        if p.primary.author_id not in active:
            p.route = 'unprocessed'                            # the origin author is no longer an active member: nothing to write
    return plans


def _route_changes(analysis, plans):
    """P63 (pure structure, no wording): decide which ``change_existing_review`` plans may be STAGED as a P53 proposal; every other one
    becomes ``change_clarify`` (a neutral entry with no task facts, nothing written). A change is stageable only when the model gave its
    exact structured values and ALL of these hold: no open question the model linked to it (exact ``item_index``); exactly ONE message of
    the person who asked for it (``requested_by_id`` = the real author bound to the cited line - the leader is never substituted for a
    member who spoke); its task is the target of no other change of this meeting (two changes of one task are asked about, never
    guessed); the structured deadline resolved where the action needs one. The backend never reads the message text here."""
    linked = {q.item_index for q in analysis.questions if q.item_index is not None}
    changes = [p for p in plans if p.route == 'change']
    per_task = {}
    for p in changes:
        pin = p.item.task_pin
        per_task.setdefault(pin.get('root') if pin is not None else None, []).append(p)
    for p in changes:
        item, pin, change = p.item, p.item.task_pin, p.item.change
        mine = [e for e in item.evidence if item.requested_by_id and e.author_id == item.requested_by_id]
        action = change.get('action') if change is not None else None
        wants_due = action in ('change_deadline', 'reopen')
        reason = None
        if p.index in linked:
            reason = 'OPEN_QUESTION'
        elif pin is None or change is None or action not in tc.ACTIONS or type(pin.get('version')) is not int or not isinstance(pin.get('root'), str):
            reason = 'NOT_VERIFIED'
        elif len(per_task[pin.get('root')]) > 1:
            reason = 'SAME_TASK'
        elif len({e.message_id for e in mine}) != 1:
            reason = 'NO_OWN_EVIDENCE'
        elif (action == 'reassign' and not change.get('owner_id')) or (wants_due and not p.due_at):
            reason = 'NOT_VERIFIED'
        if reason is not None:
            p.route = 'change_clarify'
            p.reasons.append(reason)
            continue
        p.primary = mine[0]
        p.owner_id = change.get('owner_id') if action == 'reassign' else None


def _line_set(analysis, plans):
    """The cited lines whose messages must be captured (items first, then decisions), bounded and distinct."""
    seen = []
    def add(evidence):
        for e in evidence:
            if e.line not in seen:
                seen.append(e.line)
    for p in plans:
        add(p.item.evidence)
    for q in analysis.questions:          # P59: a stored question's evidence is captured BEFORE the optional decision links
        add(q.evidence)
    for d in analysis.decisions:
        add(d.evidence)
    return seen[:MAX_CAPTURED]


def _capture(store, prep, snapshot, lines):
    """Trusted capture of every message the post cites, through the observed-history path (author bound to the snapshot's)."""
    team, source = prep.scope.team_id, prep.scope.source_ids[0]
    tracker = ProvenanceTracker(team)
    eids = {}
    for n in lines:
        mid = snapshot.message_ids[n - 1]
        hist = read_project_history(store, prep.scope.guild_id, prep.channel_id, limit=1, message_id=mid)
        tracker.observe(hist)
        author = snapshot.person_ids[snapshot.inputs.lines[n - 1].author_ref]
        eids[n] = capture_project_evidence(store, tracker, source, mid, expected_author_id=author).id
    versions = dict(tracker.snapshot().source_versions)
    if eids and versions.get(source) != snapshot.history_version:
        raise StorageError('HISTORY_CHANGED')
    return eids


def _project(team, source, version, ids):
    ids = tuple(sorted(set(ids)))
    return ProjectSnapshot(team, ((source, version),), ids, ids)


# ------------------------------------------------------------------------------------------------ commit (one transaction)

def _apply(store, c, ctx, plan, n):
    """One write plan under a SAVEPOINT: a per-item refusal degrades only that item (reported), a stale input aborts everything."""
    c.execute('SAVEPOINT mi%d' % n)
    try:
        out = _write(store, c, ctx, plan)
        c.execute('RELEASE SAVEPOINT mi%d' % n)
        return out
    except StorageError as exc:
        c.execute('ROLLBACK TO SAVEPOINT mi%d' % n)
        c.execute('RELEASE SAVEPOINT mi%d' % n)
        if exc.error_code in ABORT:
            raise
        # the code is kept in the job's own result only (never in the public post, never free text)
        return {'index': plan.index, 'state': 'unprocessed', 'title': plan.item.title, 'code': jobs.safe_code(exc.error_code),
                'lines': [e.line for e in plan.item.evidence]}


def _apply_change(store, c, ctx, plan, n):
    """P63: stage ONE change under a SAVEPOINT: a per-item refusal (wrong role, edited / stale evidence or task, an inadmissible value, ...) degrades
    only that item to a neutral ``change_clarify`` (no code, no task fact is ever shown); a stale input aborts everything, as for any item."""
    c.execute('SAVEPOINT mc%d' % n)
    try:
        out = _stage_change(store, c, ctx, plan)
        c.execute('RELEASE SAVEPOINT mc%d' % n)
        return out
    except StorageError as exc:
        c.execute('ROLLBACK TO SAVEPOINT mc%d' % n)
        c.execute('RELEASE SAVEPOINT mc%d' % n)
        if exc.error_code in ABORT:
            raise
        return {'index': plan.index, 'state': 'change_clarify', 'code': jobs.safe_code(exc.error_code),
                'lines': [e.line for e in plan.item.evidence]}


def _stage_change(store, c, ctx, plan):
    """The change as the PROPOSER's own P53 proposal: actor = the author of the cited line (never the leader in their place), event =
    that very message, evidence = its captured ref, task + version = the trusted pin, deadline = the structured one resolved in the
    confirmed zone. The proposal id derives from (meeting, evidence message, task): independent of the model's item order and index.
    Evidence that a direct command or another proposal already handled is not staged again."""
    item, scope, pin = plan.item, ctx.prep.scope, plan.item.task_pin
    team, source, action = scope.team_id, scope.source_ids[0], item.change['action']
    mid, root = plan.primary.message_id, pin['root']
    if any(e.line not in ctx.eids for e in item.evidence):
        raise StorageError('INVALID_EVIDENCE')                  # every cited line must be captured evidence before anything is staged
    key = 'meeting:%s:%s:%s' % (ctx.prep.meeting['id'], mid, root)
    base = {'index': plan.index, 'lines': [e.line for e in item.evidence]}
    if tc.handled_elsewhere(c, team, message_id=mid, task_id=root, proposal_id=tc.proposal_id_for(team, key)):
        return {**base, 'state': 'change_handled'}
    proposer = ExecutionScope(scope.guild_id, team, 'user', str(plan.primary.author_id), 'message:' + mid, (source,))
    evidence = ctx.eids[plan.primary.line]
    record = tc.stage_in_transaction(
        store, c, proposer, proposal_key=key, zone=ctx.clock.zone, task_id=root, expected_version=pin['version'], action=action,
        evidence_id=evidence, provenance=_project(team, source, ctx.snapshot.history_version, [evidence]), allowed_source_ids=(source,),
        owner_user_id=plan.owner_id if action == 'reassign' else None,
        due_at=plan.due_at if action in ('change_deadline', 'reopen') else None)
    return {**base, 'state': 'change_staged', 'proposal_id': record['proposal_id'], 'task_id': root}


def _existing_proposal(base, row):
    """Report the EXISTING proposal as it really is (its own title, owner, due, state): never the model's fresh wording of it."""
    values = {'title': row['title'], 'proposed_owner_user_id': row['proposed_owner_user_id'], 'proposed_due_at': row['proposed_due_at']}
    return {**base, 'state': 'existing_proposal', 'proposal_id': row['id'], 'open': row['state'] in tp.OPEN_STATES,
            'p_title': row['title'], 'owner': row['proposed_owner_user_id'], 'due': row['proposed_due_at'],
            'missing': tp._missing(values)}


def _write(store, c, ctx, plan):
    item, scope = plan.item, ctx.prep.scope
    team, source = scope.team_id, scope.source_ids[0]
    meeting_id = ctx.prep.meeting['id']
    lines = [e.line for e in item.evidence]
    ids = [ctx.eids[n] for n in lines]
    base = {'index': plan.index, 'title': item.title, 'lines': lines}
    snap = _project(team, source, ctx.snapshot.history_version, ids)
    primary_eid = ctx.eids[plan.primary.line]
    root = origin.origin_root(team, source, plan.primary.message_id)
    slot = plan.slot                                            # P0-B: a child of a split origin message (its manifest is already frozen)
    if slot is not None:
        root = task_batch.child_root(root, slot)
        sibling = c.execute('SELECT * FROM task_proposals WHERE team_id=? AND candidate_key=?', (team, root)).fetchone()
        if plan.route == 'assign' and sibling is not None:
            return _existing_proposal(base, sibling)            # this child already exists as a proposal: never doubled as a task
    if plan.route == 'assign':
        facts = origin.AssignmentFacts(
            title=item.title, owner=plan.owner_id, due=plan.due_at, sources=(source,), owner_source_access=plan.access,
            fingerprint=digest({'v': 1, 'meeting': meeting_id, 'origin': root, 'title': item.title, 'owner': plan.owner_id,
                                'due': plan.due_at}))
        got = origin.commit_assignment(store, c, scope, snap, evidence_id=primary_eid,
                                       supporting=tuple(e for e in ids if e != primary_eid), facts=facts, meeting_id=meeting_id,
                                       origin_items=1, slot=slot)
        if got.state == 'conflict':
            return {**base, 'state': 'conflict'}
        task = got.task
        return {**base, 'state': 'created' if got.state == 'applied' else 'existing_task', 'task_id': task['id'],
                'task_title': task['title'], 'owner': task['owner_user_id'], 'due': task['due_at'],
                'paused': task['activation_state'] != 'active'}
    # a proposal: an origin that already has a task (any status) or a proposal is never duplicated or edited
    task = origin.find_task(store, c, scope, root)
    if task is not None:
        return {**base, 'state': 'existing_task', 'task_id': task['id'], 'task_title': task['title'], 'owner': task['owner_user_id'],
                'due': task['due_at'], 'paused': False}
    key = tp.command_key(team, source, plan.primary.message_id) + ('' if slot is None else ':' + slot)
    prior = c.execute('SELECT * FROM task_proposals WHERE team_id=? AND candidate_key=?', (team, key)).fetchone()
    if prior is not None:
        return _existing_proposal(base, prior)
    actor_scope = ExecutionScope(scope.guild_id, team, 'user', plan.primary.author_id, 'message:' + plan.primary.message_id, (source,))
    try:
        got = tp.commit_proposal(store, c, actor_scope, snap, evidence_id=primary_eid, title=item.title, owner_user_id=plan.owner_id,
                                 due_at=plan.due_at, meeting_id=meeting_id, slot=slot)
    except StorageError as exc:
        prior = c.execute('SELECT * FROM task_proposals WHERE team_id=? AND candidate_key=?', (team, key)).fetchone()
        if exc.error_code == 'VERSION_CONFLICT' and prior is not None:
            return _existing_proposal(base, prior)          # a concurrent / earlier proposal of this origin: reported, never edited
        raise
    return {**base, 'state': 'proposal', 'proposal_id': got['proposal_id'], 'owner': plan.owner_id, 'due': plan.due_at,
            'missing': got['missing_fields']}


def _freeze_groups(store, c, ctx, outcomes):
    """P0-B: seal (or re-verify) the manifest of every origin message that this meeting splits into several children, BEFORE any child is
    written, in this transaction. The slot set is exactly the anchored plans of that message; a different shape than an earlier group
    (e.g. the channel split the same message otherwise), a single task / proposal already made from the message, or a broken seal refuses
    that whole group (``conflict``; nothing of it is written, nothing is replaced). Stale / authority errors abort the commit."""
    team, source = ctx.prep.scope.team_id, ctx.prep.scope.source_ids[0]
    groups = {}
    for plan in ctx.plans:
        if plan.slot is not None and plan.route in ('assign', 'proposal'):
            groups.setdefault(plan.primary.message_id, []).append(plan)
    for n, (mid, group) in enumerate(groups.items()):
        ref = c.execute('SELECT * FROM source_refs WHERE id=? AND team_id=?', (ctx.eids[group[0].primary.line], team)).fetchone()
        c.execute('SAVEPOINT fz%d' % n)
        try:
            if ref is None or str(ref['message_id']) != mid or ref['source_id'] != source:
                raise StorageError('INVALID_EVIDENCE')
            task_batch.freeze(store, c, team, ref['author_id'], tp.command_key(team, source, mid), [p.slot for p in group], ref['content_digest'])
            c.execute('RELEASE SAVEPOINT fz%d' % n)
        except StorageError as exc:
            c.execute('ROLLBACK TO SAVEPOINT fz%d' % n)
            c.execute('RELEASE SAVEPOINT fz%d' % n)
            if exc.error_code in ABORT:
                raise
            for plan in group:
                outcomes[plan.index] = {'index': plan.index, 'state': 'conflict', 'title': plan.item.title,
                                        'lines': [e.line for e in plan.item.evidence]}


def _commit(store, ctx):
    job, prep, snapshot, analysis = ctx.job, ctx.prep, ctx.snapshot, ctx.analysis
    scope, team, source = prep.scope, prep.scope.team_id, prep.scope.source_ids[0]
    leader = job['leader_user_id']
    outcomes = {}
    with store.connection(write=True) as c:
        jobs.hold_in_transaction(c, store, job['id'], job['lease_token'])      # still the lease holder, not expired
        # The write lock is ours now: this read sees exactly the state we commit against. Boundaries, every line (author, text,
        # edit state), the bot policy, the task catalog pins and the zone must equal what the model analysed.
        require_current(store, scope, ctx.grant, snapshot, bot_user_ids=(ctx.bot,))
        head = c.execute('SELECT leader_user_id,version,state FROM teams WHERE id=?', (team,)).fetchone()
        if head is None or head['state'] != 'active' or head['leader_user_id'] != leader or head['version'] != job['leader_epoch']:
            raise StopJob('LEADER_CHANGED')
        store.leader(c, team, leader)
        now = parse_instant(store.now())
        for plan in ctx.plans:                                  # a deadline resolved earlier may have passed while we were checking
            if plan.due_at and parse_instant(plan.due_at) <= now:
                plan.due_at = None
                if plan.route == 'assign':
                    plan.route = 'proposal'                     # never a task whose deadline is already over: review instead
                    plan.reasons.append('DEADLINE_PASSED')
        _freeze_groups(store, c, ctx, outcomes)
        for n, plan in enumerate(ctx.plans):
            if plan.index in outcomes:
                continue                                        # a split origin whose frozen shape / single-vs-batch rule refused it
            if plan.route in ('assign', 'proposal'):
                outcomes[plan.index] = _apply(store, c, ctx, plan, n)
            elif plan.route == 'unprocessed':
                outcomes[plan.index] = {'index': plan.index, 'state': 'unprocessed', 'title': plan.item.title, 'code': 'NOT_MEMBER',
                                        'lines': [e.line for e in plan.item.evidence]}
            elif plan.route == 'collision':
                outcomes[plan.index] = {'index': plan.index, 'state': 'collision', 'title': plan.item.title,
                                        'lines': [e.line for e in plan.item.evidence]}
            elif ctx.task_changes and plan.route == 'change':
                outcomes[plan.index] = _apply_change(store, c, ctx, plan, n)
            elif ctx.task_changes and plan.route == 'change_clarify':
                outcomes[plan.index] = {'index': plan.index, 'state': 'change_clarify', 'lines': [e.line for e in plan.item.evidence]}
        entries = _entries(ctx, outcomes)
        kept, prepared = _prepare_questions(store, c, ctx, outcomes)
        # P59: the questions are stored in THIS transaction (with the proposals and the post): any refusal rolls all of it back
        question_ids = meeting_questions.persist(store, c, team=team, meeting_id=prep.meeting['id'], source_id=source,
                                                 leader_epoch=job['leader_epoch'], questions=prepared)
        # v2: the renderer gets the PARTS (a person prints the trusted <@id>); v1 / empty analyses keep the plain string
        text = render.render(clock=ctx.clock, meeting=prep.meeting,
                             summary=analysis.summary_parts if analysis.summary_parts is not None else analysis.summary,
                             decisions=[(d.parts if d.parts is not None else d.text, [e.line for e in d.evidence])
                                        for d in analysis.decisions if d.status == 'decided'],
                             # P58: a tentative conclusion is shown as discussion, never as a decision; a question carries its
                             # candidates as candidates only (no time is applied to anything) and names no recipient
                             tentative=[(d.parts, [e.line for e in d.evidence]) for d in analysis.decisions if d.status != 'decided'],
                             questions=[{'parts': q.parts, 'lines': [e.line for e in q.evidence],
                                         'candidates': [{'parts': c.parts, 'deadline_local': c.deadline_local} for c in q.candidates]}
                                        for q in kept],
                             **entries)
        post = _project(team, source, snapshot.history_version, ctx.eids.values())
        queued = store.queue_source_summary_in_transaction(c, scope, text, snapshot=post, meeting_id=prep.meeting['id'],
                                                           bind_source_version=True)
        # P63: the staged changes' previews are recorded against this post (queued only when it is ACKed; no meeting id on them)
        for out in outcomes.values():
            if out.get('state') == 'change_staged':
                tc.plan_preview(store, c, team, proposal_id=out['proposal_id'], anchor_delivery_id=queued['delivery_id'],
                                meeting_id=prep.meeting['id'])
        # P62: recorded only (nothing is sent before the post, the asks' anchor delivery, is ACKed)
        asks = _plan_asks(store, c, ctx, kept, prepared, queued['delivery_id'])
        paused = sorted(o['task_id'] for o in outcomes.values() if o.get('state') == 'created' and o.get('paused'))
        if paused:
            jobs.queue_notice(store, c, job, 'risk', tasks=paused)
        result = {'v': 1, 'items': [{k: o[k] for k in ('index', 'state', 'task_id', 'proposal_id', 'code') if k in o}
                                    for o in outcomes.values()],
                  'decisions': sum(1 for d in analysis.decisions if d.status == 'decided'),
                  # P58 trace (structure only, no text): what was shown as discussion / left as questions, and why an item was downgraded
                  'tentative': sum(1 for d in analysis.decisions if d.status != 'decided'),
                  'questions': [{'item_index': q.item_index, 'lines': [e.line for e in q.evidence], 'candidates': len(q.candidates)}
                                for q in kept],
                  'question_ids': question_ids, 'questions_dropped': len(analysis.questions) - len(kept),
                  'reasons': {str(p.index): list(p.reasons) for p in ctx.plans if p.reasons},
                  'snapshot_id': snapshot.snapshot_id, 'analysis_digest': ctx.output_digest,
                  # P60: ``post_format`` 2 = this post carries no source link (P57-B). Only such a post may later be handed to the model
                  # as text; an earlier one (no marker) is never stripped or parsed, its text is simply not offered.
                  'adapter': ctx.adapter_version, 'text_digest': digest(text), 'post_format': 2}
        if ctx.proactive:
            result['asks'] = len(asks)                           # a count only (the routes and the people stay in the ask rows)
        jobs.finish_in_transaction(c, store, job['id'], job['lease_token'], result, queued['delivery_id'])
    return result


def _prepare_questions(store, c, ctx, outcomes):
    """-> (kept analysis questions, the prepared rows for ``meeting_questions.persist``). Fails closed: a question whose evidence was
    not captured (beyond ``MAX_CAPTURED``) is neither stored nor shown. Identities are the backend's own (captured evidence ids, the
    author ids bound to the snapshot); the optional proposal link is the EXACT proposal the linked item produced, kept only when the
    shared linkage rule proves it (same single source + a shared origin message), else the question is stored unlinked. Candidates
    are stored as inert data and never applied."""
    def parts(values):
        return [{'text': p.text, 'person_id': p.person_id} for p in values]
    kept, rows = [], []
    for ordinal, q in enumerate(ctx.analysis.questions):
        if any(e.line not in ctx.eids for e in q.evidence):
            continue
        out = outcomes.get(q.item_index) if q.item_index is not None else None
        link = out.get('proposal_id') if out and out.get('state') in ('proposal', 'existing_proposal') else None
        if link is not None and not meeting_questions.link_provable(
                store, c, ctx.prep.scope.team_id, ctx.prep.scope.source_ids[0], link, [ctx.eids[e.line] for e in q.evidence]):
            link = None                    # an existing proposal that is not provably THIS source + a shared message: stored unlinked
        rows.append({'ordinal': ordinal, 'parts': parts(q.parts),
                     'candidates': [{'parts': parts(c.parts), 'deadline_local': c.deadline_local} for c in q.candidates],
                     'evidence': [{'line': e.line, 'source_ref_id': ctx.eids[e.line], 'author_id': e.author_id} for e in q.evidence],
                     'proposal_id': link})
        kept.append(q)
    return kept, rows


def _plan_asks(store, c, ctx, kept, prepared, anchor_delivery_id):
    """P62: record the MODEL's routes of this meeting's questions (``analysis.questions[].ask``, v4 only) as asks, in a SAVEPOINT: a
    broken plan can never roll back the summary, the proposals or the questions. The backend adds no judgement: a ``speaker`` ask needs
    the author of the cited line (trusted snapshot binding), a captured evidence id and the member / source checks made before the
    transaction (``ctx.speakers_ok``); the leader as speaker is asked as ``leader``. Nothing is queued here. -> the ask ids."""
    if not ctx.proactive:
        return []
    team, source, leader = ctx.prep.scope.team_id, ctx.prep.scope.source_ids[0], str(ctx.job['leader_user_id'])
    wanted = []
    for q, row in zip(kept, prepared):
        ask = getattr(q, 'ask', None)
        if ask is None or ask.route not in question_asks.ROUTES:
            continue
        ref = ctx.eids.get(ask.line) if ask.route == 'speaker' else None
        if ask.route == 'speaker' and (ref is None or (str(ask.author_id) != leader and str(ask.author_id) not in ctx.speakers_ok)):
            continue
        wanted.append({'subject_id': meeting_questions.question_id(team, ctx.prep.meeting['id'], row['ordinal']), 'route': ask.route,
                       'speaker_id': ask.author_id, 'speaker_ref_id': ref, 'context': {'meeting_id': ctx.prep.meeting['id']}})
    if not wanted:
        return []
    c.execute('SAVEPOINT question_asks_plan')
    try:
        ids = question_asks.plan_in_transaction(store, c, team=team, source_kind='meeting', source_id=source,
                                                anchor_delivery_id=anchor_delivery_id, leader=leader, epoch=ctx.job['leader_epoch'], asks=wanted)
    except Exception:
        try:
            c.execute('ROLLBACK TO SAVEPOINT question_asks_plan')
        except Exception:
            pass
        ids = []
    try:
        c.execute('RELEASE SAVEPOINT question_asks_plan')
    except Exception:
        pass
    return ids


def _entries(ctx, outcomes):
    """Partition the committed outcomes (+ the reference / change plans) into the post's sections."""
    tasks = {t.ref: t for t in ctx.snapshot.inputs.tasks}
    formal, pending, existing, changes, clarify = [], [], [], [], []
    linked = {q.item_index for q in ctx.analysis.questions if q.item_index is not None}
    for plan in ctx.plans:
        item, lines = plan.item, [e.line for e in plan.item.evidence]
        unsettled = plan.index in linked                       # shown as "still has an open question", never as settled
        out = outcomes.get(plan.index)
        if plan.route == 'reference':
            view = tasks[item.task_ref]
            existing.append({'title': view.title, 'status': view.status, 'lines': lines})
        elif ctx.task_changes and plan.route in ('change', 'change_clarify'):
            # P63: a staged change is listed (its preview follows only after THIS post is ACKed: pending, never "sent"); anything else is one
            # neutral clarification with NO task fact (the requester may be neither the leader nor the owner)
            if out is not None and out['state'] == 'change_staged':
                view = tasks[item.task_ref]
                changes.append({'title': view.title, 'action': item.change['action'], 'owner': item.change['owner_id'],
                                'deadline_local': item.change['deadline_local'], 'lines': lines, 'preview': True})
            else:
                clarify.append({'title': None, 'reason': 'handled' if out is not None and out['state'] == 'change_handled' else 'change',
                                'lines': lines})
        elif plan.route == 'change':
            view = tasks[item.task_ref]
            changes.append({'title': view.title, 'action': item.change['action'], 'owner': item.change['owner_id'],
                            'deadline_local': item.change['deadline_local'], 'lines': lines})
        elif out is None:
            continue
        elif out['state'] == 'created' and not out['paused']:
            formal.append({'title': out['task_title'], 'owner': out['owner'], 'due': out['due'], 'lines': lines})
        elif out['state'] == 'created':
            # a task kept paused by the owner's access is shown EXACTLY like any other "to be confirmed" entry: no access, risk or
            # held clue and no promise of reminders (the leader gets the specific alert privately)
            pending.append({'title': out['task_title'], 'owner': out['owner'], 'due': out['due'], 'missing': [], 'lines': lines,
                            'open': unsettled})
        elif out['state'] == 'existing_task':
            existing.append({'title': out['task_title'], 'status': None, 'lines': lines})
        elif out['state'] == 'proposal':
            pending.append({'title': item.title, 'owner': out['owner'], 'due': out['due'], 'missing': out['missing'], 'lines': lines,
                            'open': unsettled})
        elif out['state'] == 'existing_proposal' and out['open']:
            pending.append({'title': out['p_title'], 'owner': out['owner'], 'due': out['due'], 'missing': out['missing'], 'lines': lines,
                            'open': unsettled})
        elif out['state'] == 'existing_proposal':
            existing.append({'title': out['p_title'], 'status': None, 'lines': lines})      # already handled: never resurrected
        else:
            clarify.append({'title': item.title, 'reason': out['state'] if out['state'] in render.CLARIFY else 'unprocessed',
                            'lines': lines})
    return {'formal': formal, 'pending': pending, 'existing': existing, 'changes': changes, 'clarify': clarify}


@dataclass
class Context:
    job: dict
    prep: Prepared
    snapshot: object
    analysis: object
    plans: list
    eids: dict
    grant: object
    clock: object
    bot: str
    adapter_version: str | None
    output_digest: str | None
    proactive: bool = False            # P62
    speakers_ok: frozenset = frozenset()   # P62: speakers (not the leader) whose fresh membership + source access held before the commit
    task_changes: bool = False         # P63


# ------------------------------------------------------------------------------------------------ one job

async def _fresh_grant(services, scope, leader):
    try:
        grant = await asyncio.wait_for(services.authorize(leader, tuple(scope.source_ids)), GRANT_TIMEOUT)
    except asyncio.CancelledError:
        raise
    except Exception:
        raise StorageError('PERMISSION_UNVERIFIED') from None
    if type(grant) is not SourceAccessResult:
        raise StorageError('PERMISSION_UNVERIFIED')
    grant.require(tuple(scope.source_ids))
    return grant


def _member_loader(store, services, scope):
    """The SAME Member Context builder as the channel / DM paths, over exactly the people the snapshot lists (its own person refs, so the
    model sees one numbering). Candidates are proven ACTIVE human team members by fresh bounded reads (``services.member``) AND must still
    have live access to the meeting's source (``services.authorize``, the same check an assignee gets): somebody without it (e.g. revoked)
    is not named at all. The requesting leader is the only exception. Nobody the snapshot does not list is read or shown."""
    source = scope.source_ids[0]

    async def allowed(user_id):
        return (await ta.check_owner_access(services.authorize, user_id, (source,))).decision == 'allow'

    async def load(snapshot):
        by_ref = dict(snapshot.person_ids)
        order = sorted(by_ref, key=lambda ref: int(ref[1:]))
        return await members_ctx.build([by_ref[ref] for ref in order], fetch=services.member,
                                       active=lambda ids: members_ctx.active_members(store, scope.team_id, ids),
                                       fixed_refs={uid: ref for ref, uid in by_ref.items()}, exclude=(services.bot_user_id,),
                                       check=allowed, actor_id=scope.actor_id)
    return load


async def _run(store, services, job):
    prep = await asyncio.to_thread(_prepare, store, services, job)
    scope, leader = prep.scope, job['leader_user_id']
    runtime = MeetingAnalysisRuntime(store, enabled=True, loader=services.loader, timeout=ANALYSIS_TIMEOUT,
                                     bot_user_ids=(services.bot_user_id,), routed=services.proactive is True,
                                     members=_member_loader(store, services, scope) if services.member_context is True else None)
    result = await runtime.analyze(scope, partial(services.authorize, leader), prep.meeting['id'], services.adapter)
    analysis, snapshot = result.analysis, result.snapshot
    plans = await asyncio.to_thread(lambda: _facts(store, prep, snapshot, _plan(analysis, snapshot, prep, leader),
                                                   changes=services.task_changes is True))
    if services.task_changes is True:                           # P63: which changes may be staged, then fresh proposer / new-owner reads
        _route_changes(analysis, plans)
        await _check_change_people(services, scope, plans, leader)
    owners = sorted({p.owner_id for p in plans if p.route == 'assign'})
    if owners:                                                  # fresh human-membership read, then the OWNER's own source access
        present = await ta.check_presence(services.member, owners)
        for p in plans:
            if p.route == 'assign' and p.owner_id not in present.present:
                p.route, p.owner_id = 'proposal', None
                p.reasons.append('OWNER_NOT_HUMAN')
        source = scope.source_ids[0]
        for p in plans:
            if p.route == 'assign':
                p.access = (await ta.check_owner_access(services.authorize, p.owner_id, (source,))).decision
    eids = await asyncio.to_thread(_capture, store, prep, snapshot, _line_set(analysis, plans))
    for p in plans:                                             # an item whose evidence could not be captured is not written
        if p.route in ('assign', 'proposal') and any(e.line not in eids for e in p.item.evidence):
            p.route = 'unprocessed'
        elif services.task_changes is True and p.route == 'change' and any(e.line not in eids for e in p.item.evidence):
            p.route = 'change_clarify'                          # P63: every cited line of a staged change must be captured evidence
            p.reasons.append('NO_OWN_EVIDENCE')
    speakers_ok = frozenset()
    if services.proactive is True:                              # P62: a speaker is asked only if a fresh read still shows a human member with source access
        speakers = sorted({str(q.ask.author_id) for q in analysis.questions if q.ask is not None and q.ask.route == 'speaker'}
                          - {str(leader), str(services.bot_user_id)})
        if speakers:
            present = await ta.check_presence(services.member, speakers)
            source = scope.source_ids[0]
            speakers_ok = frozenset([u for u in speakers if u in present.present
                                     and (await ta.check_owner_access(services.authorize, u, (source,))).decision == 'allow'])
    grant = await _fresh_grant(services, scope, leader)         # fresh leader + bot grant right before the transaction
    clock = await asyncio.to_thread(clock_for, store, scope)
    ctx = Context(job, prep, snapshot, analysis, plans, eids, grant, clock, str(services.bot_user_id),
                  result.receipt.adapter_version, result.receipt.output_digest, services.proactive is True, speakers_ok,
                  services.task_changes is True)
    return await asyncio.to_thread(_commit, store, ctx)


async def _check_change_people(services, scope, plans, leader):
    """P63: a proposer other than the leader needs a fresh human-member read AND live source access; a reassignment's new owner a fresh
    human-member read (their own source access is checked again on the click). Otherwise the change is only a neutral clarification.
    The leader's own grant is the commit's fresh grant."""
    live, source = [p for p in plans if p.route == 'change'], scope.source_ids[0]
    proposers = {str(p.primary.author_id) for p in live} - {str(leader)}
    owners = {str(p.owner_id) for p in live if p.owner_id}
    gate = asyncio.Semaphore(CHANGE_PROBES)

    async def proof(user):
        """ONE person's fresh proof, isolated: ONE membership read per unique person (a proposer who is also a new owner is read once), then
        the source ACL only for a proposer. A lookup that fails or times out is just 'no proof' (absent / failed member blocks every change
        that needs them; a failed ACL blocks only their own proposals); the job goes on; cancellation is never swallowed."""
        async with gate:
            try:
                async def probe():
                    if user not in (await ta.check_presence(services.member, [user])).present:
                        return False, False
                    if user not in proposers:
                        return True, False
                    return True, (await ta.check_owner_access(services.authorize, user, (source,))).decision == 'allow'
                return await asyncio.wait_for(probe(), GRANT_TIMEOUT)
            except Exception:
                return False, False
    people = sorted(proposers | owners)
    proven = dict(zip(people, await asyncio.gather(*(proof(u) for u in people))))
    for p in live:
        author, owner = str(p.primary.author_id), p.owner_id and str(p.owner_id)
        if (author != str(leader) and not (proven[author][0] and proven[author][1])) or (owner and not proven[owner][0]):
            p.route = 'change_clarify'
            p.reasons.append('NOT_VERIFIED')


def _fail_notice(store, job, code):
    """Tell the leader PRIVATELY that the summary did not complete (never a public message: no access detail is announced)."""
    with store.connection(write=True) as c:
        c.execute('SAVEPOINT meeting_notice')
        try:
            jobs.queue_notice(store, c, dict(job), 'failure', code=code)
        except StorageError:
            c.execute('ROLLBACK TO SAVEPOINT meeting_notice')
        c.execute('RELEASE SAVEPOINT meeting_notice')


async def run_one(store, services):
    """Claim and process at most ONE due job. Never raises for a job-level problem: the ledger records the outcome."""
    claimed = await asyncio.to_thread(jobs.claim, store)
    if claimed is None:
        return {'idle': True}
    job = claimed['job']
    if claimed['phase'] == 'exhausted':
        await asyncio.to_thread(_fail_notice, store, job, job['last_error_code'])
        return {'job': job['id'], 'state': 'failed', 'code': job['last_error_code']}
    try:
        async with asyncio.timeout(RUN_BUDGET):
            await _run(store, services, job)
        return {'job': job['id'], 'state': 'completed'}
    except asyncio.CancelledError:
        raise                                                   # the lease stays; the job is recovered after it expires
    except StopJob as exc:
        await asyncio.to_thread(jobs.stop, store, job['id'], job['lease_token'], exc.code)
        return {'job': job['id'], 'state': 'stopped', 'code': exc.code}
    except TimeoutError:
        code = 'TIMED_OUT'
    except Exception as exc:                                     # MeetingAnalysisError / StorageError / roster / adapter: a code only
        code = _code(exc)
    if code in PERMANENT:
        state = await asyncio.to_thread(jobs.fail, store, job['id'], job['lease_token'], code)
    else:
        state = await asyncio.to_thread(jobs.release, store, job['id'], job['lease_token'], code)
    if state == 'failed':
        fresh = await asyncio.to_thread(jobs.get, store, job['id'])
        try:
            await asyncio.to_thread(_fail_notice, store, fresh, code)
        except Exception:
            pass                                                # the failed state is durable; the notice is best effort
    return {'job': job['id'], 'state': state or 'unknown', 'code': code}
