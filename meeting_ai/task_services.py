"""Trusted runtime for TOOL06 update_task, TOOL07 record_task_progress, TOOL08 get_task_progress, TOOL10 list_tasks.

Teammates only add ONE file per tool to ``meeting_ai/task_tools`` (exporting ``TOOL``). Nothing else is edited:

* ``task_tool_registry`` is the dedicated loader. It reads ONLY the four names in ``TOOL_POLICY`` (the legacy TOOL04/05 loader
  keeps ignoring them), checks every manifest against the policy and loads each file independently of the others.
* ``task_capabilities`` is the reviewed, OPT-IN entry point (``enabled=True`` is required; default is no capability): it loads
  the package, binds the backend services to ONE request context and reports exactly which of this package's tools are
  offered. Live Discord ingress reaches it only through ``TaskBinder`` (Phase 3: channel mention/reply and DM, unbound
  requests only); installing a valid file in ``meeting_ai/task_tools`` therefore makes that tool available there.
* The model supplies meaning only (``action``, a P45 candidate ``task_ref``, plain values). Actor, team, sources, task id,
  expected version, operation, confirmation and evidence are backend-bound; every ACL decision is a FRESH live grant.

No fake service lives here: the services call the real ``team_storage.task_ops`` transactions. Test doubles and fixture
modules live in ``check_task_services.py``.
"""
import asyncio
import json
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from importlib import import_module
from pkgutil import iter_modules

from team_storage import task_assignment as ta, task_change as tc, task_ops as ops, work_context
from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError, canonical, digest, identity, utc
from team_storage.evidence import HistorySnapshot, ProvenanceTracker
from team_storage.private_chat import _session as _dm_session
from team_storage.time_display import clock_for
from team_storage.tool_operations import bind_operation, user_scope, validate_scope
from team_storage.tool_plan import PlannedCall, ToolPlan, _plan_id, resolve_plan_step, save_plan
from .conversation_context import TRUST, CandidatePins, build_state
from .evidence import observe_result_resources
from .member_context import member_key
from .task_contract import (TASK_SERVICE_EFFECTS, TASK_SERVICE_VERSION, TOOL_POLICY, TOOL_SERVICES, GetTaskProgressArgs,
                            ListTasksArgs, RecordTaskProgressArgs, UpdateTaskArgs)
from .tool_context import PrivateAudience, ToolContext
from .tool_extensions import IMPLICIT_DM_WORKFLOW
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
        # the BASE registry may already carry other backend services (settings draft, P44 read modules): keep their versions
        known = {name: version for tool in base.tools.values() for name, version in tool.requires}
        registry = ToolRegistry([ToolModule(n, t) for n, t in base.tools.items()] + manifests, service_versions={**known, **_versions()})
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

def _change_owner(args):
    """Structural shape of a TOOL06 change (shared by the direct command and the P53 proposal): which fields may be set for the
    action. -> the new owner id for a reassign (the exact ``<@digits>`` only), else None; INVALID_ARGUMENT otherwise."""
    shape = (args.new_owner_mention, args.due_at)
    if args.action == 'reassign':
        mention = ops.MENTION.fullmatch(args.new_owner_mention or '')
        if not mention or shape[1] is not None:
            raise StorageError('INVALID_ARGUMENT')
        return mention.group(1)
    if ((args.action == 'change_deadline' and (shape[0] is not None or shape[1] is None))
            or (args.action in ('cancel', 'complete') and shape != (None, None))
            or (args.action == 'reopen' and (shape[0] is not None or shape[1] is None))):
        raise StorageError('INVALID_ARGUMENT')
    return None


