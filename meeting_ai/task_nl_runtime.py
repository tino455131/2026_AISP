"""Natural-language task ingress (P38-B), called by task_runtime ONLY after the strict v1 grammar
did not match. Same channel-only, @Bot/reply-only, actor-captured, fresh-ACL boundary.

Order per event:
1. explicit resume phrase -> unique paused flow (or ask which);
2. combined focus (directive flows + proposal previews; explicit reply wins, never 'latest');
3. a field-relevant answer/correction/cancel continues that target (P42: chosen by team_storage.focus_policy and
   re-decided inside the write transaction); queries/new tasks change nothing, only an explicit pause control or a
   definite non-question topic switch writes ONE scoped barrier, then ordinary QA;
4. otherwise, only for likely task wording, ONE structured-candidate extraction; the candidate is
   never authority (team_storage.task_intent + leader role + sealed P15 decide).
Writes happen only through: backend flow-ledger transitions (no task), the unchanged
create_task_proposal / assign_task modules with EMPTY arguments via a saved backend plan.
Every refusal sets a fixed truthful text, so the model can never claim a task was created.
"""
import asyncio
import json
import logging
from dataclasses import replace
from functools import partial

from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError, digest
from team_storage.tool_plan import ToolPlan
from team_storage.task_intent import (Candidate, DirectiveMatch, body_bounds, classify_followup, decide, ground, is_deictic,
                                      greeting_switch, is_resume, match_directive, task_cues)
from team_storage.task_resolution import DB_ONLY_REASONS
from team_storage.tool_operations import BoundOperation
from team_storage.tool_plan import PlannedCall, resolve_plan_step, save_plan
from team_storage import focus_policy as fp, task_directive as td, task_focus as tf, task_proposals as tp
from .evidence import recapture_own_message
import re

from .intent_router import analyze, ground_body, is_read_request, TRIGGER_WORDS
from . import task_semantic
from .task_contract import SERVICE_VERSION, TOOL_SERVICES
from .task_resolution_runtime import TRUSTED_INGRESS
from .task_nl_parser import extract_task_candidate
from .tool_context import WriteInvocation
from .tool_contract import Service, ToolResult

WORKFLOW = 'task_nl_v1'
PROPOSAL_SLOT = 0
# Likely task wording: only these reach the model extractor (ordinary QA never does).
TRIGGERS = TRIGGER_WORDS
# Deterministic prefilter: only these (or a matched relation pattern) justify a model call.
STRONG = ('指派', '交給', '交由', '分配', '分派', '提案', '提議')
QUESTION = ('?', '？', '嗎', '呢', '誰', '什麼', '怎麼', '如何', '哪', '幾')

