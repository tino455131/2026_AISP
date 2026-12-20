"""Task ingress (P50). Same channel-only, @Bot/reply-only, actor-captured, fresh-ACL boundary as before, but NO wording is
read here: the model's native ``assign_task`` / ``create_task_proposal`` call (strict public arguments with its frame) decides
every natural-language question and ``task_semantic`` verifies it structurally.

Order per event:
1. a verified replay of THIS event (redelivery) is answered from the sealed row;
2. the confirmation control: an explicit Reply whose whole body is the check mark, to a valid ACKed draft preview;
3. a routed (model-decided) task message: new draft / immediate leader assignment / follow-up / cancel / pause / resume /
   member proposal / proposal linking (``task_semantic``).
Writes happen only through: backend flow-ledger transitions (no task), the sealed INTERNAL
create_task_proposal / assign_task commit modules (``task_contract.*Commit``, EMPTY arguments, never offered to the model)
via a saved backend plan.
Every refusal sets a fixed truthful text, so the model can never claim a task was created.
"""
import asyncio
import logging
import re
from dataclasses import replace
from functools import partial

from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError, digest
from team_storage.safe_text import safe_title as _safe_title
from team_storage.tool_plan import ToolPlan
from team_storage.task_intent import Candidate
from team_storage.task_resolution import DB_ONLY_REASONS
from team_storage.task_status import CLOSED
from team_storage.tool_operations import BoundOperation
from team_storage.tool_plan import PlannedCall, resolve_plan_step, save_plan
from team_storage import task_directive as td, task_focus as tf, task_proposals as tp
from .evidence import recapture_own_message
from . import task_semantic
from .member_context import member_key
from .task_contract import SERVICE_VERSION, TOOL_SERVICES
from .task_resolution_runtime import TRUSTED_INGRESS
from .tool_context import WriteInvocation
from .tool_contract import Service, ToolResult

WORKFLOW = 'task_nl_v1'
PROPOSAL_SLOT = 0

