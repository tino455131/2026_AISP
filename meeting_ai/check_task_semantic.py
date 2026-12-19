"""Offline integration walkthrough of the semantic (free-form) task path.

    ./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_task_semantic

Drives the REAL ``ask_channel`` request path (``_answer_request``: routing call -> task lane -> task runtime ->
flow ledger -> ``assign_task`` -> ``prepare_reply`` -> preview binding) on a temporary SQLite DB. Only the edges are
fakes: the OpenAI client is a STUB that returns a scripted routing JSON per question (it also records what the
routing call was shown), Discord REST roster/ACL are fakes, and "ACK" is a SIMULATED outbox receipt (claim ->
start -> finish with a synthetic message ID). No network, no key, no real DB. P50: the model's frame is the only
language interpretation (there are no wording gates left to disable); deadlines come only from the frame's
``deadline_local``. Exit code 0 only if every named check passes.
"""
import asyncio
import json
import re
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from team_storage import TeamStore, task_directive as td, task_origin as origin
from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError, digest
from team_storage.evidence import read_project_history
from . import ask_channel, intent_router, native_stub, task_contract, task_nl_runtime as nl, task_runtime
from .check_task_foundation import BOT, Walk
from .check_task_resolution_runtime import CHANNEL, GUILD, LEADER
from .task_resolution_runtime import TaskResolutionRuntime

T = nl.T
DUE_TOMORROW_1030 = '2026-12-10T02:30:00.000Z'      # 明早十點半 said on 12/09 evening (Asia/Taipei)
NOT_A_TASK = {'route': 'general', 'answer': 'ok', 'dialogue_act': 'none', 'task_candidate': None}


def cand(intent='assign', title=None, owner=None, deadline=None, *, stance='directive', conf='clear', hint=None,
         deferred=False, relates=None, followup='none', route='general', single=False):
    """Scripted MODEL BEHAVIOUR for one question: the rig turns ``task_candidate`` into the native ``assign_task`` /
    ``create_task_proposal`` function_call (tool_choice=auto; the legacy ``intent`` picks the tool name via
    ``native_stub.task_tool_for`` and is not sent as an argument); a null candidate is a direct text answer.
    ``single`` = frame.single_action."""
    return {'route': route, 'answer': 'ok', 'dialogue_act': 'none', 'task_candidate': {
        'intent': intent, 'title': title, 'owner_reference': owner, 'deadline_text': deadline, 'new_task': False,
        'frame': {'stance': stance, 'confidence': conf, 'deadline_local': hint, 'deadline_deferred': deferred,
                  'relates_to': relates, 'followup': followup, 'single_action': single}}}


def gates_off():
    """Kept for the scenarios' shape: there is no wording gate on the live path any more, so nothing is disabled."""
    return ExitStack()


class Rig:
    def __init__(self, root):
        self.w = Walk(Path(root), {})
        self.world, self.store = self.w.world, self.w.world.store
        self.script, self.calls, self.contexts, self.names, self.task_calls = {}, [], [], [], []
        self.legacy_reg = task_runtime.task_registry()      # the REAL installed tool modules

    # ---- stub OpenAI client: scripted routing JSON per question text
    async def create(self, **kw):
        """Native Responses stub (tool_choice=auto): first call -> scripted native task function_call or a direct
        answer; the follow-up call (after a function_call_output) -> a plain answer. Only FIRST calls are recorded."""
        items = kw['input'] if isinstance(kw['input'], list) else [{'role': 'user', 'content': kw['input']}]
        assert kw.get('tool_choice') in ('auto', 'none') and 'text' not in kw, 'no routing/classifier call exists'
        if any(isinstance(i, dict) and i.get('type') == 'function_call_output' for i in items):
            return SimpleNamespace(status='completed', output=[], output_text='ok')
        user = items[0]['content']
        data = json.loads(user) if str(user).startswith('{') else {'question': user, 'requester': {}}
        question = data.get('question')
        self.calls.append(question)
        self.names = [t.get('name') for t in kw.get('tools', [])]
        self.instructions = kw.get('instructions', '')
        self.contexts.append((data.get('requester') or {}).get('task_context'))
        payload = self.script.get(question) or NOT_A_TASK
        task = payload.get('task_candidate')
        if task is not None and native_stub.task_tool_for(task) in self.names:
            name = native_stub.task_tool_for(task)      # the tool NAME is the operation (assign / propose); no intent argument
            call = SimpleNamespace(type='function_call', name=name,
                                   arguments=json.dumps(native_stub.task_arguments(task), ensure_ascii=False),
                                   call_id='call-%d' % len(self.calls), caller=None,
                                   model_dump=lambda **k: {'type': 'function_call', 'name': name, 'call_id': 'x',
                                                           'arguments': '{}'})
            self.task_calls.append(name)
            return SimpleNamespace(status='completed', output=[call], output_text='')
        return SimpleNamespace(status='completed', output=[], output_text=payload.get('answer') or 'ok')

    def patches(self):
        rig, stack = self, ExitStack()

        class Client:
            def __init__(self, **kw):
                self.responses = SimpleNamespace(create=rig.create)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        async def allow(db, guild, member, bounded, requested, *, permission_client=None):
            return SourceAccessResult('allow', None, tuple(requested))
        stack.enter_context(mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'stub', 'VOICE_BOT_TOKEN': 'stub',
                                                           'MEETING_SUMMARY_MODEL': 'stub-model'}))
        for name, value in (('AsyncOpenAI', Client), ('check_source_set', allow),
                            ('TeamStore', lambda db: TeamStore(db, clock=rig.world.clock)),
                            ('TaskResolutionRuntime', lambda store: TaskResolutionRuntime(
                                store, token_provider=lambda: 'fake', fetchers_factory=rig.world.discord.fetchers)),
                            ('discord_rest_fetchers', lambda token: rig.world.discord.fetchers(token))):
            stack.enter_context(mock.patch.object(ask_channel, name, value))
        stack.enter_context(mock.patch.object(ask_channel.ToolMode, 'from_env',
                                              staticmethod(lambda m: SimpleNamespace(mode='direct', model='stub-model'))))
        return stack

    # ---- discord-ish helpers
    def post(self, author, content):
        mid = self.world.snowflake()
        self.world.archive.save_message(int(mid), int(GUILD), int(CHANNEL), int(author), content, self.store.now())
        return mid

    def ack(self, delivery_id):
        claim = self.store.claim_delivery(delivery_id)
        provider = self.world.snowflake()
        self.store.start_delivery_attempt(claim['id'], claim['lease_token'])
        self.store.finish_delivery(claim['id'], claim['lease_token'], message_id=provider)
        return provider

    async def answer(self, req):
        return await ask_channel._answer_request(str(self.store.path), req, None)

    async def say(self, text, *, author=LEADER, reply_to=None, bare=False, ack=True, raw=None, question=None):
        """``raw``: the stored message (the bot mention may sit anywhere); ``question``: what the router judged
        (default: the stored text without the bot mention, exactly like the Discord ingress)."""
        content = raw if raw is not None else (text if bare else f'<@{BOT}> {text}')
        mid = self.post(author, content)
        asked = question if question is not None else re.sub(rf'<@!?{BOT}>', '', content).strip()
        req = {'guild_id': GUILD, 'channel_id': CHANNEL, 'member_id': author, 'event_key': 'message:' + mid, 'message_id': mid,
               'bot_user_id': BOT, 'question': asked, 'transport': 'reply', 'private': False, 'username': 'u' + author}
        if reply_to:
            req['reply_to_message_id'] = reply_to
        result = await self.answer(req)
        provider = self.ack(result['delivery_id']) if (ack and result.get('ok') and result.get('delivery_id')) else None
        return SimpleNamespace(text=result.get('text', ''), result=result, provider=provider, mid=mid, req=req)

    def tasks(self):
        return self.w.rows('SELECT * FROM tasks ORDER BY assigned_at')

    def flows(self):
        return self.w.rows("SELECT COUNT(*) AS n FROM operation_requests WHERE tool_name='task_nl_flow_v1'")[0]['n']

    def edit(self, mid, content):
        with self.store.connection(write=True) as c:
            c.execute('UPDATE messages SET content=?, edited_at=? WHERE message_id=?', (content, self.store.now(), int(mid)))


def why(ok, *facts):
    return bool(ok), [str(f)[:160] for f in facts]


