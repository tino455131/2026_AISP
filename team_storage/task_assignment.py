"""Backend helpers for formal task assignment (P50).

There is no command grammar and no command-based write path here. The structured assignment flow lives in
``task_directive``. This module keeps only the non-language checks it and ``task_services`` rely on:
the current-message completeness check, the owner's live source access, collaborator/member presence, and the
leader-only activation status read.

Network checks run OUTSIDE any DB transaction and reach the domain only as typed, backend-built values. The owner's
ACL is checked for the owner, never inferred from the actor's ACL; anything other than a matching ``allow`` pauses
the task (awaiting_leader_decision). Nothing here forwards source text, changes Discord ACLs, schedules jobs, queues
deliveries or sends risk DMs.
"""
from dataclasses import dataclass

from .common import StorageError, settle
from .evidence import _message_digest, _read


# ---------------------------------------------------------------- typed backend seams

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


# ---------------------------------------------------------------- domain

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


# ---------------------------------------------------------------- async checks (network outside tx)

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
