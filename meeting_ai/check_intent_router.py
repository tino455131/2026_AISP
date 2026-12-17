"""Offline production checks for the P41 unified intent router (channel + DM).

    python -m meeting_ai.check_intent_router

Part 1 exercises the PURE interface (team_storage.task_intent relation rules + meeting_ai.intent_router)
over a synthetic message table. Part 2 drives the PRODUCTION chain (build_channel_task_runtime, task_nl_runtime,
ask_channel.answer_request / ask_question with its real routing schema) on temporary databases. Discord REST,
member lookup, source ACL, the candidate extractor and the OpenAI routing client are FAKES; there is no
network, API key, real DB or real Discord. "ACK" is a simulated outbox receipt. Exit code 0 only if every named
check passes. A failed check prints a short synthetic reason (never user data from a real system).
"""
import asyncio
import json
import sys
from contextlib import contextmanager
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from team_storage import task_directive as td
from team_storage.common import StorageError
from team_storage.evidence import ProvenanceTracker
from team_storage.task_intent import Candidate, IntentRefusal, match_directive, task_cues
from . import ask_channel, task_nl_runtime as nl
from .check_task_foundation import BOT, MEMBER
from .check_task_nl_assign_bypass import SAVED, _request, follow_up_request, harness, patched
from .check_task_nl_flow import NLP, OWNER, Bot
from .check_task_resolution_runtime import CHANNEL, LEADER
from .intent_router import DM_TEXT, TASK_ROUTE_INSTRUCTIONS, RouteTask, analyze, dm_blocks_task
from .task_runtime import build_channel_task_runtime
from .tool_context import PrivateAudience, ToolContext
from .tools import invoke_tool

AT = f'<@{BOT}> '
OWN = '<@32>'
SHOT = '<@32> 在明天早上九點前要完成影片拍攝'          # the reported screenshot sentence (owner mention + 前 deadline)
META = {'model_id': 'fake-offline', 'parser_version': 'fixture'}
# (text, owner reference in the original, deadline ON THE ORIGINAL (or None), reviewed relation rule)
ORDERINGS = (
    ('把影片拍攝交給 <@32>', OWN, None, 'ba_give'),
    (SHOT, OWN, '明天早上九點前', 'cx_owner_do'),
    ('影片拍攝就麻煩 <@32> 了', OWN, None, 'cx_delegate'),
    ('明天九點前，影片拍攝由 <@32> 負責', OWN, '明天九點前', 'cx_by_owner'),
    ('明天九點前，<@32> 要完成影片拍攝', OWN, '明天九點前', 'cx_owner_do'),
    ('<@32> 要完成影片拍攝，期限明天下午三點', OWN, '明天下午三點', 'cx_owner_do'),
    ('影片拍攝麻煩 <@32> 負責，明天九點前', OWN, '明天九點前', 'cx_delegate'),
    ('小華在明天下午三點前要完成影片拍攝', '小華', '明天下午三點前', 'cx_owner_do'),
)
# Must never become a proposal or a task: action == 'none' (hard) ...
HARD = ('不要把影片拍攝交給 <@32>', '<@32> 不用在明天九點前完成影片拍攝', '<@32> 在明天九點前要完成影片拍攝嗎',
        '<@32> 明天九點前要完成影片拍攝 對不對', '請問影片拍攝要交給 <@32> 嗎', '聽說影片拍攝就麻煩 <@32> 了', '「<@32> 要完成影片拍攝」',
        '如果有空影片拍攝就麻煩 <@32> 了', '> <@32> 要完成影片拍攝', '有沒有人要把影片拍攝交給 <@32>')
# ... or never a direct assignment / proposal: action in (none, ask)
NO_WRITE = ('老師說影片拍攝由 <@32> 負責', '<@32> 說他要完成影片拍攝', '<@32> 昨天已經完成影片拍攝了', '影片拍攝改由 <@32> 負責',
            '把影片拍攝改交給 <@32>', '影片拍攝重新指派給 <@32>', '<@32> 要完成影片拍攝和剪輯', '把影片拍攝交給 <@32>，把剪輯交給 <@33>',
            '<@32> 要完成影片拍攝，<@33> 要完成剪輯', '明天九點前，<@32> 要完成影片拍攝，期限後天', '把 <@32> 交給影片拍攝',
            '<@32> 要把影片拍攝交給 <@33>', '影片拍攝交給 <@32> <@33>', '我們要完成影片拍攝', '明天九點前要完成影片拍攝',
            '影片拍攝就麻煩 <@32> 和 <@33> 了', '<@32> 在明天九點前要完成影片拍攝，然後把剪輯交給 <@33>')


def cand(owner=OWN, deadline=None, title='影片拍攝', intent='assign'):
    return Candidate(intent, title, owner, deadline)


def why(ok, *notes):
    return True if ok else (False, ' | '.join(str(n) for n in notes))


