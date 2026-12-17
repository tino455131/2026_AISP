"""Offline regression for the trusted natural-language assignment bypass (no model, no history).

    python -m meeting_ai.check_task_nl_assign_bypass

Drives the PRODUCTION chain: build_channel_task_runtime + task_nl_runtime (real installed
assign_task module, temporary DB), then ask_channel.ask_question/_ask and the whole
ask_channel.answer_request with a FAKE model client that fails the check if it is ever called on the
trusted path. Discord REST, member lookup, source ACL and the NL candidate parser are fakes; there
is no network, API key, real DB or real Discord. Exit code 0 only if every check passes.
"""
import asyncio
import json
import os
import sqlite3
import sys
import time
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError
from team_storage.task_intent import Candidate
from team_storage.tool_plan import PlannedCall
from . import ask_channel, task_nl_runtime as nl
from .check_task_foundation import MEMBER
from .check_task_nl_flow import DUE_ROOT_DAY, OWNER, Bot
from .check_task_resolution_runtime import CHANNEL, GUILD, LEADER
from .routing import terminal_text
from .task_resolution_runtime import TaskResolutionRuntime
from .task_runtime import task_registry
from .tool_contract import ToolResult

SAVED = '工作：登入頁\n主責：**<@'                     # P43: the one four-line receipt of a persisted row
TEXT = '把登入頁交給小華，期限明天下午三點'


class Model:
    """Stands in for the OpenAI client: any call is a violation on the trusted path."""
    calls = 0

    def __init__(self, **_):
        self.responses = SimpleNamespace(create=self.create)
        self.local = 0

    async def create(self, **_):
        self.local += 1
        type(self).calls += 1
        raise RuntimeError('no model call is allowed here')

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


def _request(b, author, text, *, reply_to=None, channel=CHANNEL):
    mid = b.w.post(author, text, channel)
    req = {'guild_id': GUILD, 'channel_id': channel, 'member_id': author, 'event_key': 'message:' + mid,
           'message_id': mid, 'bot_user_id': '99', 'question': text, 'transport': 'reply', 'private': False,
           'username': 'tester'}
    if reply_to:
        req['reply_to_message_id'] = reply_to
    return req


async def build(b, author, text, **kw):
    """Production ingress; the 'model' is NOT asked to call the tool (that is _ask's job)."""
    return await b.rerun(_request(b, author, text, **kw), call_tool=False)


async def ask(rt, text, author=LEADER, *, context=None):
    """ask_question (typed-error mapping, as production) -> (result, model calls, trusted outcome)."""
    model, state = Model(), {'outcome': None}
    marker = ask_channel._NL_STATE.set(state)
    requester = {'user_id': author, 'username': 'tester', **rt.requester_hint}
    try:
        out = await ask_channel.ask_question(model, 'fake-model', text, context or rt.context, requester=requester)
    finally:
        ask_channel._NL_STATE.reset(marker)
    return out, model.local, state['outcome']


@contextmanager
def patched(**names):
    saved = {k: getattr(ask_channel, k) for k in names}
    for k, v in names.items():
        setattr(ask_channel, k, v)
    try:
        yield
    finally:
        for k, v in saved.items():
            setattr(ask_channel, k, v)


async def timed(wrapper, rt, text, *, budget, min_start=0.05):
    """Run ask() with a patched invoke_tool and a short whole-path deadline."""
    real = ask_channel.invoke_tool
    marker = ask_channel._PATH_DEADLINE.set(time.monotonic() + budget)
    began = time.monotonic()
    try:
        with patched(invoke_tool=lambda name, args, ctx: wrapper(real, name, args, ctx), NL_ASSIGN_MIN_START=min_start):
            out, calls, outcome = await ask(rt, text)
    finally:
        ask_channel._PATH_DEADLINE.reset(marker)
    return out, calls, outcome, time.monotonic() - began


def _ready(b, rt, out, calls):
    return (nl.trusted_assign_plan(rt.context, rt.requester_hint) and calls == 0 and out.get('ok') is True
            and out.get('workflow_status') == 'completed' and out.get('used_channel_history') is False
            and out.get('text') == terminal_text('completed') and len(b.tasks()) == 1)


# --------------------------------------------------------------------------- ready assignments
def followup(deadline_text):
    async def run(b):
        await b.turn(LEADER, '將登入頁任務指派給小華')               # question ACKed; only the deadline is missing
        rt, _ = await build(b, LEADER, deadline_text)
        out, calls, _ = await ask(rt, deadline_text)
        t = b.tasks()
        return (_ready(b, rt, out, calls) and (t[0]['title'], t[0]['owner_user_id'], t[0]['due_at']) == ('登入頁', OWNER, DUE_ROOT_DAY)
                and rt.status_text.startswith(SAVED))
    return run