T = {
    'parser': '目前無法可靠解析這句話，沒有建立任務或提案。',
    'uncertain': '我無法確定這句話裡「工作」和「主責」的對應關係，沒有建立任務。',
    'update': '修改或改派既有任務在這個版本還不支援，沒有任何變更。',
    'existing': '已經有同名的正式任務；這個版本還不支援改派或修改既有任務，沒有建立重複任務，也沒有任何變更。'
                '若真的要另外新建一個，請寫「把另一個〇〇任務交給 @成員」。',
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
    'field_unresolved': '這個{}目前無法唯一確認（例如名字有多人符合、只有日期沒有時間或時間已過），沒有變更。{}',
    'cancelled': '好的，已取消這次指派，沒有建立正式任務。',
    'stop_proposal': '好的，之後一般短回覆不會再自動補這則提案；提案本身沒有變更（撤銷提案仍需組長）。',
    'no_resume': '目前沒有可以回到的暫停任務。',
    'pause_set': '好的，已暫停：之後一般的簡短回覆不會再自動補進先前的任務或提案，沒有任何變更。要繼續請用 Discord「回覆」那則問題，或說「回到任務」。',
    'refused': '這次沒有建立或變更任務：必要的權限、成員或來源確認沒有通過（可能已變更或暫時無法確認），請稍後再試。',
    'assign_failed': '沒有建立正式任務：必要的確認沒有通過（權限、成員、來源或期限可能已變更）。',
    'not_run': '這次沒有執行建立任務或提案的步驟，所以沒有建立正式任務或提案。',
    'proposal_failed': '沒有建立或更新提案：必要的確認沒有通過。',
    'stop_not_owner': '只有提出這則提案預覽的人可以停止自動補欄位；這裡也不能撤銷提案。沒有任何變更。',
    'blocked': '目前無法確認你要補的是哪一則任務或提案（有資料驗證沒有通過），沒有任何變更。請用 Discord「回覆」那一則訊息。',
    # The ONE receipt of a persisted formal task (direct, confirmation, replay, read-back): exactly four lines.
    'saved_detail': '工作：{}\n主責：**<@{}>**\n期限：{}\n已確認依這則組長指令保存正式任務。後續提醒尚未在此版本啟動。',
    'paused': '有暫停中的待補指派，這則沒有補進去，沒有任何變更。請用 Discord「回覆」那則問題，或說「回到任務」。',
    'wrong_field':'要補或修改的欄位，對不上目前待補的項目，沒有任何變更。要修改已填的欄位或補其他項目，請用 Discord「回覆」那則問題。',
    'need_title': '我無法從原文確認要做的「工作」是什麼，沒有建立提案。請直接寫出工作名稱。',
    # Deadline hit while the trusted assignment write was in flight: neither success nor failure is known.
    'unconfirmed': '這則指派的處理逾時，結果目前無法確認，我沒有重送。請先向管理者確認這項任務是否已建立，不要立刻重複指派。',
    'confirmed': '已確認依這則組長指令保存正式任務。後續提醒尚未在此版本啟動。',
    # Semantic (free-form) drafts: honest, fixed wording; nothing here ever claims a task exists.
    'sem_not_ready': '這份草稿還缺少欄位，現在回覆 ✅ 不會建立任務，沒有任何變更。請先補齊預覽上寫著缺少的欄位。',
    'sem_edited': '原本那則訊息在預覽之後被編輯或刪除了，所以沒有建立任務，也沒有任何變更。請重新送出新的需求。',
    'sem_stale': '這份預覽已經更新、失效或被取消，沒有建立任務，也沒有任何變更。請回覆最新的預覽訊息。',
    'sem_no_field': '我沒能從這句話確定要補哪個欄位，沒有任何變更。可以換個說法再補一次，或直接回覆預覽訊息。',
    # Earlier steps used up the time budget, so the write was never started: a retry is safe.
    'too_slow': '這則指派前面的處理花了太多時間，已超過安全時限，所以這次沒有開始建立任務，也沒有任何變更。請稍後重新送出同一則指派。',
}
FIELD_NAME = {'owner': ('主責', '請再說明是哪位成員。'), 'deadline': ('期限', '請再說明日期與時間。')}


def likely_task(raw):
    return any(word in (raw or '') for word in TRIGGERS)


def shaped(raw, bot):
    """Deterministic, model-free: does the full text match a reviewed relation rule (any slot order)?"""
    try:
        return isinstance(match_directive(raw, bot_user_id=bot), DirectiveMatch)
    except ValueError:
        return False


def taskish(raw, bot):
    """Would this message plausibly act on a task? (Otherwise a refusal must not replace QA.)"""
    return (likely_task(raw) or is_resume(raw, bot_user_id=bot) or shaped(raw, bot)
            or classify_followup(raw, bot_user_id=bot, missing_fields=td.FIELDS).kind != 'unrelated')


def safe_title(title):
    """The stored title as one inert line: whitespace collapsed, length bounded, markdown escaped and every mention form
    (@everyone/@here, <@user>, <@&role>, <#channel>) broken so it can neither format the receipt nor ping anybody."""
    text = re.sub(r'\s+', ' ', str(title or '')).strip()[:200]
    text = re.sub(r'([\\*_~`|])', r'\\\1', text)
    return text.replace('@', '@​').replace('<', '<​')