# ----------------------------------------------------------------------------- part 1: pure interface
def orderings_bind_the_same_work():
    for text, owner, deadline, rule in ORDERINGS:
        raw = AT + text
        got = analyze(raw, cand(owner, deadline), bot_user_id=BOT)
        spans = (got.title, got.owner, got.deadline)
        if got.action != 'direct' or got.relation != rule:
            return False, f'{text!r}: {got.action}/{got.relation}/{got.reason}'
        if got.title.text != '影片拍攝' or got.owner.text != owner or (got.deadline.text if got.deadline else None) != deadline:
            return False, f'{text!r}: fields {[s.text if s else None for s in spans]}'
        if not all(s.check(raw) for s in spans if s):          # offsets index the ORIGINAL text
            return False, f'{text!r}: span offsets'
        if got.missing != (() if deadline else ('deadline',)):
            return False, f'{text!r}: missing {got.missing}'
    return True


def action_prefix_title_tolerated():
    got = analyze(AT + SHOT, cand(OWN, '明天早上九點前', title='完成影片拍攝'), bot_user_id=BOT)
    return why(got.action == 'direct' and got.title.text == '影片拍攝', got)


def hard_rejects_create_nothing():
    for text in HARD:
        got = analyze(AT + text, cand(), bot_user_id=BOT)
        if got.action != 'none':
            return False, f'{text!r}: {got.action}/{got.reason}'
    return True


def unproven_text_never_assigns():
    for text in NO_WRITE:
        got = analyze(AT + text, cand(), bot_user_id=BOT)
        if got.action not in ('none', 'ask'):
            return False, f'{text!r}: {got.action}/{got.reason}'
    return True


def soft_hedge_is_at_most_a_proposal():
    got = analyze(AT + '<@32> 可能要完成影片拍攝', cand(), bot_user_id=BOT)
    sug = analyze(AT + '建議影片拍攝由 <@32> 負責', cand(intent='propose'), bot_user_id=BOT)
    return why(got.action != 'direct' and sug.action in ('proposal', 'none') and sug.action != 'direct', got.action, sug.action)


def model_is_never_authority():
    raw = AT + SHOT
    for candidate, expected in ((cand(OWN, '明天早上九點前', intent='propose'), 'none'), (cand(OWN, '明天早上九點前', intent='update'), 'update'),
                                (cand(OWN, '明天早上九點前', intent='non_task'), 'none'), (cand(OWN, '明天早上九點前', intent='clarify'), 'none'),
                                (cand('<@33>', '明天早上九點前'), 'ask'),                        # wrong owner
                                (cand(OWN, '明天早上九點前', title='剪輯'), 'ask'),                # invented title
                                (cand(OWN, '後天下午三點前'), 'ask'),                              # invented deadline
                                (cand(OWN, None), 'ask'),                                          # dropped deadline
                                (Candidate('assign', '影片拍攝', OWN, '明天早上九點前', True), 'ask'),   # forced "another task"
                                (None, 'none'), ('assign', 'none')):
        got = analyze(raw, candidate, bot_user_id=BOT)
        if got.action != expected:
            return False, f'{candidate!r}: {got.action}/{got.reason} != {expected}'
        if got.action == 'direct':
            return False, 'unexpected direct'
    return True


def model_title_alone_is_never_evidence():
    cases = ((AT + '你好', Candidate('propose', '你好')), (AT + '你好', Candidate('assign', '你好', None, None)),
             (AT + '請幫我整理現在這個頻道昨天的討論紀錄', Candidate('propose', '討論紀錄', '<@77>', None)),
             (AT + '請幫我整理現在這個頻道昨天的討論紀錄', Candidate('assign', '討論紀錄', '小王', None)))
    for raw, candidate in cases:
        got = analyze(raw, candidate, bot_user_id=BOT)
        if got.action != 'none':
            return False, f'{raw!r}: {got.action}/{got.reason}'
    ok = (analyze(AT + '建議把影片拍攝交給 <@32>', cand(intent='propose'), bot_user_id=BOT).action == 'proposal'
          and analyze(AT + '建議 <@32> 可能要負責影片拍攝', cand(), bot_user_id=BOT).action == 'proposal'
          and analyze(AT + '<@32> 可能要完成影片拍攝', cand(), bot_user_id=BOT).action in ('none', 'proposal'))
    return why(ok, 'legitimate explicit proposal/hedge must stay a proposal')


def read_only_qa_and_bot_owner_are_never_tasks():
    for text, candidate in (('請總結 <@32> 負責的工作', Candidate('assign', None, None, None)),
                            ('請總結 <@32> 負責的工作', Candidate('assign', '工作', OWN)),
                            ('請整理上週的建議事項', Candidate('propose', '建議事項', None, None)),
                            ('幫我列出本週期限內的事項', Candidate('assign', '事項', None, '本週期限'))):
        got = analyze(AT + text, candidate, bot_user_id=BOT)
        if got.action != 'none':
            return False, f'{text!r}: {got.action}/{got.reason}'
    kept = analyze(AT + '把整理影片交給 <@32>', Candidate('assign', '整理影片', OWN), bot_user_id=BOT)
    if kept.action != 'direct' or kept.title.text != '整理影片':
        return False, f'work title with 整理: {kept.action}'
    for text in ('請總結 <@32> 昨天的發言', '幫我整理 <@32> 昨天的討論', '查一下 <@32> 說了什麼'):
        for candidate in (Candidate('assign', '發言', OWN), Candidate('propose', '發言', OWN), Candidate('propose', '討論', OWN, '昨天')):
            got = analyze(AT + text, candidate, bot_user_id=BOT)
            if got.action != 'none':
                return False, f'{text!r}: {got.action}/{got.reason}'
    for owner in (f'<@{BOT}>', f'<@!{BOT}>'):
        for text in ('建議把影片拍攝交給 ' + owner, '把影片拍攝交給 ' + owner):
            if analyze(AT + text, cand(owner, intent='propose'), bot_user_id=BOT).action not in ('none',):
                return False, f'{text!r}: bot as owner'
    # grounding is inside the body bounds: the leading bot mention is never a title/owner span
    return why(analyze(AT + '建議把影片拍攝交給 <@32>', Candidate('propose', '影片拍攝', f'<@{BOT}>'), bot_user_id=BOT).owner is None, 'owner')


