"""Formal task assignment from an original leader command (P29/P16 prerequisite, slice 2).

Authority = the current leader's own captured project message for THIS event, parsed in
full by the backend grammar (task_commands), plus the HMAC-sealed P15 resolution rechecked
inside the write transaction. Model arguments, flags and resolver views are not authority.

Network checks (P15 resolver REST/ACL, owner source ACL, collaborator presence) run in
``assign_with_checks`` OUTSIDE any DB transaction and reach the domain only as typed,
backend-built values. The owner's ACL is checked for the owner, never inferred from the
actor's ACL; anything other than a matching ``allow`` pauses the task
(awaiting_leader_decision). Nothing here forwards source text, changes Discord ACLs,
schedules jobs, queues deliveries or sends risk DMs.
"""
import asyncio
import sqlite3
from dataclasses import dataclass

from .common import StorageError, canonical, digest, identity, settle
from .evidence import _message_digest, _read
from .task_commands import Refusal, TaskCommand, parse_command
from . import task_proposals as tp
from .task_resolution import validate_origin, verify_for_write

COMMAND_TOOL = 'task_command_v1'
COMMAND_PREFIX = 'task-command:'


# ---------------------------------------------------------------- typed backend seams

@dataclass(frozen=True)
class ResolutionBinding:
    """Backend-assigned P15 slot + real ingress origin; never from model input."""
    slot: int
    origin: dict

    def __post_init__(self):
        if type(self.slot) is not int or not 0 <= self.slot <= 1000:
            raise StorageError('INVALID_ARGUMENT')
        object.__setattr__(self, 'origin', validate_origin(self.origin))


@dataclass(frozen=True)
class OwnerAccess:
    """Result of a live source check FOR THE OWNER over exactly ``source_ids``."""
    owner_user_id: str
    source_ids: tuple[str, ...]
    decision: str  # allow | deny | unknown

    def __post_init__(self):
        if self.decision not in ('allow', 'deny', 'unknown'):
            raise StorageError('INVALID_ARGUMENT')
        object.__setattr__(self, 'source_ids', tuple(sorted(set(self.source_ids))))


@dataclass(frozen=True)
class MemberPresence:
    """User IDs a fresh Discord REST lookup just saw as present, non-bot guild members."""
    present: frozenset


@dataclass(frozen=True)
class ProposalBinding:
    """Selected through trusted reply/focus metadata (later slice), never a model argument."""
    proposal_id: str
    version: int


# ---------------------------------------------------------------- domain (one transaction)

def _command(c, scope, snap, evidence_id, bot_user_id):
    ref = tp.command_evidence_row(c, scope, snap, evidence_id)
    parsed = parse_command(ref['evidence_excerpt'], bot_user_id=bot_user_id)
    if isinstance(parsed, Refusal) or parsed.kind != 'assign':
        raise StorageError('INVALID_ARGUMENT', parsed.reason_code if isinstance(parsed, Refusal) else 'NOT_ASSIGNMENT')
    # v1 binding: the command is the message that triggered THIS execution.
    if scope.event_key != 'message:' + str(ref['message_id']):
        raise StorageError('INVALID_EVIDENCE')
    return ref, parsed


def _semantic(team, ref, command, proposal):
    key = tp.command_key(team, ref['source_id'], ref['message_id'])
    return key, digest({'v': 1, 'command_key': key, 'content_digest': ref['content_digest'], 'command': command.arguments(),
                        'proposal': [proposal.proposal_id, proposal.version] if proposal else None})


def _replay(store, c, scope, key, request):
    row = c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=?',
                    (scope.team_id, COMMAND_PREFIX + key)).fetchone()
    if not row:
        return None
    if row['tool_name'] != COMMAND_TOOL or row['request_digest'] != request:
        raise StorageError('VERSION_CONFLICT')  # same original message, different semantics
    task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (row['result_resource_id'], scope.team_id)).fetchone()
    if not task:
        raise StorageError('INVALID_EVIDENCE')
    return task


