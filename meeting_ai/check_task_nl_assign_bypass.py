"""Offline regression for the trusted natural-language assignment write path (P50: the model decides, the backend binds).

    python -B -m meeting_ai.check_task_nl_assign_bypass

Drives the PRODUCTION chain through the real structured model route: the stub OpenAI client of ``check_task_semantic.Rig``
answers with a native ``assign_task`` / ``create_task_proposal`` function call carrying a validated frame, then ``ask_channel._answer_request`` ->
task lane -> ``build_channel_task_runtime(routed=(Candidate, meta))`` -> flow ledger -> saved ``task_nl_v1`` plan ->
``_run_trusted_tool`` -> ``invoke_tool('assign_task')`` (real installed module, temporary DB). Only the edges are fakes
(OpenAI client, Discord REST roster/ACL, the delivery ACK). There is no wording gate to exercise: a direct, authorized
leader assignment with legal fields is written at once and the model is NEVER resumed after the trusted write; everything
the backend must not do (member / uncertain / negated / unresolved / tampered / raced / denied) is pinned as a negative.
No network, API key, real DB or real Discord. Exit code 0 only if every check passes.
"""
import asyncio
import json
import sqlite3
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from tempfile import TemporaryDirectory
from unittest import mock

from team_storage import TeamStore
from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError
from team_storage.tool_plan import PlannedCall
from . import ask_channel, task_nl_runtime as nl
from .check_task_foundation import BOT, MEMBER
from .check_task_resolution_runtime import CHANNEL, GUILD, LEADER
from .check_task_semantic import NOT_A_TASK, Rig, cand
from .task_runtime import task_registry
from .tool_contract import InvalidToolCall, ToolResult

OWNER = '32'                                              # 小華
DUE = '2026-12-10T07:00:00.000Z'                          # 明天下午三點 said on 12/09 (Asia/Taipei)
LOCAL = '2026-12-10 15:00'                                # the model's structured local deadline
SAVED = '✅ **已建立正式任務**\n\n工作：登入頁\n主責：**<@'      # the one approved receipt of a persisted row (no other text)
TEXT = '把登入頁交給小華，期限明天下午三點'
READY = cand('assign', '登入頁', '小華', '明天下午三點', single=True, hint=LOCAL)
ASKED = '將登入頁任務指派給小華'                              # only the deadline is missing
MISSING = cand('assign', '登入頁', '小華', None, single=True)
BOUND = {'task_command': {'tool': 'assign_task'}}         # the consistency hint of a backend-saved assign plan
T_ASSIGN_FAILED = nl.T['assign_failed']                   # what a wrongly re-entered writer would answer for a preview


class Bypass(Rig):
    """The semantic rig plus a record of what crossed the trusted write boundary."""

    def __init__(self, root):
        super().__init__(root)
        self.resumed, self.entered, self.invoked = 0, [], []

    async def create(self, **kw):
        items = kw['input'] if isinstance(kw['input'], list) else []
        if any(isinstance(i, dict) and i.get('type') == 'function_call_output' for i in items):
            self.resumed += 1                              # the model was handed a tool result and asked to continue
        return await super().create(**kw)

    def request(self, text, *, author=LEADER, reply_to=None):
        mid = self.post(author, f'<@{BOT}> {text}')
        req = {'guild_id': GUILD, 'channel_id': CHANNEL, 'member_id': author, 'event_key': 'message:' + mid, 'message_id': mid,
               'bot_user_id': BOT, 'question': text, 'transport': 'reply', 'private': False, 'username': 'u' + author}
        if reply_to:
            req['reply_to_message_id'] = reply_to
        return req

    def watch(self, *, around=None, hold=False):
        """Record every trusted step and every tool dispatch. ``hold``: capture the trusted context but write nothing;
        ``around(real, name, args, context)``: wrap the real dispatch to inject a fault/race at the write."""
        rig, real_run, real_invoke = self, ask_channel._run_trusted_tool, ask_channel.invoke_tool

        async def run(context, tool):
            rig.entered.append((context, tool))
            if hold:
                return {'ok': True, 'text': 'held', 'used_channel_history': False}
            return await real_run(context, tool)

        async def invoke(name, args, context):
            rig.invoked.append(name)
            return await (around(real_invoke, name, args, context) if around is not None else real_invoke(name, args, context))
        stack = ExitStack()
        stack.enter_context(mock.patch.object(ask_channel, '_run_trusted_tool', run))
        stack.enter_context(mock.patch.object(ask_channel, 'invoke_tool', invoke))
        return stack