def reassignment_is_refused_but_work_titles_survive():
    keep = analyze(AT + '把登入頁改成深色模式交給 <@32>', Candidate('assign', '登入頁改成深色模式', OWN), bot_user_id=BOT)
    refused = [analyze(AT + t, Candidate('assign', '海報', '小華'), bot_user_id=BOT).action
               for t in ('把海報改交給小華', '把海報改由小華負責', '海報重新指派給小華', '把海報換給小華')]
    return why(keep.action == 'direct' and keep.title.text == '登入頁改成深色模式' and all(a != 'direct' for a in refused), keep.action, refused)


def invented_action_prefix_never_agrees():
    raw = AT + '把文件交給 <@32>，期限明天上午九點'
    bad = analyze(raw, Candidate('assign', '交付文件', OWN, '明天上午九點'), bot_user_id=BOT)
    good = analyze(raw, Candidate('assign', '文件', OWN, '明天上午九點'), bot_user_id=BOT)
    literal = analyze(AT + SHOT, cand(OWN, '明天早上九點前', title='完成影片拍攝'), bot_user_id=BOT)
    return why(bad.action == 'ask' and good.action == 'direct' and literal.action == 'direct', bad.action, good.action, literal.action)


def revalidation_uses_the_same_audited_rules():
    """task_directive._root re-runs match_directive on the full current text and compares audit(): the
    audit is stable for the same text, and a rewrite that changes the relation no longer matches."""
    for text, owner, deadline, rule in ORDERINGS:
        a, b = match_directive(AT + text, bot_user_id=BOT), match_directive(AT + text, bot_user_id=BOT)
        if isinstance(a, IntentRefusal) or a.audit() != b.audit() or a.rule_id != rule:
            return False, f'{text!r}: unstable audit'
        for prefix in ('老師說', '我覺得', '不要'):
            if not isinstance(match_directive(AT + prefix + text, bot_user_id=BOT), IntentRefusal):
                return False, f'{text!r}: {prefix} rewrite still matches'
    return True


def dm_uses_the_same_interface_and_never_blocks_help():
    block = [dm_blocks_task(t, cand(o, d)) for t, o, d, _ in ORDERINGS]
    other = (dm_blocks_task('把提醒時間改成早上九點', Candidate('assign', '提醒時間', None)),
             dm_blocks_task('第一題是什麼意思', Candidate('assign', '第一題', None)),
             dm_blocks_task('<@32> 在明天九點前要完成影片拍攝嗎', cand()),
             dm_blocks_task('把影片拍攝交給 <@32>', None), dm_blocks_task('把影片拍攝交給 <@32>', cand(intent='update')))
    return why(all(block) and not any(other), block, other)


def cheap_cues_are_hints_only():
    cue = lambda text: task_cues(AT + text, bot_user_id=BOT)  # noqa: E731
    return why(not cue('你好') and not cue('誰負責登入頁') and cue(SHOT) and cue('明天下午三點') and cue('<@32> 明天會下雨嗎'),
               [cue(t) for t in ('你好', '誰負責登入頁', SHOT, '明天下午三點')])


def routed_schema_is_strict_and_legacy_compatible():
    def nodes(schema):
        yield schema
        yield from schema.get('$defs', {}).values()
    new = RouteTask.model_json_schema()          # the parameters of the native task_request function (strict)
    for node in nodes(new):
        if node.get('type') == 'object' and (set(node['required']) != set(node['properties']) or node.get('additionalProperties') is not False):
            return False, 'non-strict object node'
    if set(new['properties']) != {'intent', 'title', 'owner_reference', 'deadline_text', 'new_task', 'frame'}:
        return False, 'property sets'
    with_task = RouteTask.model_validate_json(json.dumps({
        'intent': 'assign', 'title': '影片拍攝', 'owner_reference': OWN, 'deadline_text': None, 'new_task': False}))
    rejected = 0
    for bad in ({'intent': 'delete', 'title': None, 'owner_reference': None, 'deadline_text': None, 'new_task': False},
                {'intent': 'assign', 'title': None, 'owner_reference': None, 'deadline_text': None, 'new_task': False, 'x': 1},
                {'intent': 'assign', 'title': None, 'owner_reference': None, 'deadline_text': None}):
        try:
            RouteTask.model_validate_json(json.dumps(bad))
        except ValueError:
            rejected += 1
    return why(with_task.title == '影片拍攝' and with_task._legacy and rejected == 3, rejected)


# ----------------------------------------------------------------------------- part 2: production chain
def flows(b):
    return b.w.rows("SELECT COUNT(*) AS n FROM operation_requests WHERE tool_name='task_nl_flow_v1'")[0]['n']


def proposals(b):
    return b.w.rows('SELECT title, proposed_owner_user_id FROM task_proposals')


