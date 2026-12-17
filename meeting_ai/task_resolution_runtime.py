"""Bound production adapter for P15 task-field resolution (read-like capability).

Trusted Python only: not a model tool, not a registry service and not a prompt route.
Guild, team, actor, timezone, settings version, reference time and roster never come
from parameters; they come from the bound ExecutionScope, the DB and Discord REST.

It writes ONLY its resolution ledger row (operation_requests, task_resolution_v1).
It never creates tasks, proposals, jobs, deliveries, artifacts or conversations.
A returned TaskResolutionOutcome is a view, never proof: a future task write must
re-verify every current condition inside its own transaction.
"""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import os

from team_storage import task_resolution as ledger
from team_storage.access_policy import Decision, SourceAccessResult
from team_storage.common import StorageError, settle
from team_storage.evidence import ProvenanceTracker
from team_storage.tool_operations import ExecutionScope
from .discord_roster import (RosterUnavailable, discord_rest_fetchers, fetch_guild_roster, fetch_member)
from .task_resolution import ConfirmedTimezone, DeadlineChoice, MemberRoster, owner_lookup, resolve_task_fields

# Held only by the trusted task ingress (task_nl_runtime._Flow). ``resolve_deadline_local`` refuses anything without it;
# it is never a ToolContext method, a tool argument or a model-visible name.
TRUSTED_INGRESS = object()

RESOLVE_DEADLINE_S = 45.0
ACL_DEADLINE_S = 15.0
TEXT_LIMIT = 200
UNAVAILABLE_REASONS = frozenset({'ACTOR_UNVERIFIED', 'ACCESS_UNVERIFIED', 'OWNER_UNVERIFIED', 'INVALID_EVIDENCE',
                                 'RESOLUTION_TIMEOUT', 'RESOLUTION_UNAVAILABLE', 'RESOLUTION_INCOMPLETE',
                                 'ROSTER_UNAVAILABLE', 'ROSTER_TOO_LARGE', 'ROSTER_INCONSISTENT',
                                 'ROSTER_FORBIDDEN', 'ROSTER_TIMEOUT'})
STORAGE_REASONS = {'ROLE_REQUIRED': 'ACTOR_NOT_MEMBER', 'HISTORY_CHANGED': 'STALE_SOURCE'}
KNOWN_REFUSALS = frozenset({'TEAM_NOT_ACTIVE', 'EVENT_TOO_OLD', 'EVENT_IN_FUTURE', 'RESOLUTION_CONFLICT',
                            'RESOLUTION_EXPIRED', 'RESOLUTION_NOT_FOUND', 'RESOLUTION_INCOMPLETE',
                            'STALE_SOURCE', 'INVALID_EVIDENCE', 'ACTOR_NOT_MEMBER'})


@dataclass(frozen=True)
class Origin:
    """Real ingress channel set by the trusted context builder (guild channel or DM channel)."""
    kind: str
    channel_id: str

    def __post_init__(self):
        ledger.validate_origin({'kind': self.kind, 'channel_id': self.channel_id})

    def record(self):
        return {'kind': self.kind, 'channel_id': self.channel_id}


@dataclass(frozen=True)
class TaskResolutionOutcome:
    """A VIEW. Never proof, never write authority, never accepted back as input."""
    status: str  # resolved | needs_clarification | unavailable
    reason_code: str | None = None
    reason_codes: tuple[str, ...] = ()
    resolution_id: str | None = None
    actor_role: str | None = None
    owner_user_id: str | None = None
    owner_candidate_ids: tuple[str, ...] = ()
    more_candidates: bool = False
    candidates_reduced: bool = False
    due_at: str | None = None
    local_due_at: str | None = None
    basis: str | None = None
    deadline_candidates: tuple[DeadlineChoice, ...] = ()
    timezone: str | None = None
    settings_version: int | None = None
    reference_at: str | None = None
    source_ids: tuple[str, ...] = ()
    replayed: bool = False


def sanitized(reason_code):
    """Only status and reason code: no candidates, owner, timezone, time or source labels."""
    status = 'unavailable' if reason_code in UNAVAILABLE_REASONS else 'needs_clarification'
    return TaskResolutionOutcome(status, reason_code, (reason_code,))


def _storage_reason(exc):
    code = str(getattr(exc, 'error_code', '') or '')
    code = STORAGE_REASONS.get(code, code)
    return code if code in KNOWN_REFUSALS else 'RESOLUTION_UNAVAILABLE'