@contextmanager
def rig(root):
    r = Bypass(root)
    with r.patches(), r.watch():
        yield r


def gate(context, hint=BOUND):
    return nl.trusted_assign_plan(context, hint)


def landed(r, a):
    """Exactly one persisted task, shown with its real title/owner/deadline, written by the trusted step, model not resumed."""
    t = r.tasks()
    return bool(len(t) == 1 and (t[0]['title'], t[0]['owner_user_id'], t[0]['due_at']) == ('登入頁', OWNER, DUE)
                and a.text.startswith(SAVED) and LOCAL.replace('-', '/') in a.text and '+08:00' not in a.text and a.result.get('ok') is True and a.result.get('delivery_id')
                and r.resumed == 0 and r.entered and gate(r.entered[-1][0]) and r.invoked.count('assign_task') == 1)


def nothing_written(r, a):
    return bool(not r.tasks() and not a.text.startswith(SAVED) and '已建立正式任務' not in a.text
                and 'assign_task' not in r.invoked and not r.entered)


async def pending_followup(r, reply='明天下午三點'):
    """Real flow: the leader's assignment lacks a deadline, the question is ACKed, and the answer is an explicit Reply."""
    r.script[ASKED] = MISSING
    q = await r.say(ASKED)
    r.script[reply] = cand('clarify', None, None, reply, hint=LOCAL, relates='f1', followup='answer')
    return q, r.request(reply, reply_to=q.provider)


async def held_context(r, text=TEXT, script=READY):
    """Run the real route up to (not including) the trusted write and hand back its saved context."""
    r.script[text] = script
    with r.watch(hold=True):
        await r.say(text)
    return r.entered[-1][0]


# --------------------------------------------------------------------------- ready assignments
def followup(deadline_text):
    async def run(r):
        q, req = await pending_followup(r, deadline_text)
        asked_only = not r.tasks() and bool(q.provider)
        a = await r.say(deadline_text, reply_to=q.provider)       # same text, an explicit Reply to the ACKed question
        return asked_only and landed(r, a)
    return run


async def single_turn(r):
    r.script[TEXT] = READY
    return landed(r, await r.say(TEXT))


def in_mode(mode):
    async def run(r):
        ctx = await held_context(r)
        none_yet = not r.tasks()
        out = await ask_channel._run_trusted_tool(replace(ctx, mode=mode), 'assign_task')
        t = r.tasks()
        return (none_yet and gate(replace(ctx, mode=mode)) and out.get('ok') is True and out.get('workflow_status') == 'completed'
                and out.get('used_channel_history') is False and len(t) == 1 and t[0]['due_at'] == DUE)
    return run


async def replay_same_event(r):
    r.script[TEXT] = READY
    first = await r.say(TEXT)
    first_ok = landed(r, first)                                    # judged BEFORE the second trusted invocation
    ctx = r.entered[-1][0]
    task = dict(r.tasks()[0])
    after_first = (r.invoked.count('assign_task'), r.resumed)
    again = await r.answer(first.req)                              # same event redelivered: sealed ledger row, no tool, no model
    after_replay = (r.invoked.count('assign_task'), r.resumed)
    same_ctx = await ask_channel._run_trusted_tool(ctx, 'assign_task')   # same plan re-run: idempotent
    t = r.tasks()
    return bool(first_ok and after_first == (1, 0) and after_replay == (1, 0)
                and again.get('ok') is True and again.get('text') == first.text and again.get('delivery_id')
                and same_ctx.get('ok') is True and same_ctx.get('workflow_status') == 'completed'
                and len(t) == 1 and dict(t[0]) == task and t[0]['owner_user_id'] == OWNER and t[0]['due_at'] == DUE
                and r.invoked.count('assign_task') == 2 and r.resumed == 0)


async def second_event_never_duplicates(r):
    r.script[TEXT] = READY
    await r.say(TEXT)
    again = await r.say(TEXT)                                      # a NEW event with the same title and owner
    return len(r.tasks()) == 1 and not again.text.startswith(SAVED)


# --------------------------------------------------------------------------- races
async def concurrent_same_event(r):
    r.script[TEXT] = READY
    req = r.request(TEXT)
    results = await asyncio.gather(r.answer(req), r.answer(req), return_exceptions=True)
    receipts = [x for x in results if isinstance(x, dict) and x.get('ok') and x.get('text', '').startswith(SAVED)]
    return len(r.tasks()) == 1 and bool(receipts)