def paused(b, rt):
    return td.has_paused_flow(b.store, rt.context.execution, channel_id=CHANNEL)


def table(b, *entries):
    b.table = {**NLP, **dict(entries)}


async def two_open_flows(b):
    await b.turn(LEADER, '把文件交給小華')
    await b.turn(LEADER, '把設計稿交給小華')


async def screenshot_opens_work_and_keeps_old_flows(b):
    table(b, (SHOT, cand(OWN, '明天早上九點前')))
    await two_open_flows(b)
    before, calls = flows(b), b.extract_calls
    rt, _ = await b.turn(LEADER, SHOT)
    done, text = b.tasks(), rt.status_text or ''
    made = ([t for t in done if t['title'] == '影片拍攝' and t['owner_user_id'] == OWNER] if done else
            ('影片拍攝' in text and '期限' in text and flows(b) == before + 1))
    ok = made and not paused(b, rt) and b.extract_calls == calls + 1 and '無法可靠解析' not in text and (done or '保存正式任務' not in text)
    return ok, ('task saved: ' + done[0]['due_at'] if done else 'asked: ' + text[:60])


async def orderings_end_to_end():
    outcomes = []
    for text, owner, deadline, rule in ORDERINGS:
        with TemporaryDirectory() as root:
            b = Bot(root)
            table(b, (text, cand(owner, deadline)))
            rt, _ = await b.turn(LEADER, text)
            done, said = b.tasks(), rt.status_text or ''
            if done:
                ok = len(done) == 1 and done[0]['title'] == '影片拍攝' and done[0]['owner_user_id'] == OWNER and deadline is not None
            else:                      # asked for the missing / unresolvable field, nothing claimed
                ok = '影片拍攝' in said and '期限' in said and '保存正式任務' not in said and flows(b) == 1
            if not ok:
                return False, f'{text!r}: tasks={len(done)} text={said[:70]!r}'
            outcomes.append('task' if done else 'asked')
    return True, ','.join(outcomes)


async def member_gets_a_proposal_only(b):
    table(b, (SHOT, cand(OWN, '明天早上九點前')))
    rt, _ = await b.turn(MEMBER, SHOT)
    p = proposals(b)
    return why(not b.tasks() and len(p) == 1 and p[0]['title'] == '影片拍攝' and flows(b) == 0, p, rt.status_text)


async def unsupported_time_asks_and_never_claims_success(b):
    text = '<@32> 在下下下週前要完成影片拍攝'
    table(b, (text, cand(OWN, '下下下週前')))
    rt, _ = await b.turn(LEADER, text)
    said = rt.status_text or ''
    return why(not b.tasks() and '期限' in said and '影片拍攝' in said and '保存正式任務' not in said and flows(b) == 1, said)


async def rejected_text_changes_nothing_and_pauses_nothing(b):
    texts = ('老師說影片拍攝由 <@32> 負責', '<@32> 在明天九點前要完成影片拍攝嗎', '不要把影片拍攝交給 <@32>', '影片拍攝改由 <@32> 負責',
             '<@32> 要完成影片拍攝和剪輯', '把影片拍攝交給 <@32>，把剪輯交給 <@33>')
    table(b, *((t, cand()) for t in texts))
    await two_open_flows(b)
    before = flows(b)
    for text in texts:
        rt, _ = await b.say(LEADER, text)
        if b.tasks() or proposals(b) or flows(b) != before or paused(b, rt):
            return False, f'{text!r}: tasks={len(b.tasks())} proposals={len(proposals(b))} paused={paused(b, rt)} status={rt.status_text}'
    rt, _ = await b.say(LEADER, '你好')                         # a real, cue-free topic switch still pauses at once
    return why(paused(b, rt), 'ordinary topic switch no longer pauses')


async def cheap_exits_pay_nothing(b):
    b.parser = False
    for text in ('今天大家討論了什麼', '把提醒時間改成早上九點', '誰負責登入頁？', '第一題是什麼意思', '你好'):
        rt, _ = await b.say(LEADER, text)
        if rt.status_text is not None or rt.requester_hint or getattr(b, 'extract_calls', 0) != 0 or rt.pause_pending:
            return False, f'{text!r}: status={rt.status_text} calls={getattr(b, "extract_calls", 0)}'
    return True


async def edited_original_fails_revalidation(b):
    table(b, ('影片拍攝就麻煩 <@32> 了', cand()))
    rt, q = await b.turn(LEADER, '影片拍攝就麻煩 <@32> 了')            # question ACKed: deadline missing
    asked = '影片拍攝' in (rt.status_text or '') and '期限' in (rt.status_text or '')
    b.sql('UPDATE messages SET content=?, edited_at=? WHERE message_id=?', f'<@{BOT}> 老師說影片拍攝就麻煩 <@32> 了', b.store.now(), int(rt.mid))
    after, _ = await b.say(LEADER, '明天下午三點', reply_to=q)
    return why(asked and not b.tasks() and '沒有' in (after.status_text or ''), asked, after.status_text)