# ------------------------------------------------------------------------------------------- scenarios
async def freeform_all_gates_off(r):
    """No trigger word, no mention of the owner, plain name, colloquial time: draft -> ACK -> exact check mark."""
    text = '影片拍攝就麻煩小華明早十點半前搞定'
    r.script[text] = cand('assign', '影片拍攝', '小華', '明早十點半前', hint='2026-12-10 10:30')
    with gates_off():
        a = await r.say(text)
        draft_ok = (not r.tasks() and '任務草稿' in a.text and '工作：影片拍攝' in a.text and '<@32>' in a.text
                    and '2026/12/10 10:30' in a.text and '還缺' not in a.text and a.provider and r.flows() == 1)
        calls = len(r.calls)
        bad = [await r.say(t, reply_to=a.provider, bare=True) for t in ('✅！', '✅。', '好 ✅', '確認')]
        r.script['✅！'] = r.script['✅。'] = r.script['好 ✅'] = r.script['確認'] = NOT_A_TASK
        none_yet = not r.tasks() and all('已建立正式任務' not in b.text for b in bad)
        b = await r.say('✅', reply_to=a.provider, bare=True)
        made = r.tasks()
        replay = await r.answer(b.req)
        again = await r.say('✅', reply_to=a.provider, bare=True)
    return why(draft_ok and none_yet and len(made) == 1 and made[0]['title'] == '影片拍攝' and made[0]['owner_user_id'] == '32'
               and made[0]['due_at'] == DUE_TOMORROW_1030 and len(r.tasks()) == 1 and '已建立正式任務' in replay.get('text', '')
               and again.text == T['sem_stale'] and len(r.calls) == calls + len(bad),
               a.text, [x.text[:30] for x in bad], b.text, made, again.text, len(r.calls) - calls)


async def confirmation_costs_no_model_call(r):
    text = '把影片拍攝交給小華，期限明天早上九點'
    r.script[text] = cand('assign', '影片拍攝', '小華', '明天早上九點', hint='2026-12-10 09:00')
    a = await r.say(text)                                            # deterministic grammar cannot read 早上: draft, no task
    before = len(r.calls)
    b = await r.say('✅', reply_to=a.provider, bare=True)
    t = r.tasks()
    return why('任務草稿' in a.text and '2026/12/10 09:00' in a.text and len(t) == 1 and t[0]['due_at'] == '2026-12-10T01:00:00.000Z'
               and len(r.calls) == before, a.text, b.text, t)


async def missing_deadline_followup_pins_draft(r):
    text = '配音的事就勞駕小華，時間我再告訴你'
    r.script[text] = cand('assign', '配音', '小華', None, deferred=True)
    a = await r.say(text)
    early = await r.say('✅', reply_to=a.provider, bare=True)
    reply = '後天傍晚前'
    r.script[reply] = cand('clarify', None, None, '後天傍晚前', hint='2026-12-11 17:00', relates='f1', followup='answer')
    c = await r.say(reply)                                           # no Reply: the unique waiting draft, named by ref f1
    shown = r.contexts[-1] or {}
    old = await r.say('✅', reply_to=a.provider, bare=True)         # the superseded preview can never confirm
    final = await r.say('✅', reply_to=c.provider, bare=True)
    t = r.tasks()
    return why('還缺：期限' in a.text and '<@32>' in a.text and early.text == T['sem_not_ready'] and '2026/12/11 17:00' in c.text
               and '還缺' not in c.text and [p['ref'] for p in shown.get('pending_flows', [])] == ['f1']
               and old.text == T['sem_stale'] and len(t) == 1 and t[0]['due_at'] == '2026-12-11T09:00:00.000Z' and t[0]['title'] == '配音',
               a.text, early.text, c.text, old.text, t)


async def uncertain_suggestion_gets_safe_review(r):
    text = '週五收工以前我想看到展板成品，小陳辛苦了'
    r.script[text] = cand('propose', '展板成品', '小陳', '週五收工以前', stance='suggestion', conf='uncertain')
    a = await r.say(text)
    b = await r.say('✅', reply_to=a.provider, bare=True)
    return why('我不確定' in a.text and '工作：展板成品' in a.text and '還缺：主責、期限' in a.text and not r.tasks()
               and b.text == T['sem_not_ready'], a.text, b.text)


async def negative_report_quote_question_write_nothing(r):
    before = r.flows()
    cases = {'不要把影片拍攝交給小華': cand('assign', '影片拍攝', '小華', None, stance='negation'),
             '老師說影片拍攝由小華負責': cand('assign', '影片拍攝', '小華', None, stance='report'),
             '他說「影片拍攝交給小華」': cand('assign', '影片拍攝', '小華', None, stance='quotation'),
             '影片拍攝是不是該交給小華？': cand('propose', '影片拍攝', '小華', None, stance='question'),
             '如果影片拍攝交給小華會怎樣': cand('propose', '影片拍攝', '小華', None, stance='hypothetical')}
    texts = {}
    for text, payload in cases.items():
        r.script[text] = payload
        texts[text] = (await r.say(text)).text
    return why(texts['不要把影片拍攝交給小華'] == T['sem_negated'] and r.flows() == before and not r.tasks()
               and all(v == 'ok' for k, v in texts.items() if k != '不要把影片拍攝交給小華'), texts)


async def member_free_form_is_not_a_leader_draft(r):
    text = '影片拍攝就麻煩小華明早十點半前搞定'
    r.script[text] = cand('assign', '影片拍攝', '小華', '明早十點半前', hint='2026-12-10 10:30')
    before = r.flows()
    a = await r.say(text, author='31')
    return why(r.flows() == before and not r.tasks() and '任務草稿' not in a.text, a.text)


async def edited_source_is_distinct_and_writes_nothing(r):
    text = '宣傳單就請小華明早十點半前完成'
    r.script[text] = cand('assign', '宣傳單', '小華', '明早十點半前', hint='2026-12-10 10:30')
    a = await r.say(text)
    r.edit(a.mid, f'<@{BOT}> 老師說宣傳單就請小華明早十點半前完成')
    b = await r.say('✅', reply_to=a.provider, bare=True)
    return why('任務草稿' in a.text and b.text == T['sem_edited'] and not r.tasks(), a.text, b.text)


async def unshown_or_unknown_reference_changes_nothing(r):
    text = '剪輯就交給小華'
    r.script[text] = cand('assign', '剪輯', '小華', None)
    a = await r.say(text)
    reply = '週六中午前'
    r.script[reply] = cand('clarify', None, None, '週六中午前', hint='2026-12-12 12:00', relates='f9', followup='answer')
    flows = r.flows()
    b = await r.say(reply)
    return why('還缺：期限' in a.text and b.text == T['sem_pick'] and r.flows() == flows and not r.tasks(), a.text, b.text)


async def cancel_withdraws_the_draft(r):
    text = '字幕就請小華處理'
    r.script[text] = cand('assign', '字幕', '小華', None)
    a = await r.say(text)
    word = '算了不用了'
    r.script[word] = cand('cancel', None, None, None, relates='f1', followup='cancel')
    b = await r.say(word, reply_to=a.provider)
    c = await r.say('✅', reply_to=a.provider, bare=True)
    return why(b.text == T['cancelled'] and not r.tasks() and c.text == T['sem_stale'], b.text, c.text)


async def proven_resolvable_direct_keeps_legacy_path(r):
    text = '把登入頁交給小華，期限明天下午三點'
    r.script[text] = cand('assign', '登入頁', '小華', '明天下午三點', single=True, hint='2026-12-10 15:00')
    a = await r.say(text)
    t = r.tasks()
    weak = '把註冊頁交給小華，期限明天下午四點'                       # the same shape but the model did NOT vouch for a single action
    r.script[weak] = cand('assign', '註冊頁', '小華', '明天下午四點', single=False, hint='2026-12-10 16:00')
    b = await r.say(weak)
    return why(len(t) == 1 and t[0]['title'] == '登入頁' and t[0]['due_at'] == '2026-12-10T07:00:00.000Z' and len(r.tasks()) == 1
               and '任務草稿' in b.text and '<@32>' in a.text and '2026/12/10 15:00' in a.text, a.text, b.text, t)