def saved_text(store, scope, task):
    """The receipt of a PERSISTED task row (scoped and verified by the caller, never model text): title, bold owner mention
    and the absolute deadline as local ISO time with seconds and offset in the confirmed project zone. Without a confirmed
    zone the UTC instant is shown as such. A row that cannot be shown safely yields only the detail-free confirmation."""
    from datetime import timezone
    from zoneinfo import ZoneInfo
    from team_storage.task_resolution import SettingsProof, event_instant, parse_instant, read_settings_proof
    owner = str(task.get('owner_user_id') or '')
    due = str(task.get('due_at') or '')
    if not re.fullmatch(r'[0-9]+', owner) or not due:
        return T['confirmed']
    try:
        with store.connection() as c:
            proof = read_settings_proof(c, store, scope.team_id, event_instant(scope.event_key), now=parse_instant(store.now()))
        if not isinstance(proof, SettingsProof):
            raise ValueError('zone')
        shown = parse_instant(due).astimezone(ZoneInfo(proof.timezone)).isoformat(sep=' ', timespec='seconds') + '（' + proof.timezone + '）'
    except Exception:
        try:
            shown = parse_instant(due).astimezone(timezone.utc).isoformat(sep=' ', timespec='seconds') + '（UTC）'
        except Exception:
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


async def read_back_task(store, scope, channel_id, *, timeout=5.0):
    return await read_back_row(store, scope, channel_id, timeout=timeout) is not None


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


def _proposal_missing(store, team, proposal_id):
    with store.connection() as c:
        row = c.execute('SELECT missing_fields FROM task_proposals WHERE id=? AND team_id=?', (proposal_id, team)).fetchone()
    names = json.loads(row['missing_fields']) if row else []
    return [{'owner': 'owner', 'due_at': 'deadline'}[n] for n in names if n in ('owner', 'due_at')]


def _leader(store, scope):
    with store.connection() as c:
        row = c.execute("SELECT leader_user_id FROM teams WHERE id=? AND state='active'", (scope.team_id,)).fetchone()
    return bool(row and row[0] == scope.actor_id)


# Fixed refusals of the deterministic follow-up path that production hands to the model's task_request call instead.
SOFT = frozenset({'not_field', 'field_unresolved', 'wrong_field', 'name_reply', 'pick', 'paused', 'uncertain', 'parser', 'need_title'})


