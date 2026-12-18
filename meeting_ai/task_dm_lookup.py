"""P47 + P0-5/P0-6: lazy, task-only cross-channel lookup for a DM that names no channel.

The model sees ONE registry tool, ``list_tasks`` (the real TOOL10 module) plus two backend-authored local adapters,
``task_progress_lookup`` (TOOL08: the current leader reads any team task, the live owner only their own) and ``task_progress_report`` (TOOL07, the task owner). Nothing is discovered,
checked or read before the model calls one of them (a greeting costs nothing). Inside the call, four separate permission phases run,
each with its OWN live checker bounded to exactly the sources it needs (``TaskBinder.lazy(bounded) -> checker``); no grant is cached or
reused across them:

1. discovery - role-eligible task metadata only (``ops.list_candidates``: members see own/collaborating tasks, ``team_tasks``
   is leader-only), in the real sort order, until the page is full; no Discord call;
2. live check - every distinct source of the scanned rows, once each, bounded concurrency, actor + Bot via the production
   ``check_source_set``; a denied/unknown source simply hides every task that touches it (no name, no count, no error);
3. execution - the REAL TOOL10 service on a child context narrowed to the verified sources (its own tracker/audience);
4. tracking - ``track_result`` on a child narrowed again to the sources of the rows actually SHOWN (fresh live check of
   exactly those); only then does the page reach the model, and only those sources join the request's provenance.

Model arguments are never ids: the filters are TOOL10's own, and a continuation is an opaque handle the backend swaps back for
the sealed cursor of the page this user was last shown (``TaskBinder.continuation``, re-verified before any row is read).

P0-5/P0-6 (progress by name or position): the adapters take a STRUCTURED target only - ``title_query`` (the literal title or a
substring of it; the backend normalizes it, it never parses the user's sentence) or ``ordinal`` (a position on the page the user was
last SHOWN: a backend-rendered list or a numbered choice page, each numbered from 1) - never a task id, channel, ref, evidence or
confirmation. The backend resolves the target through the same four phases, then runs the REAL registered TOOL07/08 (unchanged
manifests and services) on a child narrowed to exactly that task's sources (all of them, for the progress read also the latest
update's), with the actor's own event and a fresh live check. A name that matches several visible tasks is answered by the backend
with numbered options (``<#channel>`` shown); the options are handed to the next turn through the existing list handoff (refs and task
ids only, NEVER the report text), and only a selection of that delivered, still valid page counts. A report is always a preview with
the human confirm buttons; it is never a write by itself and never follows another tool in the same turn.
"""
import asyncio
import json
import unicodedata
from dataclasses import replace
from functools import partial
from typing import Literal

from pydantic import Field

from team_storage import inquiries as inq
from team_storage import task_ops as ops
from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError
from team_storage.evidence import HistorySnapshot, ProvenanceTracker
from team_storage.tool_operations import user_scope
from .task_contract import ListTasksArgs
from .task_list_render import _clock, _line
from .task_services import LIST_BATCH, MAX_SCAN, PREVIEW_TEXT, STATUS_TEXT, _list_service, task_capabilities
from .tool_context import PrivateAudience
from .tool_contract import ToolArguments, ToolResult
from .tool_loop import LocalData, LocalTool
from .tools import execute_tool_result

LAZY_TOOLS = frozenset({'list_tasks'})
MAX_SOURCES = 30        # distinct sources one call may live-check; beyond it the call fails closed
CHECKS = 4              # concurrent live checks
MAX_MATCHES = 40        # title matches one lookup considers; more = ask for a fuller name
MAX_CHOICES = 5         # numbered options one ambiguity reply shows
READ, REPORT = 'read', 'report'
REAL_TOOL = {READ: 'get_task_progress', REPORT: 'record_task_progress'}