async def duplicate_of_a_held_complete_auto_opening_never_wins_with_a_draft_receipt(r):
    """Deterministic race: the FIRST attempt of an auto-eligible, complete opening is held after its plan was saved and its flow head
    opened but BEFORE the assignment write; the SAME event is delivered again and fully answered; then the first attempt resumes.
    The duplicate must neither re-show a draft ("任務草稿（尚未建立正式任務）") nor contradict the persisted task: exactly one task,
    both replies are the one DB-confirmed receipt."""
    r.script[TEXT] = READY
    req = r.request(TEXT)
    held, release, order = asyncio.Event(), asyncio.Event(), []

    async def around(real, name, args, context):
        if name == 'assign_task' and not held.is_set():
            held.set()                                  # the first attempt reached the write: hold it
            await release.wait()
            order.append('first-resumed')
        return await real(name, args, context)
    with r.watch(around=around):
        first = asyncio.ensure_future(r.answer(req))
        await asyncio.wait_for(held.wait(), 30)
        second = await r.answer(req)                    # the same event again while the first is held
        order.append('second-returned')
        release.set()
        first = await first
    texts = [first.get('text', ''), second.get('text', '')]
    return bool(len(r.tasks()) == 1 and order == ['second-returned', 'first-resumed']
                and all(t.startswith(SAVED) for t in texts) and not any('任務草稿' in t for t in texts)
                and r.tasks()[0]['title'] == '登入頁' and r.tasks()[0]['owner_user_id'] == OWNER and r.tasks()[0]['due_at'] == DUE)


async def reentering_the_writer_never_commits_a_review_or_incomplete_draft(r):
    """The same-event replay re-enters the shared writer ONLY when ``td.event_replay`` marks the head ``auto_commit`` (the untouched,
    complete auto ``open`` revision of this event). A review draft, an incomplete opening and a PREVIEW produced by an answer
    revision are re-rendered EXACTLY like the first reply (equal text, the right distinct message each), the writer is never
    entered or invoked, and nothing is written."""
    review = cand('assign', '登入頁', '小華', '明天下午三點', single=False, conf='uncertain', hint=LOCAL)
    text_a, text_b = TEXT + '（review）', TEXT + '（missing）'
    r.script[text_a], r.script[text_b] = review, cand('assign', '登入頁', '小華', None, single=True)
    first, again = {}, {}
    for label, text in (('review', text_a), ('missing', text_b)):
        a = await r.say(text)
        first[label], again[label] = a.text, (await r.answer(a.req)).get('text', '')      # the SAME event redelivered
    # a preview that came out of an ANSWER revision of an auto draft (an uncertain answer is never an immediate write)
    r.script[ASKED] = MISSING
    q = await r.say(ASKED)
    reply = '明天下午三點'
    r.script[reply] = cand('clarify', None, None, reply, hint=LOCAL, relates='f1', followup='answer', stance='suggestion', conf='uncertain')
    b = await r.say(reply, reply_to=q.provider)
    redelivered = await r.answer(b.req)
    return bool(not r.tasks() and not r.entered and 'assign_task' not in r.invoked
                and again['review'] == first['review'] and '草稿如下' in first['review'] and '✅' in first['review']
                and again['missing'] == first['missing'] and '還缺：期限' in first['missing'] and '草稿如下' not in first['missing']
                and '還缺：期限' in q.text and redelivered.get('ok') and redelivered.get('text') == b.text
                and '登入頁' in b.text and T_ASSIGN_FAILED not in redelivered.get('text', ''))


async def concurrent_same_plan(r):
    ctx = await held_context(r)
    results = await asyncio.gather(ask_channel._run_trusted_tool(ctx, 'assign_task'),
                                   ask_channel._run_trusted_tool(ctx, 'assign_task'), return_exceptions=True)
    done = [x for x in results if isinstance(x, dict) and x.get('workflow_status') == 'completed']
    return len(r.tasks()) == 1 and bool(done)


def raced_before_write(change):
    """Something changes AFTER the plan was saved and BEFORE the write: the write re-verifies and writes nothing."""
    async def run(r):
        r.script[TEXT] = READY
        req = r.request(TEXT)

        async def around(real, name, args, context):
            change(r, req)
            return await real(name, args, context)
        with r.watch(around=around):
            res = await r.answer(req)
        return bool(not r.tasks() and not res.get('text', '').startswith(SAVED) and '已建立正式任務' not in res.get('text', '')
                    and 'assign_task' in r.invoked)
    return run