async def single_turn(b):
    rt, _ = await build(b, LEADER, TEXT)
    out, calls, _ = await ask(rt, TEXT)
    return _ready(b, rt, out, calls) and rt.status_text.startswith(SAVED) and b.tasks()[0]['due_at'] == DUE_ROOT_DAY


def in_mode(mode):
    async def run(b):
        rt, _ = await build(b, LEADER, TEXT)
        out, calls, _ = await ask(rt, TEXT, context=replace(rt.context, mode=mode))
        return _ready(b, rt, out, calls)
    return run


async def replay_same_event(b):
    rt, req = await build(b, LEADER, TEXT)
    first, _, _ = await ask(rt, TEXT)
    second, calls, _ = await ask(rt, TEXT)                           # same context again: idempotent replay
    again, _ = await b.rerun(req, call_tool=False)                   # same event after restart: fixed saved text
    return (first.get('ok') and second.get('ok') and second.get('workflow_status') == 'completed' and calls == 0
            and len(b.tasks()) == 1 and again.status_text.startswith(SAVED)
            and not nl.trusted_assign_plan(again.context, again.requester_hint))


# --------------------------------------------------------------------------- never bypass
async def other_plans_keep_model_path(b):
    v1, _ = await build(b, LEADER, '指派：整理需求；主責：<@32>；期限：明天下午三點')       # v1 grammar plan
    member, _ = await build(b, MEMBER, TEXT)                                              # non-leader => proposal
    hedged, _ = await build(b, LEADER, '建議把登入頁交給小華，期限明天下午三點')              # hedged => proposal
    plain, _ = await build(b, LEADER, '今天討論了什麼？')                                    # ordinary QA, no plan
    forged = {'task_command': {'tool': 'assign_task'}}                                       # hint alone
    gates = [not nl.trusted_assign_plan(rt.context, rt.requester_hint) for rt in (v1, member, hedged)]
    out, calls, outcome = await ask(plain, '今天討論了什麼？')
    gates.append(not nl.trusted_assign_plan(plain.context, forged) and calls >= 1 and outcome is None)
    return all(gates) and not b.tasks()


async def tampered_plan_or_tool_gate(b):
    rt, _ = await build(b, LEADER, TEXT)
    plan = rt.context.plan
    extra = replace(plan, calls=plan.calls + (PlannedCall.from_arguments('extra', 'assign_task', {}),))
    wrong = replace(plan, calls=(PlannedCall('task', 'assign_task', '0' * 64),))
    renamed = replace(plan, workflow='task_command_v1')
    no_tool = replace(rt.context, allowed_tools=rt.context.allowed_tools - {'assign_task'})
    gates = [not nl.trusted_assign_plan(replace(rt.context, plan=p), rt.requester_hint) for p in (extra, wrong, renamed)]
    gates.append(not nl.trusted_assign_plan(rt.context, {}))                      # plan alone is not enough either
    gates.append(not nl.trusted_assign_plan(rt.context, {'task_command': {'tool': 'create_task_proposal'}}))
    gates.append(not nl.trusted_assign_plan(no_tool, rt.requester_hint))
    out, calls, outcome = await ask(rt, TEXT, context=no_tool)                      # falls back to the model path
    return all(gates) and calls >= 1 and outcome is None and not b.tasks()


async def uncertain_intent_never_writes(b):
    b.table = {'把登入頁交給小華': Candidate('non_task'), '把文件交給小華': Candidate('update'),
               '把設計稿交給小華': Candidate('assign', '設計稿', '小華')}
    flags = []
    for text in ('把登入頁交給小華', '把文件交給小華'):
        rt, _ = await build(b, LEADER, text)
        flags.append(not nl.trusted_assign_plan(rt.context, rt.requester_hint) and rt.context.plan is None)
    rt, _ = await build(b, LEADER, '把設計稿交給小華')                              # genuine ask-for-fields flow: no plan yet
    flags.append(rt.context.plan is None and rt.question is not None)
    return all(flags) and not b.tasks()