NEED_TARGET = '請告訴我是哪一筆任務：說出任務名稱，或先「列出任務」再用序號指定（兩種擇一）。'
NOT_FOUND = '找不到符合的任務（可能名稱不同、不在你的範圍，或你沒有權限查看）。可以先傳「列出任務」，再用清單上的名稱或序號指定。'
STALE = '這個序號已經無法對應：上一頁清單／選項已過期、已被新的頁面取代，或該任務已有變動。請先重新「列出任務」，再指定要哪一筆。'
BROAD = '符合的任務太多，無法確定是哪一筆。請提供更完整的任務名稱，或先「列出任務」再用序號指定。'
NOT_LEADER = '只有目前組長，或該任務的主責本人，可以查詢這項任務的進度。'
NOT_OWNER = '只有該任務的主責可以回報進度；這項任務不是由你主責，沒有建立任何預覽。'
NOT_REPORTABLE = '這項任務目前無法回報進度（已結束或暫停），沒有建立任何預覽。'
CHANGED = '任務剛剛有變動，沒有建立預覽也沒有查詢。請重新「列出任務」後再指定一次。'
UNREADABLE = '目前無法確認可以讀取這項任務的最新進度，沒有顯示任何內容。'
UNCLEAR = '無法唯一確認要查的任務，請重新指定。'
WRONG_CHOICE = {
    READ: '上一則選項是「回報進度」用的，我沒有保存你原本的回報內容。請重新傳送完整的回報內容並指定序號；若只是要查進度，請說出任務名稱。',
    REPORT: '上一則選項是「查進度」用的。要回報進度，請說出任務名稱，或先「列出任務」再用序號指定，並附上回報內容。'}


# ------------------------------------------------------------------------------------------------ model-facing adapters

class LookupArgs(ToolArguments):
    """task_progress_lookup. Exactly one of the two target fields is set; the other is null."""
    title_query: str | None = Field(description='the task name the user said (or a part of it); null when ordinal is used')
    ordinal: int | None = Field(description='position (from 1) on the last list/option page shown to the user; null when title_query is used')


class ReportArgs(LookupArgs):
    """task_progress_report: the same target, plus TOOL07's shareable content (never private text)."""
    progress_status: Literal['in_progress', 'blocked', 'completed']
    shared_text: str = Field(min_length=1, max_length=500, description='what the owner wants to SHARE with the leader (no private text)')
    blockers: str | None = Field(description='optional shareable blocker text')
    estimated_completion_at: str | None = Field(description='optional RFC 3339 ETA; never changes the due date')


INQUIRY_MANY = ('無法唯一確定你要回應的是哪一筆進度詢問；沒有記錄任何回覆。'
                '請用 Discord「回覆」功能直接回覆你要回應的那則提醒訊息，或說出任務名稱。')
INQUIRY_CONFLICT = '你回覆的提醒與你指定的任務不是同一筆；沒有建立預覽也沒有記錄回覆。請回覆正確的提醒，或不要回覆提醒、直接說出任務名稱。'
INQUIRY_NONE = '目前沒有等待你回覆的進度詢問（可能已回覆、任務已結束或有變動，或你沒有權限查看），沒有記錄任何回覆。'
INQUIRY_STALE = '你回覆的那則提醒已經失效（詢問已結束、任務有變動，或你已不是主責），沒有記錄任何回覆。'
INQUIRY_ACKED = ('已記錄你的回覆，這筆詢問不會再被視為未回覆。不過目前還沒有進度內容：請告訴我現在的進度（做到哪、是否有阻礙、預計何時完成），'
                 '我會先建立預覽，你按下確認後才會分享給組長；沒有確認前不會分享任何內容。')


class AckArgs(ToolArguments):
    """acknowledge_inquiry: only HOW the user answered; which inquiry is never a model argument."""
    reply_kind: Literal['acknowledged', 'partial', 'status_unclear']


ACK_TEXT = ('使用者正在回應系統發出的進度詢問／提醒，但只表示收到、只提供部分資訊，或狀態不明確、沒有完整進度內容時呼叫（例如只回「收到」）。'
            'reply_kind 只填回覆的性質：acknowledged＝只表示收到；partial＝只有部分資訊；status_unclear＝狀態不明確。不要填任何 id、任務名稱或頻道。'
            '後端依 Discord 回覆綁定或「唯一一筆」目前有權限的詢問記錄回覆、停止未回覆計時，並自己回覆下一步；這不是進度回報，也不會分享任何內容。'
            '與詢問無關的閒聊不要呼叫；有實際進度內容時改用 task_progress_report。')

LOOKUP_TEXT = ('現任組長（或該任務的主責本人，只限自己的任務）查某一筆任務最新已確認的共享進度；此工具不會替使用者提升權限。用 title_query（使用者說的任務名稱或其中一段字，原樣填入）或 ordinal（使用者以位置'
               '指稱上一則已送達清單／選項的第幾筆）二選一，另一個填 null；不要填任何 id、ref 或頻道。權限、同名多筆與序號是否有效都由後端判斷，'
               '同名時後端會直接回覆編號選項。只有 state=known 才說明進度；unknown 表示沒有可分享的回報，與無權查詢分開說明，不推測進度。回答時狀態一律用結果中的中文標籤，不要寫 in_progress 等代碼。')