async def routed_candidate(b, author, text, candidate, *, call_tool=True):
    """The production entry the routing lane uses: the candidate replaces the keyword gate AND the extractor."""
    mid = b.w.post(author, text)
    req = {'guild_id': '10', 'channel_id': CHANNEL, 'member_id': author, 'event_key': 'message:' + mid, 'message_id': mid,
           'bot_user_id': BOT, 'question': text, 'transport': 'reply', 'private': False}
    rt = await build_channel_task_runtime(b.store, b.w.context(author, mid, CHANNEL), req, registry=b.reg[0], installed=b.reg[1],
                                          owner_checker=b.owner_check, fetch_member=b.fetch_member, extract=b.extract,
                                          routed=(candidate, META))
    tool = rt.requester_hint.get('task_command', {}).get('tool')
    if tool and call_tool:
        await invoke_tool(tool, '{}', rt.context)
    return rt


async def routed_path_is_grounded_and_never_pauses(b):
    await two_open_flows(b)
    before, calls = flows(b), b.extract_calls
    free = '<@32> 明天九點前把影片拍攝弄好'                                   # no trigger word, no reviewed relation
    a = await routed_candidate(b, LEADER, free, cand(OWN, '明天九點前'))
    asked = a.status_text == nl.T['uncertain']                                # relation unproven => fixed ask, no write
    q = await routed_candidate(b, LEADER, '<@32> 明天九點前要完成影片拍攝嗎', cand(OWN, '明天九點前'))
    u = await routed_candidate(b, LEADER, '<@32> 的影片拍攝延到後天', cand(OWN, None, intent='update'))
    n = await routed_candidate(b, LEADER, '今天天氣很好', Candidate('non_task'))
    c = await routed_candidate(b, LEADER, SHOT, cand(OWN, '明天早上九點前'))   # shaped: proven without any extractor call
    started = bool(c.requester_hint or c.question) or '影片拍攝' in (c.status_text or '')
    return why(asked and q.status_text is None and u.status_text == nl.T['update'] and n.status_text is None and started
               and b.extract_calls == calls and not paused(b, a) and not any(r.pause_pending for r in (a, q, u, n, c))
               and not proposals(b) and flows(b) >= before,
               a.status_text, q.status_text, u.status_text, n.status_text, b.extract_calls - calls)


# --- ask_channel (real routing schema) with a fake routing client
class RouteModel:
    calls, payload, seen = 0, None, []

    def __init__(self, **_):
        self.responses = SimpleNamespace(create=self.create)

    @classmethod
    def reset(cls, payload=None):
        cls.calls, cls.payload, cls.seen = 0, payload, []

    async def create(self, **kw):
        """Native Responses stub: no classification call exists (tool_choice=auto, no json_schema). A scripted task
        candidate becomes a ``task_request`` function_call; the follow-up call and plain answers are text."""
        assert 'text' not in kw and kw.get('tool_choice') in ('auto', 'none')
        payload = dict(type(self).payload or route())
        items = kw['input'] if isinstance(kw['input'], list) else []
        if any(isinstance(i, dict) and i.get('type') == 'function_call_output' for i in items):
            return SimpleNamespace(status='completed', output=[], output_text=payload.get('answer') or 'ok')
        type(self).calls += 1
        names = {t['name'] for t in kw['tools']}
        type(self).seen.append({'props': {'task_candidate'} if 'task_request' in names else set(), 'names': names,
                                'instructions': kw['instructions']})
        task = payload.get('task_candidate')
        if task is not None and 'frame' not in task:
            task = framed(task)                      # the native function requires an explicit, complete semantic frame
        if task is not None and 'task_request' in names:
            call = SimpleNamespace(type='function_call', name='task_request', arguments=json.dumps(task, ensure_ascii=False),
                                   call_id='call-1', caller=None,
                                   model_dump=lambda **k: {'type': 'function_call', 'name': 'task_request', 'call_id': 'call-1',
                                                           'arguments': '{}'})
            return SimpleNamespace(status='completed', output=[call], output_text='')
        return SimpleNamespace(status='completed', output=[], output_text=payload.get('answer') or 'ok')

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


def route(answer='模型：一般回答', task=None, kind='general'):
    return {'route': kind, 'answer': answer, 'dialogue_act': 'none', 'task_candidate': task}


def task_json(title='影片拍攝', owner=OWN, deadline=None, intent='assign'):
    return {'intent': intent, 'title': title, 'owner_reference': owner, 'deadline_text': deadline, 'new_task': False}


def framed(task, **over):
    """A REAL semantic frame next to the candidate (the live strict schema requires it)."""
    return {**task, 'frame': {'stance': 'directive', 'confidence': 'clear', 'deadline_local': None, 'deadline_deferred': False,
                              'relates_to': None, 'followup': 'none', 'single_action': False, **over}}


@contextmanager
def lane_harness(b):
    saved = nl.extract_task_candidate
    nl.extract_task_candidate = b.extract                    # the P38-B extractor is a fake (no API key, no network)
    try:
        with harness(b), patched(AsyncOpenAI=RouteModel):
            yield
    finally:
        nl.extract_task_candidate = saved


async def answer(b, text, payload, author=LEADER):
    RouteModel.reset(payload)
    req = _request(b, author, text)
    with lane_harness(b):
        result = await ask_channel.answer_request('unused.db', req)
    return result, req


