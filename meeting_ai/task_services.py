"""Trusted runtime for TOOL06 update_task, TOOL07 record_task_progress, TOOL08 get_task_progress, TOOL10 list_tasks.

Teammates only add ONE file per tool to ``meeting_ai/task_tools`` (exporting ``TOOL``). Nothing else is edited:

* ``task_tool_registry`` is the dedicated loader. It reads ONLY the four names in ``TOOL_POLICY`` (the legacy TOOL04/05 loader
  keeps ignoring them), checks every manifest against the policy and loads each file independently of the others.
* ``task_capabilities`` is the reviewed, OPT-IN entry point (``enabled=True`` is required; default is no capability): it loads
  the package, binds the backend services to ONE request context and reports exactly which of this package's tools are
  offered. No live ingress calls it, so installing a file alone activates nothing in Discord.
* The model supplies meaning only (``action``, a P45 candidate ``task_ref``, plain values). Actor, team, sources, task id,
  expected version, operation, confirmation and evidence are backend-bound; every ACL decision is a FRESH live grant.

No fake service lives here: the services call the real ``team_storage.task_ops`` transactions. Test doubles and fixture
modules live in ``check_task_services.py``.
"""
import asyncio
import logging
from dataclasses import dataclass, replace
from functools import partial
from importlib import import_module
from pkgutil import iter_modules

from team_storage import task_assignment as ta, task_ops as ops
from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError, digest, utc
from team_storage.evidence import HistorySnapshot
from team_storage.tool_plan import PlannedCall, ToolPlan, resolve_plan_step, save_plan
from .conversation_context import CandidatePins
from .task_contract import (TASK_SERVICE_EFFECTS, TASK_SERVICE_VERSION, TOOL_POLICY, TOOL_SERVICES, GetTaskProgressArgs,
                            ListTasksArgs, RecordTaskProgressArgs, UpdateTaskArgs)
from .tool_context import ToolContext
from .tool_contract import Service, ToolModule, ToolResult
from .tool_registry import ToolRegistry
from .tools import DEFAULT_REGISTRY

PACKAGE = 'meeting_ai.task_tools'
WORKFLOW = 'task_tool_v1_'          # + tool name: one plan per (scope, tool); the same event with other arguments conflicts
DM_ONLY = frozenset({'record_task_progress', 'get_task_progress'})
LIST_BATCH = 25
MAX_SCAN = 500                      # hidden/out-of-scope rows scanned per call; beyond it the call fails closed


# ------------------------------------------------------------------------------------------------ loader

def _versions(names=None):
    legacy = {service: TASK_SERVICE_VERSION for service in TOOL_SERVICES.values()}
    wanted = {s for n in (names or TOOL_POLICY) for s, _ in TOOL_POLICY[n][3]}
    return {**legacy, **{s: (TASK_SERVICE_VERSION, TASK_SERVICE_EFFECTS[s]) for s in wanted}}


def _valid_manifest(name, manifest):
    arguments, effect, modes, requires = TOOL_POLICY[name]
    tool = getattr(manifest, 'tool', None)
    return (isinstance(manifest, ToolModule) and manifest.name == name and tool is not None
            and tool.arguments is arguments and tool.effect == effect and tuple(tool.requires) == requires
            and (effect != 'write' or tool.retry_safe is True)
            and 'direct' in tool.modes and frozenset(tool.modes) <= modes and frozenset(tool.actor_kinds) == frozenset({'user'}))


def task_tool_registry(package=PACKAGE, *, base=None):
    """-> (registry, installed names). Missing/invalid files are skipped one by one; an unusable package gives (base, {})."""
    base = base or DEFAULT_REGISTRY
    try:
        root = import_module(package)
        files = sorted(m.name for m in iter_modules(root.__path__) if not m.name.startswith('_') and not m.ispkg)
    except Exception:
        logging.warning('[task-services] tool package unavailable')
        return base, frozenset()
    manifests = []
    for name in files:
        if name not in TOOL_POLICY:
            continue                       # legacy TOOL04/05 names and anything else are not ours
        try:
            manifest = getattr(import_module(package + '.' + name), 'TOOL', None)
            if not _valid_manifest(name, manifest):
                raise ValueError('contract mismatch')
            ToolRegistry([manifest], service_versions=_versions([name]))
            manifests.append(manifest)
        except Exception:
            logging.warning('[task-services] %s disabled: invalid module contract', name)
    if not manifests:
        return base, frozenset()
    try:
        registry = ToolRegistry([ToolModule(n, t) for n, t in base.tools.items()] + manifests, service_versions=_versions())
    except Exception:
        logging.warning('[task-services] task tools disabled: registry conflict')
        return base, frozenset()
    return registry, frozenset(m.name for m in manifests)