async def uncertain_direct_wording_never_commits(r):
    text = '建議把登入頁交給小華，期限明天下午三點'
    r.script[text] = cand('propose', '登入頁', '小華', '明天下午三點', stance='suggestion', conf='uncertain')
    a = await r.say(text)
    return why(not r.tasks() and '我不確定' in a.text, a.text)


async def bot_mention_may_sit_anywhere(r):
    text = '把影片拍攝交給小華，期限明天早上九點'
    r.script[text] = cand('assign', '影片拍攝', '小華', '明天早上九點', hint='2026-12-10 09:00')
    last = await r.say(text, raw=f'{text} <@{BOT}>')
    middle_raw = f'影片拍攝就請小華 <@{BOT}> 明早十點半前完成'
    r.script[re.sub(rf'<@!?{BOT}>', '', middle_raw).strip()] = cand('assign', '影片拍攝', '小華', '明早十點半前', hint='2026-12-10 10:30')
    middle = await r.say('mid', raw=middle_raw)
    # the bot itself is never a valid source span, even if the model offers it
    self_text = '影片拍攝請小華處理'
    r.script[self_text] = cand('assign', '影片拍攝', f'<@{BOT}>', None)
    own = await r.say(self_text, raw=f'<@{BOT}> {self_text}')
    return why('任務草稿' in last.text and '2026/12/10 09:00' in last.text and '任務草稿' in middle.text
               and '2026/12/10 10:30' in middle.text and '主責：待補' in own.text and not r.tasks(), last.text, middle.text, own.text)


async def edited_after_routing_never_acts(r):
    text = '影片拍攝就麻煩小華明早十點半前搞定'
    r.script[text] = cand('assign', '影片拍攝', '小華', '明早十點半前', hint='2026-12-10 10:30')
    flows = r.flows()
    a = await r.say('影片拍攝改由小李負責', raw=f'<@{BOT}> 影片拍攝改由小李負責', question=text)   # judged text != stored text
    return why(a.text == T['sem_changed'] and r.flows() == flows and not r.tasks(), a.text)


async def edited_confirmation_never_commits(r):
    text = '排版這次就麻煩小華，明早八點等你交件'
    r.script[text] = cand('assign', '排版', '小華', '明早八點', hint='2026-12-10 08:00')
    preview = await r.say(text)
    before = len(r.calls)
    edited = await r.say('✅', question='先不要', reply_to=preview.provider, bare=True)
    return why(preview.provider and '✅' in preview.text and edited.text == T['sem_changed']
               and not r.tasks() and len(r.calls) == before, edited.text)


async def several_drafts_need_a_reply_for_follow_ups(r):
    first, second = '字幕就請小華處理', '配樂就交給小華'
    r.script[first], r.script[second] = cand('assign', '字幕', '小華', None), cand('assign', '配樂', '小華', None)
    a = await r.say(first)
    b = await r.say(second)
    reply = '週六中午前'
    r.script[reply] = cand('clarify', None, None, '週六中午前', hint='2026-12-12 12:00', relates='f1', followup='answer')
    flows = r.flows()
    guess = await r.say(reply)                                       # two waiting drafts, no Reply: never a guessed f1
    named = await r.say(reply, reply_to=a.provider)                   # an explicit Reply names the draft
    return why(guess.text == T['sem_pick'] and named.text.count('2026/12/12 12:00') == 1 and '工作：字幕' in named.text
               and r.flows() == flows + 1 and not r.tasks() and b.provider, guess.text, named.text)


async def unauthorized_source_exposes_no_draft_titles(r):
    text = '剪輯就請小華處理'
    r.script[text] = cand('assign', '剪輯', '小華', None)
    await r.say(text)
    before = len(r.contexts)

    async def deny(db, guild, member, bounded, requested, *, permission_client=None):
        return SourceAccessResult('deny', 'ACCESS_DENIED_USER')
    with mock.patch.object(ask_channel, 'check_source_set', deny):
        await r.say('今天天氣如何')
    seen = r.contexts[before:]
    return why(all(not c or (not c.get('pending_flows') and '剪輯' not in json.dumps(c, ensure_ascii=False)) for c in seen),
               seen)


async def pointer_title_never_becomes_a_draft(r):
    """The model (told to leave ``title`` null when the message only points at a proposal) gives no title: no reply
    selection means nothing is drafted and the leader is told to Reply to the proposal preview."""
    text = '把這個提案交給小華'
    r.script[text] = cand('assign', None, '小華', None)
    flows = r.flows()
    a = await r.say(text)
    return why('工作：' not in a.text and a.text == T['need_title'] and r.flows() == flows and not r.tasks(), a.text)


def frame_is_required_on_the_strict_schema():
    task = {'title': 't', 'owner_reference': None, 'deadline_text': None, 'new_task': False}
    frame = {'stance': 'directive', 'confidence': 'clear', 'deadline_local': None, 'deadline_deferred': False,
             'relates_to': None, 'followup': 'none', 'single_action': True}
    schema = task_contract.AssignTaskArgs.model_json_schema()      # the strict parameters of the native assign_task function
    required = schema['required']
    rejected = 0
    for cls in (task_contract.AssignTaskArgs, task_contract.CreateTaskProposalArgs):
        for bad in ({**task}, {**task, 'frame': None}, {**task, 'frame': {k: v for k, v in frame.items() if k != 'single_action'}}):
            try:
                cls.model_validate_json(json.dumps(bad))
            except ValueError:
                rejected += 1       # no frame-less / legacy candidate exists any more: never automatic, never accepted
    live = task_contract.AssignTaskArgs.model_validate_json(json.dumps({**task, 'frame': frame}))
    return why('frame' in required and rejected == 6 and 'single_action' in schema['$defs']['TaskFrame']['required']
               and intent_router.candidate_from_native('assign_task', live, model='m')[1].get('frame') == frame, required)


def no_wording_gate_is_left_on_the_live_path():
    """The retired wording helpers are gone from the live modules (no trigger/read-only words, no relation analysis)."""
    from . import task_semantic
    gone = [(intent_router, n) for n in ('analyze', 'dm_blocks_task', 'is_read_request', 'TRIGGER_WORDS', 'READ_ONLY', 'READ_LEADING')]
    gone += [(task_semantic, n) for n in ('raw_verdict', 'ambiguous_clock', 'LEGACY', 'DAY', 'CLOCK', 'PERIOD', 'READ_VERBS')]
    gone += [(nl, n) for n in ('likely_task', 'shaped', 'taskish', 'STRONG', 'QUESTION', 'TRIGGERS')]
    gone += [(task_runtime, n) for n in ('KEYWORDS', '_choose')]
    return why(not [(m.__name__, n) for m, n in gone if hasattr(m, n)], [(m.__name__, n) for m, n in gone if hasattr(m, n)])


async def auto_clear_directive_creates_in_any_order(r):
    """Native function_call first, no relation pattern, no ✅, ONE model call; every gate off."""
    text = '影片剪接這件事小華負責，明天下午三點'
    r.script[text] = cand('assign', '影片剪接', '小華', '明天下午三點', single=True, hint='2026-12-10 15:00')
    with gates_off():
        a = await r.say(text)
    t = r.tasks()
    return why(len(t) == 1 and t[0]['title'] == '影片剪接' and t[0]['owner_user_id'] == '32'
               and t[0]['due_at'] == '2026-12-10T07:00:00.000Z' and len(r.calls) == 1 and '任務草稿' not in a.text
               and {'assign_task', 'create_task_proposal'} <= set(r.names) and 'task_request' not in r.names
               and r.task_calls == ['assign_task'], a.text, t, r.calls)


async def auto_never_on_model_time_hint_or_ambiguous_3(r):
    """A bare 三點 (no 上午/下午): the model leaves ``deadline_local`` null, so the backend asks, keeps the draft and
    writes nothing; the backend never reads or completes the wording itself."""
    text = '影片剪接這件事小華負責，明天三點'
    r.script[text] = cand('assign', '影片剪接', '小華', '明天三點', single=True, hint=None)
    with gates_off():
        a = await r.say(text)
        reply = '明天下午三點'                                          # the natural completion names the period
        r.script[reply] = cand('clarify', None, None, reply, hint='2026-12-10 15:00', relates='f1', followup='answer')
        b = await r.say(reply)
        c = await r.say('✅', reply_to=b.provider, bare=True)
    t = r.tasks()
    return why('任務草稿' in a.text and '還缺：期限' in a.text and '15:00' not in a.text
               and '2026/12/10 15:00' in b.text and len(t) == 1 and t[0]['due_at'] == '2026-12-10T07:00:00.000Z', a.text, b.text, t)