REPORT_TEXT = ('任務主責為某一筆任務建立「進度預覽草稿」；使用者按確認按鈕前不會分享給組長。title_query／ordinal 的規則同 task_progress_lookup；'
               '唯一例外：系統提示有等待回覆的進度詢問（或使用者用 Discord 回覆提醒）且使用者沒有說任務名稱時，兩者都填 null，由後端對應詢問的任務；'
               '若使用者回覆的是某則提醒卻又指定了別的任務，後端會拒絕而不建立預覽。'
               'shared_text 只填使用者願意分享的內容並保留原意，排除私人內容；只有使用者明確表示完成時 progress_status 才填 completed。'
               '結果由後端回覆，不要自行宣稱已回報或已分享。')


def _definition(name, text, model):
    return {'type': 'function', 'name': name, 'description': text, 'parameters': model.model_json_schema(), 'strict': True}


def _parse(model, arguments):
    try:
        return model.model_validate_json(arguments or '{}', strict=True)
    except ValueError:                      # pydantic's ValidationError is a ValueError: anything else is "not applied"
        return None


def _reply(text, **extra):
    return {'ok': True, 'text': text, 'used_channel_history': False, **extra}


def _error_text(role, code):
    """Backend text of a typed refusal that is safe to say (None = report the error code like every other tool error)."""
    if code == 'ROLE_REQUIRED':
        return NOT_LEADER if role == READ else NOT_OWNER
    if code == 'VERSION_CONFLICT':
        return CHANGED
    if code == 'NOT_FOUND':
        return NOT_FOUND
    if code == 'SCAN_LIMIT':
        return NOT_FOUND
    if code == 'INVALID_ARGUMENT' and role == REPORT:
        return NOT_REPORTABLE
    return None


def _norm(text):
    """The literal-title comparison form: NFKC, case-folded, whitespace collapsed. Never applied to the user's sentence."""
    return ' '.join(unicodedata.normalize('NFKC', str(text or '')).casefold().split())


def progress_tools(binder, context):
    """The two local adapters of the source-free DM (called by ``TaskBinder.local_tools``; ``context`` = this request's lazy context)."""
    adapter = _Adapter(binder, context)
    return {'task_progress_lookup': LocalTool(_definition('task_progress_lookup', LOOKUP_TEXT, LookupArgs),
                                              partial(adapter.run, READ, LookupArgs), effect='read'),
            # first_only: a report is never started after another tool of the same turn (no read -> write)
            'task_progress_report': LocalTool(_definition('task_progress_report', REPORT_TEXT, ReportArgs),
                                              partial(adapter.run, REPORT, ReportArgs), first_only=True, effect='write'),
            # P21: records the owner's reply to a progress inquiry (stops no_response); never progress, never shared
            'acknowledge_inquiry': LocalTool(_definition('acknowledge_inquiry', ACK_TEXT, AckArgs),
                                             partial(adapter.acknowledge, AckArgs), first_only=True, effect='write')}