def _full_current_text(c, team, ref):
    """The parsed excerpt must be the COMPLETE current message, not a truncated capture."""
    src = c.execute('SELECT s.channel_id,t.guild_id FROM sources s JOIN teams t ON t.id=s.team_id WHERE s.id=? AND s.team_id=?',
                    (ref['source_id'], team)).fetchone()
    if not src:
        raise StorageError('INVALID_EVIDENCE')
    current = _read(c, src['guild_id'], src['channel_id'], message_id=ref['message_id'])
    if (len(current.messages) != 1 or _message_digest(ref['source_id'], current.messages[0]) != ref['content_digest']
            or current.messages[0]['content'] != ref['evidence_excerpt']):
        raise StorageError('INVALID_EVIDENCE')


def assign_from_command(store, invocation, *, evidence_id, bot_user_id, resolution=None, owner_access=None,
                        presence=None, proposal=None):
    """Atomic: (replay | validate -> task insert -> proposal CAS promote + revision -> ledger row).

    Replay of a completed command is checked right after the fresh leader check and BEFORE
    current-message validation, so an established task survives later source edits/deletion.
    """
    scope, snap = tp._snapshot(invocation)
    team, actor = scope.team_id, scope.actor_id
    if proposal is not None and not isinstance(proposal, ProposalBinding):
        raise StorageError('INVALID_ARGUMENT')
    with store.connection(write=True) as c:
        store.leader(c, team, actor)
        ref, command = _command(c, scope, snap, evidence_id, bot_user_id)
        key, request = _semantic(team, ref, command, proposal)
        old = _replay(store, c, scope, key, request)
        if old is not None:
            # Disclose only inside the bound scope (live ACL over it is the caller's tool gate);
            # current message text/history is deliberately NOT required on replay.
            if not set(store.source_ids(c, old['id'], team)) <= set(scope.source_ids):
                raise StorageError('INVALID_EVIDENCE')
            return {'task': dict(old), 'replayed': True}
        if not isinstance(resolution, ResolutionBinding) or not isinstance(owner_access, OwnerAccess):
            raise StorageError('TOOL_NOT_AVAILABLE')
        tp.validate_snapshot(c, team, snap)
        _full_current_text(c, team, ref)
        owner, due, dependencies = verify_for_write(c, store, scope, resolution.slot, origin=resolution.origin,
                                                    owner_reference=command.owner_reference, deadline_text=command.deadline_text)
        if owner != command.owner_user_id:
            raise StorageError('INVALID_EVIDENCE')
        # Everything the sealed resolution relied on must be in this write's provenance; never
        # silently drop a dependency the resolver observed after an earlier snapshot.
        if (not set(dependencies.source_ids) <= set(snap.source_ids)
                or not set(dependencies.evidence_ids) <= set(snap.evidence_ids)):
            raise StorageError('INVALID_EVIDENCE')
        if command.collaborator_user_ids and (not isinstance(presence, MemberPresence)
                                              or not set(command.collaborator_user_ids) <= set(presence.present)):
            raise StorageError('PERMISSION_UNVERIFIED')  # never trust stale DB humans alone
        sources = set(snap.source_ids)
        if proposal is not None:
            sources |= set(tp.require_proposal_scope(store, c, scope, snap, proposal.proposal_id))
            row = c.execute('SELECT state,version FROM task_proposals WHERE id=? AND team_id=?',
                            (proposal.proposal_id, team)).fetchone()
            if not row or row['state'] not in tp.OPEN_STATES or row['version'] != proposal.version:
                raise StorageError('VERSION_CONFLICT')
        sources = tuple(sorted(sources))
        access = 'unknown'
        if owner_access.owner_user_id == owner and set(sources) <= set(owner_access.source_ids):
            access = owner_access.decision
        task_id = identity(team, 'assignment', 'command:' + key)
        try:
            task = store._assign_task_in_transaction(
                c, team, actor, command.title, '', owner, due, task_id=task_id, fingerprint=request, source_ids=sources,
                assignment_event_key='command:' + key, source_ref_id=ref['id'], private_evidence=None,
                collaborators=command.collaborator_user_ids, proposal_id=proposal.proposal_id if proposal else None,
                owner_source_access=access, provenance=snap, private_evidence_ref=None)
        except sqlite3.IntegrityError:
            raise StorageError('VERSION_CONFLICT') from None  # e.g. one_assignment_per_proposal race
        promoted = None
        if proposal is not None:
            # Carry the proposal's evidence lineage onto the task (sources already included).
            c.execute('''INSERT OR IGNORE INTO resource_evidence(resource_id,team_id,source_id,source_ref_id)
                SELECT ?,team_id,source_id,source_ref_id FROM resource_evidence WHERE resource_id=? AND team_id=?''',
                      (task_id, proposal.proposal_id, team))
            promoted = tp.promote_in_transaction(store, c, team, actor, proposal.proposal_id, proposal.version,
                task_id=task_id, command={'key': key, 'ref_id': ref['id'], 'digest': request})
        store.insert(c, 'operation_requests', id=identity(team, COMMAND_PREFIX + key), team_id=team,
                     idempotency_key=COMMAND_PREFIX + key, tool_name=COMMAND_TOOL, actor_kind='user', actor_id=actor,
                     request_digest=request, state='completed', result_resource_id=task_id, resource_kind='task',
                     result_json=canonical({'task_id': task_id, 'proposal': promoted}), created_at=store.now(),
                     completed_at=store.now())
        return {'task': task, 'proposal': promoted, 'replayed': False}