async def auto_missing_deadline_asks_only_that_slot(r):
    text = '影片剪接這件事小華負責'
    r.script[text] = cand('assign', '影片剪接', '小華', None, single=True)
    with gates_off():
        a = await r.say(text)
    return why(not r.tasks() and '還缺：期限' in a.text and '主責' not in a.text.split('還缺：')[-1].split('\n')[0], a.text)


async def auto_unsafe_shapes_never_write(r):
    """Structure, not wording: a second member mention (two owners) or a model that does not vouch for a single action
    never writes immediately (a draft needing the check mark at most)."""
    h = '2026-12-10 15:00'
    cases = {'影片剪接交給 <@32>，字幕交給 <@33>，明天下午三點': cand('assign', '影片剪接', '<@32>', '明天下午三點', single=True, hint=h),
             '影片剪接交給小華，明天下午三點，如果他有空': cand('assign', '影片剪接', '小華', '明天下午三點', single=False, hint=h)}
    out = {}
    with gates_off():
        for text, payload in cases.items():
            r.script[text] = payload
            out[text] = (await r.say(text)).text
    return why(not r.tasks(), out)


async def auto_edited_after_judgement_never_writes(r):
    text = '影片剪接這件事小華負責，明天下午三點'
    r.script[text] = cand('assign', '影片剪接', '小華', '明天下午三點', single=True)
    with gates_off():
        a = await r.say('影片剪接這件事小李負責，明天下午三點', raw=f'<@{BOT}> 影片剪接這件事小李負責，明天下午三點', question=text)
    return why(a.text == T['sem_changed'] and not r.tasks(), a.text)


async def auto_replay_of_same_event_writes_once(r):
    text = '影片剪接這件事小華負責，明天下午三點'
    r.script[text] = cand('assign', '影片剪接', '小華', '明天下午三點', single=True, hint='2026-12-10 15:00')
    with gates_off():
        a = await r.say(text)
        again = await r.answer(a.req)                      # redelivery of the SAME event: verified replay, no model call
    return why(len(r.tasks()) == 1 and len(r.calls) == 1 and '已建立正式任務' in again.get('text', ''), again.get('text'), r.calls)


async def mention_newline_mention_assignment_is_created_by_the_native_call(r):
    """The reported failure: the leader writes ``@bot`` then a NEWLINE then ``@Alice 下午4點前要整理好會議逐字稿轉錄``. The model once
    answered "unsupported" because the capability lists were split. Now the request offers assign_task in ONE catalog, the
    model's native call carries verbatim spans + its own normalized deadline, and the backend writes and receipts the task."""
    raw = f'<@{BOT}>\n<@32> 下午4點前要整理好會議逐字稿轉錄'
    question = '<@32> 下午4點前要整理好會議逐字稿轉錄'               # what the Discord ingress judged (bot mention removed)
    r.script[question] = cand('assign', '整理好會議逐字稿轉錄', '<@32>', '下午4點前', single=True, hint='2026-12-10 16:00')
    a = await r.say(raw, raw=raw, question=question)
    t = r.tasks()
    flat = [line for line in r.instructions.splitlines() if line.startswith('assign_task：') or line.startswith('create_task_proposal：')]
    return why(len(t) == 1 and t[0]['title'] == '整理好會議逐字稿轉錄' and t[0]['owner_user_id'] == '32'
               and t[0]['due_at'] == '2026-12-10T08:00:00.000Z' and r.task_calls == ['assign_task'] and len(r.calls) == 1
               and '已建立正式任務' in a.text and '2026/12/10 16:00' in a.text and len(flat) == 2
               and 'task_request' not in r.instructions and 'task_request' not in r.names, a.text, t, r.task_calls, flat)


async def absent_or_partial_task_modules_never_advertise_the_workflow(r):
    """The native task functions are offered ONLY when both commit modules are valid and installed: with none, only the
    proposal or only the assignment module, the model is not offered either function (no workflow that cannot commit is
    advertised), nothing is written, and unrelated read tools stay offered. With the full set both are offered."""
    registry, installed = r.legacy_reg
    seen = {}
    for label, kept in (('none', frozenset()), ('proposal_only', frozenset({'create_task_proposal'})),
                        ('assignment_only', frozenset({'assign_task'})), ('both', frozenset(installed))):
        text = f'影片剪接這件事小華負責，明天下午三點（{label}）'
        r.script[text] = cand('assign', '影片剪接', '小華', '明天下午三點', single=True, hint='2026-12-10 15:00')
        before = len(r.task_calls)
        with mock.patch.object(task_runtime, 'task_registry', lambda *a, _k=kept, **k: (registry, _k)):
            a = await r.say(text)
        seen[label] = (sorted(set(r.names) & {'assign_task', 'create_task_proposal'}), len(r.task_calls) - before, len(r.tasks()), a.text[:40])
    return why(seen['none'][:3] == ([], 0, 0) and seen['proposal_only'][:3] == ([], 0, 0) and seen['assignment_only'][:3] == ([], 0, 0)
               and seen['both'][:3] == (['assign_task', 'create_task_proposal'], 1, 1) and 'capabilities' in r.names, seen)


async def an_unresolved_followup_never_starts_a_task_draft_or_proposal(r):
    """Malformed / stale model calls through the real loop: a native call with ALL fields valid but a follow-up that names no
    shown draft (a stale or invented ref, a ref with followup none/resume, an answer/correction/cancel/pause/resume with no target)
    must not create a task, a draft or a proposal. The decision is structure only (shown refs + follow-up kind)."""
    base = '影片剪接這件事小華負責，明天下午三點'
    full = dict(single=True, hint='2026-12-10 15:00')
    cases = ([(f'stale-{a}', dict(relates='f1', followup=a)) for a in ('cancel', 'answer', 'correction', 'none', 'pause', 'resume')]
             + [(f'null-{a}', dict(relates=None, followup=a)) for a in ('cancel', 'answer', 'correction', 'pause', 'resume')]
             + [('empty-ref', dict(relates='', followup='cancel')), ('invented-ref', dict(relates='zzz', followup='answer'))])
    out = {}
    for label, kw in cases:
        text = f'{base}（{label}）'
        r.script[text] = cand('assign', '影片剪接', '小華', '明天下午三點', **full, **kw)
        out[label] = (await r.say(text)).text
    proposals = r.w.rows('SELECT COUNT(*) AS n FROM task_proposals')[0]['n']
    # with a real draft present, a ref that is not a valid combination changes nothing either (and says so with the fixed question)
    draft = '影片剪接這件事小華負責'
    r.script[draft] = cand('assign', '影片剪接', '小華', None, single=True)
    await r.say(draft)
    flows = r.flows()
    mixed = {}
    for label, kw in (('shown-ref-with-none', dict(relates='f1', followup='none')), ('unshown-answer', dict(relates='f7', followup='answer')),
                      ('shown-ref-with-resume', dict(relates='f1', followup='resume'))):
        text = f'{base}（{label}）'
        r.script[text] = cand('assign', '影片剪接', '小華', '明天下午三點', **full, **kw)
        mixed[label] = (await r.say(text)).text
    return why(not r.tasks() and len(r.task_calls) == len(cases) + 4 and proposals == 0 and flows == 1 and r.flows() == 1
               and all(t == T['sem_pick'] for t in mixed.values()) and not any('任務草稿' in t or '已建立' in t for t in out.values()),
               out, mixed, r.flows(), len(r.tasks()))


# ---- the SHARED task service (team_storage.task_origin): one origin message -> one persisted task, whichever entry comes first
DUE_1500 = '2026-12-10T07:00:00.000Z'                   # 12/10 15:00 Asia/Taipei
ORIGIN_RAW = f'<@{BOT}> 明天下午三點前請 <@32> 整理好會議逐字稿'
ORIGIN_ASK = '明天下午三點前請 <@32> 整理好會議逐字稿'


def origin_call():
    return cand('assign', '整理好會議逐字稿', '<@32>', '明天下午三點前', single=True, hint='2026-12-10 15:00')