# --------------------------------------------------------------------------- typed errors (ask_question)
async def error_semantics(b):
    from channel_access import AccessDenied, AccessUnavailable
    rt, _ = await build(b, LEADER, TEXT)

    def raising(exc):
        async def authorize(_sources):
            raise exc
        return replace(rt.context, authorize_sources=authorize)
    results = {}
    for name, exc in (('unverified', StorageError('PERMISSION_UNVERIFIED')), ('unavailable', AccessUnavailable('x')),
                      ('denied', AccessDenied('x')), ('boom', RuntimeError('SECRET internal detail'))):
        results[name] = await ask(rt, TEXT, context=raising(exc))
    b.present.discard(OWNER)                                                         # owner left after the plan was saved
    gone = await ask(rt, TEXT)
    codes = {k: v[0] for k, v in results.items()}
    return (codes['unverified'] == {'ok': False, 'error_code': 'PERMISSION_UNVERIFIED'}
            and codes['unavailable'] == {'ok': False, 'error_code': 'PERMISSION_UNVERIFIED'}
            and codes['denied'] == {'ok': False, 'error_code': 'ACCESS_DENIED_USER'}
            and codes['boom'] == {'ok': False, 'error_code': 'UPSTREAM_UNAVAILABLE'} and 'SECRET' not in json.dumps(codes)
            and gone[0].get('ok') is False and isinstance(gone[0].get('error_code'), str)
            and rt.status_text == nl.T['assign_failed']
            and all(v[1] == 0 and v[2] == 'error' for v in (*results.values(), gone)) and not b.tasks())


# --------------------------------------------------------------------------- deadline / read-back (_ask level)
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


async def deadline_without_commit(b):
    rt, _ = await build(b, LEADER, TEXT)
    out, calls, outcome, took = await timed(hang_before_write, rt, TEXT, budget=0.3)
    settled = await nl.settle_unconfirmed(b.store, rt.context.execution, CHANNEL)
    return (outcome == 'ambiguous' and out.get('text') == nl.T['unconfirmed'] and out.get('ok') is True and calls == 0 and took < 2
            and settled == nl.T['unconfirmed'] and not b.tasks()
            and '再試' not in nl.T['unconfirmed'] and '清單' not in nl.T['unconfirmed'])


async def deadline_after_commit_confirms_exact_event(b):
    rt, _ = await build(b, LEADER, TEXT)
    out, calls, outcome, took = await timed(commit_then_hang, rt, TEXT, budget=0.5)
    scope = rt.context.execution
    settled = await nl.settle_unconfirmed(b.store, scope, CHANNEL)
    other_actor = await nl.settle_unconfirmed(b.store, replace(scope, actor_id=MEMBER), CHANNEL)
    other_channel = await nl.settle_unconfirmed(b.store, scope, '999')

    def broken():
        raise RuntimeError('db down')
    unreadable = await nl.settle_unconfirmed(SimpleNamespace(connection=broken), scope, CHANNEL)
    return (outcome == 'ambiguous' and len(b.tasks()) == 1 and took < 3
            and settled.startswith(SAVED) and OWNER in settled and settled.endswith(nl.T['confirmed'])   # scoped read-back: the receipt
            and settled.count('\n') == 3 and '（' in settled.split('\n')[2]
            and other_actor == nl.T['unconfirmed'] and other_channel == nl.T['unconfirmed'] and unreadable == nl.T['unconfirmed'])


async def timeout_errors_are_ambiguous(b):
    rt, _ = await build(b, LEADER, TEXT)
    seen = []
    for wrapper in (timeout_error_code, timeout_result_code):
        out, calls, outcome, _ = await timed(wrapper, rt, TEXT, budget=5)
        seen.append(outcome == 'ambiguous' and out.get('text') == nl.T['unconfirmed'] and out.get('ok') is True and calls == 0)
    return all(seen) and not b.tasks()


async def too_late_to_start(b):
    rt, _ = await build(b, LEADER, TEXT)
    started = []

    async def spy(real, name, args, ctx):
        started.append(name)
        return await real(name, args, ctx)
    out, calls, outcome, _ = await timed(spy, rt, TEXT, budget=1.0, min_start=5.0)  # < MIN_START left: do not begin a write
    text = out.get('text', '')
    return (not started and calls == 0 and outcome == 'not_started' and out.get('ok') is True and text == nl.T['too_slow']
            and text != nl.T['not_run'] and '沒有開始' in text and '重新送出' in text and '清單' not in text and not b.tasks())