def _env_token():
    return os.getenv('VOICE_BOT_TOKEN', '').strip() or None


class TaskResolutionRuntime:
    """Constructed by a trusted ingress; __init__ and bind() perform no I/O."""

    def __init__(self, store, *, token_provider=None, fetchers_factory=None, deadline_s=RESOLVE_DEADLINE_S):
        self._store = store
        self._token_provider = token_provider or _env_token
        self._fetchers_factory = fetchers_factory or discord_rest_fetchers
        if not isinstance(deadline_s, (int, float)) or not 0 < deadline_s <= 120:
            raise ValueError('INVALID_ARGUMENT')
        self._deadline_s = float(deadline_s)

    def bind(self, scope, *, origin, authorize_sources, provenance):
        if (not isinstance(scope, ExecutionScope) or scope.actor_kind != 'user' or not isinstance(origin, Origin)
                or not isinstance(provenance, ProvenanceTracker) or provenance.team_id != scope.team_id
                or (authorize_sources is not None and not callable(authorize_sources))):
            raise StorageError('INVALID_ARGUMENT')
        return BoundTaskResolver(_BIND, self, scope, origin, authorize_sources, provenance)


_BIND = object()


@dataclass(frozen=True)
class _Rest:
    page: object
    one: object


class BoundTaskResolver:
    """Request-local capability. Use ToolContext.resolve_task_fields; never construct directly."""

    def __init__(self, token, runtime, scope, origin, authorize_sources, provenance):
        if token is not _BIND or not isinstance(runtime, TaskResolutionRuntime):
            raise TypeError('Use TaskResolutionRuntime.bind()')
        self._runtime = runtime
        self._scope = scope
        self._origin = origin
        self._authorize = authorize_sources
        self._provenance = provenance
        self._roster = None  # S7: one complete snapshot per bound request, never cross-request

    def __repr__(self):
        return 'BoundTaskResolver()'

    @property
    def scope(self):
        return self._scope

    @property
    def provenance(self):
        return self._provenance

    @property
    def authorize_sources(self):
        return self._authorize

    def _assert_binding(self, execution, provenance, authorize_sources):
        # Per-call contract assertion: copied/replaced contexts must be rebound.
        if (execution != self._scope or provenance is not self._provenance
                or authorize_sources is not self._authorize):
            raise StorageError('INVALID_EVIDENCE')
        self._assert_observed_in_scope()

    def _assert_observed_in_scope(self):
        # R7 (fail closed): every source the bound tracker ACTUALLY observed must lie within the
        # bound scope. Re-read on every call, so a tracker that accumulates an out-of-scope source
        # after an earlier success is refused too. Never broaden the scope/ACL set, never strip it.
        if not set(self._provenance.snapshot().source_ids).issubset(self._scope.source_ids):
            raise StorageError('INVALID_EVIDENCE')

    async def resolve(self, execution, provenance, authorize_sources, owner_reference, deadline_text, *, slot):
        self._assert_binding(execution, provenance, authorize_sources)
        if (not isinstance(owner_reference, str) or not isinstance(deadline_text, str)
                or len(owner_reference) > TEXT_LIMIT or len(deadline_text) > TEXT_LIMIT
                or type(slot) is not int or not 0 <= slot <= 1000):
            raise StorageError('INVALID_ARGUMENT')
        return await self._bounded(self._resolve(owner_reference, deadline_text, slot))

    async def resolve_trusted(self, ingress, execution, provenance, authorize_sources, owner_reference, deadline_text, *, slot):
        """INTERNAL entry of the trusted natural-language assignment ingress (see TRUSTED_INGRESS). Same sealed record,
        same checks and the same sanitized refusals as ``resolve``; the only difference is HOW the owner is looked up:
        a strict ``<@id>`` mention reads exactly that member (one fresh REST read) instead of walking the whole roster,
        and an empty reference needs no roster at all. A name, number or alias still walks the roster (uniqueness can
        only be proven over everybody), behind the same early actor/ACL gate. The public ``resolve`` is unchanged."""
        if ingress is not TRUSTED_INGRESS:
            raise StorageError('INVALID_ARGUMENT')
        self._assert_binding(execution, provenance, authorize_sources)
        if (not isinstance(owner_reference, str) or not isinstance(deadline_text, str) or len(owner_reference) > TEXT_LIMIT
                or len(deadline_text) > TEXT_LIMIT or type(slot) is not int or not 0 <= slot <= 1000):
            raise StorageError('INVALID_ARGUMENT')
        return await self._bounded(self._resolve(owner_reference, deadline_text, slot, exact=True))

    async def resolve_deadline_local(self, ingress, execution, provenance, authorize_sources, deadline_text, *, slot):
        """INTERNAL pure date path for the trusted task ingress (not a tool/model capability, see TRUSTED_INGRESS).

        A date alone (no owner) needs no roster and no Discord: the sealed record gets the real ``OWNER_REQUIRED`` owner
        outcome, so the ledger/replay/write verification are exactly those of ``resolve``. Because nothing from Discord is
        involved, no actor/ACL check runs HERE, and therefore the result is deliberately NOT a disclosure: it carries only
        status, reason, resolution id and the instant (never zone, settings version, local time, role or source ids), and
        the trusted caller only uses it to gate a step. Anything shown to a user, written, or returned to a model is
        produced later, after that caller's own fresh actor/ACL checks (open: ``_require_grant``; write: tool ACL, owner and
        presence checks, final grant). The public ``resolve`` is unchanged and still checks before every return."""
        if ingress is not TRUSTED_INGRESS:
            raise StorageError('INVALID_ARGUMENT')
        self._assert_binding(execution, provenance, authorize_sources)
        if (not isinstance(deadline_text, str) or len(deadline_text) > TEXT_LIMIT or type(slot) is not int
                or not 0 <= slot <= 1000):
            raise StorageError('INVALID_ARGUMENT')
        return await self._bounded(self._resolve_local(deadline_text, slot))

    async def revalidate(self, execution, provenance, authorize_sources, *, slot):
        """For a future write path; the write itself must still recheck in its own tx."""
        self._assert_binding(execution, provenance, authorize_sources)
        if type(slot) is not int or not 0 <= slot <= 1000:
            raise StorageError('INVALID_ARGUMENT')
        return await self._bounded(self._revalidate(slot))

    async def _bounded(self, operation):
        # Whole call bounded: REST actor, roster, candidate loops, ACL and DB steps.
        try:
            async with asyncio.timeout(self._runtime._deadline_s):
                return await operation
        except TimeoutError:
            return sanitized('RESOLUTION_TIMEOUT')
        except RosterUnavailable as exc:
            return sanitized(exc.reason_code)
        except StorageError as exc:
            return sanitized(_storage_reason(exc))
        except Exception:
            return sanitized('RESOLUTION_UNAVAILABLE')

    @asynccontextmanager
    async def _session(self):
        token = self._runtime._token_provider()
        if not isinstance(token, str) or not token:
            raise RosterUnavailable('ROSTER_UNAVAILABLE')
        async with self._runtime._fetchers_factory(token) as (page, one):
            yield _Rest(page, one)

    async def _check_actor(self, rest):
        try:
            member = await fetch_member(rest.one, self._scope.guild_id, self._scope.actor_id)
        except RosterUnavailable:
            return sanitized('ACTOR_UNVERIFIED')
        if member is None or member.is_bot:
            return sanitized('ACTOR_NOT_MEMBER')
        return None

    async def _check_access(self, record):
        # Lineage is disclosed only when it is a subset of the pinned scope, so the
        # pinned scope is exactly lineage ∪ scope for every disclosed record.
        required = tuple(record['scope_source_ids'])
        if not required:
            return None
        if self._authorize is None:
            return sanitized('ACCESS_UNVERIFIED')
        try:
            async with asyncio.timeout(ACL_DEADLINE_S):
                result = await self._authorize(required)
        except Exception:
            return sanitized('ACCESS_UNVERIFIED')
        if not isinstance(result, SourceAccessResult):
            return sanitized('ACCESS_UNVERIFIED')
        if result.decision == Decision.ALLOW and set(result.authorized_source_ids) == set(required):
            return None
        if result.decision == Decision.DENY:
            return sanitized('SOURCE_UNAUTHORIZED')
        return sanitized('ACCESS_UNVERIFIED')

    async def _refuse(self, exc):
        code = _storage_reason(exc)
        if code == 'ACTOR_NOT_MEMBER':
            return sanitized(code)
        async with self._session() as rest:
            failure = await self._check_actor(rest)
        return failure or sanitized(code)

    async def _resolve(self, owner_reference, deadline_text, slot, *, exact=False):
        store, scope = self._runtime._store, self._scope
        value = await asyncio.to_thread(ledger.input_digest, store, owner_reference, deadline_text)
        # Dependency metadata ACTUALLY observed by this request's tracker (source versions and
        # evidence IDs only, no text) is pinned with the first attempt and revalidated on every use.
        observed = self._provenance.snapshot()
        try:
            entry = await asyncio.to_thread(ledger.pin_resolution, store, scope, slot, input_digest=value,
                                            origin=self._origin.record(), observed=observed)
        except StorageError as exc:
            return await self._refuse(exc)
        needs = (owner_lookup(owner_reference) if exact else '*') if entry.state == 'started' else None
        async with self._session() as rest:
            seen = {}
            if entry.state == 'started':
                if needs == '*':
                    # Early gate: never walk the roster for an unverified actor or an unauthorized scope. Only a walk is
                    # slow enough to need it; an empty reference or ONE exact mention costs at most one member read, and
                    # the fresh actor/owner/ACL checks of _disclose still run before anything is returned.
                    # This does NOT replace the fresh checks in _disclose after the (long) walk.
                    actor, access = await settle(self._check_actor(rest), self._check_access(entry.record))
                    for failure in (actor, access):
                        if isinstance(failure, Exception):
                            raise failure
                        if failure:
                            return failure
                members, seen = await self._members(rest, needs)
                outcome = self._compute(entry.record, owner_reference, deadline_text, members)
                done = await asyncio.to_thread(ledger.complete_resolution, store, scope, slot, entry.seal, outcome)
                if isinstance(done, str):
                    return sanitized(done)
                entry = done
            return await self._disclose(rest, entry, replayed=not entry.fresh, seen=seen)

    async def _resolve_local(self, deadline_text, slot):
        store, scope = self._runtime._store, self._scope
        value = await asyncio.to_thread(ledger.input_digest, store, '', deadline_text)
        try:
            entry = await asyncio.to_thread(ledger.pin_resolution, store, scope, slot, input_digest=value,
                                            origin=self._origin.record(), observed=self._provenance.snapshot())
        except StorageError as exc:
            return await self._refuse(exc)
        if entry.state == 'started':
            outcome = self._compute(entry.record, '', deadline_text, ())
            done = await asyncio.to_thread(ledger.complete_resolution, store, scope, slot, entry.seal, outcome)
            if isinstance(done, str):
                return sanitized(done)
            entry = done
        self._assert_observed_in_scope()
        view = await asyncio.to_thread(ledger.finalize_view, store, scope, entry.record['slot'], entry.seal,
                                       present_user_ids=frozenset(), provenance=self._provenance)
        if isinstance(view, str):
            return sanitized(view)
        if view.record['outcome']['owner'] is None:
            return sanitized(view.record['outcome']['reason_codes'][0])
        full = self._view(entry, view, not entry.fresh)
        return TaskResolutionOutcome(status=full.status, reason_code=full.reason_code, reason_codes=full.reason_codes,
                                     resolution_id=full.resolution_id, due_at=full.due_at, replayed=full.replayed)

    async def _revalidate(self, slot):
        store, scope = self._runtime._store, self._scope
        try:
            entry = await asyncio.to_thread(ledger.load_completed, store, scope, slot, origin=self._origin.record())
        except StorageError as exc:
            return await self._refuse(exc)
        async with self._session() as rest:
            return await self._disclose(rest, entry, replayed=True)

    async def _roster_snapshot(self, rest):
        # Request-local cache used ONLY to prove uniqueness when computing a new outcome.
        # It is never used as evidence that an owner/candidate is still present.
        if self._roster is None:
            self._roster = await fetch_guild_roster(rest.page, self._scope.guild_id)
        return self._roster

    async def _members(self, rest, needs):
        """The guild knowledge ``resolve_owner`` needs for this reference (see ``owner_lookup``): nothing, exactly the
        mentioned member (one fresh REST read, remembered as ``seen`` for THIS call only), or the walked roster."""
        if needs is None:
            return (), {}
        if needs == '*':
            return (await self._roster_snapshot(rest)).members, {}
        member = await fetch_member(rest.one, self._scope.guild_id, needs)
        return ((member,) if member is not None else ()), {needs: member is not None and not member.is_bot}

    def _compute(self, record, owner_reference, deadline_text, members):
        settings = record['settings']
        guild = self._scope.guild_id
        result = resolve_task_fields(owner_reference, deadline_text,
            roster=MemberRoster(guild, members, True),
            settings=ConfirmedTimezone(guild, settings['timezone'], settings['version']),
            now=ledger.parse_instant(record['reference_at']))
        owner, deadline = result.owner, result.deadline
        return ledger.build_outcome(
            {'status': owner.status, 'reason_code': owner.reason_code, 'user_id': owner.owner_user_id,
             'candidate_ids': [c.user_id for c in owner.candidates], 'more_candidates': owner.more_candidates},
            {'status': deadline.status, 'reason_code': deadline.reason_code, 'due_at': deadline.due_at,
             'local_due_at': deadline.local_due_at, 'basis': deadline.basis,
             'candidates': [{'due_at': c.due_at, 'local_due_at': c.local_due_at} for c in deadline.candidates]})

    async def _present(self, rest, user_ids, seen=None):
        """Fresh single-member REST presence of owner/candidates (at most 1 + 10 IDs, read concurrently), on EVERY use.

        Never answered from the request-local roster cache: a member who left after the walk
        (or after an earlier call on this same bound resolver) must not be disclosed. ``seen`` is only what THIS call's
        own exact-member read just observed (see ``_members``); replays and revalidations never pass it.
        """
        seen = seen or {}
        fetch = [user for user in user_ids if user not in seen]
        members = await settle(*(fetch_member(rest.one, self._scope.guild_id, user) for user in fetch))
        present = {user for user in user_ids if seen.get(user)}
        for user, member in zip(fetch, members):
            if isinstance(member, Exception):
                raise member
            if member is not None and not member.is_bot:
                present.add(user)
        return frozenset(present)

    async def _disclose(self, rest, entry, *, replayed, seen=None):
        """Fresh actor -> owner/candidates -> source ACL, then DB verdict, then (maybe) disclose.

        All network checks run here, after any long roster/owner work and immediately before
        finalize_view/provenance/return, so a revocation during the walk is never disclosed. The three checks are
        independent, so they run concurrently; their outcomes are judged in the fixed order actor -> owner -> ACL.
        """
        owner = entry.record['outcome']['owner'] or {}
        ids = ([owner['user_id']] if owner.get('user_id') else []) + list(owner.get('candidate_ids') or [])
        actor, present, access = await settle(self._check_actor(rest), self._present(rest, ids, seen),
                                              self._check_access(entry.record))
        if isinstance(actor, Exception):
            raise actor
        if actor:
            return actor
        if isinstance(present, RosterUnavailable):
            return sanitized('OWNER_UNVERIFIED')
        if isinstance(present, Exception):
            raise present
        if isinstance(access, Exception):
            raise access
        if access:
            return access
        self._assert_observed_in_scope()  # again after the REST awaits, right before disclosure
        view = await asyncio.to_thread(ledger.finalize_view, self._runtime._store, self._scope, entry.record['slot'],
                                       entry.seal, present_user_ids=present, provenance=self._provenance)
        if isinstance(view, str):
            return sanitized(view)
        if view.record['outcome']['owner'] is None:
            # DB-only settings refusal (TIMEZONE_REQUIRED, SETTINGS_*): status + reason only.
            # In particular SETTINGS_SOURCE_OUT_OF_SCOPE never exposes IDs, role or reference time.
            return sanitized(view.record['outcome']['reason_codes'][0])
        return self._view(entry, view, replayed)

    def _view(self, entry, view, replayed):
        record = view.record
        outcome = record['outcome']
        owner, deadline = outcome['owner'] or {}, outcome['deadline'] or {}
        settings = record['settings']
        shown = view.lineage_in_scope and outcome['owner'] is not None
        return TaskResolutionOutcome(
            status=outcome['status'], reason_code=outcome['reason_codes'][0] if outcome['reason_codes'] else None,
            reason_codes=tuple(outcome['reason_codes']), resolution_id=entry.key, actor_role=record['actor_role'],
            owner_user_id=owner.get('user_id'), owner_candidate_ids=view.candidate_ids,
            more_candidates=bool(owner.get('more_candidates')), candidates_reduced=view.candidates_reduced,
            due_at=deadline.get('due_at'), local_due_at=deadline.get('local_due_at'), basis=deadline.get('basis'),
            deadline_candidates=tuple(DeadlineChoice(c['due_at'], c['local_due_at']) for c in deadline.get('candidates') or ()),
            timezone=settings['timezone'] if shown else None, settings_version=settings['version'] if shown else None,
            reference_at=record['reference_at'],
            source_ids=tuple(settings['lineage_source_ids']) if shown else (), replayed=replayed)