def owner_leaves(r, _req):
    r.world.discord.remove(OWNER)


def deadline_passes(r, _req):
    r.world.clock.advance(days=3)


def source_edited(r, req):
    r.edit(req['message_id'], f'<@{BOT}> 老師說{TEXT}')


async def acl_revoked_before_write(r):
    state = {'deny': False}

    async def live_acl(_db, _guild, _member, _bounded, requested, *, permission_client=None):
        if state['deny']:
            return SourceAccessResult('deny', 'ACCESS_DENIED_USER')
        return SourceAccessResult('allow', None, tuple(requested))

    async def around(real, name, args, context):
        state['deny'] = True                                       # the grant disappears right before the write
        return await real(name, args, context)
    r.script[TEXT] = READY
    with mock.patch.object(ask_channel, 'check_source_set', live_acl), r.watch(around=around):
        a = await r.say(TEXT)
    return bool(not r.tasks() and not a.text.startswith(SAVED) and 'assign_task' in r.invoked)


# --------------------------------------------------------------------------- never bypass
async def other_actors_and_stances_never_write(r):
    seen = []
    r.script[TEXT] = READY
    member = await r.say(TEXT, author=MEMBER)                      # not the leader: a proposal at most, never a task
    seen.append(nothing_written(r, member))
    cases = {'建議把登入頁交給小華，期限明天下午三點': cand('propose', '登入頁', '小華', '明天下午三點', stance='suggestion', conf='uncertain'),
             '不要把登入頁交給小華，期限明天下午三點': cand('assign', '登入頁', '小華', '明天下午三點', stance='negation', single=True, hint=LOCAL),
             '老師說把登入頁交給小華，期限明天下午三點': cand('assign', '登入頁', '小華', '明天下午三點', stance='report', single=True, hint=LOCAL),
             '登入頁交給小華，期限明天下午三點，好嗎？': cand('assign', '登入頁', '小華', '明天下午三點', stance='question', single=True, hint=LOCAL),
             '登入頁若交給小華，期限明天下午三點': cand('assign', '登入頁', '小華', '明天下午三點', stance='hypothetical', single=True, hint=LOCAL),
             '把登入頁交給小華，期限明天下午三點（不太確定）': cand('assign', '登入頁', '小華', '明天下午三點', conf='uncertain', single=True, hint=LOCAL),
             '把登入頁交給小華，期限明天下午三點，順便看看別的': cand('assign', '登入頁', '小華', '明天下午三點', single=False, hint=LOCAL)}
    for text, payload in cases.items():
        r.script[text] = payload
        seen.append(nothing_written(r, await r.say(text)))
    return all(seen) and not r.tasks()


async def commands_without_model_decision_grant_nothing(r):
    """A v1-looking command or a plain question that the MODEL did not turn into a native task call has no authority at all."""
    seen = []
    for text in ('指派：整理需求；主責：<@32>；期限：明天下午三點', '今天討論了什麼？', '已為你建立任務並指派給小華'):
        r.script[text] = {**NOT_A_TASK, 'answer': 'ok'}
        a = await r.say(text)
        seen.append(nothing_written(r, a) and a.text == 'ok')
    return all(seen) and len(r.calls) == 3 and not r.tasks()


async def model_claims_are_not_receipts(r):
    text = '今天進度如何'
    r.script[text] = {**NOT_A_TASK, 'answer': '已經建立正式任務，登入頁指派給小華'}
    a = await r.say(text)
    return bool(not r.tasks() and not r.entered and 'assign_task' not in r.invoked and a.result.get('ok') is True)


async def unresolved_or_incomplete_fields_never_write(r):
    cases = {'把登入頁交給小明，期限明天下午三點': cand('assign', '登入頁', '小明', '明天下午三點', single=True, hint=LOCAL),   # two 小明
             '把登入頁交給小華，期限明天下午三點。': cand('assign', '登入頁', '小華', '明天下午三點', single=True, hint='2026-12-08 15:00'),   # past
             '把登入頁交給小華，期限我晚點再說': cand('assign', '登入頁', '小華', None, single=True, deferred=True),
             '把登入頁交給小華，期限明天': cand('assign', '登入頁', '小華', '明天', single=True),                                   # no usable local time
             '把登入頁交給<@32>和<@31>，期限明天下午三點': cand('assign', '登入頁', '<@32>', '明天下午三點', single=True, hint=LOCAL),
             '把登入頁，期限明天下午三點': cand('assign', '登入頁', None, '明天下午三點', single=True, hint=LOCAL),
             '把設計稿交給小華': cand('assign', '設計稿', '小華', None, single=True)}
    seen = []
    for text, payload in cases.items():
        r.script[text] = payload
        a = await r.say(text)
        seen.append(nothing_written(r, a))
    return all(seen) and not r.tasks()