def _update_service(store, base, owner_checker, sink=None):
    async def handler(invocation, payload):
        args = UpdateTaskArgs.model_validate(payload)
        scope = invocation.execution
        if base.private_audience is not None or base.capture_message is None:
            raise StorageError('TOOL_NOT_AVAILABLE')       # only a guild-channel command can be evidence
        pin = await _target(base, store, args.task_ref)
        if pin is None:
            return ToolResult('needs_clarification', {'state': 'needs_clarification'})
        owner = _change_owner(args)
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
        if args.action == 'complete' and union - set(state[3]):
            # P55: a completion never extends the task's lineage; any observed/command source outside it is declined (no write)
            raise StorageError('ACCESS_DENIED_USER')
        if args.action != 'complete' and (owner is not None or union - set(state[3])):
            # reassign: the NEW owner; any other action that grows the lineage: the CURRENT owner. Both on the FULL union.
            access = (await ta.check_owner_access(owner_checker, owner or state[2], tuple(sorted(union)))).decision
            checked = tuple(sorted(union))
        allowed = await _grant(base, union)               # the requester's final grant covers the SAME full union
        snap = _fresh_snapshot(base, scope)               # after every await: the evidence this write is pinned to
        if not set(snap.source_ids) <= union or ref.id not in snap.captured_ids:
            raise StorageError('HISTORY_CHANGED')           # a source was observed after the checks: they no longer cover it
        if {s: v for s, v in snap.source_versions} != {s: v for s, v in observed.source_versions}:
            raise StorageError('HISTORY_CHANGED')           # a source moved to another version after the checks
        # From here the write MAY commit even if this coroutine is cancelled (to_thread keeps running): until the transaction is
        # known to have rolled back (a typed StorageError) the request counts as "maybe written" for the reply path.
        if sink is not None:
            sink.write_in_flight = True
        try:
            out = await asyncio.to_thread(
                partial(ops.update_task_checked, store, scope, task_id=pin['root'], expected_version=pin['version'], action=args.action,
                        evidence_id=ref.id, provenance=snap, allowed_source_ids=allowed, owner_user_id=owner, due_at=args.due_at,
                        owner_access=access, owner_checked_sources=checked or ()))
        except StorageError:
            if sink is not None:
                sink.write_in_flight = False          # typed refusal inside the transaction: nothing was written
            raise
        if sink is not None:
            sink.write_in_flight = False
        data = {'state': 'updated', 'action': args.action, 'version': out['version'], 'status': out['status'], 'due_at': out['due_at']}
        if args.action == 'complete':
            data['closed_by'] = out['role']            # the verified role of the actor ('leader' | 'owner'), decided by storage
        return ToolResult('completed', data, resource_ids=(pin['root'],))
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
            return ToolResult('awaiting_confirmation', {'state': 'awaiting_confirmation', 'audience': 'task_owner_and_current_leader',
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
            raise StorageError('TOOL_NOT_AVAILABLE')       # DM only (leader, or the task's owner): a shared channel never receives progress text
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


def list_owner(base, ref):
    """The Discord id behind the model's ``owner_ref``: redeemed ONLY from the Member Context this very request built (exact ref,
    same scope). No ref -> None (no owner filter). A ref that cannot be redeemed (no Member Context here, e.g. a DM, a stale u1 or
    an invented one) is INVALID_ARGUMENT: never a silently unfiltered list. The id only narrows the already authorized set."""
    if ref is None:
        return None
    pins, scope = getattr(base, 'member_pins', None), base.execution
    try:
        base.require_capabilities()
        owner = pins.redeem(member_key(scope), ref) if pins is not None and scope is not None else None
    except Exception:
        owner = None
    if type(owner) is not str or not owner.isdecimal():
        raise StorageError('INVALID_ARGUMENT')
    return owner


def _list_service(store, base, sink=None, *, fixed=None):
    """``fixed`` = (query, after) already resolved by the caller (the source-free DM lookup), so both paths run ONE query."""
    async def handler(invocation, payload):
        args = ListTasksArgs.model_validate(payload)
        scope = invocation.execution
        if fixed is not None:
            query, after = fixed
        else:                                              # ONE normalized query: default open, owner from the Member Context only
            owner = list_owner(base, args.owner_ref)
            if owner is None and args.cursor is not None:      # continuing an owner-scoped page: the owner ``previous`` pinned to THIS cursor
                owner = getattr(sink, 'pinned_owner', lambda *_: None)(scope, args.cursor)
            query, after = ops.open_page(store, scope, ops.resolve_query(args, owner=owner), args.cursor)
        bind = query.bind(scope)
        inside = set(scope.source_ids)
        for _attempt in range(3):
            grants = {}                                    # a rescan starts from the ORIGINAL cursor with FRESH live grants
            items, more, scanned, key = [], False, 0, after
            while not more:
                rows, _ = await asyncio.to_thread(partial(ops.list_candidates, store, scope, query=query, after=key, batch=LIST_BATCH))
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
            final, now = await asyncio.to_thread(partial(ops.recheck_rows, store, scope, query=query, rows=items))
            if len(final) == len(items):
                break
        else:
            raise StorageError('VERSION_CONFLICT')         # the data kept moving: fail closed, never a page that hints at hidden rows
        shown = final[:args.limit]
        instant = query.snapshot or now                   # an overdue query is judged at ITS sealed instant, on every page
        # ``ref`` (extra to the spec fields) is how a later turn acts on ANY listed task, closed or beyond the 5-task P45 block.
        data = {'items': [{'task_id': r['task_id'], 'title': r['title'], 'status': r['status'], 'due_at': r['due_at'],
                           'overdue': r['due_at'] < instant and r['status'] not in ops.CLOSED,
                           'ref': ops.task_ref(store, scope, r['task_id'], r['version'])} for r in shown]}
        if len(final) > args.limit and shown:             # a visible, revalidated row remains beyond this page
            data['next_cursor'] = ops.seal_cursor(store, bind, (shown[-1]['due_at'], shown[-1]['task_id']), query.snapshot)
        if sink is not None:                              # P47: owner/channels of the SAME snapshot, for the backend-rendered page
            sink.stage_list([{**r, 'overdue': i['overdue']} for r, i in zip(shown, data['items'])], query)
        return ToolResult('completed', data, resource_ids=tuple(r['task_id'] for r in shown))
    return handler


# ------------------------------------------------------------------------------------------------ binding

def catalog_rows(store, scope):
    """P52 reusable model-facing task catalog rows (the P45 state block and P28-A both read exactly these): the tasks THIS actor
    may act on whose every source lies inside ``scope`` (leader: team, member: own), bounded to ``ops.CANDIDATE_LIMIT``, each with
    its keyed ``ref``, the stored title/status, the owner mention and the due date in the team's display zone (P51). The
    result's ``complete`` is False when more visible tasks exist or the scan was cut. Sync (call through ``to_thread``); the
    caller holds the fresh live grant for every scope source and decides what the model may see."""
    rows = ops.candidate_rows(store, scope)
    clock = clock_for(store, scope)
    out = ops.CandidateRows()
    out.complete = rows.complete
    for row in rows:
        owner = str(row['owner_user_id'] or '')
        out.append({'ref': ops.task_ref(store, scope, row['task_id'], row['version']), 'title': row['title'], 'root': row['task_id'],
                    'version': row['version'], 'source_id': row['source_id'], 'viewer_id': scope.actor_id, 'status': row['status'],
                    'owner': f'<@{owner}>' if owner.isdecimal() else None,
                    'due': clock.format(row['due_at'], missing='') if row['due_at'] else None, 'history': row['history']})
    return out


def task_catalog(store, scope):
    """-> ({'trust', 'items', 'complete'[, 'hint']}, pins): the model-facing catalog block and the backend-only pins behind its
    refs, built by the SAME ``build_state`` as the P45 block (so the same caps, sanitizing and truncation rules). The caller must
    hold a fresh live grant for every ``scope.source_ids`` source and bind the pins to its own ``CandidatePins``; a ref is only
    ever redeemed through ``_target`` (live grant + scope + version)."""
    rows = catalog_rows(store, scope)
    state, pins = build_state(rows, sources=scope.source_ids, viewer=scope.actor_id, complete=rows.complete)
    block = (state or {}).get('task_candidates') or {'trust': TRUST, 'items': [], 'complete': bool(rows.complete)}
    return block, pins


def work_loader(store, scope, request):
    """P60 trusted ingress loader (``ToolContext.load_work_context``): ``async (tracker, grant) -> facts`` for this ONE public
    same-source mention/reply. ``grant`` is the fresh live grant ``_task_state`` just took for exactly the scope's source. The facts are
    DB truth of this moment (``team_storage.work_context.read``); the tracker observes only the source version they depend on."""
    channel, reply = str(request['channel_id']), request.get('reply_to_message_id')

    async def load(tracker, grant):
        data = await asyncio.to_thread(partial(work_context.read, store, scope, grant, channel_id=channel, reply_to_message_id=reply))
        tracker.observe(HistorySnapshot(scope.team_id, data['source_id'], data['history'], ()))
        return data
    return load


def candidate_loader(store, scope):
    """The P45 opt-in loader (``ToolContext.load_task_candidates``): tasks the actor may act on, bound entirely to the
    request's own sources. The loader observes only what it returns, on its own tracker."""
    async def load(tracker):
        rows = await asyncio.to_thread(partial(catalog_rows, store, scope))
        for row in rows:
            for source, version in row['history'].items():
                tracker.observe(HistorySnapshot(scope.team_id, source, version, ()))
        return rows
    return load


# ------------------------------------------------------------------------------------------------ P52 existing-task reference

REFERENCE_TOOL = 'reference_existing_task'
REFERENCE_DESCRIPTION = ('使用者所指的是 state.task_candidates（或 list_tasks）已列出的「既有任務」時呼叫一次，task_ref 只放那一個 ref。'
                         '它只讀取：由後端核對權限與版本後回報該任務的名稱、負責人、狀態與截止時間，不新增、不修改任何任務。'
                         '拿不準是哪一個任務、名單不完整，或要改派／改期限／取消／重新開啟時不要用它。')
REFERENCE_SCHEMA = {'type': 'object', 'properties': {'task_ref': {'type': 'string'}}, 'required': ['task_ref'], 'additionalProperties': False}
REFERENCE_UNKNOWN_TEXT = ('我無法唯一確認你指的是哪一項既有任務（可能已變動、不在這個頻道的可查看範圍，或名單不完整），'
                          '所以沒有新增或修改任何任務。請告訴我是哪一項，或請我列出任務。')
REFERENCE_INSTRUCTIONS = """
既有任務的參照（P52；是否為同一件事全由你依語意判斷，含換句話說、翻譯、別名，後端只驗證 ref，不比對文字）：
- 用途一，指稱、查詢或追蹤「某個已存在的任務」（任何狀態，含已完成、已取消）：呼叫 reference_existing_task，task_ref 只放那一個 ref。它只回報後端核對過的事實，不新增、不修改，也不需要再呼叫其他工具。已結案的任務一樣查得到、可被指稱。
- 用途二，要「建立新工作」時，只拿 status 為 in_progress 或 blocked 的任務（不論是否逾期）判斷是不是重複；status 為 completed 或 cancelled 的任務已結案，不算重複，即使名稱相同（例如每週的週報）也直接用 assign_task（若有提供）建立新任務，不必也不要為它重新開啟舊任務。只有使用者明確要把那一項重新開啟時才用 update_task 的 reopen。
- 拿不準使用者指的是哪一個既有任務、可能是好幾個，或要找既有任務而 task_candidates.complete=false（名單不完整）：不要猜，請使用者指明，或先用 list_tasks 查。名單不完整本身不是不建立「明確全新工作」的理由，也不要因為名單裡有已結案的同名任務就不建立。
- 要改派、改期限、取消或重新開啟既有任務：用 update_task（同樣只用 ref）。
- 進行中的任務裡已有同一件事，但使用者明確要另一個、獨立的同名任務：用 assign_task（若有提供），並把 new_task 設為 true；否則同一件事不要重複建立。
- 不要把 ref 寫進回答；結果文字由後端產生，不得自行宣稱已建立或已修改。
"""


async def reference_task(store, base, ref):
    """P52 read-only target service: the backend text of ONE existing task named by a trusted ``ref``, or None when the ref
    names no unique, current, authorized task (the caller then asks; nothing is guessed). Shares ``_target`` with update_task
    (P45 pin or keyed listing ref, fresh live grant, task + version still the issued ones), then re-reads the facts in ONE
    snapshot (role, scope, version), re-takes the live grant over the task's sources and joins the verified history to this
    request's provenance. Never writes."""
    scope = base.execution
    if (base.private_audience is not None or scope is None or base.provenance is None or base.authorize_sources is None
            or scope.actor_kind != 'user'):
        raise StorageError('TOOL_NOT_AVAILABLE')
    base.require_capabilities()
    pin = await _target(base, store, ref)
    if pin is None:
        return None
    facts = await asyncio.to_thread(ops.reference_facts, store, scope, pin['root'], pin['version'])
    await _grant(base, set(facts['sources']) | set(scope.source_ids))
    handed = ProvenanceTracker(scope.team_id)
    for source, version in facts['history'].items():
        handed.observe(HistorySnapshot(scope.team_id, source, version, ()))
    try:
        base.provenance.include(handed.snapshot())      # the delivered receipt depends on exactly these verified sources
    except Exception:
        raise StorageError('HISTORY_CHANGED')
    _fresh_snapshot(base, scope)
    return await asyncio.to_thread(partial(_reference_text, store, scope, facts))


# ------------------------------------------------------------------------------------------------ P53 leader-reviewed change proposal

CHANGE_TOOL = 'propose_task_change'
CHANGE_DESCRIPTION = ('只在「無法確定要不要改」而需要現任組長複核時，提議變更一筆既有正式任務：可能要取消、改期限、改派或重新開啟，'
                      '但使用者並不是以組長身分直接下令。task_ref 只用 state 或 list_tasks 給的 ref（沒有就先列出並請使用者指明）；'
                      '參數與 update_task 相同，未使用的欄位填 null；改派時照抄原訊息中的 <@ID>，改期限／重開須給未來的 RFC 3339 時間。'
                      '這只會產生一則由後端撰寫的預覽，不會修改任務；是否生效由現任組長按預覽上的按鈕決定。'
                      '組長明確、直接下令的變更請改用 update_task；「標記完成」不是提議：使用者明確宣告任務已完成時用 update_task 的 complete，本工具沒有 complete；'
                      '否定、取消討論、假設或詢問不是變更提議，不要呼叫；'
                      '全新的工作也不要用本工具（用 assign_task 或 create_task_proposal，若有提供）。')
CHANGE_INSTRUCTIONS = """
既有任務的變更提議（P53；是否是提議、指哪一項任務、否定、人名與日期全由你依語意判斷，後端只驗證 ref 與格式化的值）：
- 提問者不是在直接下令，而是提議／建議／詢問可否取消、改期限、改派或重開某項「已列出的既有任務」：呼叫 propose_task_change（只用 ref；必須是本輪第一個也是唯一的工具）。後端只會產生預覽，任務在現任組長按下核准前完全不變，不得自行說已修改。
- 現任組長明確、直接的指示仍用 update_task（立即生效，不需再確認）。使用者明確宣告既有任務「已完成」（組長或該任務負責人）是 update_task 的 complete，不是提議，本工具不提供。
- 使用者是在否定、撤回、或只是討論（例如會議上說「不用做某事」、「這件事先不要」）而沒有要求你改某個既有任務：不要提議變更、不要建立新任務。
- 拿不準是哪一項任務，或名單不完整：先請使用者指明或用 list_tasks，不要猜。
"""
CHANGE_BIND_FAILED_TEXT = '沒有提出變更提案：無法建立可供組長核准的預覽，任務沒有任何修改。請稍後再試。'
CHANGE_REFUSED_TEXT = '沒有提出變更提案：這項任務目前無法依此變更（可能已變動、已結案、不是你可處理的任務，或內容不合規定）。任務沒有任何修改。'


async def propose_change(store, base, sink, args):
    """P53 trusted staging service: ONE sealed, expiring change proposal for the current leader (``task_change.stage_change``),
    -> the backend preview text. Targets the task exactly like ``update_task`` (``_target``: P45 pin or keyed listing ref, fresh
    live grant, version), proves the proposer's own captured command of THIS event, takes the live grant over the full lineage
    union and writes NO task change. A refusal that proves nothing was staged is a fixed text; other errors propagate typed."""
    scope = base.execution
    if (base.private_audience is not None or base.capture_message is None or scope is None or base.provenance is None
            or base.authorize_sources is None or scope.actor_kind != 'user'):
        raise StorageError('TOOL_NOT_AVAILABLE')
    base.require_capabilities()
    if args.action not in tc.ACTIONS:
        raise StorageError('TOOL_NOT_AVAILABLE')       # P55: 'complete' (and anything else) is a direct TOOL06 action, never proposable
    try:
        pin = await _target(base, store, args.task_ref)
        if pin is None:
            return None
        owner = _change_owner(args)
        state = await asyncio.to_thread(ops.task_state, store, scope, pin['root'])
        if state is None:
            raise StorageError('NOT_FOUND')
        source = await asyncio.to_thread(ops.event_source, store, scope)
        ref = await base.capture_evidence(source, ops.EVENT.fullmatch(scope.event_key).group(1), expected_author_id=scope.actor_id)
        observed = _fresh_snapshot(base, scope)
        union = set(state[3]) | set(observed.source_ids) | {ref.source_id}
        allowed = await _grant(base, union)
        snap = _fresh_snapshot(base, scope)
        if not set(snap.source_ids) <= union or ref.id not in snap.captured_ids:
            raise StorageError('HISTORY_CHANGED')
        if {s: v for s, v in snap.source_versions} != {s: v for s, v in observed.source_versions}:
            raise StorageError('HISTORY_CHANGED')
        record = await asyncio.to_thread(partial(tc.stage_change, store, scope, task_id=pin['root'], expected_version=pin['version'],
                                                 action=args.action, evidence_id=ref.id, provenance=snap, allowed_source_ids=allowed,
                                                 owner_user_id=owner, due_at=args.due_at))
    except StorageError as exc:
        if str(exc.error_code) in ('VERSION_CONFLICT', 'NOT_FOUND', 'INVALID_ARGUMENT', 'INVALID_EVIDENCE'):
            return CHANGE_REFUSED_TEXT
        raise
    text = tc.preview_text(record)
    if sink is not None:
        sink.change, sink.change_text = record['proposal_id'], text
    return text


def _reference_text(store, scope, facts):
    """Backend-authored traditional Chinese receipt from the verified facts only (no ids, no refs; P51 local due date)."""
    title, owner, status = _inert(facts['title']), str(facts['owner'] or ''), facts['status']
    who = f'<@{owner}>' if owner.isdecimal() else '（未指定）'
    when = clock_for(store, scope).format(facts['due_at'])
    text = f'這是已經存在的任務，沒有新增或修改：「{title}」\n負責人：{who}；狀態：{STATUS_TEXT.get(status, status)}；截止時間：{when}。'
    if status == 'cancelled':
        text += '\n這項任務已取消，沒有重新開啟。若要重新開啟，請告訴我新的截止時間。'
    elif status == 'completed':
        text += '\n這項任務已完成。'
    return text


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
        # only the task tools drop their per-version ref; any other tool of a merged context keeps its exact arguments
        return inner(scope, slot, tool_name, _semantic_arguments(arguments) if tool_name in TOOL_POLICY else arguments)
    return bind


def _merged_resolver(task_resolver, inner):
    """ONE write plan, two owners: a task tool resolves its own per-call plan, every other tool keeps the plan the context
    already carries (the implicit leader-DM settings draft plan)."""
    def resolve(scope, plan, tool_name, arguments, step_key=None):
        if tool_name in TOOL_POLICY:
            return task_resolver(scope, plan, tool_name, arguments, step_key)
        return inner(scope, plan, tool_name, arguments, step_key)
    return resolve


def _implicit_settings_plan(context):
    """The ONLY pre-existing plan a task binding may coexist with: the saved draft plan of ordinary leader DM chat."""
    plan, scope = context.plan, context.execution
    return (isinstance(plan, ToolPlan) and scope is not None and context.resolve_operation is not None
            and plan.workflow == IMPLICIT_DM_WORKFLOW and {c.tool_name for c in plan.calls} == {'draft_team_settings'}
            and plan.scope_digest == digest(scope.binding()) and plan.id == _plan_id(scope, plan.workflow))


def _observed(service, handler, sink, gate):
    """Wrap a backend service handler: the optional pre-write deadline gate, then report the typed result to the request-local
    ``TaskBinder`` (issued refs/cursors, progress previews, receipts). The result itself is never altered."""
    async def wrapped(invocation, payload):
        if gate is not None and service == 'task_update_write':
            gate()
        result = await handler(invocation, payload)
        if sink is not None:
            sink.note(service, payload, result)
        return result
    return wrapped


def bind_task_services(store, context, *, registry, installed, owner_checker=None, merge_plan=False, sink=None, write_gate=None,
                       only=None, list_factory=None):
    """Return ``context`` with the installed tools offered, or the SAME context when anything required is missing.
    ``owner_checker(owner_id, source_ids) -> SourceAccessResult`` is the live check for a NEW owner (None = unknown/paused).
    ``merge_plan`` (trusted ingress only) lets the binding share the context with the implicit settings draft plan.
    ``only`` (trusted ingress) narrows the offered names; ``list_factory(base, sink)`` replaces the TOOL10 service body (P47 lazy DM)."""
    scope = context.execution
    plan_ok = context.plan is None or (merge_plan and _implicit_settings_plan(context))
    if (not installed or scope is None or scope.actor_kind != 'user' or not plan_ok or context.provenance is None
            or context.planned_step is not None or context.operation is not None
            or context.authorize_sources is None or context.check_execution is None or context.bind_operation is None
            or context.observe_resources is None or context.mode not in ('direct', 'ptc') or registry is None):
        return context
    offered = {n for n in installed if (n not in DM_ONLY or context.private_audience is not None)
               and (n != 'update_task' or (context.private_audience is None and context.capture_message is not None))
               and context.mode in TOOL_POLICY[n][2] and (only is None or n in only)}
    if not offered:
        return context
    # The services read the request's capabilities (pins, audience, live grant) from THIS context, so the pins and the loader
    # must already be attached to it: ``_task_state`` clears/binds the very same collector object the services resolve from.
    base = replace(context, load_task_candidates=context.load_task_candidates or candidate_loader(store, scope),
                   task_candidate_pins=context.task_candidate_pins or CandidatePins())
    makers = {'task_update_write': (lambda: _update_service(store, base, owner_checker, sink), 'write', False),
              'task_progress_write': (lambda: _progress_write_service(store, base), 'write', True),
              'task_progress_read': (lambda: _progress_read_service(store, base), 'read', False),
              'task_list_read': (lambda: list_factory(base, sink) if list_factory else _list_service(store, base, sink), 'read', False)}
    services = {}
    for name in offered:
        for service, _ in TOOL_POLICY[name][3]:
            maker, effect, private = makers[service]
            services[service] = Service(TASK_SERVICE_VERSION, effect, _observed(service, maker(), sink, write_gate),
                                        resource_results=private, private_control=private)
    plan, resolver = context.plan, context.resolve_operation
    if any(TOOL_POLICY[n][1] == 'write' for n in offered):
        task_resolver = operation_resolver(store)
        if plan is None:
            plan, resolver = ToolPlan('task-tool-operations', 'task_tool_v1', (), digest(scope.binding())), task_resolver
        else:
            resolver = _merged_resolver(task_resolver, context.resolve_operation)
    return replace(base, registry=registry, allowed_tools=context.allowed_tools | offered,
                   services={**context.services, **services}, plan=plan, resolve_operation=resolver,
                   bind_operation=_operation_binder(context.bind_operation))


@dataclass(frozen=True)
class TaskCapabilities:
    context: ToolContext
    installed: frozenset


def task_capabilities(store, context, *, enabled=False, package=PACKAGE, owner_checker=None, merge_plan=False, sink=None,
                      write_gate=None, only=None, list_factory=None):
    """The reviewed, opt-in central entry point. ``enabled`` must be literally True (default: no capability, the context is
    returned untouched). Returns the request context with this package's services bound and EXACTLY the supported tool names
    (a subset of ``TOOL_POLICY``) that are offered in it; a package that is missing, invalid or not allowed for this context
    yields an empty set. Live ingress reaches it only through ``TaskBinder`` (``ToolContext.task_binder``). The task registry is
    built over the context's OWN registry, so the settings tools and P44 read modules it already carries stay offered."""
    if enabled is not True:
        return TaskCapabilities(context, frozenset())
    registry, installed = task_tool_registry(package, base=context.registry or DEFAULT_REGISTRY)
    bound = bind_task_services(store, context, registry=registry, installed=installed, owner_checker=owner_checker,
                               merge_plan=merge_plan, sink=sink, write_gate=write_gate, only=only, list_factory=list_factory)
    # only names this call newly made available: a tool the context already allowed before binding is not "installed" by us
    offered = (frozenset(n for n in installed if n in bound.allowed_tools and n not in context.allowed_tools)
               if bound is not context else frozenset())
    return TaskCapabilities(bound, offered)


# ------------------------------------------------------------------------------------------------ live ingress hook

HANDOFF_TOOL = 'task_list_handoff_v1'      # operation_requests row (existing table): the previous list page of ONE actor
HANDOFF_TTL = timedelta(minutes=30)
HANDOFF_REFS = 8                           # refs carried to the next turn; the cursor then continues right AFTER the last carried one
BOUND_FLAGS = ('task_command', 'settings_reply', 'settings_questions')   # requester flags of an already bound write workflow
EXISTING_TASK_TOOLS = frozenset(TOOL_POLICY)    # P0-A: every registry tool that lists / reads / changes an EXISTING task
REPLY_BOUND_GUIDE = ('\n本則訊息是用 Discord 回覆（Reply）一則已由後端驗證的任務提案預覽，後端已綁定那一則提案：只能處理那一則提案'
                     '（補欄位、確認或駁回一律用 manage_proposals；只補主責或期限就是補那則提案）。本次不提供既有任務與其他提案的查詢或異動；'
                     '使用者若要處理其他提案或既有任務，請他另外發一則新訊息說明，不要猜是哪一項，也不要宣稱已處理。\n')
STATUS_TEXT = {'in_progress': '進行中', 'blocked': '受阻', 'completed': '已完成', 'cancelled': '已取消'}
PREVIEW_TEXT = '請核對進度草稿，再按「確認此版本」。'      # internal fallback only; a new single preview is itself the reply
PREVIEW_UNSENT_TEXT = '進度草稿已建立但預覽尚未送出，尚未分享。請稍後傳「待確認」查看並確認指定版本。'


TASK_TOOL_GUIDE = """
任務工具使用原則（只用本次 Available Tools 實際提供者；其餘不存在）：
- list_tasks：列出任務（my_tasks＝我的；team_tasks 只有現任組長，是全隊清單）。沒有「指派者」篩選：組長要「我指派的任務」時查 team_tasks，不可宣稱已依指派者篩選。清單文字由後端依查詢結果產生並交付，不要自己重寫逐筆內容，有 next_cursor 就不是全部。要找或指稱既有任務時用它，或用 state 的 task_candidates／previous_list 的 ref；它只是清單，不是異動。
  篩選一律由你依使用者的意思填欄位（後端不解讀原話），沒用到的填 null：statuses＝要列的狀態陣列（不可為空），null＝預設只列進行中與受阻（in_progress、blocked）；使用者要「已完成」「已取消」「歷史」「全部狀態」或要重新開啟已結案的任務時，必須明確把 completed／cancelled 放進 statuses；status 是舊欄位，請填 null。due_after（含）與 due_before（不含）是含時區的 RFC 3339，相對日期只依下方後端可信時間換算；overdue：true＝進行中或受阻且已逾期，false＝進行中或受阻且尚未逾期（兩者都只看未結案任務，不要與 completed／cancelled 並用），null＝不篩；sort_by：due_asc（預設，最早到期在前）或 due_desc。owner_ref 只能填頂層 member_context 有的 ref（u1…），沒有該成員的 ref 就不要猜、不要填別人，請使用者在訊息中提及（@）該成員後再問，不可宣稱已依負責人篩選。這些篩選只會縮小你本來就能看到的任務，不會多看到別人的任務。翻頁時所有篩選照舊（含 limit），cursor 原樣填入；previous_list.owner_scoped 為 true（上一頁有依負責人篩選）時 owner_ref 填 null，後端會沿用同一位負責人，不要自己找或填成員代號；改變任何條件（含換人）就把 cursor 設為 null，換人時填新的 owner_ref。
- 「我要做什麼／我的待辦」：用 list_tasks（list_scope=my_tasks，組長明確要全隊才用 team_tasks），只列本人的正式任務，不要把 state 裡別人的任務當成本人的工作；待確認的提案或審核另外分開說明。
- 「大概／預計 17 點可以完成」可能只是預估完成時間，也可能是要改期限：預估完成時間不改期限（頻道沒有寫入它的工具；主責只能在私訊用 task_progress_report 的 estimated_completion_at 回報）。連是否要改期限都不確定時，參考 state 或 list_tasks 已知的主責、期限與狀態，只用文字窄問一句（例如「要把期限改成 17:00，還是只是預計 17:00 完成？」），不呼叫任何寫入工具，也不宣稱已記錄。
- update_task：只在伺服器頻道，異動「既有」任務。改派、改期限、取消、重新開啟只有現任組長可用；action=complete（標記完成）現任組長可用於任何已授權任務，任務目前的負責人只能用於自己的任務。task_ref 只用 state 或 list_tasks 給的 ref；同一輪不能先讀再寫，需要先列出就先列出，請使用者在下一則指明要改哪一個。它不能建立新任務；建立新任務只能用 assign_task 或 create_task_proposal（若本次有提供）。
- 標記完成（action=complete）：task_ref 必須是後端提供、你選定的可信 ref；只有 new_owner_mention 與 due_at 填 null。適用兩種情況：使用者在這則訊息中明確直接宣告某項「已列出的既有任務」已經完成（例如「@bot 目前影片已完成」），或明確、無歧義地要求把該既有任務標記為完成（例如「請把影片拍攝標記為完成」），且依語意只對應到唯一一筆時呼叫，不必再要求確認。要求某人「之後去做」該工作不是完成，不要呼叫。提問（「做完了嗎？」）、否定或尚未完成、轉述或引用他人的話、假設、預計之後才完成、只是回報部分進度、或指稱不明（可能是好幾筆、或不在清單內）時不要呼叫：先請使用者指明，或照一般問答回答。只能完成進行中或受阻的任務（已逾期仍可）；已結案的不能再完成。它不是進度回報，不會產生進度或代替負責人回覆；結果與結案者由後端回條說明，不要自己宣稱。
- 查詢、指稱既有任務時，已完成與已取消的任務也在範圍內（可指稱、可明確重新開啟），但 list_tasks 預設不列它們：要列出或找已結案的任務時，statuses 必須明確包含 completed／cancelled。判斷「新工作是否重複」時只比對進行中或受阻（in_progress／blocked）的任務，已結案的同名任務不算重複（例如每週重複的工作）。
- record_task_progress：只有任務負責人、只在私訊，只建立預覽草稿；使用者按確認前不會分享，不要說已分享。get_task_progress：只在私訊，只有現任組長，或該任務主責本人（只限自己的任務），讀最新已確認進度；不能讀未確認的草稿。
- 日期時間：相對說法（明天、下週五）只依下方後端可信時間換算，傳含時區的 RFC 3339；時區未確認或指稱不唯一時先問，不要猜。
- 不要把 ref、cursor 或內部代號寫進回答；是否完成只依工具結果與後端文字。
"""

INQUIRY_OPEN_GUIDE = """
提示（只表示可用，不含數量、名稱或內容）：目前可能有等待本人回覆的進度詢問。
- 使用者若是在回應該詢問、只表示收到、只有部分資訊或狀態不明確：呼叫 acknowledge_inquiry；是否真的對應、有沒有權限、有多筆時如何處理都由後端判斷並直接回覆，不要猜。
- 使用者是在回應該詢問、只給進度內容而沒有說任務名稱：task_progress_report 的 title_query 與 ordinal 可都填 null，由後端對應到唯一一筆有權限的詢問。
- 閒聊或與詢問無關的訊息不要呼叫這兩個工具。
"""

INQUIRY_REPLY_GUIDE = """
本則訊息是用 Discord 回覆（Reply）一則已送達的提醒／進度詢問；後端已綁定該則詢問，你不需要也不能指定任務。
- 只表示收到、或只有部分資訊、或狀態不明確、沒有完整進度內容：呼叫 acknowledge_inquiry（reply_kind 依語意選一）。
- 有實際進度內容（例如只說「80%了」）：呼叫 task_progress_report，title_query 與 ordinal 都填 null，shared_text 只填願意分享的內容；不需要任務名稱。
- 與該提醒無關的話題不要呼叫這兩個工具。
"""

LAZY_TASK_GUIDE = """
任務清單與進度（本次私訊沒有選頻道，只提供 list_tasks、task_progress_lookup、task_progress_report、acknowledge_inquiry；其餘任務工具不存在）：
- acknowledge_inquiry：使用者在回應系統發出的進度詢問／提醒，但只表示收到、只有部分資訊或狀態不明確、沒有完整進度內容時呼叫；不要填任何 id。後端會判斷是哪一筆詢問與權限，並自己回覆；與詢問無關的閒聊不要呼叫。只有下方明確提示「有等待回覆的進度詢問」或使用者是用 Discord 回覆提醒時，才可能有可記錄的詢問。
- 使用者要看任務清單時才呼叫 list_tasks；打招呼、閒聊或不是在查任務時不要呼叫任何工具。來源與權限由後端判斷，你不能也不需要指定頻道。
- 一般成員、或組長看自己的：list_scope 填 null 或 my_tasks。組長要全隊（例如「列出我指派的所有任務」）：用 team_tasks；list_tasks 沒有「指派者」篩選，不可宣稱已依指派者篩選。成員不可查 team_tasks。
- 清單文字由後端依查詢結果產生並交付，不要自己重寫逐筆內容；有 next_cursor 就不是全部，不可說「全部」。不要把 ref、cursor 或內部代號寫進回答。
- 篩選由你依使用者的意思填欄位（後端不解讀原話），沒用到的填 null：statuses（不可為空；null＝預設只列進行中與受阻，要已完成／已取消／歷史才明確放進去；status 是舊欄位，填 null）、due_after（含）、due_before（不含）、overdue（true＝未結案且已逾期，false＝未結案且尚未逾期，不要與已結案狀態並用）、sort_by（due_asc 預設／due_desc）。這個入口沒有成員名單：owner_ref 一律填 null，使用者要依負責人篩選時請他到頻道中提及該成員再問，不可宣稱已依負責人篩選。翻頁時照舊填同樣的篩選與 cursor。
- task_progress_lookup（現任組長可查全隊任務；任務主責只能查自己的任務）：查某一筆任務最新已確認的共享進度。task_progress_report（只有該任務主責，組長也可回報自己主責的任務，含完成）：為某一筆任務建立進度預覽草稿。
- 兩者都用 title_query 或 ordinal 指出任務，二選一、另一個填 null：title_query 填使用者說的任務名稱（或名稱中的一段字），原樣填入、不要加描述；ordinal 只在使用者以位置指稱「上一則已送達的清單或選項」中的第幾筆時填該序號。
  不要填任何 id、ref、頻道。使用者沒有明確指到哪一筆時先問，不要猜。是否有權、同名多筆、序號是否仍有效都由後端判斷；同名多筆時後端會直接回覆編號選項，不要改寫它。
- task_progress_report 只在使用者明確要回報進度時呼叫；shared_text 只填使用者願意分享的內容（排除私人內容）；確認後這筆進度屬於這項任務，現任及之後接任的組長都可以查詢，不是只給當下的某一個人。它只建立預覽，使用者按下確認按鈕前不會分享，不要說已回報或已分享。同一輪已呼叫其他工具後不可再回報。
- 回答進度時狀態一律用結果中的中文標籤（進行中、受阻、已完成…），不要寫 in_progress 等代碼。
- 說出截止、預估完成或確認時間時，原樣引用結果中的 due_at_display／estimated_completion_at_display／confirmed_at_display，不要自行換算 due_at 等原始時間。
- 這個入口不能改任務或讀頻道歷史；被要求時請使用者在私訊中明確提及一個 #頻道。
"""


def _parse_time(text):
    return datetime.fromisoformat(text.replace('Z', '+00:00'))


def _inert(text):
    """A stored title/name as one inert line: whitespace collapsed, bounded, markdown escaped, every mention form broken."""
    text = ' '.join(str(text or '').split())[:200]
    for ch in '\\*_~`|':
        text = text.replace(ch, '\\' + ch)
    return text.replace('@', '@​').replace('<', '<​')


def _local_instant(store, scope, instant):
    """'YYYY-MM-DD HH:MM:SS+08:00（Asia/Taipei）' in the team's confirmed zone; UTC (said so) when no zone is confirmed."""
    from zoneinfo import ZoneInfo
    from datetime import timezone as _tz
    from team_storage.task_resolution import SettingsProof, event_instant, parse_instant, read_settings_proof
    try:
        moment = parse_instant(instant)
    except Exception:
        return None
    try:
        with store.connection() as c:
            proof = read_settings_proof(c, store, scope.team_id, event_instant(scope.event_key), now=parse_instant(store.now()))
        if not isinstance(proof, SettingsProof):
            raise ValueError('zone')
        return moment.astimezone(ZoneInfo(proof.timezone)).isoformat(sep=' ', timespec='seconds') + '（' + proof.timezone + '）'
    except Exception:
        return moment.astimezone(_tz.utc).isoformat(sep=' ', timespec='seconds') + '（UTC）'


def _page_query(body):
    """The ``ListQuery`` a saved page was produced with, or None: a body of an older filter shape (no ``v``/``statuses``) or a
    malformed one is OBSOLETE and is never reinterpreted (fail closed: the page is simply not handed over)."""
    statuses = body.get('statuses')
    if (body.get('v') != ops.QUERY_VERSION or not isinstance(statuses, list) or not statuses
            or any(s not in ops.STATUSES for s in statuses) or body.get('sort') not in ops.SORTS
            or body.get('list_scope') not in ('my_tasks', 'team_tasks')):
        return None
    return ops.ListQuery(body['list_scope'], tuple(statuses), body.get('owner'), body.get('due_after'), body.get('due_before'),
                         body.get('overdue'), body['sort'])


class TaskBinder:
    """Request-local trusted ingress object (``ToolContext.task_binder``; never a model tool and never a router).

    * ``__call__(context, requester)`` is the ONE central opt-in: it offers TOOL06/07/08/10 to an UNBOUND request only (no
      task_command / settings reply, no foreign plan, an explicit source scope). The model then decides everything by itself.
    * it remembers what the backend issued in THIS request (refs, cursors) so the final reply can be scrubbed, the progress
      preview ids, the typed write result (backend receipt text) and the last listed page (bounded handoff to the next turn)."""

    def __init__(self, store, *, owner_checker=None, write_gate=None, package=PACKAGE, surface=None, explicit_sources=None, lazy=None,
                 inquiry_reply=None):
        """``surface`` = ('channel', channel_id) or ('dm', dm_channel_id): the conversation surface a handed-over page belongs
        to (None = no handoff at all). ``explicit_sources`` (DM only) are the sources the user selected with a #channel mention:
        the task tools are offered only when the scope is EXACTLY those (settings lineage never widens a DM).
        ``lazy`` (P47, DM ingress only) = ``bounded sources -> live checker``: a DM WITHOUT any source then gets list_tasks
        only, through ``task_dm_lookup`` (discovery and live checks happen inside the tool call, never before it)."""
        self.store, self.owner_checker, self.write_gate, self.package = store, owner_checker, write_gate, package
        self.surface = surface
        self.explicit_sources = None if explicit_sources is None else tuple(sorted(set(explicit_sources)))
        self.lazy = lazy
        self.inquiry_reply = inquiry_reply   # P21: {'inquiry_id','task_id','delivery_id'} of a Discord Reply to a reminder this bot sent (verified ids only)
        self.unbound = None           # the context as it was BEFORE binding (P41 lane / bound workflows keep using it)
        self.offered = frozenset()
        self.previews = []             # pending ids the owner progress preview created in this request (storage-issued)
        self.issued = set()
        self.page = None
        self.last_write = None
        self.write_in_flight = False   # a TOOL06 transaction was started and not known to have rolled back
        self.staged = None             # rows (+owner/channels) of the list page the service just produced
        self.staged_query = None       # the ONE normalized ``ops.ListQuery`` that page was produced with
        self.owner_pins = {}           # (exact scope key, sealed cursor) -> trusted owner id of a verified previous owner-scoped page
        self.listing = None           # the last list page of this request, for the backend-rendered reply
        self.list_calls = 0
        self.cross = False             # the page came from the cross-channel lookup: channel mentions are shown
        self.observed = set()          # sources the cross-channel lookup actually observed (verified live, shown rows only)
        self.lazy_on = False           # P0-5/6: the lazy source-free DM lookup is active in THIS request
        self.rendered = False          # the backend rendered this turn's list page (its ordinals are what the user saw)
        self.preview_scope = {}        # pending id -> the task's sources (the preview is queued on exactly those)
        self.change = None             # P53: proposal id this request staged (sealed to its reply delivery by ``change_binder``)
        self.change_text = None        # P53: the exact preview text of that proposal (only that reply may be bound)
        self.change_refused = False    # P53: the preview binding was refused (the reply rolled back)
        self.fetch_member = None       # P61: the request's fresh REST member read (set by the channel ingress; None = no proposal tools)
        self.proposal_inflight = False     # P61: a proposal action transaction was started and is not known to have rolled back
        self.proposal_committed = False    # P61: a proposal action of this request committed (sticky: later failures never undo that)
        self.reply_bound = None            # P0-A: {'proposal_id','version'} the VERIFIED, authorized proposal preview this Reply is bound to
                                           # (set only by the channel ingress gate, never by the model): the request then touches that
                                           # proposal only - no existing task, no task listing, no other proposal

    def proposal_handlers(self, context):
        """P61 (trusted ingress, never a registry tool): ``(list, manage)`` async handlers of the native proposal tools, or None.
        Offered only on an unbound PUBLIC channel request that has the P60 work context and pins, the command capture, the sealed P15
        resolver and the fresh member read; never in a DM, PTC or a bound workflow. Both read the SAME request-scoped catalog."""
        scope = context.execution
        if (not self.offered or self.surface is None or self.surface[0] != 'channel' or self.fetch_member is None or scope is None
                or context.load_work_context is None):
            return None
        from . import proposal_tools
        if not proposal_tools._available(context):
            return None
        return (partial(proposal_tools.list_proposals, self.store, context),
                partial(proposal_tools.manage_proposals, self.store, context, self))

    def may_have_written(self):
        """True when a task CHANGE of this request is committed or may still commit: the reply path must then never offer a
        retry. A refusal before the transaction, or a typed rollback, does not count."""
        return (self.write_in_flight or self.proposal_inflight or self.proposal_committed
                or (self.last_write is not None and self.last_write[0] == 'update'))

    # ---- binding
    def __call__(self, context, requester=None):
        asked = requester or {}
        scope = context.execution
        self.unbound = context
        if (self.lazy is not None and scope is not None and not scope.source_ids and not self.explicit_sources
                and context.mode == 'direct' and context.private_audience is not None and not any(asked.get(k) for k in BOUND_FLAGS)
                and (context.plan is None or _implicit_settings_plan(context))):
            # P47: a source-free DM (the ordinary leader DM's implicit settings plan may coexist; a bound settings decision or
            # settings lineage never gets here) offers ONLY list_tasks, served by the lazy lookup. No I/O happens here.
            from .task_dm_lookup import lazy_context
            return lazy_context(self, context)
        if (scope is None or not scope.source_ids or any(asked.get(k) for k in BOUND_FLAGS)
                or (self.explicit_sources is not None and tuple(scope.source_ids) != self.explicit_sources)
                or (context.plan is not None and not _implicit_settings_plan(context))):
            return context          # bound workflow (P46 trusted assignment fast path included): no registry load, no change
        caps = task_capabilities(self.store, context, enabled=True, package=self.package, owner_checker=self.owner_checker,
                                 merge_plan=True, sink=self, write_gate=self.write_gate)
        self.offered = caps.installed
        if self.reply_bound is not None:
            # P0-A: a Reply to a verified proposal preview: the existing-task tools are not offered at all (so a bare date can never
            # become a reschedule of the actor's own, unrelated task); the proposal tools stay and are restricted to the bound proposal.
            return replace(caps.context, allowed_tools=caps.context.allowed_tools - EXISTING_TASK_TOOLS)
        return caps.context

    # ---- what the services report (typed results only)
    def note(self, service, payload, result):
        if result.status == 'error':
            return
        data = result.data
        if service == 'task_list_read':
            self.list_calls += 1
            staged, self.staged = self.staged, None
            query, self.staged_query = self.staged_query, None
            same = staged is not None and query is not None and [r['task_id'] for r in staged] == [i['task_id'] for i in data.get('items', ())]
            self.listing = ({'rows': staged, 'first': payload.get('cursor') is None, 'more': bool(data.get('next_cursor')),
                             'query': query, 'cross': self.cross} if same else None)
            refs = [item['ref'] for item in data.get('items', ())]
            cursor = data.get('next_cursor')
            self.issued.update(refs)
            if cursor:
                self.issued.add(cursor)
            # ordinals are positions in THIS page (1-based) and never change
            # the lazy DM also keeps the task id of every position (server-side handoff only): its ordinals resolve against the
            # page the user was SHOWN, re-verified (ref = actor+team+task+version HMAC) when used
            self.page = ({'list_scope': query.list_scope, 'statuses': list(query.statuses or ()), 'owner': query.owner,
                          'due_after': query.due_after, 'due_before': query.due_before, 'overdue': query.overdue, 'sort': query.sort,
                          'limit': payload.get('limit'),
                          'items': [{'n': n, 'ref': i['ref'], **({'task': i['task_id']} if self.lazy_on else {})}
                                    for n, i in enumerate(data.get('items', ()), 1)], 'cursor': cursor} if query is not None else None)
        elif service == 'task_progress_write' and result.status == 'awaiting_confirmation' and result.resource_ids:
            if result.resource_ids[0] not in self.previews:
                self.previews.append(result.resource_ids[0])
            self.last_write = ('progress_preview', data, None)
        elif service == 'task_update_write' and result.status == 'completed' and result.resource_ids:
            self.last_write = ('update', data, result.resource_ids[0])

    def stage_list(self, rows, query=None):
        """Called by the TOOL10 service with the rows it is about to return (owner/channels of the verified snapshot) and the
        normalized query they were produced with."""
        self.staged, self.staged_query = rows, query

    def list_reply(self, used_tools):
        """P47: the plain list text, authored by the backend from the verified rows (None = keep the model's composition).
        Only when list_tasks was the sole tool of the turn and ran exactly once; refs/cursors/ids are never part of it."""
        if self.listing is None or self.list_calls != 1 or tuple(used_tools) != ('list_tasks',) or self.unbound is None:
            return None
        try:
            from .task_list_render import render_list
            text = render_list(self.store, self.unbound.execution, self.listing)
            self.rendered = bool(text)         # these exact ordinals are what the user will be shown
            return text
        except Exception:
            logging.warning('[task-services] list rendering failed')
            return None

    def receipt(self, result):
        """Backend-authored text for the ONE typed write result of this request (None = use the generic terminal text)."""
        if self.last_write is None:
            return None
        kind, data, task_id = self.last_write
        if kind == 'progress_preview' and result.status == 'awaiting_confirmation':
            return PREVIEW_TEXT
        if kind == 'update' and result.status == 'completed':
            return self._update_receipt(data, task_id)
        return None

    def _update_receipt(self, data, task_id):
        """Traditional Chinese receipt of a COMMITTED TOOL06 change, read back from the stored task (title, assignee, local
        deadline in the confirmed team zone, localized status, paused notice). Falls back to the plain facts, never invents."""
        action = data.get('action')
        plain = {'reassign': '已改派任務。', 'change_deadline': '已調整任務截止時間。', 'cancel': '已取消任務。',
                 'reopen': '已重新開啟任務。', 'complete': '已將任務標記為完成。'}.get(action, '已更新任務。')
        scope = self.unbound.execution if self.unbound is not None else None
        try:
            with self.store.connection() as c:
                task = c.execute('SELECT title,owner_user_id,status,due_at,activation_state,version,completed_at FROM tasks '
                                 'WHERE id=? AND team_id=?', (task_id, scope.team_id)).fetchone()
                sources = set(self.store.source_ids(c, task_id, scope.team_id)) if task else set()
                change = c.execute('SELECT actor_id,reason FROM task_changes WHERE task_id=? AND team_id=? AND new_version=?',
                                   (task_id, scope.team_id, data.get('version'))).fetchone() if task and action == 'complete' else None
            # enrich ONLY the row this very result produced: same version, and every source inside the request's authorized scope
            if (not task or task['version'] != data.get('version') or not sources or not sources <= set(scope.source_ids)):
                return plain
            title, owner = _inert(task['title']), str(task['owner_user_id'] or '')
            who = f'<@{owner}>' if owner.isdecimal() else '（未指定）'
            when = clock_for(self.store, scope).format(task['due_at'])      # P51 display: '2026/12/19 17:00' (labelled UTC fallback)
            state = STATUS_TEXT.get(task['status'], task['status'])
            head = {'reassign': f'已將任務「{title}」改派給 {who}。', 'change_deadline': f'已將任務「{title}」的截止時間改為 {when}。',
                    'cancel': f'已取消任務「{title}」。', 'reopen': f'已重新開啟任務「{title}」。',
                    'complete': f'已將任務「{title}」標記為完成。'}.get(action, f'已更新任務「{title}」。')
            text = f'{head}\n負責人：{who}；狀態：{state}；截止時間：{when}。'
            if action == 'complete':
                # the closer is the verified actor of THIS very change (stored by storage), never the model's claim or the owner by default
                role = {'tool_update:complete:leader': '組長', 'tool_update:complete:owner': '負責人'}.get(change['reason'] if change else None)
                if (not role or task['status'] != 'completed' or not task['completed_at'] or change['actor_id'] != scope.actor_id
                        or not str(change['actor_id']).isdecimal()):
                    return plain
                done = clock_for(self.store, scope).format(task['completed_at'])
                return text + f'\n結案者：<@{change["actor_id"]}>（{role}）；完成時間：{done}。'
            if task['activation_state'] != 'active':
                text += '\n這項任務目前暫停：需要組長確認後才會恢復，暫時不會通知負責人或發出提醒。'
            return text
        except Exception:
            return plain

    def guidance(self):
        """Prompt text for a request that really got task tools: tool semantics plus the backend's trusted time (event time in
        the team's confirmed zone). Empty for every request without task tools, so other prompts stay exactly as they were."""
        if not self.offered or self.unbound is None or self.unbound.execution is None:
            return ''
        scope = self.unbound.execution
        try:
            from team_storage.task_resolution import event_instant
            local = _local_instant(self.store, scope, event_instant(scope.event_key).isoformat())
        except Exception:
            local = None
        if local is None:
            note = '\n後端可信時間：目前無法取得；涉及日期時間時請先問使用者。\n'
        elif '（UTC）' in local:
            note = f'\n後端可信時間：{local}；團隊尚未確認時區，涉及日期時間時請先問使用者的時區，不要猜。\n'
        else:
            note = f'\n後端可信時間：{local}。\n'
        if self.lazy is not None and not scope.source_ids:      # P47: source-free DM, list_tasks only
            held = self.continuation(scope)
            more = ('\n上一頁清單（已送達本人、尚未過期）可續查：同樣篩選 ' + json.dumps(held['filters'], ensure_ascii=False)
                    + f'，使用者要「下一頁／繼續」時 cursor 填 "{held["handle"]}"；其他情況 cursor 設為 null。\n') if held else ''
            return LAZY_TASK_GUIDE + self._inquiry_hint(scope) + note + more + self._offer_hint(scope)
        return TASK_TOOL_GUIDE + note + (REPLY_BOUND_GUIDE if self.reply_bound is not None else '')

    def scrub(self, text, pins=None, *more):
        """Exact-token removal of every ref/cursor the backend issued for this request: they are internal codes and never
        belong in a Discord message (no language parsing, only the known tokens). ``more``: further pin holders (P60 work items)."""
        tokens = set(self.issued) | set(pins.refs() if pins is not None else ())
        for extra in more:
            tokens |= set(extra.refs() if extra is not None else ())
        for token in sorted(tokens, key=len, reverse=True):
            if token and token in text:
                text = text.replace(token, '')
        return text

    # ---- bounded handoff of the previous list page (existing operation ledger table, no new schema)
    def session_id(self, scope):
        """The conversation session this surface's replies are stored in (None = no handoff for this binder)."""
        if self.surface is None:
            return None
        kind, where = self.surface
        if kind == 'channel':
            return identity(scope.team_id, 'conversation', scope.actor_id, str(where), 'channel')
        if kind == 'dm':
            return _dm_session(scope, str(where))
        return None

    def persist(self, scope, delivery_id):
        """Save THIS turn's list page, called only AFTER the reply was prepared (``delivery_id`` is the real stored delivery of
        that reply). The page is usable later only if that delivery is actually sent and still valid (see ``previous``). A new
        EMPTY page is saved too, so it replaces (invalidates) the older one. Best effort: the answer is never affected."""
        page, session = self.page, self.session_id(scope)
        if page is None or session is None or not isinstance(delivery_id, str) or not delivery_id:
            return
        # EVERY listed row was already shown to the user: only the refs injected next turn are capped, the original next_cursor
        # (possibly None) is kept as is, so the next page never repeats or skips a row
        lazy = self.lazy_on and not scope.source_ids       # the source-free DM keeps EVERY position (ordinals), not just 8 refs
        kept = page['items'] if lazy else page['items'][:HANDOFF_REFS]
        cursor = page['cursor']
        try:
            with self.store.connection(write=True) as c:
                reply = c.execute("SELECT m.conversation_id,a.content_digest FROM conversation_messages m JOIN artifacts a "
                                  "ON a.id=m.artifact_id AND a.team_id=m.team_id WHERE m.delivery_id=? AND m.team_id=? AND m.role='assistant'",
                                  (delivery_id, scope.team_id)).fetchone()
                if not reply or reply['conversation_id'] != session:
                    return                      # not a reply of THIS surface/session: never saved
                body = {'v': ops.QUERY_VERSION, 'delivery_id': delivery_id, 'session': session, 'answer_digest': reply['content_digest'],
                        'sources': list(scope.source_ids), 'list_scope': page['list_scope'], 'statuses': page.get('statuses'),
                        'owner': page.get('owner'), 'due_after': page.get('due_after'), 'due_before': page.get('due_before'),
                        'overdue': page.get('overdue'), 'sort': page.get('sort'), 'limit': page['limit'],
                        'listed': len(page['items']), 'items': kept, 'cursor': cursor if page['items'] else None}
                if lazy:
                    # kind: a plain page or a numbered choice page; shown: positions are usable only when the backend itself
                    # wrote the page the user saw (a model-composed list never becomes ordinals); intent: what a choice may do.
                    # Never any report text: only refs and task ids.
                    kind = page.get('kind', 'list')
                    body.update(kind=kind, intent=page.get('intent'), shown=bool(kind == 'choice' or self.rendered))
                key = 'task-list-handoff:' + delivery_id
                if c.execute('SELECT 1 FROM operation_requests WHERE team_id=? AND idempotency_key=?', (scope.team_id, key)).fetchone():
                    return                      # the same reply is saved once
                self.store.insert(c, 'operation_requests', id=identity(scope.team_id, key), team_id=scope.team_id, idempotency_key=key,
                                  tool_name=HANDOFF_TOOL, actor_kind='user', actor_id=scope.actor_id, request_digest=digest(body),
                                  state='completed', result_json=canonical(body), created_at=self.store.now(),
                                  completed_at=self.store.now())
        except Exception:
            logging.warning('[task-services] list handoff not saved')

    def _delivered(self, c, scope, body, row_digest):
        """True only for the stored reply that really carried this page: sent, not deleted/invalidated/redacted/superseded, its
        question still there, session active and unexpired, same surface, same answer, same metadata digest.
        -> 'ok' | 'pending' (not sent yet / failed: skip, the user never saw it) | 'dead' (sent but no longer valid)."""
        now = self.store.now()
        got = c.execute('''SELECT d.state,m.conversation_id,m.redacted_at AS m_red,m.deleted_at AS m_del,m.memory_expires_at AS m_exp,
                a.content_digest,a.deleted_at,a.invalidated_at,a.redacted_at,a.superseded_at,
                q.redacted_at AS q_red,q.deleted_at AS q_del,q.memory_expires_at AS q_exp,cs.state AS cs_state,cs.memory_expires_at AS cs_exp,
                cs.owner_user_id
            FROM conversation_messages m JOIN artifacts a ON a.id=m.artifact_id AND a.team_id=m.team_id
            JOIN deliveries d ON d.id=m.delivery_id AND d.team_id=m.team_id
            JOIN conversation_messages q ON q.id=m.in_reply_to_id AND q.team_id=m.team_id
            JOIN conversation_sessions cs ON cs.id=m.conversation_id AND cs.team_id=m.team_id
            WHERE m.delivery_id=? AND m.team_id=? AND m.role='assistant' ''', (body['delivery_id'], scope.team_id)).fetchone()
        if not got or got['state'] != 'sent':
            return 'pending'
        if (got['conversation_id'] != body['session'] or got['content_digest'] != body['answer_digest'] or digest(body) != row_digest
                or got['owner_user_id'] != scope.actor_id or got['cs_state'] != 'active' or got['cs_exp'] <= now
                or got['m_red'] or got['m_del'] or got['m_exp'] <= now or got['q_red'] or got['q_del'] or got['q_exp'] <= now
                or got['deleted_at'] or got['invalidated_at'] or got['redacted_at'] or got['superseded_at']):
            return 'dead'
        return 'ok'

    def _last_page(self, scope):
        """-> (body, created_at) of the newest page that was really SENT on this surface and is still valid, else None."""
        if self.session_id(scope) is None:
            return None
        with self.store.connection() as c:
            rows = c.execute('SELECT request_digest,result_json,created_at FROM operation_requests WHERE team_id=? AND tool_name=? '
                             "AND actor_id=? AND state='completed' ORDER BY created_at DESC,rowid DESC LIMIT 5",
                             (scope.team_id, HANDOFF_TOOL, scope.actor_id)).fetchall()
            for row in rows:
                try:
                    candidate = json.loads(row['result_json'])
                    verdict = self._delivered(c, scope, candidate, row['request_digest'])
                except Exception:
                    return None
                if verdict == 'pending':
                    continue
                return (candidate, row['created_at']) if verdict == 'ok' else None
        return None

    def continuation(self, scope):
        """P47 (source-free DM, DB metadata only, no Discord call): the page this actor was last SHOWN here, as
        {'handle','cursor','filters'}; None when it is gone/stale/not delivered. ``handle`` is an opaque stand-in for the sealed
        cursor (the model never sees the cursor itself before a fresh live check); the list service swaps it back and re-opens the
        cursor (HMAC bound to actor/team/filters) before any row is read."""
        got = self._last_page(scope)
        if got is None:
            return None
        body, created = got
        try:
            query = _page_query(body)
            if (_parse_time(self.store.now()) - _parse_time(created) > HANDOFF_TTL or body['session'] != self.session_id(scope)
                    or tuple(body['sources']) != tuple(scope.source_ids) or not body['cursor'] or body.get('kind', 'list') != 'list'
                    or query is None or query.owner is not None):         # an owner-scoped page is never continued from a handle
                return None
            filters = {**query.filters(), 'limit': body['limit']}
            ops.open_cursor_full(self.store, query.bind(scope), body['cursor'])
            handle = 'p' + ops.private_digest(self.store, 'task-page-handle-v1\x00' + canonical([scope.team_id, scope.actor_id, body['delivery_id'], body['cursor']])).rsplit(':', 1)[-1][:12]
            return {'handle': handle, 'cursor': body['cursor'], 'filters': filters}
        except Exception:
            return None

    def shown_page(self, scope):
        """P0-6 (source-free DM, DB metadata only): the handoff body of the newest page this actor was really SHOWN here whose
        positions may be used ('list' rendered by the backend, or a numbered 'choice'); None when it is gone, stale, unsent,
        model-composed or from another surface. The first SENT page decides: an older page is never used instead."""
        if not self.lazy_on or scope.source_ids:
            return None
        got = self._last_page(scope)
        if got is None:
            return None
        body, created = got
        try:
            if (_parse_time(self.store.now()) - _parse_time(created) > HANDOFF_TTL or body['session'] != self.session_id(scope)
                    or tuple(body['sources']) != () or body.get('kind') not in ('list', 'choice') or not body.get('shown')
                    or not isinstance(body['items'], list)):
                return None
            return body
        except Exception:
            return None

    def _inquiry_hint(self, scope):
        """P21: a Reply-bound turn, or (metadata only, no Discord call) the plain availability of a delivered open inquiry of THIS
        member. Never a count, name, id or text; the tools still live-check and re-verify everything before saying or recording."""
        if self.inquiry_reply:
            return INQUIRY_REPLY_GUIDE
        try:
            from team_storage.inquiries import open_candidates
            return INQUIRY_OPEN_GUIDE if open_candidates(self.store, scope, limit=1) else ''
        except Exception:
            return ''

    def _offer_hint(self, scope):
        """Prompt text about the page the user can point at by position: count and kind only, never a title or an id."""
        body = self.shown_page(scope)
        if body is None or not body['items']:
            return ''
        count, choice = len(body['items']), body['kind'] == 'choice'
        text = (f'\n上一則已送達本人的是任務{"選項" if choice else "清單"}頁，共 {count} 筆（序號 1 到 {count}，每頁都從 1 起算）。'
                '使用者以位置指稱其中一筆（例如「第二個」「第二筆」）時，task_progress_lookup／task_progress_report 的 ordinal 填該序號、'
                'title_query 填 null；序號只對應這一頁，其他情況 ordinal 填 null。\n')
        if choice and body.get('intent') == 'report':
            text += ('這是「回報進度」遇到同名時的選項：後端沒有保存原本的回報內容。使用者必須重新給完整回報內容並指定序號，才可呼叫 '
                     'task_progress_report；只說序號而沒有回報內容時請他補上，不要查詢進度。\n')
        elif choice:
            text += '這是「查進度」遇到同名時的選項：使用者回覆序號後用 task_progress_lookup 查詢。\n'
        return text

    def local_tools(self, context):
        """P0-5 (trusted ingress, never a registry tool): the DM lookup/report adapters, ONLY for the source-free lazy DM."""
        scope = context.execution
        if (not self.lazy_on or not self.offered or scope is None or scope.source_ids or context.private_audience is None
                or context.mode != 'direct'):
            return {}
        from .task_dm_lookup import progress_tools
        return progress_tools(self, context)

    def reference_handler(self, context):
        """P52 (trusted ingress, never a registry tool): ``async (ref) -> text | None`` for the read-only
        ``reference_existing_task`` local tool, or None. Only on an unbound public channel request that really got task tools
        (update_task / list_tasks) AND its candidate pins; a DM, PTC, bound workflow or tool-less request gets nothing."""
        scope = context.execution
        if (self.reply_bound is not None or not (self.offered & {'update_task', 'list_tasks'}) or scope is None or not scope.source_ids
                or context.mode != 'direct'
                or context.private_audience is not None or context.task_candidate_pins is None or context.provenance is None
                or context.authorize_sources is None):
            return None
        return partial(reference_task, self.store, context)

    def change_handler(self, context):
        """P53 (trusted ingress, never a registry tool): ``async (UpdateTaskArgs) -> preview text | None`` for the
        ``propose_task_change`` local tool, or None. Offered exactly where ``update_task`` is (an unbound public channel request
        with the command capture, candidate pins and live grant); never in a DM, PTC or bound workflow."""
        scope = context.execution
        if (self.reply_bound is not None or 'update_task' not in self.offered or scope is None or not scope.source_ids
                or context.mode != 'direct'
                or context.private_audience is not None or context.task_candidate_pins is None or context.provenance is None
                or context.authorize_sources is None or context.capture_message is None):
            return None
        return partial(propose_change, self.store, context, self)

    def change_binder(self, scope, channel_id, text):
        """P53: the TRUSTED ``prepare_reply(bind=...)`` callback sealing this request's staged proposal to the reply delivery in
        the SAME transaction that inserts it (so an independent outbox worker can never claim an unbound preview). None unless the
        reply text is exactly this request's preview. A refusal raises (the whole reply rolls back) and sets ``change_refused``:
        the caller then sends the honest ``CHANGE_BIND_FAILED_TEXT`` instead, never a dead preview."""
        self.change_refused = False
        if self.change is None or text != self.change_text or scope is None:
            return None
        proposal = self.change

        def bind(connection, delivery_id):
            try:
                return tc.bind_in_transaction(self.store, connection, scope, channel_id=str(channel_id), delivery_id=delivery_id,
                                              proposal_id=proposal)
            except StorageError:
                self.change_refused = True
                logging.warning('[task-change] preview binding refused')
                raise
        return bind

    def previous(self, scope):
        """-> {'items','cursor','filters','history'} or None: the page the user was ACTUALLY shown last on THIS surface.
        Newest saved rows first (rowid breaks equal timestamps): a reply that is not sent yet is skipped, the first sent reply
        decides - if it is no longer valid, nothing is handed over. Same actor, same surface/session, exactly the same sources,
        at most HANDOFF_TTL old. Every ordinal keeps its number: a ref that no longer redeems is reported as unavailable, never
        skipped and renumbered. The cursor must still be a valid seal for this actor/scope/filters. Called only after the fresh
        live grant of the whole scope."""
        session = self.session_id(scope)
        got = self._last_page(scope)
        if got is None:
            return None
        body, created = got
        try:
            if (_parse_time(self.store.now()) - _parse_time(created) > HANDOFF_TTL or body['session'] != session
                    or tuple(body['sources']) != tuple(scope.source_ids) or body.get('kind', 'list') != 'list'):
                return None
            query = _page_query(body)
            if query is None:
                return None                             # obsolete / malformed filter shape: fail closed
            limit = body['limit']
            carried, cursor, listed = list(body['items'])[:HANDOFF_REFS], body['cursor'], int(body.get('listed', len(body['items'])))
        except Exception:
            return None
        items, gone, history = [], [], {}
        for entry in carried:
            pin = ops.resolve_ref(self.store, scope, entry['ref'])
            task = None
            if pin is not None:
                with self.store.connection() as c:
                    task = c.execute('SELECT title,status FROM tasks WHERE id=? AND team_id=?', (pin['root'], scope.team_id)).fetchone()
                    sources = self.store.source_ids(c, pin['root'], scope.team_id)
                    versions = {s: c.execute('SELECT history_version FROM sources WHERE id=? AND team_id=?', (s, scope.team_id)).fetchone()
                                for s in sources}
            if pin is None or not task or any(v is None for v in versions.values()):
                gone.append(entry['n'])
                continue
            history.update({s: v[0] for s, v in versions.items()})
            items.append({'n': entry['n'], 'ref': entry['ref'], 'title': task['title'], 'status': task['status']})
        if cursor is not None:
            try:
                ops.open_cursor_full(self.store, query.bind(scope), cursor)
            except Exception:
                cursor = None
        if not items and cursor is None:
            return None
        self.issued.update(i['ref'] for i in items)
        scoped = False
        if cursor:
            self.issued.add(cursor)
            # The owner never goes to the model (its u-ref is valid for ONE request): it stays here, bound to this request's exact
            # scope and this verified sealed cursor, and ``_list_service`` uses it only for a call that sends exactly this cursor.
            if query.owner is not None and self.surface is not None and self.surface[0] == 'channel':
                self.owner_pins[(member_key(scope), cursor)] = query.owner
                scoped = True
        return {'items': items, 'cursor': cursor, 'unavailable': gone, 'history': history, 'listed': listed, 'retained': len(carried),
                'owner_scoped': scoped, 'filters': {**query.filters(), 'limit': limit}}

    def pinned_owner(self, scope, cursor):
        """The trusted owner id ``previous`` pinned to exactly this sealed cursor in THIS request and scope, else None."""
        return self.owner_pins.get((member_key(scope), cursor)) if isinstance(cursor, str) else None


# ------------------------------------------------------------------------------------------------ confirmed apply (TOOL07)

def build_confirmed_progress_runtime(store, resolved, actor, authorize, *, package=PACKAGE):
    """Trusted native apply of ONE human-confirmed progress_share draft (after a button, never from a model turn):
    -> (context, arguments). The scope carries the confirmation, so the service takes the APPLY branch; the arguments are
    read back from the confirmed draft's immutable payload and the service re-checks they equal it."""
    scope = user_scope(store, guild_id=resolved['guild_id'], actor_id=actor, event_key=resolved['confirmation_event_key'],
                       source_ids=tuple(s['id'] for s in resolved['sources']), confirmation_event_id=resolved['confirmation_event_id'])
    if (scope.confirmation is None or scope.confirmation.pending_id != resolved['pending_id']
            or scope.confirmation.kind != 'progress_share'):
        raise StorageError('INVALID_EVIDENCE')
    trace = ProvenanceTracker(scope.team_id)
    for source in resolved['sources']:
        trace.observe(HistorySnapshot(scope.team_id, source['id'], source['history_version'], ()))

    async def history():
        raise StorageError('TOOL_NOT_AVAILABLE')
    base = ToolContext(history, execution=scope, mode='direct', allowed_tools=frozenset(), provenance=trace,
                       private_audience=PrivateAudience(scope, trace), authorize_sources=authorize,
                       bind_operation=partial(bind_operation, store), check_execution=partial(validate_scope, store),
                       observe_resources=partial(observe_result_resources, store))
    caps = task_capabilities(store, base, enabled=True, package=package)
    if 'record_task_progress' not in caps.installed:
        raise StorageError('TOOL_NOT_AVAILABLE')
    with store.connection() as c:
        row = c.execute('SELECT immutable_payload FROM pending_actions WHERE id=? AND team_id=?',
                        (resolved['pending_id'], scope.team_id)).fetchone()
    if not row or not row['immutable_payload']:
        raise StorageError('CONFIRMATION_REQUIRED')
    data = json.loads(row['immutable_payload'])['data']
    args = {'task_ref': 'confirmed', 'progress_status': data['status'], 'shared_text': data['shared_text'],
            'blockers': data['blockers'], 'estimated_completion_at': data['estimated_completion_at']}
    return replace(caps.context, allowed_tools=frozenset({'record_task_progress'})), args