class _Adapter:
    def __init__(self, binder, context):
        self.binder, self.context, self.store = binder, context, binder.store

    @property
    def scope(self):
        return self.context.execution

    async def run(self, role, model, arguments):
        """LocalTool handler: a backend-authored final reply, ``LocalData`` for a successful read, or None (not applied)."""
        args = _parse(model, arguments)
        if args is None:
            return None
        try:
            picked = await self._pick(role, args)
            if isinstance(picked, str):
                return _reply(picked)
            kind, rows = picked
            if kind == 'many':
                return await self._choices(role, rows)
            return await self._execute(role, rows[0], args)
        except StorageError as exc:
            code = str(exc.error_code)
            text = _error_text(role, code)
            return _reply(text) if text else {'ok': False, 'error_code': code}

    # ---- P21 inquiries: the owner's open, delivered inquiry (Reply-bound, or the single visible one); ids are never model input
    async def _inquiry(self):
        """-> ('one', candidate) | ('many', None) | ('stale', None) | ('none', None). Candidates come from metadata; each one's task
        sources are then live-checked (a denied/unknown source hides it), so nothing hidden is named, counted or recorded."""
        store, scope, binder = self.store, self.scope, self.binder
        bound = binder.inquiry_reply
        # a verified Reply is filtered by its exact id IN SQL (before any limit); a plain DM beyond the bound fails closed
        found = await asyncio.to_thread(partial(inq.open_candidates, store, scope, inquiry_id=bound['inquiry_id'] if bound else None))
        if bound and not found:
            return 'stale', None
        if len(found) > inq.MAX_CANDIDATES:
            return 'many', None
        checked, visible = {}, []
        for cand in found:
            fresh = sorted(set(cand['sources']) - set(checked))
            if len(checked) + len(fresh) > MAX_SOURCES:
                return 'none', None
            if fresh:
                await _check(binder.lazy, fresh, checked)
            if cand['sources'] and all(checked[s] for s in cand['sources']):
                visible.append(cand)
        if not visible:
            return ('stale' if bound else 'none'), None
        return ('one', visible[0]) if len(visible) == 1 else ('many', None)

    async def acknowledge(self, model, arguments):
        """LocalTool handler of ``acknowledge_inquiry``: record the reply immediately (permission first), ask for the missing progress."""
        if _parse(model, arguments) is None:
            return None
        try:
            kind, cand = await self._inquiry()
            if kind != 'one':
                return _reply({'many': INQUIRY_MANY, 'stale': INQUIRY_STALE}.get(kind, INQUIRY_NONE))
            await asyncio.to_thread(partial(inq.record_reply, self.store, self.scope, inquiry_id=cand['inquiry_id'],
                                            expected_task_version=cand['task_version']))
            return _reply(INQUIRY_ACKED)
        except StorageError as exc:
            code = str(exc.error_code)
            if code in ('VERSION_CONFLICT', 'ROLE_REQUIRED'):
                return _reply(INQUIRY_STALE)
            return {'ok': False, 'error_code': code}

    async def _by_inquiry(self):
        """Report with NO named target (e.g. a Reply saying only "80%了"): the Reply-bound or single visible inquiry's task."""
        kind, cand = await self._inquiry()
        if kind == 'one':
            return 'one', [{'task_id': cand['task_id'], 'version': cand['task_version'], 'status': cand['status'],
                            'owner': self.scope.actor_id, 'sources': tuple(cand['sources'])}]
        if self.binder.inquiry_reply:                                        # a bound Reply never falls back to "which task?"
            return INQUIRY_STALE if kind == 'stale' else INQUIRY_NONE
        return {'many': INQUIRY_MANY, 'stale': INQUIRY_STALE}.get(kind)      # 'none' -> the usual "which task?" question

    # ---- resolution: structured target -> ONE verified task (or a backend text / numbered options)
    async def _pick(self, role, args):
        if role == REPORT and self.binder.inquiry_reply:
            # a Discord Reply to a reminder fixes the task: a named target may only repeat that exact task (same version), else refuse
            bound = await self._by_inquiry()
            if not isinstance(bound, tuple) or (args.title_query is None and args.ordinal is None):
                return bound
            named = await self._pick_named(role, args)
            same = (isinstance(named, tuple) and named[0] == 'one' and named[1][0]['task_id'] == bound[1][0]['task_id']
                    and named[1][0]['version'] == bound[1][0]['version'])
            return bound if same else INQUIRY_CONFLICT
        if role == REPORT and args.title_query is None and args.ordinal is None:
            return (await self._by_inquiry()) or NEED_TARGET
        return await self._pick_named(role, args)

    async def _pick_named(self, role, args):
        if (args.title_query is None) == (args.ordinal is None):
            return NEED_TARGET
        if args.title_query is not None:
            query = _norm(args.title_query)
            return await self._by_title(role, query) if query else NEED_TARGET
        if not 1 <= args.ordinal <= 20:
            return STALE
        return await self._by_ordinal(role, args.ordinal)

    async def _list_scope(self, role):
        """Which task set a lookup scans: a report is always the actor's own tasks; a progress READ is the whole team for the
        current leader and only the actor's own tasks for anybody else (the live owner may read their own task's progress)."""
        if role == REPORT:
            return 'my_tasks'
        leader = await asyncio.to_thread(ops.actor_is_leader, self.store, self.scope)
        return 'team_tasks' if leader else 'my_tasks'

    def _usable(self, role, list_scope, rows):
        """Role filter of the rows a lookup may act on: a report needs an own, still open task; an own-scope read an own task."""
        if role == REPORT:
            return [r for r in rows if r['owner'] == self.scope.actor_id and r['status'] not in ops.CLOSED]
        if list_scope == 'my_tasks':                                  # 'my_tasks' also lists collaborations: only OWN tasks read
            return [r for r in rows if r['owner'] == self.scope.actor_id]
        return rows

    async def _by_title(self, role, query):
        store, scope = self.store, self.scope
        list_scope = await self._list_scope(role)
        try:
            exact, near = await _scan(store, scope, list_scope, query)   # DB only; a non-leader reading gets ROLE_REQUIRED here
        except StorageError as exc:
            if str(exc.error_code) == 'SCAN_LIMIT':
                return NOT_FOUND                                      # cannot prove the visible set: same answer as no match
            raise
        # The tier (exact before substring) is decided over rows the actor may really use AND can see now, never over hidden ones.
        for tier in (exact, near):
            if not tier:
                continue
            visible, cut = await self._proven(role, list_scope, tier)
            if len(visible) >= 2:
                return 'many', visible[:MAX_CHOICES]
            if cut:
                return NOT_FOUND                                      # uniqueness could not be proven: say nothing about matches
            if len(visible) == 1:
                return 'one', visible
        return NOT_FOUND

    async def _proven(self, role, list_scope, rows):
        """-> (rows proven usable: role-current (``recheck_rows``) and every source live-checked, cut). Stops as soon as one more than
        a choice page is proven; ``cut`` = the source bound was hit first, so the set is not fully proven."""
        store, scope = self.store, self.scope
        checked, out = {}, []
        for i in range(0, len(rows), 25):
            fresh_rows, _ = await asyncio.to_thread(partial(ops.recheck_rows, store, scope, list_scope=list_scope, status=None,
                                                            due_before=None, rows=rows[i:i + 25]))
            fresh_rows = self._usable(role, list_scope, fresh_rows)   # report: own + open; own-scope read: own tasks only
            for row in fresh_rows:
                fresh = sorted(set(row['sources']) - set(checked))
                if len(checked) + len(fresh) > MAX_SOURCES:
                    return out, True
                if fresh:
                    await _check(self.binder.lazy, fresh, checked)
                if row['sources'] and all(checked[s] for s in row['sources']):
                    out.append(row)
                    if len(out) > MAX_CHOICES:
                        return out, False
        return out, False

    async def _by_ordinal(self, role, n):
        store, scope, binder = self.store, self.scope, self.binder
        body = await asyncio.to_thread(binder.shown_page, scope)      # newest SENT, valid, backend-written page of this surface
        if body is None:
            return STALE
        if body['kind'] == 'choice' and body.get('intent') != role:
            return WRONG_CHOICE[role]
        entry = next((e for e in body['items'] if e.get('n') == n and e.get('task') and e.get('ref')), None)
        if entry is None:
            return STALE                                              # no such position on the page that was shown
        state = await asyncio.to_thread(ops.task_state, store, scope, entry['task'])
        if state is None or not state[3]:
            return STALE
        version, status, owner, sources = state
        if await asyncio.to_thread(ops.task_ref, store, scope, entry['task'], version) != entry['ref']:
            return STALE                                              # the task changed since the page was shown: never remap
        row = {'task_id': entry['task'], 'version': version, 'status': status, 'owner': owner, 'sources': tuple(sources)}
        if role == REPORT:
            if owner != scope.actor_id:
                return NOT_OWNER
            if status in ops.CLOSED:
                return NOT_REPORTABLE
        else:
            row['need'] = await asyncio.to_thread(ops.progress_sources, store, scope, entry['task'])   # ROLE_REQUIRED unless leader
        checked = {}
        await _check(self.binder.lazy, sorted(row['sources']), checked)
        if not all(checked.values()):
            return STALE                                              # hidden now: indistinguishable from "gone"
        return 'one', [row]

    # ---- ambiguity: bounded numbered options, remembered ONLY as refs/task ids for the next turn
    async def _choices(self, role, rows):
        store, scope, binder = self.store, self.scope, self.binder
        # after the live checks: role, owner, version and sources are re-read once more; any drift = neutral "choose again"
        list_scope = await self._list_scope(role)
        fresh, _ = await asyncio.to_thread(partial(ops.recheck_rows, store, scope, list_scope=list_scope, status=None, due_before=None,
                                                   rows=rows))
        fresh = self._usable(role, list_scope, fresh)
        if len(fresh) != len(rows) or len(fresh) < 2:
            return _reply(STALE)
        rows = fresh
        fmt, notice = await asyncio.to_thread(_clock, store, scope)
        refs =[await asyncio.to_thread(ops.task_ref, store, scope, r['task_id'], r['version']) for r in rows]
        body = [_line(n, row, 40, True, fmt, True) for n, row in enumerate(rows, 1)]
        what = '查進度' if role == READ else '回報進度'
        foot = ['例如回覆「第二個」。' if role == READ else
                '請重新傳送完整的回報內容並指定序號；為了不保存私人內容，我沒有暫存你剛才的回報。',
                '若都不是這幾筆，請提供更完整的任務名稱、在私訊中提及 #頻道，或先「列出任務」再用序號指定。']
        text = '\n'.join([f'符合的任務不只一筆，請回覆要{what}的序號（序號只對應下面這幾筆）：', *([notice] if notice else []), *body, *foot])
        sources = {s for r in rows for s in r['sources']}
        tracker = ProvenanceTracker(scope.team_id)
        tracker.observe_private(scope.actor_id)
        await asyncio.to_thread(_observe, store, tracker, scope.team_id, sorted(sources))
        self.context.provenance.include(tracker.snapshot())           # the reply shows these rows: their sources join its provenance
        binder.observed.update(sources)
        binder.issued.update(refs)
        binder.page = {'kind': 'choice', 'intent': role, 'list_scope': None, 'status': None, 'due_before': None, 'limit': None,
                       'items': [{'n': n, 'ref': ref, 'task': r['task_id']} for n, (ref, r) in enumerate(zip(refs, rows), 1)],
                       'cursor': None}
        return _reply(text)

    # ---- execution: the REAL registered TOOL07/08 on a child narrowed to this one task
    async def _execute(self, role, row, args):
        store, scope, binder, context = self.store, self.scope, self.binder, self.context
        tool = REAL_TOOL[role]
        sources = tuple(sorted(row['sources']))
        if role == READ:
            need = row.get('need') or await asyncio.to_thread(ops.progress_sources, store, scope, row['task_id'])
            extra = sorted(set(need) - set(sources))
            if extra:                                                 # the latest update's own sources: a separate, fresh check
                checked = {}
                await _check(binder.lazy, extra, checked)
                if not all(checked.values()):
                    return _reply(UNREADABLE)
            sources = tuple(sorted(set(need) | set(sources)))
        if context.check_execution is None or binder.unbound is None:
            raise StorageError('TOOL_NOT_AVAILABLE')
        child = await _narrow(store, context, context.check_execution, sources, binder.lazy)
        unbound = binder.unbound
        # a clean child: the request's pre-binding registry/operation binder, none of its tools, plan, services or pins; the
        # backend binds ONLY this one real task service to it (own scope, tracker, audience, live checker)
        child = replace(child, registry=unbound.registry, allowed_tools=frozenset(), services={}, service_names=frozenset(),
                        plan=None, resolve_operation=None, planned_step=None, operation=None, bind_operation=unbound.bind_operation,
                        load_task_candidates=None, task_candidate_pins=None)
        await asyncio.to_thread(_observe, store, child.provenance, scope.team_id, sources)
        caps = task_capabilities(store, child, enabled=True, package=binder.package, sink=binder, only=frozenset({tool}))
        if tool not in caps.installed:
            raise StorageError('TOOL_NOT_AVAILABLE')
        ref = await asyncio.to_thread(ops.task_ref, store, scope, row['task_id'], row['version'])
        binder.issued.add(ref)
        payload = {'task_ref': ref}                                   # minted by the backend for exactly this task and version
        if role == REPORT:
            payload.update(progress_status=args.progress_status, shared_text=args.shared_text, blockers=args.blockers,
                           estimated_completion_at=args.estimated_completion_at)
        result = await execute_tool_result(tool, json.dumps(payload, ensure_ascii=False), caps.context)
        if result.status == 'error':
            text = _error_text(role, result.error_code)
            return _reply(text) if text else {'ok': False, 'error_code': result.error_code}
        context.provenance.include(caps.context.provenance.snapshot())    # the sources this answer actually depends on
        binder.observed.update(sources)
        if role == REPORT:
            if result.status != 'awaiting_confirmation' or not result.resource_ids:
                return {'ok': False, 'error_code': 'UPSTREAM_UNAVAILABLE'}      # never a "done" without the human confirmation
            binder.preview_scope[result.resource_ids[0]] = sources
            try:     # P21: an authorized preview for THIS task = the owner answered its open, delivered inquiry (before confirmation)
                await asyncio.to_thread(partial(inq.record_reply, store, scope, task_id=row['task_id'],
                                                expected_task_version=row['version'], optional=True))
            except StorageError:
                pass                                                  # the preview stands; the inquiry stays as it was
            lead = await asyncio.to_thread(_lead_in, store, scope, row, sources)     # verified channel + due only, no stored strings
            return _reply(lead + PREVIEW_TEXT, workflow_status='awaiting_confirmation')
        if result.status == 'needs_clarification':
            return _reply(UNCLEAR)
        wire = result.to_wire()                                       # user-facing labels; the real tool result is unchanged
        data = dict(wire.get('data') or {})
        if data.get('task_status') in STATUS_TEXT:
            data['task_status'] = STATUS_TEXT[data['task_status']]
        if isinstance(data.get('progress'), dict) and data['progress'].get('status') in STATUS_TEXT:
            data['progress'] = {**data['progress'], 'status': STATUS_TEXT[data['progress']['status']]}
        # P51: ready-to-say display companions of the instants (the raw fields stay as the tool returned them); the model is told
        # to quote ``*_display`` as is and never to convert a raw instant itself, so no time is converted twice.
        show = (await asyncio.to_thread(_clock, store, scope))[0]
        if data.get('due_at'):
            data['due_at_display'] = show(data['due_at'])
        if isinstance(data.get('progress'), dict):
            extra = {f'{k}_display': show(data['progress'][k]) for k in ('estimated_completion_at', 'confirmed_at')
                     if data['progress'].get(k)}
            data['progress'] = {**data['progress'], **extra}
        return LocalData({**wire, 'data': data})


