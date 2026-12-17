"""Offline integration walkthrough of the semantic (free-form) task path.

    ./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_task_semantic

Drives the REAL ``ask_channel`` request path (``_answer_request``: routing call -> task lane -> task runtime ->
flow ledger -> ``assign_task`` -> ``prepare_reply`` -> preview binding) on a temporary SQLite DB. Only the edges are
fakes: the OpenAI client is a STUB that returns a scripted routing JSON per question (it also records what the
routing call was shown), Discord REST roster/ACL are fakes, and "ACK" is a SIMULATED outbox receipt (claim ->
start -> finish with a synthetic message ID). No network, no key, no real DB. The main free-form case runs with
EVERY old pattern gate disabled (trigger words, read-only words, relation rules, follow-up classifier, resume,
shape detection). Exit code 0 only if every named check passes.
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

from team_storage import TeamStore, task_directive as td
from team_storage.access_policy import SourceAccessResult
from team_storage.task_intent import Candidate, IntentDecision, IntentRefusal
from . import ask_channel, intent_router, task_nl_runtime as nl, task_runtime
from .check_task_foundation import BOT, Walk
from .check_task_resolution_runtime import CHANNEL, GUILD, LEADER
from .task_resolution_runtime import TaskResolutionRuntime

T = nl.T
DUE_TOMORROW_1030 = '2026-12-10T02:30:00.000Z'      # 明早十點半 said on 12/09 evening (Asia/Taipei)
NOT_A_TASK = {'route': 'general', 'answer': 'ok', 'dialogue_act': 'none', 'task_candidate': None}


def cand(intent='assign', title=None, owner=None, deadline=None, *, stance='directive', conf='clear', hint=None,
         deferred=False, relates=None, followup='none', route='general'):
    return {'route': route, 'answer': 'ok', 'dialogue_act': 'none', 'task_candidate': {
        'intent': intent, 'title': title, 'owner_reference': owner, 'deadline_text': deadline, 'new_task': False,
        'frame': {'stance': stance, 'confidence': conf, 'deadline_local': hint, 'deadline_deferred': deferred,
                  'relates_to': relates, 'followup': followup}}}


def gates_off():
    """Disable EVERY old pattern gate used before/around the routing call."""
    stack = ExitStack()
    unrelated = SimpleNamespace(kind='unrelated', span=None, explicit_reply_required=False, correction=False)
    refuse = lambda raw, bot_user_id=None: IntentRefusal('NOT_EXPLICIT')                       # noqa: E731
    patches = [
        (intent_router, 'TRIGGER_WORDS', ()), (intent_router, 'READ_ONLY', ()), (intent_router, 'READ_LEADING', re.compile(r'(?!x)x')),
        (intent_router, 'match_directive', refuse), (intent_router, 'hard_reject', lambda text: False),
        (intent_router, 'decide', lambda raw, candidate, bot_user_id=None: IntentDecision('non_task', 'GATES_OFF')),
        (nl, 'TRIGGERS', ()), (nl, 'STRONG', ()), (nl, 'likely_task', lambda raw: False), (nl, 'shaped', lambda raw, bot: False),
        (nl, 'classify_followup', lambda *a, **k: unrelated), (nl, 'is_resume', lambda *a, **k: False),
        (nl, 'definite_switch', lambda *a, **k: False), (nl, 'match_directive', refuse),
        (task_runtime, 'KEYWORDS', ()), (td, 'classify_followup', lambda *a, **k: unrelated), (td, 'match_directive', refuse)]
    for obj, name, value in patches:
        stack.enter_context(mock.patch.object(obj, name, value))
    return stack


class Rig:
    def __init__(self, root):
        self.w = Walk(Path(root), {})
        self.world, self.store = self.w.world, self.w.world.store
        self.script, self.calls, self.contexts = {}, [], []
        self.legacy_reg = task_runtime.task_registry()      # the REAL installed tool modules

    # ---- stub OpenAI client: scripted routing JSON per question text
    async def create(self, **kw):
        data = json.loads(kw['input']) if str(kw['input']).startswith('{') else {'question': kw['input'], 'requester': {}}
        question = data.get('question')
        self.calls.append(question)
        self.contexts.append((data.get('requester') or {}).get('task_context'))
        payload = self.script.get(question) or NOT_A_TASK
        return SimpleNamespace(status='completed', output_text=json.dumps(payload, ensure_ascii=False))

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

    async def legacy_open(self, text, candidate):
        """A PRE-EXISTING deterministic flow (injected extractor, the offline legacy path), ACKed."""
        mid = self.post(LEADER, f'<@{BOT}> {text}')
        req = {'guild_id': GUILD, 'channel_id': CHANNEL, 'member_id': LEADER, 'event_key': 'message:' + mid, 'message_id': mid,
               'bot_user_id': BOT, 'question': text, 'transport': 'reply', 'private': False}

        async def extract(raw):
            return candidate, {'model_id': 'fake-offline', 'parser_version': 'fixture'}

        async def fetch(user_id):
            return SimpleNamespace(user_id=user_id, is_bot=False, membership_state='active')

        async def owner_check(owner, sources):
            return SourceAccessResult('allow', None, sources)
        rt = await task_runtime.build_channel_task_runtime(
            self.store, self.w.context(LEADER, mid, CHANNEL), req, registry=self.legacy_reg[0], installed=self.legacy_reg[1],
            owner_checker=owner_check, fetch_member=fetch, extract=extract)
        out = self.store.prepare_reply(req, rt.status_text, provenance=rt.context.provenance.snapshot())
        task_runtime.bind_preview(self.store, rt, req, out)
        return rt, self.ack(out['delivery_id'])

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
                    and '2026-12-10 10:30' in a.text and '還缺' not in a.text and a.provider and r.flows() == 1)
        calls = len(r.calls)
        bad = [await r.say(t, reply_to=a.provider, bare=True) for t in ('✅！', '✅。', '好 ✅', '確認')]
        r.script['✅！'] = r.script['✅。'] = r.script['好 ✅'] = r.script['確認'] = NOT_A_TASK
        none_yet = not r.tasks() and all('保存正式任務' not in b.text for b in bad)
        b = await r.say('✅', reply_to=a.provider, bare=True)
        made = r.tasks()
        replay = await r.answer(b.req)
        again = await r.say('✅', reply_to=a.provider, bare=True)
    return why(draft_ok and none_yet and len(made) == 1 and made[0]['title'] == '影片拍攝' and made[0]['owner_user_id'] == '32'
               and made[0]['due_at'] == DUE_TOMORROW_1030 and len(r.tasks()) == 1 and '保存正式任務' in replay.get('text', '')
               and again.text == T['sem_stale'] and len(r.calls) == calls + len(bad),
               a.text, [x.text[:30] for x in bad], b.text, made, again.text, len(r.calls) - calls)


async def confirmation_costs_no_model_call(r):
    text = '把影片拍攝交給小華，期限明天早上九點'
    r.script[text] = cand('assign', '影片拍攝', '小華', '明天早上九點', hint='2026-12-10 09:00')
    a = await r.say(text)                                            # deterministic grammar cannot read 早上: draft, no task
    before = len(r.calls)
    b = await r.say('✅', reply_to=a.provider, bare=True)
    t = r.tasks()
    return why('任務草稿' in a.text and '2026-12-10 09:00' in a.text and len(t) == 1 and t[0]['due_at'] == '2026-12-10T01:00:00.000Z'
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
    return why('還缺：期限' in a.text and '<@32>' in a.text and early.text == T['sem_not_ready'] and '2026-12-11 17:00' in c.text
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
    r.script[text] = cand('assign', '登入頁', '小華', '明天下午三點')
    a = await r.say(text)
    t = r.tasks()
    return why(len(t) == 1 and t[0]['title'] == '登入頁' and t[0]['due_at'] == '2026-12-10T07:00:00.000Z', a.text, t)


async def uncertain_direct_wording_never_commits(r):
    text = '建議把登入頁交給小華，期限明天下午三點'
    r.script[text] = cand('propose', '登入頁', '小華', '明天下午三點', stance='suggestion', conf='uncertain')
    a = await r.say(text)
    return why(not r.tasks() and '我不確定' in a.text, a.text)


async def existing_deterministic_flow_falls_back_to_semantic_preview(r):
    rt, q = await r.legacy_open('將登入頁任務指派給小華', (Candidate('assign', '登入頁任務', '小華')))
    asked = '還缺少期限' in (rt.status_text or '') and not r.tasks()
    reply = '那就抓明早十點半好了'
    r.script[reply] = cand('clarify', None, None, '明早十點半', hint='2026-12-10 10:30', relates='f1', followup='answer')
    a = await r.say(reply, reply_to=q)
    shown = (r.contexts[-1] or {}).get('pending_flows', [])
    b = await r.say('✅', reply_to=a.provider, bare=True)
    t = r.tasks()
    return why(asked and '任務草稿' in a.text and '2026-12-10 10:30' in a.text and [p['ref'] for p in shown] == ['f1']
               and len(t) == 1 and t[0]['owner_user_id'] == '32' and t[0]['due_at'] == DUE_TOMORROW_1030,
               rt.status_text, a.text, b.text, t)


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
    return why('任務草稿' in last.text and '2026-12-10 09:00' in last.text and '任務草稿' in middle.text
               and '2026-12-10 10:30' in middle.text and '主責：待補' in own.text and not r.tasks(), last.text, middle.text, own.text)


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
    return why(guess.text == T['sem_pick'] and named.text.count('2026-12-12 12:00') == 1 and '工作：字幕' in named.text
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
    text = '把這個提案交給小華'
    r.script[text] = cand('assign', '這個提案', '小華', None)
    flows = r.flows()
    a = await r.say(text)
    return why('工作：這個提案' not in a.text and r.flows() == flows and not r.tasks(), a.text)


def frame_is_required_on_the_strict_schema():
    base = {'route': 'general', 'answer': 'x', 'dialogue_act': 'none'}
    task = {'intent': 'assign', 'title': 't', 'owner_reference': None, 'deadline_text': None, 'new_task': False}
    frame = {'stance': 'directive', 'confidence': 'clear', 'deadline_local': None, 'deadline_deferred': False,
             'relates_to': None, 'followup': 'none'}
    schema = ask_channel.RoutedAskRoute.model_json_schema()
    required = schema['$defs']['RouteTask']['required']
    try:
        ask_channel.RoutedAskRoute.model_validate_json(json.dumps({**base, 'task_candidate': {**task, 'frame': None}}))
        null_rejected = False
    except ValueError:
        null_rejected = True
    legacy = ask_channel.RoutedAskRoute.model_validate_json(json.dumps({**base, 'task_candidate': task}))
    live = ask_channel.RoutedAskRoute.model_validate_json(json.dumps({**base, 'task_candidate': {**task, 'frame': frame}}))
    return why('frame' in required and null_rejected and legacy.task_candidate._legacy and not live.task_candidate._legacy
               and intent_router.candidate_from_route(legacy.task_candidate, model='m')[1].get('frame') is None
               and intent_router.candidate_from_route(live.task_candidate, model='m')[1].get('frame') == frame, required)


def dm_never_writes():
    raw = '影片拍攝就麻煩小華明早十點半前搞定'
    c = Candidate('assign', '影片拍攝', '小華', '明早十點半前')
    clear = {'stance': 'directive', 'confidence': 'clear'}
    return why(intent_router.dm_blocks_task(raw, c, clear) and not intent_router.dm_blocks_task('你好', Candidate('clarify'), None))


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
    ('proven_resolvable_direct_keeps_legacy_path', proven_resolvable_direct_keeps_legacy_path),
    ('uncertain_direct_wording_never_commits', uncertain_direct_wording_never_commits),
    ('existing_deterministic_flow_falls_back_to_semantic_preview', existing_deterministic_flow_falls_back_to_semantic_preview),
    ('bot_mention_may_sit_anywhere_and_is_never_a_span', bot_mention_may_sit_anywhere),
    ('edited_confirmation_never_commits', edited_confirmation_never_commits),
    ('message_edited_after_routing_never_acts', edited_after_routing_never_acts),
    ('several_drafts_require_a_reply_for_follow_ups', several_drafts_need_a_reply_for_follow_ups),
    ('unauthorized_source_exposes_no_draft_titles', unauthorized_source_exposes_no_draft_titles),
    ('pointer_title_never_becomes_a_draft', pointer_title_never_becomes_a_draft),
)


async def walkthrough(root):
    checks = []

    def record(name, outcome, error=None):
        ok, facts = outcome if isinstance(outcome, tuple) else (bool(outcome), [])
        checks.append({'name': name, 'passed': ok, **({'facts': facts} if not ok else {}), **({'error': error} if error else {})})
    record('confirm_token_is_exact_only', confirm_token_is_exact())
    record('frame_is_required_on_strict_schema_legacy_mocks_still_parse', frame_is_required_on_the_strict_schema())
    record('dm_free_form_directive_never_writes', dm_never_writes())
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
