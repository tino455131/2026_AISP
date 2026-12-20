"""Backend-owned TOOL04/TOOL05 services, plans and channel ingress runtime.

Teammates install ONLY ``meeting_ai/task_tools/create_task_proposal.py`` and/or
``assign_task.py``; each is validated and enabled independently. A missing, extra or
invalid module never disables history/settings or the other task tool.

Per real guild-channel message event (never DM / private-tainted context):
1. capture the triggering message (actor-authored, fresh source ACL) and require the
   captured excerpt to be the FULL current text;
2. hand it to ``task_nl_runtime``: NO wording is read at ingress (P50: no keyword gate, no v1 label grammar, no phrase
   shortcut). Before the routing call only a verified replay of this event and the exact check-mark control on a Reply can
   act; everything else is decided by the frame of the model's native assign_task / create_task_proposal call in the routed
   pass and verified structurally;
3. offer exactly one matching INTERNAL commit tool with EMPTY arguments (never shown to the model), bound by a backend-saved
   plan (``task_nl_runtime``).
Services return fixed statuses; ingress replaces the model text with fixed backend text.
"""
import asyncio
import logging
from dataclasses import dataclass, field
from functools import partial
from importlib import import_module
from pkgutil import iter_modules

from team_storage.common import StorageError
from team_storage.evidence import read_project_history
from team_storage import task_focus as tf
from .tool_context import ToolContext
from .tool_contract import ToolModule
from .tool_registry import ToolRegistry
from .tools import DEFAULT_REGISTRY
from .task_contract import ARGUMENTS, SERVICE_VERSION, TOOL_SERVICES

PACKAGE = 'meeting_ai.task_tools'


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
    batch_base: str | None = None    # P0-B: origin root of the batch whose receipt this reply carries (bound to its delivery after prepare_reply)


def _full_text(store, scope, evidence_id, guild_id, channel_id, message_id):
    snapshot = read_project_history(store, guild_id, channel_id, message_id=message_id)
    with store.connection() as c:
        ref = c.execute('SELECT evidence_excerpt,author_id FROM source_refs WHERE id=? AND team_id=?',
                        (evidence_id, scope.team_id)).fetchone()
    if (not ref or len(snapshot.messages) != 1 or ref['author_id'] != scope.actor_id
            or snapshot.messages[0]['content'] != ref['evidence_excerpt']):
        return None  # truncated/edited/unknown: never authorize a partial excerpt
    return ref['evidence_excerpt']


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


def _maybe_task(store, context, request):
    """Structural gate only (no model, no REST, NO WORDING): a Reply (the exact check-mark control targets a draft only
    through one) or a verified ledger replay of THIS event (redelivery). Every other message is decided by the model's
    native ``assign_task`` / ``create_task_proposal`` call in the routed pass and re-verified by the backend."""
    from team_storage import task_directive as td
    if request.get('reply_to_message_id'):
        return True
    try:
        return td.event_replay(store, context.execution, channel_id=str(request['channel_id'])) is not None
    except StorageError:
        return True     # integrity problem: let the guarded path refuse with fixed text


async def build_channel_task_runtime(store, context, request, *, registry=None, installed=None,
                                     owner_checker=None, fetch_member=None, extract=None, routed=None, bound=None, batch=None):
    """Lazy: returns an unchanged context unless task_nl_runtime acts (replay / check-mark control / a routed decision).

    ``routed`` is an UNTRUSTED ``(Candidate, meta)`` produced by the model's native assign_task / create_task_proposal call; it replaces
    the structural gate, nothing else: the full original is re-ingested from the captured, authorized evidence and every
    authority check below is unchanged. ``extract`` is accepted for call compatibility and ignored (no second model call).
    ``batch`` (P0-B): the model's UNTRUSTED ``CreateTasksBatchArgs`` of one message with several jobs, handled by ``task_batch_flow``.
    ``bound`` (trusted ingress only, P0-A): ``{'proposal_id','version'}`` of the verified proposal preview this Reply is bound to; every
    native write of the flow then re-reads that exact binding first and never falls through to an unrelated create."""
    runtime = TaskRuntime(context)
    if not _eligible(context, request):
        return runtime
    if routed is None and batch is None and not await asyncio.to_thread(partial(_maybe_task, store, context, request)):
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
        from . import task_nl_runtime
        return await task_nl_runtime.handle(store, runtime, request, raw=raw, ref=ref, registry=registry,
                                            installed=installed, extract=extract, owner_checker=owner_checker,
                                            fetch_member=fetch_member, routed=routed, bound=bound, batch=batch)
    except StorageError:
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