def find_replay(store, invocation, *, evidence_id, bot_user_id, proposal=None):
    """Read-only: completed task for this exact command, else None (fresh leader check)."""
    scope, snap = tp._snapshot(invocation)
    with store.connection() as c:
        store.leader(c, scope.team_id, scope.actor_id)
        ref, command = _command(c, scope, snap, evidence_id, bot_user_id)
        key, request = _semantic(scope.team_id, ref, command, proposal)
        old = _replay(store, c, scope, key, request)
        if old is None:
            return None
        if not set(store.source_ids(c, old['id'], scope.team_id)) <= set(scope.source_ids):
            raise StorageError('INVALID_EVIDENCE')
        return dict(old)


def preview_command(store, invocation, *, evidence_id, bot_user_id):
    """Read-only parse of the captured original message for the network pre-checks."""
    scope, snap = tp._snapshot(invocation)
    with store.connection() as c:
        store.leader(c, scope.team_id, scope.actor_id)
        return _command(c, scope, snap, evidence_id, bot_user_id)[1]


def proposal_sources(store, invocation, proposal):
    scope, snap = tp._snapshot(invocation)
    with store.connection() as c:
        return tp.require_proposal_scope(store, c, scope, snap, proposal.proposal_id)


def leader_risk_status(store, scope, task_id, allowed_source_ids):
    """Leader-only read. ``allowed_source_ids`` MUST come from a fresh live check of the leader."""
    with store.connection() as c:
        store.leader(c, scope.team_id, scope.actor_id)
        task = c.execute('SELECT id,version,activation_state,activation_reason FROM tasks WHERE id=? AND team_id=?',
                         (task_id, scope.team_id)).fetchone()
        if not task:
            raise StorageError('NOT_FOUND')
        if not set(store.source_ids(c, task_id, scope.team_id)) <= set(allowed_source_ids):
            raise StorageError('ACCESS_DENIED_USER')
        return {'task_id': task['id'], 'version': task['version'], 'activation_state': task['activation_state'],
                'activation_reason': task['activation_reason']}


# ---------------------------------------------------------------- async service (network outside tx)

async def check_owner_access(checker, owner_user_id, source_ids):
    """``checker(owner_id, source_ids) -> SourceAccessResult`` evaluates the OWNER (production:
    check_source_set with member_id=owner). Errors/partial grants => unknown => paused."""
    from .access_policy import SourceAccessResult
    decision = 'unknown'
    if checker is not None and source_ids:
        try:
            result = await checker(str(owner_user_id), tuple(source_ids))
        except Exception:
            result = None
        if type(result) is SourceAccessResult:
            if result.decision == 'allow' and set(result.authorized_source_ids) == set(source_ids):
                decision = 'allow'
            elif result.decision == 'deny':
                decision = 'deny'
    return OwnerAccess(str(owner_user_id), tuple(source_ids), decision)