async def _scan(store, scope, list_scope, query):
    """Role-eligible task metadata (no Discord call) whose normalized title equals ``query``; failing that, contains it."""
    exact, near, after, scanned = [], [], None, 0      # -> (exact, near): both unfiltered by live ACL
    while True:
        rows, _ = await asyncio.to_thread(partial(ops.list_candidates, store, scope, list_scope=list_scope, status=None,
                                                  due_before=None, after=after, batch=LIST_BATCH))
        for row in rows:
            scanned += 1
            if scanned > MAX_SCAN:
                raise StorageError('SCAN_LIMIT')
            after = (row['due_at'], row['task_id'])
            title = _norm(row['title'])
            if title == query:
                exact.append(row)
            elif query in title:
                near.append(row)
        if len(rows) < LIST_BATCH:
            return exact, near


def _lead_in(store, scope, row, sources):
    """'要回報的任務：<#channel>・截止 …' for the VERIFIED row only (same version, owner still the actor, exactly the same sources, one
    snapshot; channel ids come only from those source ids). Any drift = no lead-in. No title or user text."""
    try:
        with store.connection() as c:
            task = c.execute('SELECT due_at,version,owner_user_id FROM tasks WHERE id=? AND team_id=?',
                             (row['task_id'], scope.team_id)).fetchone()
            if (not task or task['version'] != row['version'] or task['owner_user_id'] != scope.actor_id
                    or tuple(sorted(store.source_ids(c, row['task_id'], scope.team_id))) != tuple(sorted(sources))):
                return ''
            channels = [str(r[0]) for s in sources for r in c.execute(
                "SELECT channel_id FROM sources WHERE id=? AND team_id=? AND availability='present'", (s, scope.team_id))]
        fmt, _notice = _clock(store, scope)           # a fallback time carries its own 'UTC' label
        where = ' '.join(f'<#{x}>' for x in dict.fromkeys(channels) if x.isdecimal())
        return f'要回報的任務：{where}・截止 {fmt(task["due_at"])}\n' if where and task else ''
    except Exception:
        return ''