async def lane_free_form_suggestion_is_asked_not_executed(b):
    await two_open_flows(b)
    before, calls = flows(b), b.extract_calls
    text = '<@32> 明天九點前把影片拍攝弄好'
    result, req = await answer(b, text, route(task=task_json(deadline='明天九點前')))
    scope = b.w.context(LEADER, req['message_id'], CHANNEL).execution
    # 明天九點前 has no 上午／下午: the grounded owner is kept as a draft and ONLY the deadline is asked, specifically
    # (never guessed, never written); one routing call, no extractor, nothing paused.
    return why(result.get('ok') and '任務草稿' in result['text'] and '還缺：期限' in result['text'] and '上午' in result['text']
               and RouteModel.calls == 1 and b.extract_calls == calls
               and 'task_candidate' in RouteModel.seen[0]['props'] and TASK_ROUTE_INSTRUCTIONS in RouteModel.seen[0]['instructions']
               and not b.tasks() and not proposals(b) and flows(b) == before + 1 and not td.has_paused_flow(b.store, scope, channel_id=CHANNEL),
               result, RouteModel.calls, flows(b) - before)


async def lane_false_positive_falls_back_to_the_answer_without_pausing(b):
    """An IGNORED false suggestion must leave older flows exactly as the same QA without any suggestion."""
    seen = []
    for payload in (route(task=task_json(title='下雨', deadline='明天')), route(),
                    route(task=task_json('發言', OWN, intent='propose'))):
        with TemporaryDirectory() as root:
            c = Bot(root)
            await two_open_flows(c)
            text = '請總結 <@32> 昨天的發言' if payload['task_candidate'] and payload['task_candidate']['title'] == '發言' else '<@32> 明天會下雨嗎'
            out, req = await answer(c, text, payload)
            scope = c.w.context(LEADER, req['message_id'], CHANNEL).execution
            seen.append((out.get('ok') and out['text'] == '模型：一般回答' and not c.tasks() and not proposals(c),
                         td.has_paused_flow(c.store, scope, channel_id=CHANNEL)))
    # P42: a question/query (even one that mentions a person) never pauses open drafts; the suggestion changes nothing either.
    return why(all(s[0] for s in seen) and seen[0][1] == seen[1][1] and seen[1][1] is False, seen)


async def ambiguous_assignment_clarifies_for_every_actor(b):
    table(b, ('把影片拍攝交給 <@32> 和 <@33>', cand()), ('建議把影片拍攝交給 <@32>', cand()))
    for author in (MEMBER, LEADER):
        rt, _ = await b.turn(author, '把影片拍攝交給 <@32> 和 <@33>')
        if rt.status_text != nl.T['uncertain'] or proposals(b) or b.tasks():
            return False, f'{author}: {rt.status_text}'
    await b.turn(MEMBER, '建議把影片拍攝交給 <@32>')                       # a clearly intended member suggestion stays a proposal
    rt = await routed_candidate(b, MEMBER, '<@32> 明天九點前把影片拍攝弄好', cand(OWN, '明天九點前'))
    return why(len(proposals(b)) == 1 and rt.status_text == nl.T['uncertain'] and not b.tasks(), proposals(b), rt.status_text)


async def lane_plain_qa_costs_one_routing_call(b):
    await two_open_flows(b)
    result, _ = await answer(b, '今天大家討論了什麼', route())
    return why(result.get('ok') and result['text'] == '模型：一般回答' and RouteModel.calls == 1 and b.extract_calls == 2,
               result, RouteModel.calls, b.extract_calls)


async def lane_shaped_screenshot_goes_through_the_one_routing_call(b):
    """New contract: no legacy extractor in production; the ONE routing call carries a real frame, the colloquial
    deadline becomes a confirmation draft (nothing is saved), and older flows are neither paused nor changed."""
    await two_open_flows(b)
    before, calls = flows(b), b.extract_calls
    task = framed(task_json('影片拍攝', OWN, '明天早上九點前'), deadline_local='2026-12-10 09:00')
    result, req = await answer(b, SHOT, route(task=task))
    scope = b.w.context(LEADER, req['message_id'], CHANNEL).execution
    text = result.get('text', '')
    return why(result.get('ok') and RouteModel.calls == 1 and b.extract_calls == calls and '影片拍攝' in text
               and '2026-12-10 09:00' in text and '確認請回覆這則訊息並只傳 ✅' in text and not b.tasks()
               and flows(b) == before + 1 and not td.has_paused_flow(b.store, scope, channel_id=CHANNEL),
               text[:80], flows(b) - before, RouteModel.calls, b.extract_calls - calls)


async def lane_model_only_proposal_is_never_built(b):
    await two_open_flows(b)
    for text, task in (('你好', task_json('你好', None, intent='propose')),
                       ('請幫我整理現在這個頻道昨天的討論紀錄', task_json('討論紀錄', '小王', intent='propose')),
                       ('請幫我整理現在這個頻道昨天的討論紀錄', task_json('討論紀錄', '<@77>', intent='assign'))):
        result, _ = await answer(b, text, route(task=task))
        if not result.get('ok') or result['text'] != '模型：一般回答' or proposals(b) or b.tasks():
            return False, f'{text!r}: {result.get("text")} proposals={len(proposals(b))}'
    return True