# ------------------------------------------------------------------------------------------------ helpers

async def _grant(base, sources):
    """FRESH live grant for exactly these sources (any other answer fails closed)."""
    required = tuple(sorted(set(sources)))
    if not required:
        raise StorageError('INVALID_EVIDENCE')
    grant = await base.authorize_sources(required)
    if type(grant) is not SourceAccessResult:
        raise StorageError('PERMISSION_UNVERIFIED')
    grant.require(required)
    return set(required)


async def _current(store, scope, pin):
    state = await asyncio.to_thread(ops.task_state, store, scope, pin['root'])
    return state is not None and state[0] == pin['version'] and bool(state[3]) and set(state[3]) <= set(scope.source_ids)


async def _hydrate(base, store, ref):
    """A ref that is NOT in this request's P45 block (more tasks than the block can show, or a closed one): redeem it from the
    keyed refs the listing/P45 issued. The ref names nothing by itself (actor+team+task+version bound HMAC, dead after any
    change); redeeming takes the same fresh live grant on EVERY scope source that ``CandidatePins.resolve`` takes, and the
    storage lookup only considers tasks this actor may act on whose every source lies inside the request scope."""
    base.require_capabilities()
    scope = base.execution
    await _grant(base, scope.source_ids)
    return await asyncio.to_thread(ops.resolve_ref, store, scope, ref)


async def _target(base, store, ref):
    """The task the model named by ``ref``, re-verified now (scope, live grant, task + version still the issued ones).
    First the request's own P45 pins (``ask_channel._task_state`` binds them; nothing is pre-populated here), then a keyed ref
    issued by the listing. None = unknown/ambiguous ref (ask the user); a stale pin is a version conflict, never a guess."""
    pins = base.task_candidate_pins
    if pins is None or base.execution is None:
        raise StorageError('TOOL_NOT_AVAILABLE')
    status, pin = await pins.resolve(base, ref, current=partial(_current, store, base.execution))
    if status == 'ok':
        return pin
    if status == 'none':
        return await _hydrate(base, store, ref)
    if status == 'ambiguous':
        return None
    raise StorageError('VERSION_CONFLICT' if status == 'stale' else 'PERMISSION_UNVERIFIED')


def _fresh_snapshot(base, scope, *, allow_private=False):
    snap = base.provenance.snapshot()
    if (snap.team_id != scope.team_id or not set(snap.source_ids) <= set(scope.source_ids)
            or (snap.private_owner_ids and (not allow_private or set(snap.private_owner_ids) != {scope.actor_id}))):
        raise StorageError('INVALID_EVIDENCE')
    return snap


# ------------------------------------------------------------------------------------------------ services