def channel_request(r, mid, author=LEADER):
    return {'guild_id': GUILD, 'channel_id': CHANNEL, 'member_id': author, 'event_key': 'message:' + mid, 'message_id': mid,
            'bot_user_id': BOT, 'question': ORIGIN_ASK, 'transport': 'reply', 'private': False, 'username': 'u' + author}


async def simulated_meeting_commit(r, mid, *, actor=LEADER, owner='32', due=DUE_1500, title='逐字稿整理', items=1, supporting=(),
                                   sources=None, evidence=None, **kw):
    """The SIMULATED trusted meeting entry: its own execution, the ONE internal service, no public write and no model. Returns the
    CommitOutcome or the StorageError code."""
    ctx = r.w.context(actor, mid)
    scope = ctx.execution
    ref = await ctx.capture_evidence(scope.source_ids[0], mid, expected_author_id=actor)
    extra = []
    for other in supporting:
        # the production evidence guard is unchanged: a message that is not this execution's own event must first be OBSERVED
        # (receipt) on the execution's own tracker through the trusted reader, then captured
        ctx.provenance.observe(read_project_history(r.store, GUILD, CHANNEL, message_id=other))
        extra.append((await ctx.capture_evidence(scope.source_ids[0], other, expected_author_id=actor)).id)
    snap = ctx.provenance.snapshot()
    facts = origin.AssignmentFacts(title=title, owner=owner, due=due, fingerprint=digest({'meeting': mid, 'title': title}),
                                   sources=tuple(sorted(sources if sources is not None else snap.source_ids)), owner_source_access='allow')
    try:
        with r.store.connection(write=True) as c:
            return origin.commit_assignment(r.store, c, scope, snap, evidence_id=evidence or ref.id, facts=facts,
                                            supporting=tuple(extra), origin_items=items, **kw)
    except StorageError as exc:
        return str(exc.error_code)


async def meeting_origin_first_then_channel_never_makes_a_twin(r):
    mid = r.post(LEADER, ORIGIN_RAW)
    r.script[ORIGIN_ASK] = origin_call()
    meeting = await simulated_meeting_commit(r, mid, title='逐字稿整理（會議摘要措辭）')
    channel = await r.answer(channel_request(r, mid))
    rows = r.tasks()
    return why(getattr(meeting, 'state', meeting) == 'applied' and len(rows) == 1 and rows[0]['id'] == meeting.origin.task_id
               and rows[0]['title'] == '逐字稿整理（會議摘要措辭）' and '已建立正式任務' in channel.get('text', '') and r.task_calls == ['assign_task'],
               getattr(meeting, 'state', meeting), channel.get('text'), len(rows))


async def channel_first_then_meeting_replays_conflicts_and_survives_closing(r):
    r.script[ORIGIN_ASK] = origin_call()
    a = await r.say(ORIGIN_ASK, raw=ORIGIN_RAW, question=ORIGIN_ASK)
    made = r.tasks()
    if len(made) != 1:
        return why(False, a.text, made)
    task_id = made[0]['id']
    replay = await simulated_meeting_commit(r, a.mid, title='另一種說法的標題')
    other_owner = await simulated_meeting_commit(r, a.mid, owner='33')
    other_due = await simulated_meeting_commit(r, a.mid, due='2026-12-11T07:00:00.000Z')
    several = await simulated_meeting_commit(r, a.mid, items=2)
    with r.store.connection(write=True) as c:
        c.execute("UPDATE tasks SET status='completed',version=version+1,completed_at=? WHERE id=?", (r.store.now(), task_id))
    closed = await simulated_meeting_commit(r, a.mid)
    redelivered = await r.answer(a.req)
    # a NEW message with the same wording is a different origin: the closed twin never blocks it, the old id never merges it
    fresh_mid = r.post(LEADER, ORIGIN_RAW)
    r.script[ORIGIN_ASK] = origin_call()
    again = await r.answer(channel_request(r, fresh_mid))
    rows = r.tasks()
    states = [getattr(x, 'state', x) for x in (replay, other_owner, other_due, several, closed)]
    return why(states == ['replay', 'conflict', 'conflict', 'ambiguous', 'replay'] and replay.task['id'] == task_id
               and closed.task['id'] == task_id and len(rows) == 2 and '已建立正式任務' in redelivered.get('text', '')
               and '已建立正式任務' in again.get('text', '') and {t['id'] for t in rows} >= {task_id}, states, len(rows), again.get('text'))


async def conflicting_or_closed_origin_task_is_reported_explicitly_by_the_channel(r):
    mid = r.post(LEADER, ORIGIN_RAW)
    made = await simulated_meeting_commit(r, mid, owner='33')                     # the meeting entry made it for ANOTHER owner
    r.script[ORIGIN_ASK] = origin_call()
    conflict = await r.answer(channel_request(r, mid))
    with r.store.connection(write=True) as c:
        c.execute("UPDATE tasks SET status='cancelled',version=version+1,cancelled_at=? WHERE id=?", (r.store.now(), made.origin.task_id))
    mid2 = r.post(LEADER, ORIGIN_RAW)
    closed_same = await simulated_meeting_commit(r, mid2)                         # (another origin) same owner/due, then closed
    with r.store.connection(write=True) as c:
        c.execute("UPDATE tasks SET status='completed',version=version+1,completed_at=? WHERE id=?", (r.store.now(), closed_same.origin.task_id))
    closed = await r.answer(channel_request(r, mid2))
    return why(conflict.get('text') == T['origin_conflict'] and closed.get('text') == T['origin_closed'] and len(r.tasks()) == 2
               and r.task_calls == ['assign_task', 'assign_task'] and '已建立' not in closed.get('text', ''),
               conflict.get('text'), closed.get('text'), len(r.tasks()))


async def shared_service_requires_leader_scope_and_current_privileged_evidence(r):
    from .check_task_foundation import MEMBER
    mid, other = r.post(LEADER, ORIGIN_RAW), r.post(LEADER, f'<@{BOT}> 再補充一點背景')
    foreign = r.w.source_b
    non_leader = await simulated_meeting_commit(r, r.post(MEMBER, ORIGIN_RAW), actor=MEMBER)
    invented = await simulated_meeting_commit(r, mid, evidence='ev-invented-by-a-model')
    outside = await simulated_meeting_commit(r, mid, sources=(foreign,))
    bad_meeting = await simulated_meeting_commit(r, mid, meeting_id='meeting-of-nobody')
    ctx = r.w.context(LEADER, mid)                              # an execution of the origin message itself (its own event)
    uncaptured = None
    ref = await ctx.capture_evidence(ctx.execution.source_ids[0], mid, expected_author_id=LEADER)
    with r.store.connection(write=True) as c:
        try:
            origin.commit_assignment(r.store, c, ctx.execution, ctx.provenance.snapshot(), evidence_id=ref.id, supporting=(other,),
                                     facts=origin.AssignmentFacts('t', '32', DUE_1500, 'f', tuple(ctx.provenance.snapshot().source_ids)))
        except StorageError as exc:
            uncaptured = str(exc.error_code)                                      # supporting message never captured here
    # supporting evidence: both messages captured and current -> the WHOLE multi-message provenance is represented
    mid_b, support = r.post(LEADER, ORIGIN_RAW), r.post(LEADER, f'<@{BOT}> 補充：會議在週一')
    both = await simulated_meeting_commit(r, mid_b, supporting=(support,))
    linked = ({row['source_ref_id'] for row in r.w.rows('SELECT source_ref_id FROM resource_evidence WHERE resource_id=?',
                                                         both.origin.task_id)} if hasattr(both, 'origin') else set())
    # edited / deleted AFTER capture: the commit re-checks currentness and refuses
    mid_c = r.post(LEADER, ORIGIN_RAW)
    ctx_c = r.w.context(LEADER, mid_c)
    ref_c = await ctx_c.capture_evidence(ctx_c.execution.source_ids[0], mid_c, expected_author_id=LEADER)
    snap_c = ctx_c.provenance.snapshot()
    r.edit(mid_c, f'<@{BOT}> 擷取之後才被編輯')
    with r.store.connection(write=True) as c:
        try:
            origin.commit_assignment(r.store, c, ctx_c.execution, snap_c, evidence_id=ref_c.id,
                                     facts=origin.AssignmentFacts('t', '32', DUE_1500, 'f', tuple(sorted(snap_c.source_ids))))
            stale = 'written'
        except StorageError as exc:
            stale = str(exc.error_code)
    return why(non_leader == 'ROLE_REQUIRED' and invented == 'INVALID_EVIDENCE' and outside == 'INVALID_EVIDENCE'
               and bad_meeting == 'INVALID_EVIDENCE' and uncaptured == 'INVALID_EVIDENCE'
               and stale in ('INVALID_EVIDENCE', 'HISTORY_CHANGED')          # an edited message is refused (snapshot or currentness probe)
               and getattr(both, 'state', None) == 'applied' and set(both.origin.evidence_ids) <= linked
               and len(both.origin.evidence_ids) == 2 and len(r.tasks()) == 1,
               non_leader, invented, outside, bad_meeting, uncaptured, stale, getattr(both, 'state', both), linked)


