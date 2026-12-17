"""Backend-owned TOOL04/TOOL05 services, plans and channel ingress runtime.

Teammates install ONLY ``meeting_ai/task_tools/create_task_proposal.py`` and/or
``assign_task.py``; each is validated and enabled independently. A missing, extra or
invalid module never disables history/settings or the other task tool.

Per real guild-channel message event (never DM / private-tainted context):
1. capture the triggering message (actor-authored, fresh source ACL) and require the
   captured excerpt to be the FULL current text;
2. parse it with the strict v1 grammar (team_storage.task_commands); if the message is an
   explicit reply, resolve focus only from a sealed, ACKed proposal preview;
3. offer exactly one matching tool with EMPTY arguments, bound by a backend-saved plan.
Services return fixed statuses; ingress replaces the model text with fixed backend text.
"""
import asyncio
import logging
from dataclasses import dataclass, field, replace
from functools import partial
from importlib import import_module
from pkgutil import iter_modules

from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError
from team_storage.evidence import read_project_history
from team_storage.task_resolution import DB_ONLY_REASONS
from team_storage.task_commands import Refusal, parse_clarification, parse_for_routing
from team_storage import task_assignment as ta, task_focus as tf, task_proposals as tp
from team_storage.tool_plan import PlannedCall, resolve_plan_step, save_plan
from .tool_context import ToolContext
from .tool_contract import Service, ToolModule, ToolResult
from .tool_registry import ToolRegistry
from .tools import DEFAULT_REGISTRY
from .task_contract import ARGUMENTS, SERVICE_VERSION, TOOL_SERVICES

PACKAGE = 'meeting_ai.task_tools'
WORKFLOW = 'task_command_v1'
PROPOSAL_SLOT, ASSIGN_SLOT = 0, 1
KEYWORDS = ('指派', '提案', '主責', '期限')
UNRESOLVED_PROPOSAL = '這則回覆的主責或期限目前無法唯一確認，提案沒有變更。請以「主責：@成員」或明確的「期限：…」回覆提案訊息。'
UNRESOLVED_ASSIGN = '這則指派的主責或期限目前無法唯一確認，沒有建立正式任務。請確認主責是目前成員、期限明確且在未來。'


def _valid_manifest(name, manifest):
    tool = getattr(manifest, 'tool', None)
    return (isinstance(manifest, ToolModule) and manifest.name == name and tool is not None
            and tool.arguments is ARGUMENTS[name] and tool.effect == 'write' and tool.retry_safe is True
            and tuple(tool.requires) == ((TOOL_SERVICES[name], SERVICE_VERSION),)
            and frozenset(tool.modes) == frozenset({'direct', 'ptc'}) and frozenset(tool.actor_kinds) == frozenset({'user'}))


def task_registry(package=PACKAGE, *, base=None):
    """Return (registry, installed names). Empty/invalid package => (base, frozenset())."""
    base = base or DEFAULT_REGISTRY
    try:
        root = import_module(package)
        files = sorted(m.name for m in iter_modules(root.__path__) if not m.name.startswith('_') and not m.ispkg)
    except Exception:
        logging.warning('[tasks] task tool package unavailable')
        return base, frozenset()
    manifests = []
    for name in files:
        if name not in TOOL_SERVICES:
            logging.warning('[tasks] ignored unexpected task module')
            continue
        try:
            manifest = getattr(import_module(package + '.' + name), 'TOOL', None)
            if not _valid_manifest(name, manifest):
                raise ValueError('contract mismatch')
            ToolRegistry([manifest], service_versions={TOOL_SERVICES[name]: SERVICE_VERSION})
            manifests.append(manifest)
        except Exception:
            logging.warning('[tasks] %s disabled: invalid module contract', name)
    if not manifests:
        return base, frozenset()
    try:
        registry = ToolRegistry([ToolModule(n, t) for n, t in base.tools.items()] + manifests,
                                service_versions={s: SERVICE_VERSION for s in TOOL_SERVICES.values()})
    except Exception:
        logging.warning('[tasks] task tools disabled: registry conflict')
        return base, frozenset()
    return registry, frozenset(m.name for m in manifests)