# --------------------------------------------------------------------------- whole answer_request (behavioral)
@contextmanager
def harness(b):
    """Production answer_request() against the temp DB: only Discord/OpenAI/ACL edges are fakes."""
    @asynccontextmanager
    async def fetchers(_token):
        yield None, None

    async def member(_one, _guild, user_id):
        return SimpleNamespace(user_id=user_id, is_bot=False, membership_state='active') if user_id in b.present else None

    async def allow(_db, _guild, _owner, _scope_sources, sources, permission_client=None):
        return SourceAccessResult('allow', None, tuple(sources))

    def resolver(store):
        return TaskResolutionRuntime(store, token_provider=lambda: 'fake', fetchers_factory=b.w.world.discord.fetchers, deadline_s=45.0)
    env = {'OPENAI_API_KEY': 'offline-fake', 'VOICE_BOT_TOKEN': 'offline-fake'}
    before = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    Model.calls = 0
    try:
        with patched(TeamStore=lambda _db: b.store, check_source_set=allow, discord_rest_fetchers=fetchers, fetch_member=member,
                     AsyncOpenAI=Model, TaskResolutionRuntime=resolver):
            yield
    finally:
        for k, v in before.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


async def follow_up_request(b, text='明天下午三點'):
    _, ack = await b.turn(LEADER, '將登入頁任務指派給小華')           # real flow: question ACKed, only the deadline missing
    return _request(b, LEADER, text, reply_to=ack)                  # explicit Discord reply to the ACKed question


async def answer_ok(b):
    req = await follow_up_request(b)
    with harness(b):
        result = await ask_channel.answer_request('unused.db', req)
    t = b.tasks()
    return (result.get('ok') is True and result.get('delivery_id') and result.get('text', '').startswith(SAVED)
            and Model.calls == 0 and len(t) == 1 and t[0]['due_at'] == DUE_ROOT_DAY)


async def answer_prepare_reply_fails_after_commit(b):
    unconfirmed = {'ok': False, 'error_code': 'TASK_OUTCOME_UNCONFIRMED'}
    stale = {'ok': False, 'error_code': 'STALE_JOB'}                                  # deleted question: Node stays SILENT
    seen = []
    for error, expected in ((StorageError('HISTORY_CHANGED'), unconfirmed), (StorageError('STALE_JOB'), stale),
                            (sqlite3.OperationalError('disk'), unconfirmed)):
        with TemporaryDirectory() as root:
            c = Bot(root)
            req = await follow_up_request(c)

            def broken(*_a, _e=error, **_k):
                raise _e
            c.store.prepare_reply = broken                                           # task commits, reply cannot be prepared
            with harness(c):
                seen.append((await ask_channel.answer_request('unused.db', req), expected, len(c.tasks()), Model.calls))
    return all(r == expected and n == 1 and m == 0 for r, expected, n, m in seen)


async def answer_replay_redelivery(b):
    """Same event redelivered after a lost prepare_reply: ledger replay, 0 model calls, no new task."""
    unconfirmed = {'ok': False, 'error_code': 'TASK_OUTCOME_UNCONFIRMED'}
    req = await follow_up_request(b)
    real = b.store.prepare_reply

    def failing(error):
        def broken(*_a, **_k):
            raise error
        return broken
    seen = []
    for prepare in (failing(StorageError('HISTORY_CHANGED')),      # first delivery: task saved, reply lost
                    failing(sqlite3.OperationalError('disk')),     # redelivery: replay + storage failure
                    failing(StorageError('STALE_JOB')),            # redelivery after the question was deleted
                    real):                                         # redelivery with a healthy store
        b.store.prepare_reply = prepare
        with harness(b):
            seen.append((await ask_channel.answer_request('unused.db', req), Model.calls, len(b.tasks())))
    first, storage, stale, healthy = seen
    replay_calls = [storage[1], stale[1], healthy[1]]
    return (first[0] == unconfirmed and storage[0] == unconfirmed and stale[0] == {'ok': False, 'error_code': 'STALE_JOB'}
            and healthy[0].get('ok') is True and healthy[0].get('delivery_id') and healthy[0].get('text', '').startswith(SAVED)
            and replay_calls == [0, 0, 0] and all(s[2] == 1 for s in seen))