async def check_presence(fetch_member, user_ids):
    """``fetch_member(user_id)`` -> validated REST Member (discord_roster.fetch_member) or None.

    Present only if the observed identity equals the requested ID, ``is_bot is False`` and the
    member is active. Missing fetcher, errors or malformed values fail closed.
    """
    present = set()
    users = [str(user) for user in user_ids]
    if users and fetch_member is None:
        raise StorageError('PERMISSION_UNVERIFIED')

    async def observe(user):
        return await fetch_member(user)
    # Independent fresh reads of each person run concurrently; any failure is judged afterwards in argument order.
    for user, member in zip(users, await settle(*(observe(user) for user in users))):
        if isinstance(member, Exception):
            raise StorageError('PERMISSION_UNVERIFIED') from None
        if member is None:
            continue
        if (getattr(member, 'is_bot', None) is False and getattr(member, 'user_id', None) == str(user)
                and getattr(member, 'membership_state', 'active') == 'active'):
            present.add(str(user))
        elif type(getattr(member, 'is_bot', None)) is not bool or getattr(member, 'user_id', None) != str(user):
            raise StorageError('PERMISSION_UNVERIFIED')  # malformed observation
    return MemberPresence(frozenset(present))


def _matches(view, command, due=None):
    return (getattr(view, 'status', None) == 'resolved' and getattr(view, 'owner_user_id', None) == command.owner_user_id
            and (due is None or getattr(view, 'due_at', None) == due))


async def assign_with_checks(store, invocation, *, evidence_id, bot_user_id, resolve, resolution,
                             owner_checker, fetch_member=None, proposal=None, revalidate=None, snapshot=None):
    """Service seam used by the TOOL05 runtime.

    ``resolve(owner_reference, deadline_text, slot)`` / ``revalidate(slot)`` are the bound P15
    resolver calls (fresh actor/owner REST + actor ACL); views only gate whether a write is
    attempted, and ``revalidate`` runs AFTER the owner ACL / collaborator awaits, right before
    the DB transaction. ``snapshot()`` returns the execution tracker's current snapshot so any
    dependency the resolver observed is part of the write provenance (validated in the tx).
    """
    from dataclasses import replace
    old = await asyncio.to_thread(find_replay, store, invocation, evidence_id=evidence_id,
                                  bot_user_id=bot_user_id, proposal=proposal)
    if old is not None:
        return {'state': 'completed', 'task': old, 'replayed': True}
    command = await asyncio.to_thread(preview_command, store, invocation, evidence_id=evidence_id, bot_user_id=bot_user_id)
    view = await resolve(command.owner_reference, command.deadline_text, resolution.slot)
    if not _matches(view, command):
        return {'state': 'needs_clarification', 'reason_codes': list(getattr(view, 'reason_codes', ()) or ())}
    if snapshot is not None:
        invocation = replace(invocation, provenance=snapshot())
    sources = set(invocation.provenance.source_ids)
    if proposal is not None:
        sources |= set(await asyncio.to_thread(proposal_sources, store, invocation, proposal))
    access = await check_owner_access(owner_checker, command.owner_user_id, tuple(sorted(sources)))
    presence = await check_presence(fetch_member, command.collaborator_user_ids)
    if revalidate is not None:
        again = await revalidate(resolution.slot)
        if not _matches(again, command, view.due_at):
            return {'state': 'needs_clarification', 'reason_codes': list(getattr(again, 'reason_codes', ()) or ())}
        if snapshot is not None:
            invocation = replace(invocation, provenance=snapshot())
    result = await asyncio.to_thread(assign_from_command, store, invocation, evidence_id=evidence_id,
                                     bot_user_id=bot_user_id, resolution=resolution, owner_access=access,
                                     presence=presence, proposal=proposal)
    return {'state': 'completed', **result}