@dataclass
class TaskRuntime:
    context: ToolContext
    requester_hint: dict = field(default_factory=dict)
    status_text: str | None = None
    preview: dict | None = None      # {'proposal_id','version'} to bind after prepare_reply
    outcome: dict | None = None
    question: dict | None = None     # {'root','version'} NL directive question to bind after prepare_reply
    pause_pending: bool = False      # candidate genuine switch (bare greeting): confirmed by settle_pause after the native tools
    extracted: bool = False          # the candidate extractor already ran for this message (no second extraction)


def _full_text(store, scope, evidence_id, guild_id, channel_id, message_id):
    snapshot = read_project_history(store, guild_id, channel_id, message_id=message_id)
    with store.connection() as c:
        ref = c.execute('SELECT evidence_excerpt,author_id FROM source_refs WHERE id=? AND team_id=?',
                        (evidence_id, scope.team_id)).fetchone()
    if (not ref or len(snapshot.messages) != 1 or ref['author_id'] != scope.actor_id
            or snapshot.messages[0]['content'] != ref['evidence_excerpt']):
        return None  # truncated/edited/unknown: never authorize a partial excerpt
    return ref['evidence_excerpt']


def _choose(raw, bot, focus, installed):
    if focus['state'] in ('ambiguous', 'stale', 'restricted', 'not_allowed'):
        return None  # explicit reply to an unusable preview fails closed
    proposal = focus if focus['state'] == 'proposal' else None
    command = parse_for_routing(raw, bot_user_id=bot)
    if isinstance(command, Refusal) and proposal is not None:
        command = parse_clarification(raw, bot_user_id=bot)
    if isinstance(command, Refusal):
        return None
    if command.kind == 'assign' and 'assign_task' in installed:
        return 'assign_task', command, proposal
    if command.kind == 'propose' and 'create_task_proposal' in installed:
        return 'create_task_proposal', command, None
    if command.kind == 'clarify' and proposal is not None and 'create_task_proposal' in installed:
        return 'create_task_proposal', command, proposal
    return None


def _eligible(context, request):
    scope = context.execution
    mid, bot = str(request.get('message_id') or ''), str(request.get('bot_user_id') or '')
    return (scope is not None and scope.actor_kind == 'user' and not request.get('private')
            and request.get('transport', 'reply') == 'reply' and context.private_audience is None
            and context.provenance is not None and context.task_resolver is not None
            and context.capture_message is not None and context.authorize_sources is not None
            and context.observe_resources is not None and mid.isascii() and mid.isdecimal()
            and scope.event_key == 'message:' + mid and bot.isascii() and bot.isdecimal()
            and len(scope.source_ids) == 1 and not context.provenance.snapshot().private_owner_ids)


async def settle_pause(store, runtime, request, *, read=False, task=False):
    """Confirm a candidate genuine switch (``pause_pending``) AFTER the native tools ran, from TRUSTED outcome signals
    (``read``: identity/history/read tool answered; ``task``: a task tool handled it) via focus_policy; a read or a task
    outcome never pauses. Failure is logged and changes nothing."""
    from team_storage import focus_policy as fp, task_directive as td
    try:
        await asyncio.to_thread(td.apply_event, store, runtime.context.execution, channel_id=str(request['channel_id']),
                                kind=fp.classify(read=read, task=task, switch=True))
    except Exception:
        logging.warning('[tasks] topic-switch pause failed')


def _maybe_task(store, context, request, *, legacy=False):
    """Control gate only (no model, no REST): the explicit v1 command keywords, a reply (confirmation/follow-up controls),
    the resume control, a field-shaped answer for an already pending deterministic flow, an event replay, or a pending
    ACKed directive/proposal focus for this actor in this channel. Free-form task wording is NOT recognised here in
    production: that is decided by the model's native ``task_request`` call and re-verified by the backend.
    ``legacy`` (an injected offline extractor) keeps the original wording gate for the offline fixtures."""
    from team_storage import task_directive as td
    from team_storage.task_intent import classify_followup, is_resume
    from .task_nl_runtime import taskish
    question, bot = request.get('question') or '', str(request['bot_user_id'])
    if any(k in question for k in KEYWORDS) or request.get('reply_to_message_id'):
        return True
    if is_resume(question, bot_user_id=bot) or (legacy and taskish(question, bot)):
        return True
    from team_storage.focus_policy import control
    if control(question, bot) == 'pause':
        return True         # explicit pause control: the runtime writes ONE scoped barrier (or ignores it if nothing is open)
    if classify_followup(question, bot_user_id=bot, missing_fields=td.FIELDS).kind != 'unrelated':
        return True         # a field-like answer: only meaningful for a pending deterministic flow (re-checked there)
    try:
        if td.event_replay(store, context.execution, channel_id=str(request['channel_id'])) is not None:
            return True     # verified ledger replay of THIS event (redelivery): answered from the sealed row, no model
        return td.select_task_focus(store, context.execution, channel_id=str(request['channel_id']))['state'] != 'none'
    except StorageError:
        return True     # integrity problem: let the guarded path refuse with fixed text