async def dm_never_offers_task_request(r):
    """A DM runs the same native loop but the model is never given the native task functions; nothing is written."""
    mid = r.post(LEADER, '影片剪接交給小華，明天下午三點')
    req = {'guild_id': GUILD, 'channel_id': CHANNEL, 'member_id': LEADER, 'event_key': 'message:' + mid, 'message_id': mid,
           'bot_user_id': BOT, 'question': '影片剪接交給小華，明天下午三點', 'transport': 'reply', 'private': True}
    r.script[req['question']] = cand('assign', '影片剪接', '小華', '明天下午三點', single=True)
    await r.answer(req)
    return why(not r.tasks() and not ({'task_request', 'assign_task', 'create_task_proposal'} & set(r.names))
               and r.calls == [req['question']], r.names)


async def memory_is_isolated_from_the_operation_tracker(r):
    """The conversation memory loader gets its OWN tracker: whatever it observes never reaches the P15 pins / write
    snapshot of the operation (the 8-ref INVALID_EVIDENCE blocker)."""
    from team_storage.access_policy import Decision
    from team_storage.evidence import ProvenanceTracker
    seen, snaps = {}, []

    def memory(self, guild, channel, owner, current, *, private=False, provenance=None, limit=None, strict=False):
        seen['tracker'] = provenance
        provenance._evidence.add('older-ref-%d' % len(seen))      # what an old Q&A pair would pin (isolated tracker only)
        return [{'role': 'user', 'text': 'older question'}, {'role': 'assistant', 'text': 'older answer'}]
    real = td.open_semantic_with_checks

    async def spy(*a, **kw):
        snaps.append(kw['snapshot']())
        return await real(*a, **kw)

    async def pc():
        return object()

    async def allow(access, owner, refs):
        return SimpleNamespace(decision=Decision.ALLOW)
    text = '影片剪接這件事小華負責，明天下午三點'
    r.script[text] = cand('assign', '影片剪接', '小華', '明天下午三點', single=True, hint='2026-12-10 15:00')
    with ExitStack() as stack:
        stack.enter_context(mock.patch.object(TeamStore, 'memory_channel_sources', lambda self, *a, **k: ('s',), create=True))
        stack.enter_context(mock.patch.object(TeamStore, 'conversation_context', memory, create=True))
        stack.enter_context(mock.patch.object(ask_channel, 'authorize_sources', allow))
        stack.enter_context(mock.patch.object(ask_channel, 'ChannelAccess', lambda *a: None))
        stack.enter_context(mock.patch.object(td, 'open_semantic_with_checks', spy))
        stack.enter_context(gates_off())
        mid = r.post(LEADER, f'<@{BOT}> {text}')
        req = {'guild_id': GUILD, 'channel_id': CHANNEL, 'member_id': LEADER, 'event_key': 'message:' + mid, 'message_id': mid,
               'bot_user_id': BOT, 'question': text, 'transport': 'reply', 'private': False, 'username': 'u'}
        await ask_channel._answer_request(str(r.store.path), req, pc)
    op = snaps[0] if snaps else None
    return why(isinstance(seen.get('tracker'), ProvenanceTracker) and op is not None
               and not any(e.startswith('older-ref') for e in op.evidence_ids) and len(r.tasks()) == 1, op, r.tasks())


async def clear_direct_with_read_looking_title_still_creates(r):
    text = '整理好會議記錄交給小華，明天下午三點'
    r.script[text] = cand('assign', '整理好會議記錄', '小華', '明天下午三點', single=True, hint='2026-12-10 15:00')
    with gates_off():
        a = await r.say(text)
    t = r.tasks()
    return why(len(t) == 1 and t[0]['title'] == '整理好會議記錄' and '<@32>' in a.text and '2026/12/10 15:00' in a.text
               and '整理好會議記錄' in a.text, a.text, t)


async def single_clear_slot_answer_completes_exactly_once_without_check_mark(r):
    text = '海報是小華的任務'
    r.script[text] = cand('assign', '海報', '小華', None, single=True)
    with gates_off():
        a = await r.say(text)
        reply = '就明天晚上6點吧'
        r.script[reply] = cand('clarify', None, None, '明天晚上6點', hint='2026-12-10 18:00', relates='f1', followup='answer')
        b = await r.say(reply, reply_to=a.provider)                      # explicit Reply to the ACKed question, right away
        again = await r.answer(b.req)                                   # redelivery of the answering event
    t = r.tasks()
    return why('還缺：期限' in a.text and len(t) == 1 and t[0]['due_at'] == '2026-12-10T10:00:00.000Z' and '<@32>' in b.text
               and '2026/12/10 18:00' in b.text and len(r.tasks()) == 1 and '已建立正式任務' in again.get('text', ''), a.text, b.text, t)


async def slot_completion_needs_a_timely_explicit_reply(r):
    """A model that treats a LATER message as the answer (its shown ref f1, no Reply) never silently completes the old draft:
    the result is an unconfirmed PREVIEW (a new version b) and no formal task. The superseded preview a can no longer be
    answered, and the check mark on the CURRENT preview b still works 23 hours later (it is not subject to the window)."""
    first = '海報是小華的任務'
    r.script[first] = cand('assign', '海報', '小華', None, single=True)
    with gates_off():
        a = await r.say(first)
        unreferenced = '明天下午三點開會'                                   # model errs: treats it as the missing deadline
        r.script[unreferenced] = cand('clarify', None, None, '明天下午三點', hint='2026-12-11 15:00', relates='f1',
                                      followup='answer', stance='suggestion')
        b = await r.say(unreferenced)                                       # valid shown ref, no Reply: preview only
        none_a = not r.tasks() and '任務草稿' in b.text and bool(b.provider)
        r.world.clock.advance(hours=23)
        late_text = '就明天下午四點吧'
        r.script[late_text] = cand('clarify', None, None, '明天下午四點', hint='2026-12-11 16:00', relates='f1', followup='answer')
        c = await r.say(late_text, reply_to=a.provider)                      # a Reply to the superseded preview a: blocked
        none_b = not r.tasks() and '2026/12/11 16:00' not in c.text
        done = await r.say('✅', reply_to=b.provider, bare=True)             # the check mark on the current preview b works
    t = r.tasks()
    return why(none_a and none_b and len(t) == 1 and t[0]['due_at'] == '2026-12-11T07:00:00.000Z', b.text, c.text, done.text, t)


async def slot_completion_reply_after_the_window_is_a_preview(r):
    first = '海報是小華的任務'
    r.script[first] = cand('assign', '海報', '小華', None, single=True)
    with gates_off():
        a = await r.say(first)
        r.world.clock.advance(minutes=11)
        reply = '就明天晚上6點吧'
        r.script[reply] = cand('clarify', None, None, '明天晚上6點', hint='2026-12-10 18:00', relates='f1', followup='answer')
        b = await r.say(reply, reply_to=a.provider)
    return why(not r.tasks() and '任務草稿' in b.text and '2026/12/10 18:00' in b.text, b.text)


async def normalized_answer_is_primary_and_completes_like_any_clear_slot_answer(r):
    """P43: the frame's normalized local deadline is the answer's primary input (the wording is never parsed or required);
    the P42 rules are unchanged: only a clear single answer with an explicit timely Reply completes, otherwise a preview."""
    text = '海報是小華的任務'
    r.script[text] = cand('assign', '海報', '小華', None, single=True)
    with gates_off():
        a = await r.say(text)
        late = '那就明早九點前吧'
        r.script[late] = cand('clarify', None, None, '明早九點前', hint='2026-12-10 09:00', relates='f1', followup='answer')
        b = await r.say(late, reply_to=a.provider)                        # explicit Reply to the ACKed question, right away
    t = r.tasks()
    return why('還缺：期限' in a.text and len(t) == 1 and t[0]['due_at'] == '2026-12-10T01:00:00.000Z'
               and b.text.endswith('\n期限：2026/12/10 09:00') and '+08:00' not in b.text, a.text, b.text, t)