def _update_service(store, base, owner_checker):
    async def handler(invocation, payload):
        args = UpdateTaskArgs.model_validate(payload)
        scope = invocation.execution
        if base.private_audience is not None or base.capture_message is None:
            raise StorageError('TOOL_NOT_AVAILABLE')       # only a guild-channel command can be evidence
        pin = await _target(base, store, args.task_ref)
        if pin is None:
            return ToolResult('needs_clarification', {'state': 'needs_clarification'})
        owner, shape = None, (args.new_owner_mention, args.due_at, args.reopen_status)
        if args.action == 'reassign':
            mention = ops.MENTION.fullmatch(args.new_owner_mention or '')
            if not mention or shape[1:] != (None, None):
                raise StorageError('INVALID_ARGUMENT')
            owner = mention.group(1)
        elif ((args.action == 'change_deadline' and (shape[0] is not None or shape[1] is None or shape[2] is not None))
              or (args.action == 'cancel' and shape != (None, None, None))
              or (args.action == 'reopen' and (shape[0] is not None or shape[1] is None or shape[2] is None))):
            raise StorageError('INVALID_ARGUMENT')
        state = await asyncio.to_thread(ops.task_state, store, scope, pin['root'])
        if state is None:
            raise StorageError('NOT_FOUND')
        # P06: the actor's OWN archived command of THIS event, captured through the trusted reader into this request.
        source = await asyncio.to_thread(ops.event_source, store, scope)
        ref = await base.capture_evidence(source, ops.EVENT.fullmatch(scope.event_key).group(1), expected_author_id=scope.actor_id)
        _, text = await asyncio.to_thread(ops.command_text, store, scope, ref.id)
        if owner is not None and owner not in set(ops.MENTION.findall(text)):
            raise StorageError('INVALID_EVIDENCE')         # a new owner must come from the captured command, not the model
        # Lineage = task sources + the command's source + EVERY project source this request actually observed (the P45 block,
        # earlier tool results, the command). Sources that are merely authorized in the scope but never observed are NOT added.
        observed = _fresh_snapshot(base, scope)
        union = set(state[3]) | set(observed.source_ids) | {ref.source_id}
        access, checked = None, None
        if owner is not None or union - set(state[3]):
            # reassign: the NEW owner; any other action that grows the lineage: the CURRENT owner. Both on the FULL union.
            access = (await ta.check_owner_access(owner_checker, owner or state[2], tuple(sorted(union)))).decision
            checked = tuple(sorted(union))
        allowed = await _grant(base, union)               # the requester's final grant covers the SAME full union
        snap = _fresh_snapshot(base, scope)               # after every await: the evidence this write is pinned to
        if not set(snap.source_ids) <= union or ref.id not in snap.captured_ids:
            raise StorageError('HISTORY_CHANGED')           # a source was observed after the checks: they no longer cover it
        if {s: v for s, v in snap.source_versions} != {s: v for s, v in observed.source_versions}:
            raise StorageError('HISTORY_CHANGED')           # a source moved to another version after the checks
        out = await asyncio.to_thread(
            partial(ops.update_task_checked, store, scope, task_id=pin['root'], expected_version=pin['version'], action=args.action,
                    evidence_id=ref.id, provenance=snap, allowed_source_ids=allowed, owner_user_id=owner, due_at=args.due_at,
                    reopen_status=args.reopen_status, owner_access=access, owner_checked_sources=checked or ()))
        return ToolResult('completed', {'state': 'updated', 'action': args.action, 'version': out['version'],
                                        'status': out['status'], 'due_at': out['due_at']}, resource_ids=(pin['root'],))
    return handler


def _progress_write_service(store, base):
    async def handler(invocation, payload):
        args = RecordTaskProgressArgs.model_validate(payload)
        scope = invocation.execution
        data = ops.progress_data(args.progress_status, args.shared_text, args.blockers, args.estimated_completion_at)
        if scope.confirmation is None:
            # PREVIEW: chosen only by the trusted scope having no confirmation, never by the model.
            if base.private_audience is None:
                raise StorageError('TOOL_NOT_AVAILABLE')
            pin = await _target(base, store, args.task_ref)
            if pin is None:
                # A private-control service must return resources on every non-error result, so an unknown/ambiguous ref
                # is a typed refusal here (the model asks the owner which task) instead of a clarification result.
                raise StorageError('INVALID_ARGUMENT')
            state = await asyncio.to_thread(ops.task_state, store, scope, pin['root'])
            if state is None or state[2] != scope.actor_id:
                raise StorageError('ROLE_REQUIRED')
            await _grant(base, set(state[3]) | set(scope.source_ids) | set(_fresh_snapshot(base, scope, allow_private=True).source_ids))
            snap = _fresh_snapshot(base, scope, allow_private=True)
            out = await asyncio.to_thread(partial(ops.preview_progress, store, scope, task_id=pin['root'],
                                                  expected_version=pin['version'], data=data, provenance=snap))
            return ToolResult('awaiting_confirmation', {'state': 'awaiting_confirmation', 'audience': 'team_leader',
                                                        'preview': data, 'draft_version': out['version']}, resource_ids=(out['id'],))
        # APPLY: the task, owner and base version come from the confirmed draft; the content must equal what was confirmed.
        if scope.confirmation.kind != 'progress_share':
            raise StorageError('CONFIRMATION_REQUIRED')
        needed = await asyncio.to_thread(ops.apply_sources, store, scope)
        if not set(needed) <= set(scope.source_ids):
            raise StorageError('INVALID_EVIDENCE')
        await _grant(base, set(needed) | set(scope.source_ids))
        out = await asyncio.to_thread(partial(ops.apply_progress, store, scope, data=data))
        return ToolResult('completed', {'state': 'recorded', 'status': out['status']}, resource_ids=(out['progress_id'],))
    return handler