def _observe(store, tracker, team, sources):
    """Observe the current history version of exactly these (already verified) sources, like the P45 candidate loader does."""
    with store.connection() as c:
        for source in sources:
            row = c.execute('SELECT history_version FROM sources WHERE id=? AND team_id=?', (source, team)).fetchone()
            if row is None:
                raise StorageError('INVALID_EVIDENCE')
            tracker.observe(HistorySnapshot(team, source, row[0], ()))


# ------------------------------------------------------------------------------------------------ P47 list lookup

def lazy_context(binder, context):
    """The source-free DM context with ONLY list_tasks (served lazily); the SAME context when it cannot be offered."""
    caps = task_capabilities(binder.store, context, enabled=True, package=binder.package, merge_plan=True, sink=binder,
                             only=LAZY_TOOLS, list_factory=partial(_lazy_service, binder))
    binder.offered = caps.installed
    if not caps.installed:
        return context
    binder.lazy_on = True            # the progress adapters (``TaskBinder.local_tools``) are offered beside it, in this request only
    return replace(caps.context, authorize_sources=_observed_authorizer(binder, caps.context.authorize_sources))


def _observed_authorizer(binder, inner):
    """The request-level checker: sources THIS request already observed are re-checked live (bounded to exactly them, e.g. a
    second list call of the same turn); anything else keeps the DM's own bound (empty = nothing)."""
    async def authorize(requested):
        requested = tuple(requested)
        if requested and set(requested) <= binder.observed:
            return await binder.lazy(requested)(requested)
        return await inner(requested)
    return authorize