async def answer_deadline_cases(b):
    out = {}
    for name, wrapper in (('after_commit', commit_then_hang), ('before_commit', hang_before_write),
                          ('timeout_error', timeout_error_code), ('post_commit_error', commit_then_raise)):
        with TemporaryDirectory() as root:
            c = Bot(root)
            req = await follow_up_request(c)
            real = ask_channel.invoke_tool
            with harness(c), patched(invoke_tool=lambda n, a, x, w=wrapper, r=real: w(r, n, a, x),
                                     NL_ASSIGN_BUDGET=0.8, NL_ASSIGN_MIN_START=0.05):
                out[name] = (await ask_channel.answer_request('unused.db', req), len(c.tasks()))
    after, before, terr, post = out['after_commit'], out['before_commit'], out['timeout_error'], out['post_commit_error']
    return (after[0].get('text', '').endswith(nl.T['confirmed']) and after[0].get('text', '').count('\n') == 3 and after[1] == 1
            and after[0].get('delivery_id')
            and before[0].get('text') == nl.T['unconfirmed'] and before[1] == 0 and before[0].get('delivery_id')
            and terr[0].get('text') == nl.T['unconfirmed'] and terr[1] == 0
            and post[0].get('text', '').endswith(nl.T['confirmed']) and post[0].get('text', '').count('\n') == 3
            and post[1] == 1 and post[0].get('ok') is True
            and not any('再試' in r[0].get('text', '') or '清單' in r[0].get('text', '') for r in out.values()))


async def answer_permission_error_preserved(b):
    req = await follow_up_request(b)

    async def deny(real, name, args, ctx):
        raise StorageError('PERMISSION_UNVERIFIED')           # refused BEFORE any write
    real = ask_channel.invoke_tool
    with harness(b), patched(invoke_tool=lambda n, a, x: deny(real, n, a, x)):
        result = await ask_channel.answer_request('unused.db', req)
    return result == {'ok': False, 'error_code': 'PERMISSION_UNVERIFIED'} and not b.tasks()


async def answer_budget_exhausted(b):
    req = await follow_up_request(b)
    with harness(b), patched(NL_ASSIGN_BUDGET=1.0):          # < MIN_START left before the write could begin
        result = await ask_channel.answer_request('unused.db', req)
    return (result.get('ok') is True and result.get('delivery_id') and result.get('text') == nl.T['too_slow']
            and not b.tasks() and Model.calls == 0)


async def answer_ordinary_qa_untouched(b):
    req = _request(b, LEADER, '今天討論了什麼？')
    with harness(b):
        result = await ask_channel.answer_request('unused.db', req)
    return Model.calls >= 1 and result.get('ok') is False and not b.tasks()      # model path ran (fake failed), no task


CHECKS = [
    ('followup_deadline_three_chinese_bypasses_model', followup('明天下午三點')),
    ('followup_deadline_digit_three_bypasses_model', followup('明天下午3點')),
    ('single_turn_ready_directive_bypasses_model', single_turn),
    ('direct_mode_bypass', in_mode('direct')),
    ('ptc_mode_bypass_same_tool_gates', in_mode('ptc')),
    ('same_event_replay_idempotent', replay_same_event),
    ('v1_member_hedged_plain_or_hint_only_keep_model_path', other_plans_keep_model_path),
    ('tampered_plan_missing_hint_or_tool_keeps_model_path', tampered_plan_or_tool_gate),
    ('uncertain_or_update_intent_never_plans_a_write', uncertain_intent_never_writes),
    ('typed_errors_preserved_no_leak', error_semantics),
    ('deadline_before_commit_unconfirmed_no_retry_or_list_advice', deadline_without_commit),
    ('deadline_after_commit_readback_exact_event_only', deadline_after_commit_confirms_exact_event),
    ('timeout_error_and_result_codes_are_ambiguous', timeout_errors_are_ambiguous),
    ('budget_exhausted_before_write_is_distinct_and_useful', too_late_to_start),
    ('answer_request_trusted_followup_end_to_end', answer_ok),
    ('answer_request_prepare_reply_failure_after_commit_fails_closed', answer_prepare_reply_fails_after_commit),
    ('answer_request_ledger_replay_bypasses_model_and_fails_closed', answer_replay_redelivery),
    ('answer_request_deadline_and_post_commit_error_readback', answer_deadline_cases),
    ('answer_request_pre_write_permission_error_preserved', answer_permission_error_preserved),
    ('answer_request_budget_exhausted_text_delivered', answer_budget_exhausted),
    ('answer_request_ordinary_qa_still_uses_model_path', answer_ordinary_qa_untouched),
]


async def walkthrough():
    results = []
    for name, check in CHECKS:
        with TemporaryDirectory() as root:
            try:
                results.append({'name': name, 'passed': bool(await check(Bot(root)))})
            except Exception as exc:   # type only; never message text or secrets
                results.append({'name': name, 'passed': False, 'error': type(exc).__name__})
    return results


def main(argv=None):
    checks = asyncio.run(walkthrough())
    report = {'offline': True, 'network': False, 'model': 'fake client that fails the check if called',
              'production_task_tools_installed': sorted(task_registry()[1]), 'checks': checks,
              'all_passed': all(c['passed'] for c in checks)}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['all_passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