T = {
    'parser': '目前無法可靠解析這句話，沒有建立任務或提案。',
    'uncertain': '我無法確定這句話裡「工作」和「主責」的對應關係，沒有建立任務。',
    'update': '這則訊息沒有建立或修改任何任務，沒有任何變更。要調整既有任務，請告訴我是哪一項、要怎麼改。',
    'existing': '已有同名的未結案任務，沒有新增或修改。你想調整原任務，還是另外建立一筆？',
    'origin_conflict': '這則訊息已經建立過一項正式任務，這次的主責或期限與它不同、或無法確認是同一件；為避免重複或遺失，沒有再建立或變更任何任務。請確認要保留哪一項，或用新訊息另外說明。',
    'origin_closed': '這則訊息先前已經建立過這項任務，它目前已結案（已完成或已取消）；沒有再建立或變更任何任務。要再做一次，請用新的訊息交辦。',
    'needs_title': '「這個提案」要指哪一則提案目前無法確認，沒有建立任務。請直接用 Discord「回覆」那則提案預覽再指派。',
    'mismatch': '你回覆的提案和這句話寫的工作名稱不一致，沒有建立任務。請確認要指派哪一項工作。',
    'proposal_gone': '這則提案已經變更、失效或無法使用，沒有建立任務。請回覆最新的提案預覽。',
    'pick': '目前有多個待補的任務或提案，我不會自己猜。請用 Discord「回覆」你要補充的那一則訊息。',
    'stale': '你回覆的那則訊息已經失效、尚未送達或不屬於你，沒有任何變更。',
    'not_field': '這則回覆看不出是主責或期限，沒有任何變更。',
    'sem_negated': '好的，沒有建立或變更任何任務。',
    'sem_changed': '這則訊息在處理期間被編輯了，我沒有依它建立或變更任何任務。請重新送出。',
    'sem_pick': '目前有待補或待確認的任務草稿，我無法確定這句話是補哪一則，沒有任何變更。請用 Discord「回覆」要補充的那則預覽。',
    'name_reply': '只寫名字時，請用 Discord「回覆」問題那則訊息，或直接 @主責成員；這次沒有變更。',
    'field_unresolved': '這個{}目前無法唯一確認（例如名字沒有符合的成員或有多人符合、只有日期沒有時間、或時間已過），沒有建立任何任務、沒有變更。{}',
    'cancelled': '好的，已取消這次指派，沒有建立正式任務。',
    'stop_proposal': '好的，之後一般短回覆不會再自動補這則提案；提案本身沒有變更（撤銷提案仍需組長）。',
    'no_resume': '目前沒有可以回到的暫停任務。',
    'pause_set': '好的，已暫停：之後一般的簡短回覆不會再自動補進先前的任務或提案，沒有任何變更。要繼續請用 Discord「回覆」那則問題，或請我回到先前暫停的任務。',
    'refused': '這次沒有建立或變更任務：必要的權限、成員或來源確認沒有通過（可能已變更或暫時無法確認），請稍後再試。',
    'assign_failed': '沒有建立正式任務：必要的確認沒有通過（權限、成員、來源或期限可能已變更）。',
    'not_run': '這次沒有執行建立任務或提案的步驟，所以沒有建立正式任務或提案。',
    'proposal_failed': '沒有建立或更新提案：必要的確認沒有通過。',
    'stop_not_owner': '只有提出這則提案預覽的人可以停止自動補欄位；這裡也不能撤銷提案。沒有任何變更。',
    # P0-A: a Reply bound to a proposal preview that this actor may not act on / that cannot be verified. Fixed texts, no model, no tool,
    # no title, owner, date or other task detail; nothing is ever redirected to another proposal or an existing task.
    'reply_denied': '你回覆的是一則任務提案，你目前不能直接更新它，沒有任何變更。請提出提案的人或組長來更新。',
    'reply_blocked': '這則提案目前無法驗證，沒有任何變更。請回覆最新預覽。',
    'reply_stale': '你回覆的提案預覽已過期或已結案，沒有任何變更。請回覆最新預覽。',
    'reply_batch': '你回覆的那則訊息一次回報了好幾項工作，我無法判斷你指的是哪一項，沒有任何變更。請另外發一則新訊息，寫出工作名稱與要做的動作。',
    'reply_scope':'這則訊息是回覆一則提案預覽，只能補充或處理那一則提案；要處理其他提案或另外提出工作，請另外發一則新訊息。沒有任何變更。',
    'blocked': '目前無法確認你要補的是哪一則任務或提案（有資料驗證沒有通過），沒有任何變更。請用 Discord「回覆」那一則訊息。',
    # The ONE receipt of a persisted formal task (direct, confirmation, replay, read-back): the approved template, no other text.
    'saved_detail': '✅ **已建立正式任務**\n\n工作：{}\n主責：**<@{}>**\n期限：{}',
    'paused': '有暫停中的待補指派，這則沒有補進去，沒有任何變更。請用 Discord「回覆」那則問題，或請我回到先前暫停的任務。',
    'wrong_field':'要補或修改的欄位，對不上目前待補的項目，沒有任何變更。要修改已填的欄位或補其他項目，請用 Discord「回覆」那則問題。',
    'need_title': '我無法從原文確認要做的「工作」是什麼，沒有建立提案。請直接寫出工作名稱。',
    # Deadline hit while the trusted assignment write was in flight: neither success nor failure is known.
    'unconfirmed': '這則指派的處理逾時，結果目前無法確認，我沒有重送。請先向管理者確認這項任務是否已建立，不要立刻重複指派。',
    'confirmed': '✅ **已建立正式任務**',
    # Semantic (free-form) drafts: honest, fixed wording; nothing here ever claims a task exists.
    'sem_not_ready': '這份草稿還缺少欄位，現在回覆 ✅ 不會建立任務，沒有任何變更。請先補齊預覽上寫著缺少的欄位。',
    'sem_edited': '原本那則訊息在預覽之後被編輯或刪除了，所以沒有建立任務，也沒有任何變更。請重新送出新的需求。',
    'sem_stale': '這份預覽已經更新、失效或被取消，沒有建立任務，也沒有任何變更。請回覆最新的預覽訊息。',
    'sem_no_field': '我沒能從這句話確定要補哪個欄位，沒有任何變更。可以換個說法再補一次，或直接回覆預覽訊息。',
    # P56 pending clarification: nothing here ever claims a task exists or was changed.
    'sem_clarify_pending': '目前有一則待釐清的任務還沒有決定（要另外新增，還是調整既有任務），所以沒有建立或變更任何任務。請回覆那則訊息說明。',
    'clarify_existing': '好的，這次待釐清的新任務已關閉，沒有建立或變更任何任務。要調整既有任務，請告訴我是哪一項、要怎麼改；我會用既有的調整流程處理，不會自行猜是哪一項。',
    'title_unresolved': '你寫的新工作名稱無法在這則訊息中逐字確認，沒有任何變更；先前待釐清的那則訊息仍然有效。請「回覆」那則訊息，直接寫出新的工作名稱，或只寫「另外新增」沿用原名稱。',
    'clarify_retry': '我無法確定你的選擇（要另外新增，還是調整既有任務），所以沒有建立或變更任何任務；先前待釐清的那則訊息仍然有效。請「回覆」那則訊息，明確說明要「另外新增」還是「調整既有任務」。',
    # Earlier steps used up the time budget, so the write was never started: a retry is safe.
    'too_slow': '這則指派前面的處理花了太多時間，已超過安全時限，所以這次沒有開始建立任務，也沒有任何變更。請稍後重新送出同一則指派。',
}
FIELD_NAME = task_semantic.FIELD_NAME