def _progress_read_service(store, base):
    async def handler(invocation, payload):
        args = GetTaskProgressArgs.model_validate(payload)
        scope = invocation.execution
        if base.private_audience is None:
            raise StorageError('TOOL_NOT_AVAILABLE')       # leader DM only: a shared channel never receives progress text
        pin = await _target(base, store, args.task_ref)
        if pin is None:
            return ToolResult('needs_clarification', {'state': 'needs_clarification'})
        need = await asyncio.to_thread(ops.progress_sources, store, scope, pin['root'])
        if not set(need) <= set(scope.source_ids):
            raise StorageError('ACCESS_DENIED_USER')       # never widen the DM's explicitly selected scope
        allowed = await _grant(base, set(need) | set(scope.source_ids))
        out = await asyncio.to_thread(partial(ops.progress_for_leader, store, scope, pin['root'], allowed,
                                              expected_version=pin['version']))
        ids = (pin['root'],) + ((out['progress_id'],) if out['progress_id'] else ())
        return ToolResult('completed', {'state': 'known' if out['progress'] else 'unknown', 'title': out['title'],
                                        'task_status': out['task_status'], 'due_at': out['due_at'], 'progress': out['progress']},
                          resource_ids=ids)
    return handler


def _list_service(store, base):
    async def handler(invocation, payload):
        args = ListTasksArgs.model_validate(payload)
        scope = invocation.execution
        list_scope = args.list_scope or 'my_tasks'        # spec default; team_tasks only ever through the leader role check
        due_before = ops.rfc3339(args.due_before) if args.due_before is not None else None
        bind = ops.cursor_bind(scope, list_scope, args.status, due_before)
        after = ops.open_cursor(store, bind, args.cursor) if args.cursor is not None else None
        inside = set(scope.source_ids)
        for _attempt in range(3):
            grants = {}                                    # a rescan starts from the ORIGINAL cursor with FRESH live grants
            items, more, scanned, key = [], False, 0, after
            while not more:
                rows, _ = await asyncio.to_thread(partial(ops.list_candidates, store, scope, list_scope=list_scope, status=args.status,
                                                          due_before=due_before, after=key, batch=LIST_BATCH))
                for row in rows:
                    scanned += 1
                    if scanned > MAX_SCAN:
                        raise StorageError('SCAN_LIMIT')   # fail closed: never a partial page that hints at hidden rows
                    key = (row['due_at'], row['task_id'])
                    if not row['sources'] or not set(row['sources']) <= inside:
                        continue                           # outside this request's scope: invisible, never counted
                    if row['sources'] not in grants:
                        try:
                            grants[row['sources']] = bool(await _grant(base, row['sources']))
                        except StorageError:
                            grants[row['sources']] = False # per-row live ACL on EVERY page; a refusal just hides the row
                    if not grants[row['sources']]:
                        continue
                    items.append(row)
                    if len(items) > args.limit:
                        more = True                        # the EXTRA visible row: a cursor may only follow if it survives
                        break
                if len(rows) < LIST_BATCH:
                    break
            # The awaits above may have raced a role/assignee/source change: ONE snapshot re-verifies every returned row AND
            # the extra one. Any row that no longer qualifies means the page is stale: rescan (bounded) instead of guessing.
            final, now = await asyncio.to_thread(partial(ops.recheck_rows, store, scope, list_scope=list_scope, status=args.status,
                                                         due_before=due_before, rows=items))
            if len(final) == len(items):
                break
        else:
            raise StorageError('VERSION_CONFLICT')         # the data kept moving: fail closed, never a page that hints at hidden rows
        shown = final[:args.limit]
        # ``ref`` (extra to the spec fields) is how a later turn acts on ANY listed task, closed or beyond the 5-task P45 block.
        data = {'items': [{'task_id': r['task_id'], 'title': r['title'], 'status': r['status'], 'due_at': r['due_at'],
                           'overdue': r['due_at'] < now and r['status'] not in ops.CLOSED,
                           'ref': ops.task_ref(store, scope, r['task_id'], r['version'])} for r in shown]}
        if len(final) > args.limit and shown:             # a visible, revalidated row remains beyond this page
            data['next_cursor'] = ops.seal_cursor(store, bind, (shown[-1]['due_at'], shown[-1]['task_id']))
        return ToolResult('completed', data, resource_ids=tuple(r['task_id'] for r in shown))
    return handler


# ------------------------------------------------------------------------------------------------ binding

def candidate_loader(store, scope):
    """The P45 opt-in loader (``ToolContext.load_task_candidates``): tasks the actor may act on, bound entirely to the
    request's own sources. The loader observes only what it returns, on its own tracker."""
    async def load(tracker):
        rows = await asyncio.to_thread(partial(ops.candidate_rows, store, scope))
        out = []
        for row in rows:
            for source, version in row['history'].items():
                tracker.observe(HistorySnapshot(scope.team_id, source, version, ()))
            out.append({'ref': ops.task_ref(store, scope, row['task_id'], row['version']), 'title': row['title'], 'root': row['task_id'],
                        'version': row['version'], 'source_id': row['source_id'], 'viewer_id': scope.actor_id, 'status': row['status']})
        return out
    return load