async def read_only_requests_stay_qa_through_answer_request(b):
    await two_open_flows(b)
    calls = b.extract_calls
    for text, task in (('請總結 <@32> 負責的工作', None), ('請總結 <@32> 負責的工作', task_json(None, None)),
                       ('請總結 <@32> 負責的工作', task_json('工作', OWN)), ('請整理上週的建議事項', task_json('建議事項', None, intent='propose')),
                       ('請整理上週的建議事項', task_json(None, None, intent='assign'))):
        result, _ = await answer(b, text, route(task=task))
        if (not result.get('ok') or result['text'] != '模型：一般回答' or b.extract_calls != calls or b.tasks() or proposals(b)
                or RouteModel.calls != 1):
            return False, f'{text!r}: {result.get("text", "")[:40]} extract={b.extract_calls - calls} route={RouteModel.calls}'
    kept = analyze(AT + '把整理影片交給 <@32>', Candidate('assign', '整理影片', OWN), bot_user_id=BOT)
    return why(kept.action == 'direct', kept.action)


async def lane_missing_deadline_draft_asks_only_that_slot_with_one_routing_call(b):
    """New contract: a free-form request missing its deadline costs exactly ONE routing call (no extractor), keeps the
    other fields, asks only for the missing one and saves nothing."""
    text = '<@32> 影片拍攝就麻煩你了'
    result, _ = await answer(b, text, route(task=framed(task_json('影片拍攝', OWN, None))))
    said = result.get('text', '')
    return why(result.get('ok') and RouteModel.calls == 1 and '影片拍攝' in said and '<@32>' in said and '還缺：期限' in said
               and not b.tasks() and '保存正式任務' not in said and getattr(b, 'extract_calls', 0) == 0,
               said[:80], RouteModel.calls, getattr(b, 'extract_calls', 0))


async def unrelated_new_task_does_not_blanket_pause(b):
    text = '小華這次接手影片拍攝的剪輯和送件工作'
    await two_open_flows(b)
    rt, _ = await b.say(LEADER, text)                        # build only: no cue/trigger, NOT a definite switch
    held = not rt.pause_pending and not paused(b, rt)
    first, req = await answer(b, text, route(task=task_json('影片拍攝', '小華')))    # no mention/keyword/deadline
    scope = b.w.context(LEADER, req['message_id'], CHANNEL).execution
    kept = (first.get('ok') and '任務草稿' in first['text'] and '還缺：期限' in first['text']
            and not td.has_paused_flow(b.store, scope, channel_id=CHANNEL)
            and not b.tasks() and not proposals(b))
    second, req2 = await answer(b, '現在是幾點？', route())     # P42: a question never pauses; nothing is mutated
    scope2 = b.w.context(LEADER, req2['message_id'], CHANNEL).execution
    return why(held and kept and not td.has_paused_flow(b.store, scope2, channel_id=CHANNEL), held, kept)


async def member_and_hedged_proposals_still_work(b):
    text = '建議把影片拍攝交給 <@32>'
    table(b, (text, cand()))
    await b.turn(MEMBER, text)
    await b.turn(LEADER, text)
    p = proposals(b)
    return why(len(p) == 2 and not b.tasks() and all(r['title'] == '影片拍攝' for r in p), p)


async def pr66_direct_execution_keeps_no_model_call(b):
    req = await follow_up_request(b)
    RouteModel.reset(route())
    with lane_harness(b):
        result = await ask_channel.answer_request('unused.db', req)
    return why(result.get('ok') and result.get('text', '').startswith(SAVED) and RouteModel.calls == 0 and len(b.tasks()) == 1, result, RouteModel.calls)


async def dm_context(b):
    rt, _ = await b.say(LEADER, '你好')
    scope = rt.context.execution
    trace = ProvenanceTracker(scope.team_id)
    trace.observe_private(scope.actor_id)

    async def history(*_a, **_k):
        return []
    return ToolContext(history, execution=scope, provenance=trace, private_audience=PrivateAudience(scope, trace),
                       allowed_tools=frozenset(), core_prompt='core')


async def dm_never_writes_and_never_hijacks_preferences(b):
    context = await dm_context(b)
    requester = {'user_id': LEADER, 'delivery': 'private', 'source_channel_id': '', 'source_selection': 'none'}
    before = flows(b)
    seen = []
    for text, payload in ((SHOT, route(task=task_json(deadline='明天早上九點前'))),
                          ('影片拍攝就麻煩 <@32> 了', route(task=task_json())),
                          ('把提醒時間改成早上九點', route(task=task_json('提醒時間', None))),          # preference text, wrong suggestion
                          ('第一題是什麼意思', route(task=task_json('第一題', None))),
                          ('你好', route()),
                          (SHOT, route(task=task_json('x' * 400, OWN))),                              # oversized suggestion ignored
                          ('<@32> 明天九點前要完成影片拍攝嗎', route(task=task_json(deadline='明天九點前')))):
        RouteModel.reset(payload)
        with patched(AsyncOpenAI=RouteModel):
            out = await ask_channel.ask_question(RouteModel(), 'fake-model', text, context, requester=requester)
        seen.append((out.get('ok'), out.get('text'), 'task_request' in RouteModel.seen[0]['names'],
                     DM_TEXT in RouteModel.seen[0]['instructions']))
    # Native loop: a DM is never OFFERED task_request (so no candidate can reach the project), the instructions carry the
    # fixed DM refusal wording, preferences/help text is answered normally, and nothing is written.
    return why(all(s[0] and not s[2] and s[3] for s in seen) and all(s[1] == '模型：一般回答' for s in seen)
               and not b.tasks() and not proposals(b) and flows(b) == before, seen)


