"""Trusted tool invocation bindings, separate from each domain operation's transaction.

Binding fixes a backend-assigned event slot to a tool, arguments and scope. It does NOT
mean the business operation completed. Write handlers must reuse operation.key in a
domain API with its own atomic idempotency (e.g. assign_task.assignment_event_key).
Never wrap network I/O in a SQLite transaction or retry arbitrary non-idempotent code.
"""
from dataclasses import dataclass, asdict, field
import re

from .common import ErrorCode, StorageError, canonical, digest, identity
from .membership import require_member


def _id(value):
    value = str(value)
    if not value.isascii() or not value.isdecimal() or int(value) <= 0:
        raise StorageError(ErrorCode.INVALID_ARGUMENT)
    return value


@dataclass(frozen=True)
class ConfirmationRef:
    event_id: str
    pending_id: str
    pending_version: int
    payload_digest: str
    kind: str


@dataclass(frozen=True)
class ExecutionScope:
    guild_id: str
    team_id: str
    actor_kind: str
    actor_id: str | None
    event_key: str
    source_ids: tuple[str, ...]
    confirmation: ConfirmationRef | None = None
    job_id: str | None = None
    job_lease_token: str | None = field(default=None, repr=False)
    job_digest: str | None = None

    def __post_init__(self):
        guild = _id(self.guild_id)
        if self.team_id != identity('guild', guild):
            raise StorageError(ErrorCode.INVALID_ARGUMENT)
        object.__setattr__(self, 'guild_id', guild)
        if (not isinstance(self.source_ids, (tuple,list,set,frozenset))
                or any(not isinstance(s, str) or not s for s in self.source_ids)
                or not isinstance(self.event_key, str)
                or (self.confirmation is not None and not isinstance(self.confirmation, ConfirmationRef))):
            raise StorageError(ErrorCode.INVALID_ARGUMENT)
        object.__setattr__(self, 'source_ids', tuple(sorted(set(self.source_ids))))
        if self.actor_kind == 'user':
            object.__setattr__(self, 'actor_id', _id(self.actor_id))
            if self.job_id or self.job_lease_token or self.job_digest or not re.fullmatch(r'(message|interaction):[1-9][0-9]*', self.event_key):
                raise StorageError(ErrorCode.INVALID_ARGUMENT)
        elif self.actor_kind == 'scheduler':
            if self.actor_id is not None or not self.job_id or not self.job_lease_token or not self.job_digest or self.confirmation or self.event_key != 'job:' + self.job_id:
                raise StorageError(ErrorCode.INVALID_ARGUMENT)
        else:
            raise StorageError(ErrorCode.INVALID_ARGUMENT)

    def binding(self):
        # Leases may change on retry. Never put secrets or attempt identifiers in a stable key.
        return {k: v for k, v in asdict(self).items() if k != 'job_lease_token'}


@dataclass(frozen=True)
class BoundOperation:
    key: str
    request_digest: str


def _confirmation(c, store, team, actor, event_id):
    row = c.execute('''SELECT ce.*,p.state,p.version,p.payload_digest AS current_digest,p.expires_at,p.immutable_payload
        FROM confirmation_events ce JOIN pending_actions p ON p.id=ce.pending_action_id AND p.team_id=ce.team_id
        WHERE ce.id=? AND ce.team_id=? AND ce.confirmer_user_id=?''', (event_id, team, actor)).fetchone()
    # P49: a progress draft's content is cleared once it is recorded (the update holds it); that applied draft is still the
    # confirmation of a replay, so the cleared payload is accepted ONLY when this very confirmation already has its update.
    recorded = bool(row) and row['action_kind'] == 'progress_share' and c.execute(
        'SELECT 1 FROM progress_updates u JOIN pending_actions p ON p.id=? AND p.team_id=u.team_id AND p.task_id=u.task_id '
        'WHERE u.confirmation_event_id=? AND u.team_id=? AND u.owner_id=? AND p.required_confirmer=u.owner_id',
        (row['pending_action_id'], event_id, team, actor)).fetchone() is not None
    if (not row or row['state'] != 'confirmed' or row['expires_at'] <= store.now() or (not row['immutable_payload'] and not recorded)
            or row['pending_version'] != row['version'] or row['payload_digest'] != row['current_digest']):
        raise StorageError(ErrorCode.CONFIRMATION_REQUIRED)
    return ConfirmationRef(row['id'], row['pending_action_id'], row['pending_version'], row['payload_digest'], row['action_kind'])


def user_scope(store, *, guild_id, actor_id, event_key, source_ids=(), confirmation_event_id=None):
    """Only a trusted Discord adapter/controller calls this, never a model argument dict.

    Source IDs are provenance bounds, NOT live ACL grants (P05). Confirmation IDs must
    come from the trusted confirmation controller; here we bind ownership/team/version.
    """
    guild, actor = _id(guild_id), _id(actor_id)
    team = identity('guild', guild)
    with store.connection() as c:
        confirmation = _confirmation(c, store, team, actor, confirmation_event_id) if confirmation_event_id else None
    return ExecutionScope(guild, team, 'user', actor, event_key, tuple(source_ids), confirmation)