def _semantic_arguments(arguments):
    """The operation identity of a call: its arguments WITHOUT the per-version ``task_ref``. A ref changes whenever the task
    changes, so a fresh request replaying the same event would otherwise never match its own earlier operation. The TARGET is
    not lost: the service resolves it from the bound pins and the domain layer refuses a replay of one event on another task."""
    return {k: v for k, v in arguments.items() if k != 'task_ref'}


def operation_resolver(store):
    """Trusted ``resolve_operation``: the plan step is derived from the schema-validated call, so the slot never comes from the
    model or call order. The same event with the same semantic arguments replays; other arguments for that event conflict."""
    def resolve(scope, plan, tool_name, arguments, step_key=None):
        semantic = _semantic_arguments(arguments)
        real = save_plan(store, scope, WORKFLOW + tool_name, [PlannedCall.from_arguments('call', tool_name, semantic)])
        return resolve_plan_step(store, scope, real, tool_name, semantic, 'call')
    return resolve


def _operation_binder(inner):
    def bind(scope, slot, tool_name, arguments):
        return inner(scope, slot, tool_name, _semantic_arguments(arguments))
    return bind


def bind_task_services(store, context, *, registry, installed, owner_checker=None):
    """Return ``context`` with the installed tools offered, or the SAME context when anything required is missing.
    ``owner_checker(owner_id, source_ids) -> SourceAccessResult`` is the live check for a NEW owner (None = unknown/paused)."""
    scope = context.execution
    if (not installed or scope is None or scope.actor_kind != 'user' or context.plan is not None or context.provenance is None
            or context.authorize_sources is None or context.check_execution is None or context.bind_operation is None
            or context.observe_resources is None or context.mode not in ('direct', 'ptc') or registry is None):
        return context
    offered = {n for n in installed if (n not in DM_ONLY or context.private_audience is not None)
               and (n != 'update_task' or (context.private_audience is None and context.capture_message is not None))
               and context.mode in TOOL_POLICY[n][2]}
    if not offered:
        return context
    # The services read the request's capabilities (pins, audience, live grant) from THIS context, so the pins and the loader
    # must already be attached to it: ``_task_state`` clears/binds the very same collector object the services resolve from.
    base = replace(context, load_task_candidates=context.load_task_candidates or candidate_loader(store, scope),
                   task_candidate_pins=context.task_candidate_pins or CandidatePins())
    makers = {'task_update_write': (lambda: _update_service(store, base, owner_checker), 'write', False),
              'task_progress_write': (lambda: _progress_write_service(store, base), 'write', True),
              'task_progress_read': (lambda: _progress_read_service(store, base), 'read', False),
              'task_list_read': (lambda: _list_service(store, base), 'read', False)}
    services = {}
    for name in offered:
        for service, _ in TOOL_POLICY[name][3]:
            maker, effect, private = makers[service]
            services[service] = Service(TASK_SERVICE_VERSION, effect, maker(), resource_results=private, private_control=private)
    if any(TOOL_POLICY[n][1] == 'write' for n in offered):
        plan = ToolPlan('task-tool-operations', 'task_tool_v1', (), digest(scope.binding()))
        resolver = operation_resolver(store)
    else:
        plan, resolver = None, None
    return replace(base, registry=registry, allowed_tools=context.allowed_tools | offered,
                   services={**context.services, **services}, plan=plan, resolve_operation=resolver,
                   bind_operation=_operation_binder(context.bind_operation))


@dataclass(frozen=True)
class TaskCapabilities:
    context: ToolContext
    installed: frozenset


def task_capabilities(store, context, *, enabled=False, package=PACKAGE, owner_checker=None):
    """The reviewed, opt-in central entry point. ``enabled`` must be literally True (default: no capability, the context is
    returned untouched). Returns the request context with this package's services bound and EXACTLY the supported tool names
    (a subset of ``TOOL_POLICY``) that are offered in it; a package that is missing, invalid or not allowed for this context
    yields an empty set. No live Discord path calls this yet."""
    if enabled is not True:
        return TaskCapabilities(context, frozenset())
    registry, installed = task_tool_registry(package)
    bound = bind_task_services(store, context, registry=registry, installed=installed, owner_checker=owner_checker)
    # only names this call newly made available: a tool the context already allowed before binding is not "installed" by us
    offered = (frozenset(n for n in installed if n in bound.allowed_tools and n not in context.allowed_tools)
               if bound is not context else frozenset())
    return TaskCapabilities(bound, offered)