def safe_title(title):
    """The stored title as one inert line: whitespace collapsed, length bounded, markdown escaped and every mention form
    (@everyone/@here, <@user>, <@&role>, <#channel>) broken so it can neither format the receipt nor ping anybody."""
    return _safe_title(title)


def saved_text(store, scope, task):
    """The receipt of a PERSISTED task row (scoped and verified by the caller, never model text): title, bold owner mention
    and the deadline as '2026/12/19 17:00' in the confirmed team zone (P51, shared formatter; a labelled UTC fallback when no
    zone is confirmed). A row that cannot be shown safely yields only the detail-free confirmation."""
    from team_storage.time_display import clock_for
    owner = str(task.get('owner_user_id') or '')
    due = str(task.get('due_at') or '')
    if not re.fullmatch(r'[0-9]+', owner) or not due:
        return T['confirmed']
    shown = clock_for(store, scope).format(due, missing=None)
    if shown is None:
        return T['confirmed']
    return T['saved_detail'].format(safe_title(task.get('title')), owner, shown)


def _trusted_plan(context, requester, tool):
    from .tools import tool_definitions
    plan = getattr(context, 'plan', None)
    if not isinstance(plan, ToolPlan) or plan.workflow != WORKFLOW or len(plan.calls) != 1:
        return False
    call = plan.calls[0]
    if (call.key, call.tool_name, call.arguments_digest) != ('task', tool, digest({})):
        return False
    if (requester or {}).get('task_command') != {'tool': tool}:
        return False
    scope = context.execution
    if (scope is None or scope.actor_kind != 'user' or context.resolve_operation is None
            or tool not in context.allowed_tools):
        return False
    return any(d['name'] == tool for d in tool_definitions(context))


def trusted_assign_plan(context, requester):
    """True only for the backend-saved, single-step ``task_nl_v1`` assign_task plan built by
    ``_Flow.offer``. The requester hint is a consistency check, never authority; user text and a
    model route never reach this. Anything else (v1 grammar plan, proposals, extra/missing steps,
    uninstalled or mode-unavailable tool) keeps the ordinary model-driven path. The write itself
    is still fully re-verified by execute_tool_result (plan digest, scope, live ACL, idempotency)."""
    return _trusted_plan(context, requester, 'assign_task')


def trusted_proposal_plan(context, requester):
    """Same gate for the backend-saved single-step create_task_proposal plan (routed free-form path)."""
    return _trusted_plan(context, requester, 'create_task_proposal')


async def read_back_row(store, scope, channel_id, *, timeout=5.0):
    """The sealed task row written by THIS exact event (same actor, same channel, source scope re-verified by
    td.event_replay), else None: absence, a foreign scope or any failure discloses nothing."""
    try:
        replay = await asyncio.wait_for(asyncio.to_thread(td.event_replay, store, scope, channel_id=str(channel_id)), timeout)
    except Exception:
        return None
    if isinstance(replay, dict) and replay.get('state') == 'completed' and isinstance(replay.get('task'), dict):
        return replay['task']
    return None


def receipt_for(store, scope, task):
    try:
        return saved_text(store, scope, task)
    except Exception:
        return T['confirmed']