CHECKS = [
    ('four_orderings_and_screenshot_bind_title_owner_raw_deadline', orderings_bind_the_same_work),
    ('model_action_prefix_title_is_the_same_work', action_prefix_title_tolerated),
    ('question_negation_quote_condition_never_even_a_proposal', hard_rejects_create_nothing),
    ('narration_update_multi_task_role_swap_unproven_never_assigns', unproven_text_never_assigns),
    ('soft_hedge_or_suggestion_is_at_most_a_proposal', soft_hedge_is_at_most_a_proposal),
    ('model_is_never_authority_invented_or_mismatched_fields', model_is_never_authority),
    ('transaction_revalidation_audit_is_stable_and_edit_sensitive', revalidation_uses_the_same_audited_rules),
    ('dm_shares_interface_and_leaves_preferences_alone', dm_uses_the_same_interface_and_never_blocks_help),
    ('cheap_cues_are_structural_hints', cheap_cues_are_hints_only),
    ('model_title_alone_is_never_proposal_evidence', model_title_alone_is_never_evidence),
    ('read_only_qa_and_bot_owner_are_never_tasks', read_only_qa_and_bot_owner_are_never_tasks),
    ('reassignment_refused_work_titles_with_改成_survive', reassignment_is_refused_but_work_titles_survive),
    ('invented_action_prefix_never_agrees', invented_action_prefix_never_agrees),
    ('task_request_schema_strict_and_legacy_candidates_parse', routed_schema_is_strict_and_legacy_compatible),
]
ASYNC_CHECKS = [
    ('screenshot_opens_work_keeps_two_old_flows_unpaused', screenshot_opens_work_and_keeps_old_flows),
    ('all_orderings_end_to_end_truthful_text', None),
    ('non_leader_gets_proposal_only', member_gets_a_proposal_only),
    ('unsupported_time_asks_no_false_success', unsupported_time_asks_and_never_claims_success),
    ('rejected_text_changes_nothing_pauses_nothing_topic_switch_still_pauses', rejected_text_changes_nothing_and_pauses_nothing),
    ('cheap_exits_pay_no_extraction_and_no_pause', cheap_exits_pay_nothing),
    ('edited_original_fails_transaction_revalidation', edited_original_fails_revalidation),
    ('routed_candidate_grounded_no_extractor_no_pause', routed_path_is_grounded_and_never_pauses),
    ('lane_free_form_suggestion_asked_not_executed', lane_free_form_suggestion_is_asked_not_executed),
    ('lane_false_positive_answers_without_pause_real_switch_pauses', lane_false_positive_falls_back_to_the_answer_without_pausing),
    ('lane_plain_qa_one_routing_call_no_extraction', lane_plain_qa_costs_one_routing_call),
    ('lane_shaped_screenshot_one_routing_call_draft_keeps_flows', lane_shaped_screenshot_goes_through_the_one_routing_call),
    ('lane_model_only_proposal_is_never_built', lane_model_only_proposal_is_never_built),
    ('read_only_requests_stay_qa_through_answer_request_no_extraction', read_only_requests_stay_qa_through_answer_request),
    ('lane_missing_deadline_draft_one_routing_call_asks_only_that_slot', lane_missing_deadline_draft_asks_only_that_slot_with_one_routing_call),
    ('unrelated_new_task_no_blanket_pause_before_classification', unrelated_new_task_does_not_blanket_pause),
    ('member_and_hedged_proposals_preserved', member_and_hedged_proposals_still_work),
    ('ambiguous_assignment_clarifies_for_every_actor_member_suggestion_kept', ambiguous_assignment_clarifies_for_every_actor),
    ('pr66_direct_execution_zero_model_calls', pr66_direct_execution_keeps_no_model_call),
    ('dm_blocks_task_writes_but_not_preferences_or_help', dm_never_writes_and_never_hijacks_preferences),
]


def verdict(value):
    if isinstance(value, tuple):
        return {'passed': bool(value[0]), ('note' if value[0] else 'why'): value[1][:300]}
    return {'passed': bool(value)}


async def walkthrough():
    results = []
    for name, check in CHECKS:
        try:
            results.append({'name': name, **verdict(check())})
        except Exception as exc:   # type only; never message text or secrets
            results.append({'name': name, 'passed': False, 'error': type(exc).__name__})
    for name, check in ASYNC_CHECKS:
        with TemporaryDirectory() as root:
            try:
                value = await (orderings_end_to_end() if check is None else check(Bot(root)))
                results.append({'name': name, **verdict(value)})
            except Exception as exc:
                results.append({'name': name, 'passed': False, 'error': type(exc).__name__ + (':' + str(exc)[:120] if isinstance(exc, StorageError) else '')})
    return results


def main(argv=None):
    checks = asyncio.run(walkthrough())
    report = {'offline': True, 'network': False, 'routing_model': 'fake client, not OpenAI', 'nlp': 'fake candidate table, not OpenAI',
              'ack': 'simulated outbox receipt, not real Discord', 'checks': checks, 'all_passed': all(c['passed'] for c in checks)}
    print(json.dumps(report, ensure_ascii=True, indent=2))      # ASCII-safe: legacy Windows consoles (cp950) cannot print every glyph
    return 0 if report['all_passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