async def normalized_duplicate_requires_explicit_new_task(r):
    """Duplicate safety without wording: a same-title task is refused unless the model explicitly flags "another one"."""
    counts = []
    for extra, requested, hour in (('', False, 15), ('', False, 16), ('另一個', True, 17)):
        deadline = f'明天 {hour}:00'
        text = f'把{extra}海報任務交給小華，期限{deadline}'
        payload = cand('assign', '海報', '小華', deadline, single=True, hint=f'2026-12-10 {hour}:00')
        payload['task_candidate']['new_task'] = requested
        r.script[text] = payload
        await r.say(text)
        counts.append(len(r.tasks()))
    return why(counts == [1, 1, 2] and {t['due_at'] for t in r.tasks()} == {
        '2026-12-10T07:00:00.000Z', '2026-12-10T09:00:00.000Z'}, counts)


async def normalized_malformed_never_falls_back(r):
    raw = '明天上午九點'
    text = f'把海報交給小華，期限{raw}'
    r.script[text] = cand('assign', '海報', '小華', raw, single=True, hint='2026-12-10T09:00')
    a = await r.say(text)
    before = len(r.tasks())
    r.script[raw] = cand('clarify', None, None, raw, hint='', relates='f1', followup='answer')
    b = await r.say(raw, reply_to=a.provider)
    return why(before == 0 and not r.tasks() and '還缺：期限' in a.text and '已建立正式任務' not in b.text, a.text, b.text)


RECEIPT_HEAD = '✅ **已建立正式任務**\n\n'     # the approved receipt template, no trailing text


async def normalized_local_is_primary_direct_write_with_exact_receipt(r):
    """A wording the old parser cannot read (bare weekday) still writes when the frame carries the normalized local value:
    no wording parse, no legacy path, no check mark; the receipt is the exact four lines, replayed identically."""
    text = '影片剪接這件事小華負責，週五下午五點前'
    r.script[text] = cand('assign', '影片剪接', '小華', '週五下午五點前', single=True, hint='2026-12-11 17:00')
    want = RECEIPT_HEAD + '工作：影片剪接\n主責：**<@32>**\n期限：2026/12/11 17:00'
    with gates_off():
        a = await r.say(text)
        again = await r.answer(a.req)                                     # same event redelivered: verified replay, no model
    t = r.tasks()
    return why(len(t) == 1 and t[0]['due_at'] == '2026-12-11T09:00:00.000Z' and a.text == want and again.get('text') == want
               and len(r.calls) == 1, a.text, again.get('text'), t, len(r.calls))


async def normalized_local_wins_over_a_wording_that_also_resolves(r):
    text = '影片剪接這件事小華負責，明天下午三點'
    r.script[text] = cand('assign', '影片剪接', '小華', '明天下午三點', single=True, hint='2026-12-10 16:00')
    with gates_off():
        a = await r.say(text)
    t = r.tasks()
    return why(len(t) == 1 and t[0]['due_at'] == '2026-12-10T08:00:00.000Z' and '2026/12/10 16:00' in a.text and '+08:00' not in a.text, a.text, t)


async def invalid_normalized_value_or_ungrounded_span_asks_and_never_writes(r):
    """Past day / impossible day: the deadline stays missing and is asked, the (resolvable) wording is NOT a fallback.
    A normalized value without a uniquely grounded deadline span is ignored."""
    cases = (('影片剪接', '2026-12-08 15:00', '明天下午三點'), ('宣傳單', '2026-02-30 15:00', '明天下午三點'),
             ('字幕', '2026-12-10 15:00', None), ('封面', None, '收工前'))
    out = []
    with gates_off():
        for title, hint, wording in cases:
            text = f'{title}這件事小華負責' + (f'，{wording}' if wording else '')
            r.script[text] = cand('assign', title, '小華', wording, single=True, hint=hint)
            out.append((await r.say(text)).text)
    return why(not r.tasks() and r.flows() == len(cases) and all('還缺：期限' in o and '任務草稿' in o for o in out), out)


def title_guard_is_inert():
    shown = nl.safe_title('**海報** <@123> @everyone <@&9>\n`x` |y| ' + 'z' * 400)
    clean = nl.safe_title('物品採買')
    return why('\n' not in shown and '<@' not in shown and '@everyone' not in shown and '\\*' in shown and '\\`' in shown
               and len(shown) < 260 and clean == '物品採買', shown[:80])


async def followup_only_a_clear_answer_commits(r):
    first = '海報是小華的任務'
    r.script[first] = cand('assign', '海報', '小華', None, single=True)
    with gates_off():
        a = await r.say(first)
        notes = {}
        for label, kwargs in (('uncertain', dict(conf='uncertain')), ('report', dict(stance='report')),
                              ('question', dict(stance='question')), ('negation', dict(stance='negation')),
                              ('review', dict(stance='quotation'))):
            reply = '就明天晚上6點吧' + '。' * (1 + len(notes))        # a distinct message per case, same content
            r.script[reply] = cand('clarify', None, None, '明天晚上6點', hint='2026-12-10 18:00', relates='f1', followup='answer', **kwargs)
            notes[label] = (await r.say(reply)).text
            if r.tasks():
                break
    return why(not r.tasks() and '還缺：期限' in a.text, notes, a.text)


async def real_api_shape_answer_commits(r):
    first = '海報是小華的任務'
    r.script[first] = cand('assign', '海報', '小華', None, single=True)
    with gates_off():
        a = await r.say(first)
        real = '就抓明天下午三點好了'                                    # the real API shape: suggestion / clear / single_action false
        r.script[real] = cand('clarify', None, None, '明天下午三點', hint='2026-12-10 15:00', stance='suggestion', relates='f1',
                              followup='answer')
        c = await r.say(real, reply_to=a.provider)
    t = r.tasks()
    return why(len(t) == 1 and t[0]['due_at'] == '2026-12-10T07:00:00.000Z' and '<@32>' in c.text, c.text, t)


async def cancel_needs_related_clear_text(r):
    first = '海報是小華的任務'
    r.script[first] = cand('assign', '海報', '小華', None, single=True)
    with gates_off():
        a = await r.say(first)
        unrelated = '今天中午大家一起去吃火鍋然後下午再討論別的專案進度還有其他很多很多事情'
        r.script[unrelated] = cand('cancel', None, None, None, relates='f1', followup='cancel', conf='uncertain')
        b = await r.say(unrelated)                                    # the MODEL is unsure it is a cancel: nothing changes
        short = '算了不用了'
        r.script[short] = cand('cancel', None, None, None, relates='f1', followup='cancel')
        c = await r.say(short, reply_to=a.provider)
    return why(b.text == T['uncertain'] and c.text == T['cancelled'] and not r.tasks(), b.text, c.text)


async def frame_less_or_partial_function_arguments_fail_closed(r):
    text = '海報是小華的任務，明天下午三點'
    bare = {'intent': 'assign', 'title': '海報', 'owner_reference': '小華', 'deadline_text': '明天下午三點', 'new_task': False}
    partial = {**bare, 'frame': {'stance': 'directive', 'confidence': 'clear'}}
    out = []
    with gates_off():
        for index, task in enumerate((bare, partial)):
            variant = text + '。' * (index + 1)
            r.script[variant] = {'answer': 'ok', 'task_candidate': task}
            out.append((await r.say(variant)).text)
    return why(not r.tasks() and r.flows() == 0 and out == ['ok', 'ok'], out)