async def settle_unconfirmed(store, scope, channel_id, *, timeout=5.0):
    """Text after an ambiguous trusted write. A cancelled worker thread may still commit, so absence stays 'unconfirmed'
    (no details); a verified, scoped read-back of the persisted row gets the normal receipt."""
    task = await read_back_row(store, scope, channel_id, timeout=timeout)
    return receipt_for(store, scope, task) if task is not None else T['unconfirmed']


def _leader(store, scope):
    from team_storage.authority import is_current_leader      # P49: the one shared role check
    with store.connection() as c:
        return is_current_leader(c, scope.team_id, scope.actor_id)


class _Flow:
    """Per-event helper bound to one TaskRuntime (no process-global state)."""

    def __init__(self, store, runtime, request, *, raw, ref, registry, installed, extract, owner_checker, fetch_member, routed=None,
                 bound=None, batch=None):
        self.store, self.rt, self.raw, self.ref = store, runtime, raw, ref
        self.batch = batch                  # P0-B: the model's CreateTasksBatchArgs (UNTRUSTED), handled by task_batch_flow
        self.bound = bound if isinstance(bound, dict) and bound.get('proposal_id') and type(bound.get('version')) is int else None   # P0-A
        self.base = runtime.context
        self.scope = self.base.execution
        self.channel, self.bot = str(request['channel_id']), str(request['bot_user_id'])
        self.reply = str(request.get('reply_to_message_id') or '') or None
        self.registry, self.installed = registry, installed
        # (``extract`` is accepted for call compatibility and ignored: there is no second model call and no NL fallback.)
        # The routing call judged request['question']; if the stored message changed since (user edited it while
        # the call ran) nothing routed may act on the new text.
        mention = re.compile(r'<@!?' + re.escape(str(request.get('bot_user_id'))) + '>')
        asked = request.get('question')
        self.same_message = asked is None or mention.sub('', raw).strip() == mention.sub('', str(asked)).strip()
        self.owner_checker, self.fetch_member = owner_checker, fetch_member
        self.origin = {'kind': 'channel', 'channel_id': self.channel}
        # P41: an UNTRUSTED (Candidate, meta) already produced by the routing call; no second model call.
        self.routed = routed if (isinstance(routed, tuple) and len(routed) == 2 and isinstance(routed[0], Candidate)) else None
        # The UNTRUSTED semantic frame of the same routing call (None for legacy callers: legacy behaviour).
        meta = self.routed[1] if self.routed is not None else None
        self.frame = meta.get('frame') if isinstance(meta, dict) and isinstance(meta.get('frame'), dict) else None

    # ------------------------------------------------------------ small helpers
    def say(self, key, *fmt):
        self.rt.status_text = T[key].format(*fmt) if fmt else T[key]
        self.rt.outcome = {'kind': 'fixed', 'key': key}
        return self.rt

    def saved(self, task):
        self.rt.status_text = saved_text(self.store, self.scope, task)
        self.rt.outcome = {'kind': 'fixed', 'key': 'saved'}
        return self.rt

    def origin_replay(self, task):
        """A task another trusted entry already made from THIS origin message and that is the same assignment: its factual receipt,
        or - when it is closed - a fixed note that says so (never "created")."""
        return self.say('origin_closed') if str(task.get('status')) in CLOSED else self.saved(task)

    def inv(self):
        return WriteInvocation(self.scope, BoundOperation('task-nl:' + self.scope.event_key, self.ref.id), self.base.provenance.snapshot())

    def ref_owner(self, candidate):
        """The Discord id behind the model's ``owner_ref``, redeemed ONLY from the one Member Context this very request built (exact
        ref, same scope), else None (no ref, no context, another scope or a ref that was never issued: nothing is guessed).
        It is an identity READING, never evidence: callers may only use it for a preview that still needs the leader's check mark."""
        ref = getattr(candidate, 'owner_ref', None)
        pins = getattr(self.base, 'member_pins', None)
        if ref is None or pins is None or self.scope is None:
            return None
        try:
            self.base.require_capabilities()
            return pins.redeem(member_key(self.scope), ref)
        except Exception:
            return None

    async def resolve(self, owner, deadline, slot):
        """The trusted ingress' P15 calls (the public ``resolve_task_fields`` stays what v1 commands and tools use).
        A date alone is pure local P15 (sealed OWNER_REQUIRED owner part, no Discord; the gate-only result is never shown
        or written from here, every later step re-checks actor/ACL first, see resolve_deadline_local); otherwise the owner
        is looked up exactly (a strict mention reads ONE member, only a name/alias walks the roster; see resolve_trusted)."""
        base = self.base
        base.require_capabilities()
        if base.task_resolver is None or base.execution is None or base.provenance is None:
            raise StorageError('TOOL_NOT_AVAILABLE')
        if deadline and not owner:
            return await base.task_resolver.resolve_deadline_local(TRUSTED_INGRESS, base.execution, base.provenance,
                                                                   base.authorize_sources, deadline, slot=slot)
        return await base.task_resolver.resolve_trusted(TRUSTED_INGRESS, base.execution, base.provenance,
                                                        base.authorize_sources, owner, deadline, slot=slot)

    def observe(self, ids):
        return self.base.observe_resources(self.scope, self.base.provenance, self.base.authorize_sources, tuple(ids))

    async def ask(self, out):
        self.rt.status_text = await asyncio.to_thread(td.question_text, self.store, self.scope.team_id, out['root'],
                                                      out['question_version'])
        self.rt.question = {'root': out['root'], 'version': out['question_version']}
        self.rt.outcome = {'kind': 'question', 'root': out['root']}
        return self.rt

    async def offer(self, tool, inner, default_key):
        if tool not in self.installed:
            return self.rt                     # never fake a capability the team has not installed
        runtime = self.rt

        async def handler(invocation, payload):
            try:
                return await inner(invocation, payload)
            except Exception:
                # The step RAN and failed: truthful failure text; the typed error still propagates.
                runtime.status_text = T['assign_failed'] if tool == 'assign_task' else T['proposal_failed']
                runtime.preview = None
                raise
        plan = await asyncio.to_thread(save_plan, self.store, self.scope, WORKFLOW, [PlannedCall.from_arguments('task', tool, {})])
        service = TOOL_SERVICES[tool]
        self.rt.status_text = T[default_key]   # neutral/truthful unless the service really changes state
        self.rt.context = replace(self.base, registry=self.registry, allowed_tools=self.base.allowed_tools | {tool},
            services={**self.base.services, service: Service(SERVICE_VERSION, 'write', handler, resource_results=False)},
            plan=plan, resolve_operation=partial(resolve_plan_step, self.store))
        self.rt.requester_hint = {'task_command': {'tool': tool}}
        return self.rt

    async def grant(self, required):
        access = await self.base.authorize_sources(required)
        if type(access) is not SourceAccessResult:
            raise StorageError('PERMISSION_UNVERIFIED')
        access.require(required)

    async def leader(self):
        return await asyncio.to_thread(_leader, self.store, self.scope)

    # ------------------------------------------------------------ entry
    async def run(self):
        # Same event again (crash/restart/redelivery): replay what THIS event already did, before any
        # focus resolution (whose question/version may have moved because of this very event).
        replay = await asyncio.to_thread(td.event_replay, self.store, self.scope, channel_id=self.channel)
        if replay is not None:
            if replay['state'] == 'completed':
                return self.saved(replay['task'])
            if replay['state'] == 'question':
                if replay.get('auto_commit') is True and not replay.get('missing'):
                    # ``auto_commit`` is set ONLY by ``td.event_replay`` for the untouched, complete AUTO ``open`` revision of THIS
                    # event that ``auto_commit_ok`` accepts (never an answer / correction / resume / refresh, never a review
                    # draft): its commit was not finished by another attempt of the SAME event (a concurrent delivery, a crash, a
                    # held attempt). It is never re-shown as a draft (that would contradict - and could win over - the task the
                    # other attempt persists): the very same writer is re-entered through the saved plan, with all its own
                    # checks, idempotently (whichever attempt commits second replays the persisted task).
                    out = await self.offer_assign(replay['root'], replay['version'])
                    if out.requester_hint:
                        return out
                return await self.ask(replay)      # re-render + re-bind; usable only after a NEW real ACK
            if replay['state'] == 'refused':
                return self.say('refused')         # demoted since this event acted: no proposal fallback
            if replay['state'] == 'clarified_existing':
                return self.say('clarify_existing')    # this very event already closed the clarification (nothing was written)
            return self.say('cancelled')
        if not self.same_message:
            return self.say('sem_changed')         # edited after it was judged: no draft, no follow-up, no write
        if self.batch is not None:
            from . import task_batch_flow          # P0-B: one message, several independent jobs (own shared group service)
            return await task_batch_flow.run(self)
        # The confirmation control: an explicit Reply whose whole body is the check mark. It is an authorization
        # control (no model, no sentence format); anything it does not validly target falls through unchanged.
        if self.reply and td.confirm_text(self.raw, self.bot):
            confirmed = await task_semantic.confirm(self)
            if confirmed is not None:
                return confirmed
        if self.frame is None:
            return self.rt                         # not routed: the routing call (with its frame) decides everything else
        # Drafts waiting for a field or for the confirmation Reply. Whether THIS message relates to one (and whether it is
        # a new request, a follow-up, a cancel, a pause or a resume) is decided by the model's frame, never by wording.
        pending = await asyncio.to_thread(td.semantic_pending, self.store, self.scope, channel_id=self.channel,
                                          reply_to_message_id=self.reply)
        out = await task_semantic.handle(self, pending)
        return self.rt if out is None else out

    def guard(self, focus):
        """The shared focus decision (Reply or implicit) is re-run inside the writer's transaction with the SAME evidence."""
        evidence, wanted = getattr(self, 'sel', ('', 'any'))
        return td.default_guard(self.store, self.scope, channel_id=self.channel, evidence=evidence, field=wanted,
                                reply=focus.get('via') == 'reply')

    # ------------------------------------------------------------ writers
    async def offer_assign(self, root, version, *, evidence_id=None, reply=None, field=None, confirm=False, guard=None):
        base, runtime, flow = self.base, self.rt, self

        async def revalidate(slot):
            base.require_capabilities()
            return await base.task_resolver.revalidate(base.execution, base.provenance, base.authorize_sources, slot=slot)

        async def handler(invocation, payload):
            if payload != {}:
                raise StorageError('INVALID_ARGUMENT')
            call = td.assign_with_checks(
                flow.store, invocation, root, version, bot_user_id=flow.bot, resolve=flow.resolve, revalidate=revalidate,
                recapture=partial(recapture_own_message, flow.store, base.execution, base.provenance, base.authorize_sources),
                owner_checker=flow.owner_checker, fetch_member=flow.fetch_member, authorize=base.authorize_sources,
                snapshot=base.provenance.snapshot, evidence_id=evidence_id, reply_to_message_id=reply, observe=flow.observe,
                confirm=confirm, include=base.provenance.include, guard=guard)
            try:
                out = await call
            except StorageError:
                if confirm and not await asyncio.to_thread(td.root_intact, flow.store, flow.scope, root):
                    runtime.status_text = T['sem_edited']      # distinct from a permission/verification failure
                    return ToolResult('needs_clarification', {'state': 'needs_clarification'})
                raise
            if out['state'] == 'existing_task':
                runtime.status_text = T['existing']
                return ToolResult('needs_clarification', {'state': 'existing_task'})
            if out['state'] == 'origin_conflict':
                # Another trusted entry already made a DIFFERENT assignment (owner/due) from this very origin message: explicit
                # conflict, nothing written or changed (never a silent loss, never a second task).
                runtime.status_text = T['origin_conflict']
                return ToolResult('needs_clarification', {'state': 'origin_conflict'})
            if out['state'] != 'completed' and confirm and out.get('field') in FIELD_NAME:
                # A sealed field of the confirmed draft went stale (e.g. the deadline passed): clear ONLY that field,
                # keep the rest, and re-ask with the new preview. The confirmation wrote nothing.
                fresh = await asyncio.to_thread(td.refresh_semantic, flow.store, invocation, root, version, reply_to_message_id=reply)
                runtime.status_text = await asyncio.to_thread(td.question_text, flow.store, flow.scope.team_id, fresh['root'],
                                                              fresh['question_version'])
                runtime.question = {'root': fresh['root'], 'version': fresh['question_version']}
                runtime.outcome = {'kind': 'question', 'root': fresh['root']}
                return ToolResult('needs_clarification', {'state': 'needs_clarification'})
            if out['state'] != 'completed':
                bad = out.get('field')                 # the field that ACTUALLY failed, if known
                runtime.status_text = (T['field_unresolved'].format(*FIELD_NAME[bad]) if bad in FIELD_NAME
                                       else T['assign_failed'])
                return ToolResult('needs_clarification', {'state': 'needs_clarification'})
            task = out['task']
            runtime.outcome = {'kind': 'task', 'task_id': task['id']}
            # Public text: no owner ACL/activation detail (leader-only via leader_risk_status).
            runtime.status_text = (T['origin_closed'] if out.get('origin_replay') and str(task.get('status')) in CLOSED
                                   else saved_text(flow.store, flow.scope, task))
            return ToolResult('completed', {'state': 'task_saved'}, resource_ids=(task['id'],))
        return await self.offer('assign_task', handler, 'not_run')

    async def offer_proposal(self, title, owner_text, deadline_text, *, proposal=None):
        base, runtime, flow = self.base, self.rt, self

        async def handler(invocation, payload):
            if payload != {}:
                raise StorageError('INVALID_ARGUMENT')
            owner = due = binding = None
            if owner_text or deadline_text:
                view = await flow.resolve(owner_text, deadline_text, PROPOSAL_SLOT)
                if getattr(view, 'resolution_id', None) is None:
                    if getattr(view, 'reason_code', None) not in DB_ONLY_REASONS:
                        raise StorageError('PERMISSION_UNVERIFIED')   # never a write on permission/transient refusal
                else:
                    owner = view.owner_user_id if owner_text else None
                    due = view.due_at if deadline_text else None
                    binding = tp.ProposalResolution(PROPOSAL_SLOT, flow.origin, owner_text, deadline_text)
            fresh = replace(invocation, provenance=base.provenance.snapshot())
            await flow.grant(tuple(sorted(set(fresh.provenance.source_ids) | set(flow.scope.source_ids))))
            if proposal is None:
                out = await asyncio.to_thread(tp.create_proposal, flow.store, fresh, evidence_id=flow.ref.id, title=title,
                                              owner_user_id=owner, due_at=due, resolution=binding)
            else:
                changes = {k: v for k, v in (('owner_user_id', owner), ('due_at', due)) if v is not None}
                if not changes:
                    field = 'owner' if owner_text else 'deadline'
                    runtime.status_text = T['field_unresolved'].format(*FIELD_NAME[field])
                    return ToolResult('needs_clarification', {'state': 'needs_clarification'})
                implicit = flow.guard(proposal)       # None for an explicit Reply
                out = await asyncio.to_thread(tp.update_proposal, flow.store, fresh, proposal['proposal_id'],
                                              proposal['version'], evidence_id=flow.ref.id, changes=changes, resolution=binding,
                                              guard=(lambda c: implicit(c, 'proposal', proposal['proposal_id'])) if implicit else None)
            runtime.outcome = {'kind': 'proposal', **out}
            # P51: the display zone is chosen ONCE here, shown in the text and pinned into the sealed binding (display only)
            zone = await asyncio.to_thread(tf.display_zone, flow.store, flow.scope)
            runtime.preview = {'proposal_id': out['proposal_id'], 'version': out['version'], 'display_zone': zone}
            runtime.status_text = await asyncio.to_thread(partial(tf.preview_text, flow.store, flow.scope.team_id,
                                                                  out['proposal_id'], out['version'], display_zone=zone))
            return ToolResult('needs_clarification' if out['missing_fields'] else 'completed',
                              {'state': out['state'], 'missing_fields': out['missing_fields']}, resource_ids=(out['proposal_id'],))
        return await self.offer('create_task_proposal', handler, 'not_run')



async def handle(store, runtime, request, **kwargs):
    """Build-time refusals are reported with a fixed truthful text (never the model's claim)."""
    base = runtime.context
    try:
        flow = _Flow(store, runtime, request, **kwargs)
        return await flow.run()
    except Exception as exc:   # StorageError, resolver/REST/timeout...: never a raw error/secret to users
        logging.warning('[tasks] task step refused (%s)', type(exc).__name__)
        runtime.context, runtime.requester_hint = base, {}          # no task tool offered after a refusal
        runtime.question, runtime.preview = None, None
        routed = kwargs.get('routed')
        frame = routed[1].get('frame') if (isinstance(routed, tuple) and len(routed) == 2 and isinstance(routed[1], dict)) else None
        if frame is None and not td.confirm_text(kwargs.get('raw') or '', str(request.get('bot_user_id'))):
            runtime.status_text, runtime.outcome = None, None       # nothing was decided: ordinary QA is not blocked
            return runtime
        runtime.status_text, runtime.outcome = T['refused'], {'kind': 'fixed', 'key': 'refused'}
        return runtime