async def build_channel_task_runtime(store, context, request, *, registry=None, installed=None,
                                     owner_checker=None, fetch_member=None, extract=None, routed=None):
    """Lazy: returns an unchanged context unless a valid module matches a trusted command (v1
    grammar first, no model call) or the natural-language path (task_nl_runtime) handles it.

    ``routed`` is an UNTRUSTED ``(Candidate, meta)`` produced by the model's native task_request call; it replaces
    the cheap keyword gate and the extractor call, nothing else: the full original is re-ingested from
    the captured, authorized evidence and every authority check below is unchanged."""
    runtime = TaskRuntime(context)
    if not _eligible(context, request):
        return runtime
    if routed is None and not await asyncio.to_thread(partial(_maybe_task, store, context, request, legacy=extract is not None)):
        return runtime
    if registry is None:
        registry, installed = await asyncio.to_thread(task_registry)
    if not installed:
        return runtime
    base, scope = context, context.execution
    channel, mid, bot = str(request['channel_id']), str(request['message_id']), str(request['bot_user_id'])
    try:
        ref = await base.capture_evidence(scope.source_ids[0], mid, expected_author_id=scope.actor_id)
        raw = await asyncio.to_thread(_full_text, store, scope, ref.id, str(request['guild_id']), channel, mid)
        if raw is None:
            return runtime
        focus = {'state': 'none'}
        if request.get('reply_to_message_id'):
            focus = await asyncio.to_thread(tf.resolve_reply_focus, store, scope, channel_id=channel,
                                            reply_to_message_id=request['reply_to_message_id'])
        chosen = _choose(raw, bot, focus, installed)
        if chosen is None:
            if not isinstance(parse_for_routing(raw, bot_user_id=bot), Refusal):
                return runtime      # a valid v1 command whose module is not installed: never fake it
            from . import task_nl_runtime
            return await task_nl_runtime.handle(store, runtime, request, raw=raw, ref=ref, registry=registry,
                                                installed=installed, extract=extract, owner_checker=owner_checker,
                                                fetch_member=fetch_member, routed=routed)
        tool, command, proposal = chosen
        if proposal is not None:
            # Live ACL + observe the proposal lineage BEFORE any write snapshot is taken.
            await base.observe_resources(scope, base.provenance, base.authorize_sources, (proposal['proposal_id'],))
        plan = await asyncio.to_thread(save_plan, store, scope, WORKFLOW, [PlannedCall.from_arguments('task', tool, {})])
    except StorageError:
        return runtime

    async def proposal_service(invocation, payload):
        if payload != {}:
            raise StorageError('INVALID_ARGUMENT')
        owner = due = binding = None
        if command.owner_user_id or command.deadline_text:
            view = await base.resolve_task_fields(command.owner_reference, command.deadline_text or '', slot=PROPOSAL_SLOT)
            if getattr(view, 'resolution_id', None) is None:
                # Sanitized P15 refusal: only DB-only settings gaps may still become a field-less
                # proposal; permission/transient/stale refusals never become a write.
                if getattr(view, 'reason_code', None) not in DB_ONLY_REASONS:
                    raise StorageError('PERMISSION_UNVERIFIED')
            else:
                if command.owner_user_id and view.owner_user_id == command.owner_user_id:
                    owner = command.owner_user_id
                if command.deadline_text and view.due_at:
                    due = view.due_at
                binding = tp.ProposalResolution(PROPOSAL_SLOT, {'kind': 'channel', 'channel_id': channel},
                                                command.owner_reference, command.deadline_text or '')
        fresh = replace(invocation, provenance=base.provenance.snapshot())
        # Fresh requester ACL over everything this write depends on, after every await above.
        required = tuple(sorted(set(fresh.provenance.source_ids) | set(scope.source_ids)))
        access = await base.authorize_sources(required)
        if type(access) is not SourceAccessResult:
            raise StorageError('PERMISSION_UNVERIFIED')
        access.require(required)
        if proposal is None:
            out = await asyncio.to_thread(tp.create_proposal, store, fresh, evidence_id=ref.id, title=command.title,
                                          owner_user_id=owner, due_at=due, resolution=binding)
        else:
            changes = {k: v for k, v in (('owner_user_id', owner), ('due_at', due)) if v is not None}
            if not changes:
                runtime.status_text = UNRESOLVED_PROPOSAL
                return ToolResult('needs_clarification', {'state': 'needs_clarification'})
            out = await asyncio.to_thread(tp.update_proposal, store, fresh, proposal['proposal_id'], proposal['version'],
                                          evidence_id=ref.id, changes=changes, resolution=binding)
        runtime.outcome = {'kind': 'proposal', **out}
        runtime.preview = {'proposal_id': out['proposal_id'], 'version': out['version']}
        runtime.status_text = await asyncio.to_thread(tf.preview_text, store, scope.team_id, out['proposal_id'], out['version'])
        return ToolResult('needs_clarification' if out['missing_fields'] else 'completed',
                          {'state': out['state'], 'missing_fields': out['missing_fields']}, resource_ids=(out['proposal_id'],))

    async def assignment_service(invocation, payload):
        if payload != {}:
            raise StorageError('INVALID_ARGUMENT')
        resolver = base.task_resolver

        async def resolve(owner_reference, deadline_text, slot):
            return await base.resolve_task_fields(owner_reference, deadline_text, slot=slot)

        async def revalidate(slot):
            base.require_capabilities()
            return await resolver.revalidate(base.execution, base.provenance, base.authorize_sources, slot=slot)

        out = await ta.assign_with_checks(
            store, invocation, evidence_id=ref.id, bot_user_id=bot, resolve=resolve, revalidate=revalidate,
            resolution=ta.ResolutionBinding(ASSIGN_SLOT, {'kind': 'channel', 'channel_id': channel}),
            owner_checker=owner_checker, fetch_member=fetch_member, snapshot=base.provenance.snapshot,
            proposal=ta.ProposalBinding(proposal['proposal_id'], proposal['version']) if proposal else None)
        if out['state'] != 'completed':
            runtime.status_text = UNRESOLVED_ASSIGN
            return ToolResult('needs_clarification', {'state': 'needs_clarification'})
        task = out['task']
        runtime.outcome = {'kind': 'task', 'task_id': task['id']}
        # Public text: no activation/ACL detail (leader-only via leader_risk_status).
        from .task_nl_runtime import receipt_for      # the one receipt of a persisted row (lazy: task_nl_runtime imports this layer)
        runtime.status_text = receipt_for(store, scope, task)
        return ToolResult('completed', {'state': 'task_saved'}, resource_ids=(task['id'],))

    service = TOOL_SERVICES[tool]
    handler = proposal_service if tool == 'create_task_proposal' else assignment_service
    runtime.context = replace(context, registry=registry, allowed_tools=context.allowed_tools | {tool},
        services={**context.services, service: Service(SERVICE_VERSION, 'write', handler, resource_results=False)},
        plan=plan, resolve_operation=partial(resolve_plan_step, store))
    runtime.requester_hint = {'task_command': {'tool': tool}}
    return runtime


def bind_preview(store, runtime, request, result):
    """After prepare_reply, before Node dispatch. Failure leaves focus unavailable (fail closed)."""
    if (runtime is None or (runtime.preview is None and runtime.question is None) or not result.get('delivery_id')
            or request.get('transport', 'reply') != 'reply'):
        return None
    try:
        if runtime.question is not None:
            from team_storage import task_directive as td
            return td.bind_question(store, runtime.context.execution, channel_id=str(request['channel_id']),
                                    delivery_id=result['delivery_id'], **runtime.question)
        return tf.bind_proposal_preview(store, runtime.context.execution, channel_id=str(request['channel_id']),
                                        delivery_id=result['delivery_id'], **runtime.preview)
    except StorageError:
        logging.warning('[tasks] task preview/question binding refused')
        return None