async def registry_write_after_another_tool_is_refused():
    from . import tool_loop
    from .native_stub import function_call, text
    from .tool_context import ToolContext
    from .tool_contract import ToolResult
    ran, queue = [], [function_call('r', {}, 'c1'), function_call('w', {}, 'c2'), text('done')]

    async def invoke(name, args, ctx):
        ran.append(name)
        return ToolResult('completed', {'ok': True})

    async def create(**kw):
        return queue.pop(0)

    async def nothing(*a, **k):
        return []
    defs = [{'type': 'function', 'name': n, 'parameters': {}} for n in ('r', 'w')]
    with ExitStack() as stack:
        stack.enter_context(mock.patch.object(tool_loop, 'invoke_tool', invoke))
        stack.enter_context(mock.patch.object(tool_loop, 'tool_definitions', lambda ctx: defs))
        stack.enter_context(mock.patch.object(tool_loop, 'tool_effect', lambda ctx, name: 'write' if name == 'w' else 'read'))
        out = await tool_loop.run_tool_loop(SimpleNamespace(responses=SimpleNamespace(create=create)), {}, ToolContext(nothing),
                                            'x', max_calls=3, raise_tool_errors=True)
    return why(ran == ['r'] and out.text == 'done', ran, out)


def confirm_token_is_exact():
    ok = ('✅', '✅️', ' ✅ ', f'<@{BOT}> ✅')
    bad = ('✅！', '✅。', '✅✅', '好 ✅', '✅ 好', 'ok', '', '❌')
    return why(all(td.confirm_text(x, BOT) for x in ok) and not any(td.confirm_text(x, BOT) for x in bad),
               [x for x in ok if not td.confirm_text(x, BOT)], [x for x in bad if td.confirm_text(x, BOT)])


SCENARIOS = (
    ('freeform_all_gates_off_draft_ack_exact_check_mark', freeform_all_gates_off),
    ('confirmation_and_colloquial_time_cost_no_extra_model_call', confirmation_costs_no_model_call),
    ('missing_deadline_followup_supersedes_old_preview', missing_deadline_followup_pins_draft),
    ('uncertain_suggestion_gets_safe_review_only', uncertain_suggestion_gets_safe_review),
    ('negation_report_quote_question_hypothetical_write_nothing', negative_report_quote_question_write_nothing),
    ('member_free_form_never_opens_leader_draft', member_free_form_is_not_a_leader_draft),
    ('edited_source_reports_edit_and_writes_nothing', edited_source_is_distinct_and_writes_nothing),
    ('unshown_reference_changes_nothing', unshown_or_unknown_reference_changes_nothing),
    ('cancel_withdraws_draft_then_check_mark_is_stale', cancel_withdraws_the_draft),
    ('clear_single_directive_with_model_deadline_creates_and_non_single_is_a_draft', proven_resolvable_direct_keeps_legacy_path),
    ('uncertain_direct_wording_never_commits', uncertain_direct_wording_never_commits),
    ('bot_mention_may_sit_anywhere_and_is_never_a_span', bot_mention_may_sit_anywhere),
    ('edited_confirmation_never_commits', edited_confirmation_never_commits),
    ('message_edited_after_routing_never_acts', edited_after_routing_never_acts),
    ('several_drafts_require_a_reply_for_follow_ups', several_drafts_need_a_reply_for_follow_ups),
    ('unauthorized_source_exposes_no_draft_titles', unauthorized_source_exposes_no_draft_titles),
    ('pointer_title_never_becomes_a_draft', pointer_title_never_becomes_a_draft),
    ('native_auto_clear_directive_creates_any_order_one_model_call', auto_clear_directive_creates_in_any_order),
    ('native_auto_ambiguous_3_has_no_model_deadline_so_it_is_asked_never_written', auto_never_on_model_time_hint_or_ambiguous_3),
    ('native_auto_missing_deadline_asks_only_the_slot', auto_missing_deadline_asks_only_that_slot),
    ('native_auto_two_owner_mentions_or_non_single_never_write_immediately', auto_unsafe_shapes_never_write),
    ('native_auto_edited_after_judgement_never_writes', auto_edited_after_judgement_never_writes),
    ('native_auto_same_event_replay_writes_once_no_model', auto_replay_of_same_event_writes_once),
    ('native_mention_newline_mention_assignment_creates_the_task', mention_newline_mention_assignment_is_created_by_the_native_call),
    ('absent_or_partial_task_modules_never_advertise_the_native_task_functions', absent_or_partial_task_modules_never_advertise_the_workflow),
    ('unresolved_followup_ref_or_kind_never_starts_a_task_draft_or_proposal', an_unresolved_followup_never_starts_a_task_draft_or_proposal),
    ('shared_service_meeting_origin_first_then_channel_never_makes_a_twin',meeting_origin_first_then_channel_never_makes_a_twin),
    ('shared_service_channel_first_then_meeting_replays_conflicts_ambiguous_and_survives_closing', channel_first_then_meeting_replays_conflicts_and_survives_closing),
    ('shared_service_conflicting_or_closed_origin_task_is_explicit_in_the_channel', conflicting_or_closed_origin_task_is_reported_explicitly_by_the_channel),
    ('shared_service_needs_leader_scope_and_current_privileged_evidence_and_keeps_multi_message_provenance', shared_service_requires_leader_scope_and_current_privileged_evidence),
    ('native_dm_never_offers_task_request_or_writes', dm_never_offers_task_request),
    ('native_memory_tracker_isolated_from_operation_pins', memory_is_isolated_from_the_operation_tracker),
    ('clear_direct_with_read_looking_title_creates_and_reply_has_title_owner_local_time', clear_direct_with_read_looking_title_still_creates),
    ('single_clear_slot_answer_completes_once_without_check_mark_and_replays', single_clear_slot_answer_completes_exactly_once_without_check_mark),
    ('normalized_answer_is_primary_completes_only_as_a_clear_replied_slot_answer', normalized_answer_is_primary_and_completes_like_any_clear_slot_answer),
    ('p43_normalized_local_primary_direct_write_exact_four_line_receipt_and_replay', normalized_local_is_primary_direct_write_with_exact_receipt),
    ('p43_malformed_direct_or_followup_never_uses_raw_fallback', normalized_malformed_never_falls_back),
    ('same_title_is_refused_unless_the_model_flags_another_task', normalized_duplicate_requires_explicit_new_task),
    ('p43_normalized_local_wins_over_resolvable_wording', normalized_local_wins_over_a_wording_that_also_resolves),
    ('p43_invalid_normalized_or_ungrounded_asks_never_writes_no_wording_fallback', invalid_normalized_value_or_ungrounded_span_asks_and_never_writes),
    ('slot_completion_unreferenced_or_day_old_reply_is_preview_only', slot_completion_needs_a_timely_explicit_reply),
    ('slot_completion_reply_after_ten_minutes_is_preview_only', slot_completion_reply_after_the_window_is_a_preview),
    ('followup_uncertain_report_question_negation_quote_never_commit', followup_only_a_clear_answer_commits),
    ('followup_real_api_shape_suggestion_clear_commits', real_api_shape_answer_commits),
    ('cancel_needs_a_model_clear_cancel', cancel_needs_related_clear_text),
    ('frame_less_or_partial_function_arguments_fail_closed', frame_less_or_partial_function_arguments_fail_closed),
)


async def walkthrough(root):
    checks = []

    def record(name, outcome, error=None):
        ok, facts = outcome if isinstance(outcome, tuple) else (bool(outcome), [])
        checks.append({'name': name, 'passed': ok, **({'facts': facts} if not ok else {}), **({'error': error} if error else {})})
    record('confirm_token_is_exact_only', confirm_token_is_exact())
    record('frame_is_required_on_strict_schema_legacy_mocks_still_parse', frame_is_required_on_the_strict_schema())
    record('no_wording_gate_is_left_on_the_live_path', no_wording_gate_is_left_on_the_live_path())
    record('p43_receipt_title_guard_breaks_mentions_and_markdown', title_guard_is_inert())
    record('registry_write_after_another_tool_is_refused', await registry_write_after_another_tool_is_refused())
    for index, (name, scenario) in enumerate(SCENARIOS):
        try:
            rig = Rig(Path(root) / f'w{index}')
            with rig.patches():
                record(name, await scenario(rig))
        except Exception as exc:           # type + short message only: offline fixtures, no secrets
            record(name, (False, []), f'{type(exc).__name__}: {str(exc)[:200]}')
    return checks


def main():
    with TemporaryDirectory() as root:
        checks = asyncio.run(walkthrough(root))
    for check in checks:
        print(('PASS ' if check['passed'] else 'FAIL ') + check['name'] + ('' if check['passed'] else ' ' + json.dumps(
            {k: v for k, v in check.items() if k not in ('name', 'passed')}, ensure_ascii=True)))
    passed = all(c['passed'] for c in checks)
    print(json.dumps({'passed': passed, 'checks': len(checks)}))
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