async def _check(lookup, sources, checked):
    gate = asyncio.Semaphore(CHECKS)

    async def one(source):
        async with gate:
            try:
                access = await lookup((source,))((source,))
                if type(access) is not SourceAccessResult:
                    return False
                access.require((source,))
                return True
            except StorageError:
                return False                 # denied / unknown / unavailable: hidden, never reported
    for source, ok in zip(sources, await asyncio.gather(*(one(s) for s in sources))):
        checked[source] = ok


async def _visible_pages(store, scope, args, list_scope, due, after, lookup):
    """Phases 1+2: -> the live-verified sources of the scanned, role-eligible rows (enough to fill one page)."""
    checked, key, scanned, whole = {}, after, 0, 0
    while True:
        rows, _ = await asyncio.to_thread(partial(ops.list_candidates, store, scope, list_scope=list_scope, status=args.status,
                                                  due_before=due, after=key, batch=LIST_BATCH))
        fresh = sorted({s for row in rows for s in row['sources']} - set(checked))
        if len(checked) + len(fresh) > MAX_SOURCES:
            raise StorageError('SCAN_LIMIT')
        await _check(lookup, fresh, checked)
        for row in rows:
            scanned += 1
            if scanned > MAX_SCAN:
                raise StorageError('SCAN_LIMIT')
            key = (row['due_at'], row['task_id'])
            if row['sources'] and all(checked[s] for s in row['sources']):
                whole += 1
                if whole > args.limit:          # the extra visible row: the page is full, nothing further is needed
                    return {s for s, ok in checked.items() if ok}
        if len(rows) < LIST_BATCH:
            return {s for s, ok in checked.items() if ok}