def _scheduler_scope(c, store, job_id, lease_token):
    job = c.execute('SELECT j.*,t.guild_id FROM scheduled_jobs j JOIN teams t ON t.id=j.team_id WHERE j.id=?', (job_id,)).fetchone()
    if (not job or job['state'] != 'running' or not lease_token or job['lease_token'] != lease_token
            or not job['lease_until'] or job['lease_until'] <= store.now() or job['scheduled_at'] > store.now()):
        raise StorageError(ErrorCode.STALE_JOB)
    settings = c.execute('SELECT version FROM team_settings WHERE team_id=? AND effective_at<=? ORDER BY version DESC LIMIT 1', (job['team_id'], store.now())).fetchone()
    window_job = job['kind'] == 'daily_summary' and c.execute(
        'SELECT 1 FROM daily_summary_windows WHERE id=? AND team_id=? AND source_id=? AND settings_version=?',
        (job['id'], job['team_id'], job['source_id'], job['settings_version'])).fetchone() is not None
    if not settings or (settings['version'] != job['settings_version'] and not window_job):
        # P31: the job of a planner WINDOW belongs to an interval that already closed; its window row pins the settings version that governed
        # it (a later settings change only splits future intervals). Only a job with such a matching window is exempt from the current-version
        # equality: every other job (a daily job without a window included) keeps the guard
        raise StorageError(ErrorCode.STALE_JOB)
    sources = {job['source_id']} if job['source_id'] else set()
    if job['task_id']:
        task = c.execute('SELECT version,status,activation_state FROM tasks WHERE id=? AND team_id=?', (job['task_id'], job['team_id'])).fetchone()
        if not task or task['version'] != job['task_version'] or task['activation_state'] != 'active' or (job['kind'] in ('reminder','progress_inquiry','followup') and task['status'] in ('completed','cancelled')):
            raise StorageError(ErrorCode.STALE_JOB)
        sources.update(store.source_ids(c, job['task_id'], job['team_id']))
    fixed = {k: job[k] for k in ('kind','task_id','source_id','inquiry_id','settings_version','task_version','scheduled_at')}
    return ExecutionScope(job['guild_id'], job['team_id'], 'scheduler', None, 'job:' + job_id,
                          tuple(sources), job_id=job_id, job_lease_token=lease_token, job_digest=digest(fixed))


def scheduler_scope(store, *, job_id, lease_token):
    """For a trusted leased worker only; no user-request or model-supplied scheduler flag."""
    with store.connection() as c:
        return _scheduler_scope(c, store, job_id, lease_token)


def _validate_scope(c, store, scope, *, write=False):
    if not isinstance(scope, ExecutionScope):
        raise StorageError(ErrorCode.INVALID_ARGUMENT)
    if scope.actor_kind == 'user':
        if write:
            require_member(c, scope.team_id, scope.actor_id)
        elif c.execute("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND membership_state='left'", (scope.team_id, scope.actor_id)).fetchone():
            raise StorageError(ErrorCode.ROLE_REQUIRED)
        if scope.confirmation and _confirmation(c, store, scope.team_id, scope.actor_id, scope.confirmation.event_id) != scope.confirmation:
            raise StorageError(ErrorCode.CONFIRMATION_REQUIRED)
    elif _scheduler_scope(c, store, scope.job_id, scope.job_lease_token).binding() != scope.binding():
        raise StorageError(ErrorCode.STALE_JOB)
    if any(not c.execute("SELECT 1 FROM sources WHERE id=? AND team_id=? AND availability='present'", (s, scope.team_id)).fetchone() for s in scope.source_ids):
        raise StorageError(ErrorCode.INVALID_EVIDENCE)


def validate_scope(store, scope):
    """Recheck persisted bindings; does NOT replace live Discord ACL checks (P05)."""
    with store.connection() as c:
        _validate_scope(c, store, scope)


def bind_operation(store, scope, slot, tool_name, arguments):
    """Reserve a stable logical slot, then let the domain handler enforce atomic replay.

    A slot is assigned by the backend plan/loop, NOT Responses call_id or model input.
    Replanning a slot with different content is a conflict, not a new write opportunity.
    """
    if not isinstance(scope, ExecutionScope) or type(slot) is not int or slot < 0 or not isinstance(arguments, dict) or not isinstance(tool_name,str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}', tool_name):
        raise StorageError(ErrorCode.INVALID_ARGUMENT)
    key = identity(scope.team_id, 'tool-operation', scope.actor_kind, scope.actor_id, scope.event_key, slot)
    fingerprint = digest({'scope': scope.binding(), 'tool': tool_name, 'arguments': arguments})
    ledger_key = 'tool-binding:' + key
    with store.connection(write=True) as c:
        _validate_scope(c, store, scope, write=True)
        previous = c.execute('SELECT request_digest FROM operation_requests WHERE team_id=? AND idempotency_key=?', (scope.team_id, ledger_key)).fetchone()
        if previous:
            if previous['request_digest'] != fingerprint:
                raise StorageError(ErrorCode.VERSION_CONFLICT)
        else:
            store.insert(c, 'operation_requests', id=identity(scope.team_id, ledger_key), team_id=scope.team_id,
                         idempotency_key=ledger_key, tool_name='bind_tool_operation', actor_kind=scope.actor_kind,
                         actor_id=scope.actor_id, job_id=scope.job_id, request_digest=fingerprint, state='completed',
                         result_json=canonical({'operation_key': key}), created_at=store.now(), completed_at=store.now())
    return BoundOperation(key, fingerprint)