class _Flow:
    """Per-event helper bound to one TaskRuntime (no process-global state)."""

    def __init__(self, store, runtime, request, *, raw, ref, registry, installed, extract, owner_checker, fetch_member, routed=None):
        self.store, self.rt, self.raw, self.ref = store, runtime, raw, ref
        self.base = runtime.context
        self.scope = self.base.execution
        self.channel, self.bot = str(request['channel_id']), str(request['bot_user_id'])
        self.reply = str(request.get('reply_to_message_id') or '') or None
        self.registry, self.installed = registry, installed
        self.extract = extract or extract_task_candidate
        self.production = extract is None          # an injected extractor = offline legacy behaviour (tests)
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
        # Task-like wording: a trigger word, a reviewed relation rule in any slot order, or a routed candidate.
        self.task_like = self.routed is not None or likely_task(raw) or shaped(raw, self.bot)

    # ------------------------------------------------------------ small helpers
    def say(self, key, *fmt):
        self.rt.status_text = T[key].format(*fmt) if fmt else T[key]
        self.rt.outcome = {'kind': 'fixed', 'key': key}
        return self.rt

    def saved(self, task):
        self.rt.status_text = saved_text(self.store, self.scope, task)
        self.rt.outcome = {'kind': 'fixed', 'key': 'saved'}
        return self.rt

    def inv(self):
        return WriteInvocation(self.scope, BoundOperation('task-nl:' + self.scope.event_key, self.ref.id), self.base.provenance.snapshot())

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
                self.rt.outcome = {'kind': 'task', 'task_id': replay['task']['id'], 'replayed': True}
                return self.saved(replay['task'])
            if replay['state'] == 'question':
                return await self.ask(replay)      # re-render + re-bind; usable only after a NEW real ACK
            if replay['state'] == 'refused':
                return self.say('refused')         # demoted since this event acted: no proposal fallback
            return self.say('cancelled')
        if not self.same_message:
            return self.say('sem_changed')         # edited after it was judged: no draft, no follow-up, no write
        # The confirmation control: an explicit Reply whose whole body is the check mark. It is an authorization
        # control (no model, no sentence format); anything it does not validly target falls through unchanged.
        if self.reply and td.confirm_text(self.raw, self.bot):
            confirmed = await task_semantic.confirm(self)
            if confirmed is not None:
                return confirmed
        # P42 (focus_policy.transition): an explicit pause CONTROL persists the paused state (ONE barrier row, nothing is
        # mutated). A bare greeting is only a CANDIDATE genuine switch: it is confirmed after the native tools ran
        # (task_runtime.settle_pause), never before; queries, history/help and new tasks never pause anything.
        if not self.reply and fp.control(self.raw, self.bot) == 'pause':
            if await asyncio.to_thread(td.apply_event, self.store, self.scope, channel_id=self.channel, kind='control_pause'):
                return self.say('pause_set')
        elif (not self.reply and greeting_switch(self.raw, bot_user_id=self.bot)
                and await asyncio.to_thread(td.has_live_focus, self.store, self.scope, channel_id=self.channel)):
            self.rt.pause_pending = True
        # Semantic drafts (free-form requests waiting for a field or for the confirmation Reply). Whether THIS
        # message relates to one is decided by the routing call's frame, never by sentence classification.
        pending = await asyncio.to_thread(td.semantic_pending, self.store, self.scope, channel_id=self.channel,
                                          reply_to_message_id=self.reply)
        drafts = [p for p in pending if p['semantic']]
        if self.frame is not None:
            out = await task_semantic.handle(self, pending)
            if out is task_semantic.LEGACY:
                drafts = []                        # a proven AND resolvable direct directive keeps its legacy path
            elif out is not None:
                return out
            elif await self.leader() or self.frame.get('stance') not in ('directive', 'suggestion'):
                # leaders: the semantic judgement is final (no legacy write path); a member keeps the member
                # proposal path only for a directive/suggestion, never for negation/report/quote/question text
                return self.rt
        elif drafts:
            return self.rt                         # not (yet) decided: the routing call decides, nothing paused/changed
        if is_resume(self.raw, bot_user_id=self.bot):
            out = await asyncio.to_thread(td.resume_unique, self.store, self.inv(), evidence_id=self.ref.id,
                                          bot_user_id=self.bot, channel_id=self.channel)
            if out['state'] == 'flow':
                return await self.ask(out)
            return self.say('pick' if out['state'] == 'ambiguous' else 'no_resume')
        probe = classify_followup(self.raw, bot_user_id=self.bot, missing_fields=td.FIELDS)
        wanted = probe.kind if probe.kind in td.FIELDS else 'any'
        span_text = self.raw[probe.span.start:probe.span.end] if getattr(probe, 'span', None) else ''
        self.sel = (fp.Evidence(self.raw, self.bot, (span_text,), None, probe.kind in td.FIELDS), wanted)   # re-decided by writers
        focus = await asyncio.to_thread(td.select_task_focus, self.store, self.scope, channel_id=self.channel,
                                        reply_to_message_id=self.reply, field=wanted, evidence=self.sel[0])
        if focus['state'] == 'conflict':
            return self.say('pick')                # a Reply names ONE target but the text names another: never fill/cancel
        if self.reply and focus['state'] not in ('none', 'flow', 'proposal'):
            return self.say('stale')
        if focus['state'] == 'blocked':
            if probe.kind != 'unrelated':
                return self.say('blocked')         # a default WRITE target cannot be proven: fail closed
            focus = {'state': 'none'}              # ordinary QA is unaffected by a corrupt old row
        if focus['state'] == 'unbound' and probe.kind != 'unrelated':
            return self.say('sem_no_field')        # extra unbound wording and no title evidence: no implicit update
        if focus['state'] == 'unbound':
            focus = {'state': 'none'}
        if focus['state'] in ('suppressed', 'stale'):
            # A pause barrier / an edited or expired target hides the only match: a field-like answer changes nothing and
            # never falls back to another target; a query or unrelated message simply goes on (focus untouched).
            if probe.kind != 'unrelated':
                return self.say('paused' if focus['state'] == 'suppressed' else
                                'sem_edited' if focus.get('reason') == 'edited' else 'sem_stale')
            focus = {'state': 'none'}
        if focus['state'] == 'flow' and focus.get('semantic'):
            # Confirmation drafts are only ever handled by the semantic path (never by sentence classification).
            if self.reply:
                return self.rt
            focus = {'state': 'none'}
        if focus['state'] == 'none' and not self.reply and probe.kind in td.FIELDS:
            # A field answer/correction that matches NO live target's missing field (e.g. 主責改成小華
            # when the owner is already filled): if anything is pending, say so; never let QA claim it.
            live = await asyncio.to_thread(td.select_task_focus, self.store, self.scope, channel_id=self.channel, field='any')
            if live['state'] != 'none':
                return self.say('wrong_field')
            if await asyncio.to_thread(td.has_paused_flow, self.store, self.scope, channel_id=self.channel):
                return self.say('paused')          # no auto-resume, no field change, no QA claim
        if focus['state'] == 'flow':
            follow = classify_followup(self.raw, bot_user_id=self.bot, missing_fields=focus['missing'])
            if follow.kind == 'cancel':
                try:
                    await asyncio.to_thread(td.cancel_flow, self.store, self.inv(), focus['root'], focus['version'],
                                            evidence_id=self.ref.id, bot_user_id=self.bot,
                                            reply_to_message_id=self.reply if focus['via'] == 'reply' else None,
                                            guard=self.guard(focus))
                except StorageError as exc:
                    if str(exc.error_code) != 'VERSION_CONFLICT':
                        raise
                    return self.say('sem_stale')
                return self.say('cancelled')
            if follow.kind in td.FIELDS:
                if follow.explicit_reply_required and focus['via'] != 'reply':
                    return self.say('name_reply')
                return await self.flow_answer(focus, follow)
            if focus['via'] == 'reply' and not self.task_like:
                return self.say('not_field')
        elif focus['state'] == 'proposal':
            missing = await asyncio.to_thread(_proposal_missing, self.store, self.scope.team_id, focus['proposal_id'])
            follow = classify_followup(self.raw, bot_user_id=self.bot, missing_fields=missing)
            if follow.kind == 'cancel':
                if focus.get('requester_id') != self.scope.actor_id:
                    return self.say('stop_not_owner')
                guard = self.guard(focus)
                try:
                    await asyncio.to_thread(tf.stop_preview_focus, self.store, self.scope, delivery_id=focus['preview_delivery_id'],
                                            guard=(lambda c: guard(c, 'proposal', focus['proposal_id'])) if guard else None)
                except StorageError as exc:
                    if str(exc.error_code) != 'VERSION_CONFLICT':
                        raise
                    return self.say('sem_stale')
                return self.say('stop_proposal')
            if follow.kind in td.FIELDS:
                if follow.explicit_reply_required and focus['via'] != 'reply':
                    return self.say('name_reply')
                return await self.proposal_answer(focus, follow)
            if not self.task_like:
                return self.say('not_field') if focus['via'] == 'reply' else self.rt
        elif focus['state'] == 'ambiguous':
            if classify_followup(self.raw, bot_user_id=self.bot, missing_fields=td.FIELDS).kind != 'unrelated':
                return self.say('pick')
        out = await self.root(focus)
        # Nothing addressed: ordinary handling; no open draft/preview is changed (see the pause rules above).
        return self.rt if out is None else out

    def guard(self, focus):
        """The shared focus decision (Reply or implicit) is re-run inside the writer's transaction with the SAME evidence."""
        evidence, wanted = getattr(self, 'sel', ('', 'any'))
        return td.default_guard(self.store, self.scope, channel_id=self.channel, evidence=evidence, field=wanted,
                                reply=focus.get('via') == 'reply')

    # ------------------------------------------------------------ follow-ups
    async def flow_answer(self, focus, follow):
        text = self.raw[follow.span.start:follow.span.end]
        remaining = [f for f in focus['missing'] if f != follow.kind]
        reply = self.reply if focus['via'] == 'reply' else None
        # Pin THIS event's sealed P15 record for the answered field (a new event = new evidence/time).
        view = td._require_resolution(await self.resolve(text if follow.kind == 'owner' else '',
                                                         text if follow.kind == 'deadline' else '', td.SLOTS[follow.kind]))
        if getattr(view, 'owner_user_id' if follow.kind == 'owner' else 'due_at', None) is None:
            return self.say('field_unresolved', *FIELD_NAME[follow.kind])
        # Another filled field may have gone semantically stale (past deadline / departed owner):
        # record this valid answer, clear ONLY that field in a sealed revision, ask for it again.
        dead = await asyncio.to_thread(td.dead_fields, self.store, self.inv(), focus['root'], exclude=follow.kind)
        if remaining or dead:
            await self.grant(tuple(sorted(set(self.base.provenance.snapshot().source_ids) | set(self.scope.source_ids))))
            try:
                out = await asyncio.to_thread(td.record_answer, self.store, self.inv(), focus['root'], focus['version'],
                                              evidence_id=self.ref.id, bot_user_id=self.bot, reply_to_message_id=reply,
                                              guard=self.guard(focus))
            except StorageError as exc:
                if str(exc.error_code) != 'VERSION_CONFLICT':
                    raise
                return self.say('sem_stale')           # the shared focus decision changed before the write: nothing saved
            return await self.ask(out)
        return await self.offer_assign(focus['root'], focus['version'], evidence_id=self.ref.id, reply=reply,
                                       field=follow.kind, guard=self.guard(focus))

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
            runtime.status_text = saved_text(flow.store, flow.scope, task)
            return ToolResult('completed', {'state': 'task_saved'}, resource_ids=(task['id'],))
        return await self.offer('assign_task', handler, 'not_run')

    async def proposal_answer(self, focus, follow):
        text = self.raw[follow.span.start:follow.span.end]
        owner = text if follow.kind == 'owner' else ''
        deadline = text if follow.kind == 'deadline' else ''
        await self.observe((focus['proposal_id'],))
        return await self.offer_proposal(None, owner, deadline, proposal=focus)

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
            runtime.preview = {'proposal_id': out['proposal_id'], 'version': out['version']}
            runtime.status_text = await asyncio.to_thread(tf.preview_text, flow.store, flow.scope.team_id,
                                                          out['proposal_id'], out['version'])
            return ToolResult('needs_clarification' if out['missing_fields'] else 'completed',
                              {'state': out['state'], 'missing_fields': out['missing_fields']}, resource_ids=(out['proposal_id'],))
        return await self.offer('create_task_proposal', handler, 'not_run')

    # ------------------------------------------------------------ new root
    async def root(self, focus):
        """Deterministic prefilter BEFORE any model call:
        - a reviewed relation pattern matched (``shaped``): it is a task directive; any parser
          failure or disagreement gets FIXED text, never ordinary QA;
        - otherwise only strong task verbs (or 負責 outside a question) justify extraction; a
          question/ordinary wording stays ordinary QA, even with no key or a parser timeout."""
        if self.routed is not None:
            return await self.routed_root(focus)
        if self.production:
            return None     # production: the model's native task_request (with its frame) decides every natural-language root
        if not self.task_like or is_read_request(self.raw, self.bot):
            return None                         # clear read-only request: ordinary QA, no extraction
        bounds = body_bounds(self.raw, self.bot)
        body = self.raw[bounds[0]:bounds[1]] if isinstance(bounds, tuple) else ''
        shaped = isinstance(match_directive(self.raw, bot_user_id=self.bot), DirectiveMatch)
        question = any(q in body for q in QUESTION)
        strong = any(w in body for w in STRONG) or ('負責' in body and not question)
        if not shaped and not strong:
            return None
        task_firm = shaped or not question      # a failure here must not become a QA "success"
        self.rt.extracted = True                # the semantic route must not extract the same message again
        try:
            got = await self.extract(self.raw)
        except Exception:
            logging.warning('[tasks] NL candidate extraction failed')
            got = None
        candidate = got[0] if isinstance(got, tuple) and len(got) == 2 else None
        if not isinstance(candidate, Candidate):
            return self.say('parser') if task_firm else None
        meta = got[1]
        if candidate.intent not in ('assign', 'propose', 'update'):
            return self.say('uncertain') if shaped else None   # model disagrees with a matched pattern
        return await self.act(candidate, meta, focus, routed=False, firm=task_firm)

    async def routed_root(self, focus):
        """Semantic path: the candidate came from the routing call that already ran (no extra model
        call). Same ``act`` as the legacy extractor path; nothing here pauses older flows."""
        candidate, meta = self.routed
        return await self.act(candidate, meta, focus, routed=True, firm=False)

    async def act(self, candidate, meta, focus, *, routed, firm):
        """ONE decision for both paths: ``analyze`` re-derives intent from the FULL original text; the
        candidate (model) never authorizes. Questions/negation/quotes, titles without original evidence
        and updates create nothing; unproven associations ask; the routed lane never creates a proposal
        from model-only fields (explicit/deterministic member assignments still become proposals)."""
        result = analyze(self.raw, candidate, bot_user_id=self.bot)
        if result.action == 'update':
            return self.say('update') if (not routed or task_cues(self.raw, bot_user_id=self.bot)) else None
        if result.action == 'none':
            return self.say('need_title') if (firm and result.reason == 'NO_ORIGINAL_EVIDENCE') else None
        if result.action == 'ask' or (routed and result.action == 'proposal'):
            return self.say('uncertain')
        leader = await asyncio.to_thread(_leader, self.store, self.scope)
        if result.action == 'direct' and leader:
            return await self.open_directive(candidate, meta, result.decision, focus)
        if focus['state'] in ('flow', 'proposal') and focus.get('via') == 'reply':
            return self.say('not_field')        # a reply never silently starts an unrelated new item
        return await self.new_proposal(candidate, result.decision)

    async def open_directive(self, candidate, meta, decision, focus):
        selection = None
        if focus['state'] == 'proposal' and focus['via'] == 'reply':
            selection = {'via': 'reply', 'reply_to': self.reply}
        elif is_deictic(decision.match.title.text):
            selection = {'via': 'unique'}       # only a pointing title may use the unique own preview
        out = await td.open_with_checks(
            self.store, self.inv(), evidence_id=self.ref.id, candidate=candidate, candidate_meta=meta, bot_user_id=self.bot,
            channel_id=self.channel, resolve=self.resolve, snapshot=self.base.provenance.snapshot,
            authorize=self.base.authorize_sources, observe=self.observe, proposal_selection=selection)
        state = out['state']
        if state == 'open' and out['missing']:
            return await self.ask(out)
        if state == 'open':
            return await self.offer_assign(out['root'], out['version'])
        if state == 'completed':
            # The root key is THIS message: it already created its task (retry) => replay success.
            task = await asyncio.to_thread(td.find_replay, self.store, self.inv(), out['root'])
            if task is None:
                return self.say('refused')
            return self.saved(task)
        return self.say({'existing_task': 'existing', 'needs_title': 'needs_title', 'proposal_mismatch': 'mismatch',
                         'proposal_unavailable': 'proposal_gone'}.get(state, 'uncertain'))

    async def new_proposal(self, candidate, decision):
        """Every stored field is a relation span or a UNIQUE verbatim substring of the original
        message; anything the model invented is dropped (title missing => ask, no write)."""
        def grounded(value):
            span = ground_body(self.raw, self.bot, value)       # body bounds only; never the bot mention
            if span and re.fullmatch(rf'<@!?{self.bot}>', span.text):
                return ''
            return span.text if span else ''
        m = decision.match
        title = m.title.text if m else grounded(candidate.title)
        if not title or is_deictic(title):
            return self.say('need_title')
        owner = m.owner.text if m else grounded(candidate.owner_reference)
        deadline = (m.deadline.text if m.deadline else '') if m else grounded(candidate.deadline_text)
        return await self.offer_proposal(title, owner, deadline)


async def handle(store, runtime, request, **kwargs):
    """Build-time refusals are reported with a fixed truthful text (never the model's claim)."""
    base = runtime.context
    try:
        flow = _Flow(store, runtime, request, **kwargs)
        out = await flow.run()
        if (flow.production and flow.routed is None and not out.requester_hint and (out.outcome or {}).get('kind') == 'fixed'
                and out.outcome.get('key') in SOFT):
            # The deterministic follow-up did not recognise/resolve this phrasing: the routing call (with its
            # frame) decides instead of a fixed refusal. Nothing was written or changed.
            out.status_text, out.outcome = None, None
        return out
    except Exception as exc:   # StorageError, resolver/REST/timeout...: never a raw error/secret to users
        logging.warning('[tasks] natural-language task step refused (%s)', type(exc).__name__)
        runtime.context, runtime.requester_hint = base, {}          # no task tool offered after a refusal
        runtime.question, runtime.preview = None, None
        if not taskish(kwargs.get('raw') or '', str(request.get('bot_user_id'))):
            runtime.status_text, runtime.outcome = None, None       # ordinary QA is not blocked
            return runtime
        runtime.status_text, runtime.outcome = T['refused'], {'kind': 'fixed', 'key': 'refused'}
        return runtime