async def forged_hint_or_arguments_cannot_write(r):
    ctx = await held_context(r)
    plan = ctx.plan
    gates = [gate(ctx),
             not gate(ctx, {}), not gate(ctx, {'task_command': {'tool': 'create_task_proposal'}}),
             not gate(ctx, {'task_command': {'tool': 'assign_task', 'title': 'x'}}), not gate(ctx, {'task_command': True}),
             not gate(replace(ctx, plan=None)), not gate(replace(ctx, plan=None), {'task_command': {'tool': 'assign_task'}})]
    forged = []
    for args in ('{"title": "偷渡", "owner": "32"}', '{"x": 1}'):
        try:
            await ask_channel.invoke_tool('assign_task', args, ctx)
            forged.append(False)                                   # a forged call must be refused, never answered
        except InvalidToolCall:
            forged.append(True)
    return all(gates) and all(forged) and not r.tasks() and plan is not None


MUTATIONS = {
    'extra_plan_step': lambda c: replace(c, plan=replace(c.plan, calls=c.plan.calls + (PlannedCall.from_arguments('extra', 'assign_task', {}),))),
    'wrong_arguments_digest': lambda c: replace(c, plan=replace(c.plan, calls=(PlannedCall('task', 'assign_task', '0' * 64),))),
    'foreign_workflow': lambda c: replace(c, plan=replace(c.plan, workflow='task_command_v1')),
    'plan_removed': lambda c: replace(c, plan=None),
    'tool_not_allowed': lambda c: replace(c, allowed_tools=c.allowed_tools - {'assign_task'}),
    'operation_resolver_removed': lambda c: replace(c, resolve_operation=None),
}


async def tampered_plan_or_tool_keeps_model_path(r):
    ctx = await held_context(r)                                    # the untampered plan is trusted
    seen = [gate(ctx) and not r.tasks()]
    for name, mutate in MUTATIONS.items():
        seen.append(not gate(mutate(ctx)))
        with TemporaryDirectory() as root, rig(root) as c:
            real = ask_channel.build_channel_task_runtime

            async def tamper(store, context, request, _real=real, _c=c, _mutate=mutate, **kw):
                runtime = await _real(store, context, request, **kw)
                if kw.get('routed') is not None and runtime.requester_hint:
                    runtime.context = _mutate(runtime.context)    # the saved plan/context is altered after the backend built it
                return runtime
            c.script[TEXT] = READY
            with mock.patch.object(ask_channel, 'build_channel_task_runtime', tamper):
                a = await c.say(TEXT)
            seen.append(bool(not c.tasks() and not c.entered and 'assign_task' not in c.invoked and not a.text.startswith(SAVED)
                             and c.resumed >= 1))               # fell back to the ordinary model path, which wrote nothing
    return all(seen)


async def other_tool_plans_are_not_assignments(r):
    """A saved proposal plan (member / uncertain path) is a different, non-assigning trusted step."""
    r.script[TEXT] = READY
    member = await r.say(TEXT, author=MEMBER)
    return bool(not r.entered and 'assign_task' not in r.invoked and not r.tasks() and not member.text.startswith(SAVED))


# --------------------------------------------------------------------------- typed errors
async def access_failures_never_write(r):
    async def deny(*_a, **_k):
        return SourceAccessResult('deny', 'ACCESS_DENIED_USER')

    async def unknown(*_a, **_k):
        return SourceAccessResult('unknown', 'PERMISSION_UNVERIFIED')

    async def boom(*_a, **_k):
        raise RuntimeError('SECRET internal detail')
    seen = []
    for fake in (deny, unknown, boom):
        with TemporaryDirectory() as root, rig(root) as c:
            c.script[TEXT] = READY
            with mock.patch.object(ask_channel, 'check_source_set', fake):
                a = await c.say(TEXT)
            seen.append(bool(not c.tasks() and not a.text.startswith(SAVED) and 'assign_task' not in c.invoked
                             and 'SECRET' not in json.dumps(a.result, ensure_ascii=False)))
    return all(seen)