async def _narrow(store, invocation, check_execution, sources, lookup):
    """A child of the request context bound to exactly ``sources``: own scope, own tracker/audience, own live checker."""
    sources = tuple(sorted(sources))
    scope = invocation.execution
    child = await asyncio.to_thread(partial(user_scope, store, guild_id=scope.guild_id, actor_id=scope.actor_id,
                                            event_key=scope.event_key, source_ids=sources))
    await asyncio.to_thread(check_execution, child)
    tracker = ProvenanceTracker(scope.team_id)
    tracker.observe_private(scope.actor_id)
    return replace(invocation, execution=child, provenance=tracker, authorize_sources=lookup(sources),
                   private_audience=PrivateAudience(child, tracker), capability_scope=None, capability_provenance=None)


def _lazy_service(binder, base, sink):
    """Body of the ``task_list_read`` service for the source-free DM (installed through ``bind_task_services(list_factory=)``)."""
    store, lookup = binder.store, binder.lazy

    async def handler(invocation, payload):
        scope = invocation.execution
        if (scope.source_ids or invocation.private_audience is None or invocation.provenance is None
                or base.check_execution is None or base.observe_resources is None):
            raise StorageError('TOOL_NOT_AVAILABLE')
        args = ListTasksArgs.model_validate(payload)
        if args.cursor is not None:
            held = await asyncio.to_thread(binder.continuation, scope)      # DB metadata only, re-verified now
            if held is not None and args.cursor == held['handle']:
                args = args.model_copy(update={'cursor': held['cursor']})
        list_scope = args.list_scope or 'my_tasks'
        due = ops.rfc3339(args.due_before) if args.due_before is not None else None
        after = (ops.open_cursor(store, ops.cursor_bind(scope, list_scope, args.status, due), args.cursor)
                 if args.cursor is not None else None)
        binder.cross, binder.staged = True, None
        visible = await _visible_pages(store, scope, args, list_scope, due, after, lookup)
        if not visible:
            sink.stage_list([])
            return ToolResult('completed', {'items': []})
        child = await _narrow(store, invocation, base.check_execution, visible, lookup)
        result = await _list_service(store, child, sink)(child, args.model_dump(mode='json'))     # the registered TOOL10 service
        shown = {s for row in (binder.staged or ()) for s in row['sources']}
        if shown:
            tracked = await _narrow(store, invocation, base.check_execution, shown, lookup)
            await tracked.track_result(result)                  # fresh live check of exactly the shown sources, then observe
            invocation.provenance.include(tracked.provenance.snapshot())
            binder.observed.update(shown)
        return ToolResult('completed', result.data)             # already tracked on the narrowed child: nothing broader to observe
    return handler
