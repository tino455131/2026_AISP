"""Durable backend-authored named steps. Neither model IDs nor call order allocate slots."""
from dataclasses import dataclass
import json
import re

from .common import StorageError, canonical, digest, identity
from .tool_operations import _validate_scope


def _name(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}', value):
        raise StorageError('INVALID_ARGUMENT')
    return value


@dataclass(frozen=True)
class PlannedCall:
    key: str
    tool_name: str
    arguments_digest: str

    @classmethod
    def from_arguments(cls, key, tool_name, arguments):
        if not isinstance(arguments, dict):
            raise StorageError('INVALID_ARGUMENT')
        return cls(_name(key), _name(tool_name), digest(arguments))


@dataclass(frozen=True)
class ToolPlan:
    id: str
    workflow: str
    calls: tuple[PlannedCall, ...]
    scope_digest: str


def _plan_id(scope, workflow):
    return identity(scope.team_id, 'tool-plan', scope.actor_kind, scope.actor_id, scope.event_key, workflow)


def _payload(scope, workflow, calls):
    if (not calls or len(calls) > 32 or any(not isinstance(c, PlannedCall) for c in calls)
            or len({call.key for call in calls}) != len(calls)
            or any(not isinstance(c.arguments_digest,str) or not re.fullmatch(r'[0-9a-f]{64}', c.arguments_digest) for c in calls)):
        raise StorageError('INVALID_ARGUMENT')
    steps = sorted([{'key': _name(c.key), 'tool_name': _name(c.tool_name),
                     'arguments_digest': c.arguments_digest} for c in calls], key=lambda c: c['key'])
    return {'workflow': _name(workflow), 'scope_digest': digest(scope.binding()), 'calls': steps}


def save_plan(store, scope, workflow, calls):
    """Only trusted workflow code supplies named, normalized semantic commands."""
    calls = tuple(calls)
    payload = _payload(scope, workflow, calls)
    rid = _plan_id(scope, workflow)
    with store.connection(write=True) as c:
        _validate_scope(c, store, scope, write=True)
        old = c.execute('SELECT request_digest FROM operation_requests WHERE id=? AND team_id=?', (rid, scope.team_id)).fetchone()
        if old and old[0] != digest(payload):
            raise StorageError('VERSION_CONFLICT')
        if not old:
            store.insert(c, 'operation_requests', id=rid, team_id=scope.team_id,
                         idempotency_key='tool-plan:' + rid, tool_name='tool_plan', actor_kind=scope.actor_kind,
                         actor_id=scope.actor_id, job_id=scope.job_id, request_digest=digest(payload),
                         state='completed', result_json=canonical(payload), created_at=store.now(), completed_at=store.now())
    return ToolPlan(rid, workflow, tuple(sorted(calls, key=lambda c: c.key)), payload['scope_digest'])


def load_plan(store, scope, workflow):
    _name(workflow)
    with store.connection() as c:
        _validate_scope(c, store, scope)
        row = c.execute("SELECT result_json,request_digest FROM operation_requests WHERE id=? AND team_id=? AND tool_name='tool_plan'", (_plan_id(scope, workflow), scope.team_id)).fetchone()
        if not row:
            raise StorageError('TOOL_NOT_AVAILABLE')
        payload = json.loads(row['result_json'])
        if payload['scope_digest'] != digest(scope.binding()) or digest(payload) != row['request_digest']:
            raise StorageError('VERSION_CONFLICT')
        calls = tuple(PlannedCall(**step) for step in payload['calls'])
        return ToolPlan(_plan_id(scope, workflow), workflow, calls, payload['scope_digest'])


def resolve_plan_step(store, scope, plan, tool_name, arguments, step_key=None):
    if not isinstance(plan, ToolPlan) or load_plan(store, scope, plan.workflow) != plan:
        raise StorageError('VERSION_CONFLICT')
    candidates = [call for call in plan.calls if call.tool_name == tool_name
                  and call.arguments_digest == digest(arguments) and (step_key is None or call.key == step_key)]
    if len(candidates) != 1:
        raise StorageError('VERSION_CONFLICT')
    # Namespace is stable across workflows and reordered calls. A hash collision fails
    # closed in bind_operation; it never silently aliases different commands.
    return int(identity('named-tool-slot', plan.workflow, candidates[0].key).replace('-', '')[:15], 16)