async def write_error_preserved_no_leak(r):
    async def permission(real, name, args, ctx):
        raise StorageError('PERMISSION_UNVERIFIED')               # refused BEFORE any write
    async def crash(real, name, args, ctx):
        raise RuntimeError('SECRET internal detail')
    r.script[TEXT] = READY
    with r.watch(around=permission):
        first = await r.answer(r.request(TEXT))
    with TemporaryDirectory() as root, rig(root) as c:
        c.script[TEXT] = READY
        with c.watch(around=crash):
            second = await c.answer(c.request(TEXT))
        leaked = 'SECRET' in json.dumps(second, ensure_ascii=False, default=str)
        wrote = bool(c.tasks())
    return first == {'ok': False, 'error_code': 'PERMISSION_UNVERIFIED'} and not r.tasks() and not leaked and not wrote


# --------------------------------------------------------------------------- deadline / read-back
async def hang_before_write(real, name, args, ctx):
    await asyncio.sleep(30)


async def commit_then_hang(real, name, args, ctx):
    await real(name, args, ctx)
    await asyncio.sleep(30)


async def timeout_error_code(real, name, args, ctx):
    raise StorageError('TIMED_OUT')


async def timeout_result_code(real, name, args, ctx):
    return ToolResult('error', error_code='TIMED_OUT')


async def commit_then_raise(real, name, args, ctx):
    await real(name, args, ctx)
    raise StorageError('PERMISSION_UNVERIFIED')


def tight():
    return mock.patch.multiple(ask_channel, NL_ASSIGN_BUDGET=0.8, NL_ASSIGN_MIN_START=0.05)


async def deadline_without_commit(r):
    ctx = await held_context(r, TEXT, READY)
    scope = ctx.execution
    with TemporaryDirectory() as root, rig(root) as c:
        c.script[TEXT] = READY
        with tight(), c.watch(around=hang_before_write):
            res = await c.answer(c.request(TEXT))
        settled = await nl.settle_unconfirmed(c.store, c.entered[-1][0].execution, CHANNEL)
        unwritten = not c.tasks()
    return bool(res.get('text') == nl.T['unconfirmed'] and res.get('ok') is True and unwritten and settled == nl.T['unconfirmed']
                and scope is not None and '再試' not in nl.T['unconfirmed'] and '清單' not in nl.T['unconfirmed'])


async def deadline_after_commit_confirms_exact_event(r):
    r.script[TEXT] = READY
    with tight(), r.watch(around=commit_then_hang):
        res = await r.answer(r.request(TEXT))
    scope = r.entered[-1][0].execution
    settled = await nl.settle_unconfirmed(r.store, scope, CHANNEL)
    other_actor = await nl.settle_unconfirmed(r.store, replace(scope, actor_id=MEMBER), CHANNEL)
    other_channel = await nl.settle_unconfirmed(r.store, scope, '999')

    def broken():
        raise RuntimeError('db down')
    unreadable = await nl.settle_unconfirmed(type('S', (), {'connection': staticmethod(broken)})(), scope, CHANNEL)
    return bool(len(r.tasks()) == 1 and res.get('text', '').startswith(SAVED) and res['text'].startswith(nl.T['confirmed'] + '\n\n')
                and res['text'].count('\n') == 4 and res['text'].endswith('期限：2026/12/10 15:00')
                and settled.startswith(SAVED) and OWNER in settled and settled.startswith(nl.T['confirmed'] + '\n\n')
                and settled.count('\n') == 4
                and settled.split('\n')[4] == '期限：2026/12/10 15:00' and r.tasks()[0]['due_at'] == DUE   # P51: local text, raw UTC untouched
                and other_actor == nl.T['unconfirmed'] and other_channel == nl.T['unconfirmed'] and unreadable == nl.T['unconfirmed'])


async def timeout_errors_are_ambiguous(r):
    seen = []
    for wrapper in (timeout_error_code, timeout_result_code):
        with TemporaryDirectory() as root, rig(root) as c:
            c.script[TEXT] = READY
            with tight(), c.watch(around=wrapper):
                res = await c.answer(c.request(TEXT))
            seen.append(bool(res.get('text') == nl.T['unconfirmed'] and res.get('ok') is True and not c.tasks()))
    return all(seen)


async def budget_exhausted_before_write(r):
    r.script[TEXT] = READY
    with mock.patch.object(ask_channel, 'NL_ASSIGN_BUDGET', 1.0):  # less than NL_ASSIGN_MIN_START (5s) is left for the write
        res = await r.answer(r.request(TEXT))
    text = res.get('text', '')
    return bool(res.get('ok') is True and res.get('delivery_id') and text == nl.T['too_slow'] and text != nl.T['not_run']
                and '沒有開始' in text and '重新送出' in text and '清單' not in text
                and not r.tasks() and 'assign_task' not in r.invoked and r.resumed == 0)


# --------------------------------------------------------------------------- whole request (reply / ledger behavior)
async def answer_ok(r):
    q, req = await pending_followup(r)
    res = await r.answer(req)
    t = r.tasks()
    return bool(res.get('ok') is True and res.get('delivery_id') and res.get('text', '').startswith(SAVED)
                and len(t) == 1 and t[0]['due_at'] == DUE and r.resumed == 0)


async def answer_prepare_reply_fails_after_commit(r):
    unconfirmed = {'ok': False, 'error_code': 'TASK_OUTCOME_UNCONFIRMED'}
    stale = {'ok': False, 'error_code': 'STALE_JOB'}                  # deleted question: Node stays SILENT
    seen = []
    for error, expected in ((StorageError('HISTORY_CHANGED'), unconfirmed), (StorageError('STALE_JOB'), stale),
                            (sqlite3.OperationalError('disk'), unconfirmed)):
        with TemporaryDirectory() as root, rig(root) as c:
            q, req = await pending_followup(c)

            def broken(_self, *_a, _e=error, **_k):
                raise _e
            with mock.patch.object(TeamStore, 'prepare_reply', broken):     # the task commits, the reply cannot be prepared
                res = await c.answer(req)
            seen.append((res, expected, len(c.tasks()), c.resumed))
    return all(res == expected and n == 1 and resumed == 0 for res, expected, n, resumed in seen)


async def answer_replay_redelivery(r):
    """The same event redelivered after a lost prepare_reply: ledger replay, no tool, no model, no new task."""
    unconfirmed = {'ok': False, 'error_code': 'TASK_OUTCOME_UNCONFIRMED'}
    q, req = await pending_followup(r)

    def failing(error):
        def broken(_self, *_a, **_k):
            raise error
        return broken
    seen, writes, model = [], [], []
    for prepare in (failing(StorageError('HISTORY_CHANGED')),         # first delivery: task saved, reply lost
                    failing(sqlite3.OperationalError('disk')),        # redelivery: replay + storage failure
                    failing(StorageError('STALE_JOB')),               # redelivery after the question was deleted
                    None):                                            # redelivery with a healthy store
        with ExitStack() as stack:
            if prepare is not None:
                stack.enter_context(mock.patch.object(TeamStore, 'prepare_reply', prepare))
            seen.append(await r.answer(req))
        writes.append(r.invoked.count('assign_task'))
        model.append(r.resumed)
    first, storage, stale, healthy = seen
    return bool(first == unconfirmed and storage == unconfirmed and stale == {'ok': False, 'error_code': 'STALE_JOB'}
                and healthy.get('ok') is True and healthy.get('delivery_id') and healthy.get('text', '').startswith(SAVED)
                and writes == [1, 1, 1, 1] and model == [0, 0, 0, 0] and len(r.tasks()) == 1)


async def answer_deadline_cases(r):
    out = {}
    for name, wrapper in (('after_commit', commit_then_hang), ('before_commit', hang_before_write),
                          ('timeout_error', timeout_error_code), ('post_commit_error', commit_then_raise)):
        with TemporaryDirectory() as root, rig(root) as c:
            q, req = await pending_followup(c)
            with tight(), c.watch(around=wrapper):
                out[name] = (await c.answer(req), len(c.tasks()))
    after, before, terr, post = out['after_commit'], out['before_commit'], out['timeout_error'], out['post_commit_error']
    return bool(after[0].get('text', '').startswith(SAVED) and after[0].get('text', '').count('\n') == 4 and after[1] == 1
                and after[0].get('delivery_id')
                and before[0].get('text') == nl.T['unconfirmed'] and before[1] == 0 and before[0].get('delivery_id')
                and terr[0].get('text') == nl.T['unconfirmed'] and terr[1] == 0
                and post[0].get('text', '').startswith(SAVED) and post[0].get('text', '').count('\n') == 4
                and post[1] == 1 and post[0].get('ok') is True
                and not any('再試' in v[0].get('text', '') or '清單' in v[0].get('text', '') for v in out.values()))


async def answer_ordinary_qa_untouched(r):
    text = '今天討論了什麼？'
    r.script[text] = NOT_A_TASK
    a = await r.say(text)
    return bool(a.text == 'ok' and len(r.calls) == 1 and not r.tasks() and not r.entered and r.flows() == 0)


CHECKS = [
    ('followup_deadline_three_chinese_bypasses_model', followup('明天下午三點')),
    ('followup_deadline_digit_three_bypasses_model', followup('明天下午3點')),
    ('single_turn_ready_directive_bypasses_model', single_turn),
    ('direct_mode_bypass', in_mode('direct')),
    ('ptc_mode_bypass_same_tool_gates', in_mode('ptc')),
    ('same_event_replay_idempotent', replay_same_event),
    ('second_event_same_task_never_duplicates', second_event_never_duplicates),
    ('concurrent_same_event_writes_once', concurrent_same_event),
    ('held_first_attempt_then_duplicate_event_both_receive_the_one_persisted_task', duplicate_of_a_held_complete_auto_opening_never_wins_with_a_draft_receipt),
    ('replay_never_reenters_the_writer_for_review_or_incomplete_drafts', reentering_the_writer_never_commits_a_review_or_incomplete_draft),
    ('concurrent_same_plan_writes_once', concurrent_same_plan),
    ('owner_leaving_after_plan_writes_nothing', raced_before_write(owner_leaves)),
    ('deadline_passing_after_plan_writes_nothing', raced_before_write(deadline_passes)),
    ('source_edited_after_plan_writes_nothing', raced_before_write(source_edited)),
    ('acl_revoked_after_plan_writes_nothing', acl_revoked_before_write),
    ('member_uncertain_negated_reported_questioned_or_multi_action_never_write', other_actors_and_stances_never_write),
    ('v1_command_or_plain_question_without_model_native_task_call_has_no_authority', commands_without_model_decision_grant_nothing),
    ('model_claim_of_success_is_never_a_receipt', model_claims_are_not_receipts),
    ('ambiguous_past_deferred_multi_owner_or_incomplete_fields_never_write', unresolved_or_incomplete_fields_never_write),
    ('forged_hint_missing_plan_or_arguments_cannot_write', forged_hint_or_arguments_cannot_write),
    ('tampered_plan_service_or_tool_keeps_model_path', tampered_plan_or_tool_keeps_model_path),
    ('proposal_plan_is_not_an_assignment', other_tool_plans_are_not_assignments),
    ('access_failures_never_write_no_leak', access_failures_never_write),
    ('write_errors_preserved_no_leak', write_error_preserved_no_leak),
    ('deadline_before_commit_unconfirmed_no_retry_or_list_advice', deadline_without_commit),
    ('deadline_after_commit_readback_exact_event_only', deadline_after_commit_confirms_exact_event),
    ('timeout_error_and_result_codes_are_ambiguous', timeout_errors_are_ambiguous),
    ('budget_exhausted_before_write_is_distinct_and_useful', budget_exhausted_before_write),
    ('answer_request_trusted_followup_end_to_end', answer_ok),
    ('answer_request_prepare_reply_failure_after_commit_fails_closed', answer_prepare_reply_fails_after_commit),
    ('answer_request_ledger_replay_bypasses_model_and_fails_closed', answer_replay_redelivery),
    ('answer_request_deadline_and_post_commit_error_readback', answer_deadline_cases),
    ('answer_request_ordinary_qa_still_uses_model_path', answer_ordinary_qa_untouched),
]


async def walkthrough():
    results = []
    for name, check in CHECKS:
        with TemporaryDirectory() as root:
            try:
                with rig(root) as r:
                    results.append({'name': name, 'passed': bool(await check(r))})
            except Exception as exc:   # type only; never message text or secrets
                results.append({'name': name, 'passed': False, 'error': type(exc).__name__})
    return results


def main(argv=None):
    checks = asyncio.run(walkthrough())
    report = {'offline': True, 'network': False, 'model': 'stub client: scripted native assign_task / create_task_proposal calls (validated frame)',
              'production_task_tools_installed': sorted(task_registry()[1]), 'checks': checks,
              'all_passed': all(c['passed'] for c in checks)}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['all_passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
