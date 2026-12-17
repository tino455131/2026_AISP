"""P42 offline regression checks: the shared focus policy across channel directives/drafts, proposal previews and DM.

    ./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_focus_policy

Same harness as check_task_semantic (real ``ask_channel._answer_request`` on a temporary SQLite DB; only the OpenAI
client, Discord REST roster/ACL and the outbox ACK are fakes). No network, no key, no real DB, no second model call.
Exit code 0 only if every named check passes.
"""
import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from team_storage import conversation_focus as turns, focus_policy as fp, task_directive as td
from team_storage.common import StorageError
from . import task_nl_runtime as nl
from .check_task_foundation import BOT
from .check_task_resolution_runtime import CHANNEL, LEADER
from .check_task_semantic import NOT_A_TASK, Rig, cand, why

T = nl.T
ANSWER = '明天下午三點'
DEADLINE_SHOWN = '2026-12-10 15:00'


def versions(r):
    """root -> latest flow version (a draft that was touched, paused or answered changes this)."""
    out = {}
    for row in r.w.rows("SELECT idempotency_key FROM operation_requests WHERE tool_name='task_nl_flow_v1'"):
        root, version = row['idempotency_key'][len('task-nl-flow:'):].rsplit(':', 1)
        out[root] = max(out.get(root, 0), int(version))
    return out


def scope_of(r):
    return r.w.context(LEADER, r.post(LEADER, 'probe'), CHANNEL).execution


async def open_draft(r, title):
    text = f'{title}就請小華處理'
    r.script[text] = cand('assign', title, '小華', None)
    return await r.say(text)


async def shown(r):
    """{title: ref} exactly as the routing call was shown them (a harmless query)."""
    await r.say('你是誰')
    return {p['title']: p['ref'] for p in (r.contexts[-1] or {}).get('pending_flows', [])}


def answer(r, text, **kw):
    r.script[text] = cand('clarify', None, None, ANSWER, followup='answer', **kw)
    return r.say(text)


# ------------------------------------------------------------------------------------------- scenarios
async def third_task_and_queries_pause_nothing_then_title_fills_only_the_named(r):
    await open_draft(r, '製作海報')
    await open_draft(r, '拍攝影片')
    two = versions(r)
    await open_draft(r, '撰寫講稿')                                       # a new task pauses/changes nothing
    after_new = versions(r)
    scope = scope_of(r)
    queries = [await r.say(q) for q in ('你是誰', '昨天頻道有什麼紀錄', '你可以做什麼')]   # identity / history / help
    after_q = versions(r)
    text = '剛剛的海報明天下午三點交'                                      # title null, only a verbatim mention of the title
    a = await answer(r, text)
    after = versions(r)
    touched = [root for root in after if after[root] != after_q[root]]
    return why(all(after_new[k] == v for k, v in two.items()) and after_q == after_new and len(after_new) == 3
               and not td.has_paused_flow(r.store, scope, channel_id=CHANNEL) and all(q.text == 'ok' for q in queries)
               and '工作：製作海報' in a.text and DEADLINE_SHOWN in a.text and len(touched) == 1 and not r.tasks()
               and '確認請回覆這則訊息並只傳 ✅' in a.text,
               after_new, after_q, a.text, touched)


async def hidden_or_truncated_titles_are_never_guessed(r):
    for title in ('製作海報', '拍攝影片', '撰寫講稿', '整理經費'):
        await open_draft(r, title)
    refs = await shown(r)
    hidden = [t for t in ('製作海報', '拍攝影片', '撰寫講稿', '整理經費') if t not in refs]
    before = versions(r)
    a = await answer(r, f'{hidden[0]}{ANSWER}交')                         # names the one draft the model never saw
    return why(len(refs) == 3 and len(hidden) == 1 and a.text == T['sem_pick'] and versions(r) == before and not r.tasks(),
               refs, hidden, a.text)


async def edited_first_root_never_retargets_to_the_remaining_draft(r):
    first = await open_draft(r, '製作海報')
    await open_draft(r, '拍攝影片')
    r.edit(first.mid, f'<@{BOT}> 老師說製作海報就請小華處理')
    refs = await shown(r)                                                 # the edited draft is no longer listed
    before = versions(r)
    a = await answer(r, f'剛剛的海報{ANSWER}交', relates=refs.get('拍攝影片'))      # the model points at f1 = the other draft
    only_one = await answer(r, f'海報{ANSWER}前', relates=refs.get('拍攝影片'))
    return why(list(refs) == ['拍攝影片'] and a.text == T['sem_edited'] and only_one.text == T['sem_edited']
               and versions(r) == before and not r.tasks(), refs, a.text, only_one.text)


async def second_matching_title_or_wrong_model_ref_is_refused(r):
    await open_draft(r, '製作海報')
    await open_draft(r, '宣傳海報')
    await open_draft(r, '拍攝影片')
    refs = await shown(r)
    before = versions(r)
    short = await answer(r, f'海報{ANSWER}交')                            # 海報 occurs in two titles: tie => ask
    wrong = await answer(r, f'製作海報{ANSWER}交', relates=refs['拍攝影片'])  # evidence names one draft, the model another
    unchanged = versions(r) == before
    full = await answer(r, f'製作海報{ANSWER}交')                         # the whole title is unique evidence
    return why(short.text == T['sem_pick'] and wrong.text == T['sem_pick'] and unchanged and '工作：製作海報' in full.text
               and DEADLINE_SHOWN in full.text and not r.tasks(), short.text, wrong.text, full.text)


async def explicit_reply_wins_and_pause_suppresses_implicit_answers_until_reply_or_resume(r):
    a = await open_draft(r, '製作海報')
    paused = await r.say('先暫停任務')                                      # explicit control: ONE barrier row, nothing mutated
    before = versions(r)
    implicit = await answer(r, ANSWER, relates='f1')                       # nothing is shown any more: no draft is touched
    held = versions(r) == before and not r.tasks()
    r.script[ANSWER + '。'] = cand('clarify', None, None, ANSWER, followup='answer', relates='f1')
    named = await r.say(ANSWER + '。', reply_to=a.provider)               # an explicit Reply to its own ACKed question wins
    return why(paused.text == T['pause_set'] and held and 'ok' == implicit.text and '工作：製作海報' in named.text
               and DEADLINE_SHOWN in named.text, paused.text, implicit.text, named.text)


async def verified_resume_restores_one_focus(r):
    await open_draft(r, '製作海報')
    await r.say('先暫停任務')
    scope = scope_of(r)
    hidden = td.has_paused_flow(r.store, scope, channel_id=CHANNEL)
    resumed = await r.say('回到任務')
    b = await answer(r, ANSWER, relates='f1')
    return why(hidden and '工作：製作海報' in resumed.text and '工作：製作海報' in b.text and DEADLINE_SHOWN in b.text and not r.tasks(),
               resumed.text, b.text)


async def another_user_cannot_reach_or_learn_the_leaders_drafts(r):
    await open_draft(r, '製作海報')
    before = versions(r)
    r.script[f'海報{ANSWER}交'] = cand('clarify', None, None, ANSWER, followup='answer', relates='f1')
    m = await r.say(f'海報{ANSWER}交', author='31')
    return why(versions(r) == before and '製作海報' not in m.text and not r.tasks(), m.text)


async def write_transaction_rechecks_implicit_selection(r):
    await open_draft(r, '製作海報')
    scope = scope_of(r)
    guard = td.default_guard(r.store, scope, channel_id=CHANNEL, evidence='', field='any')
    root = next(iter(versions(r)))
    with r.store.connection(write=True) as c:
        guard(c, 'flow', root)                                             # still the unique live target: allowed
    await open_draft(r, '拍攝影片')                                         # a second target appears before the write
    try:
        with r.store.connection(write=True) as c:
            guard(c, 'flow', root)
        refused = False
    except StorageError as exc:
        refused = str(exc.error_code) == 'VERSION_CONFLICT'
    return why(refused, 'guard must refuse once the selection is no longer unique')


async def reply_naming_another_draft_never_fills_creates_or_cancels(r):
    a = await open_draft(r, '製作海報')
    await open_draft(r, '拍攝影片')
    before = versions(r)
    text = f'剛剛的影片{ANSWER}交'                                         # replied to 製作海報's ACK, but names the OTHER draft
    r.script[text] = cand('clarify', None, None, ANSWER, followup='answer', relates='f1')   # forced clear clarify, title missed
    fill = await r.say(text, reply_to=a.provider)
    cancel_text = '剛剛的影片算了不用了'
    r.script[cancel_text] = cand('cancel', None, None, None, relates='f1', followup='cancel')
    cancel = await r.say(cancel_text, reply_to=a.provider)
    intact = versions(r) == before and not r.tasks()
    colloquial = '就抓明天下午三點好了'                                      # no title evidence at all: the Reply still works
    r.script[colloquial] = cand('clarify', None, None, ANSWER, followup='answer', relates='f1')
    ok = await r.say(colloquial, reply_to=a.provider)
    return why(fill.text == T['sem_pick'] and cancel.text == T['sem_pick'] and intact and '工作：製作海報' in ok.text
               and DEADLINE_SHOWN in ok.text and not r.tasks(), fill.text, cancel.text, ok.text)


async def model_title_naming_no_live_draft_blocks_reply_and_implicit(r):
    a = await open_draft(r, '製作海報')
    before = versions(r)
    text = f'剛剛的影片{ANSWER}交'
    r.script[text] = cand('clarify', '影片', None, ANSWER, followup='answer', relates='f1')   # grounded title: not a live draft
    by_reply, implicit = await r.say(text, reply_to=a.provider), await r.say(text)
    held = versions(r) == before
    own = f'製作海報{ANSWER}交'
    r.script[own] = cand('clarify', '製作海報', None, ANSWER, followup='answer', relates='f1')   # its own title: supported
    fine = await r.say(own, reply_to=a.provider)
    return why(by_reply.text == T['sem_pick'] and implicit.text == T['sem_pick'] and held
               and '工作：製作海報' in fine.text and DEADLINE_SHOWN in fine.text and not r.tasks(), by_reply.text, implicit.text)


async def whole_title_inside_a_longer_title_is_a_tie(r):
    await open_draft(r, '海報')
    await open_draft(r, '宣傳海報')
    before = versions(r)
    tie = await answer(r, f'剛剛的海報{ANSWER}交')
    longer = await answer(r, f'宣傳海報{ANSWER}交')
    return why(tie.text == T['sem_pick'] and len(versions(r)) == 2 and sum(versions(r)[k] - before[k] for k in before) == 1
               and '工作：宣傳海報' in longer.text and not r.tasks(), tie.text, longer.text)


async def greeting_pauses_semantic_slots_but_queries_never_do(r):
    a = await open_draft(r, '製作海報')
    scope = scope_of(r)
    for query in ('組長是誰', '昨天頻道的紀錄', '現在幾點'):                  # identity / history / time, no question mark
        await r.say(query)
    calm = not td.has_paused_flow(r.store, scope, channel_id=CHANNEL)
    await r.say('你好')                                                    # a bare greeting is the genuine switch
    paused = td.has_paused_flow(r.store, scope, channel_id=CHANNEL)
    before = versions(r)
    held = await answer(r, ANSWER, relates='f1')
    unchanged = versions(r) == before and not r.tasks()
    r.script[ANSWER + '。'] = cand('clarify', None, None, ANSWER, followup='answer', relates='f1')
    named = await r.say(ANSWER + '。', reply_to=a.provider)                 # an explicit Reply resumes it
    return why(calm and paused and unchanged and held.text == 'ok' and DEADLINE_SHOWN in named.text, calm, paused, held.text)


async def unbound_wording_never_updates_a_draft_without_title_evidence(r):
    a = await open_draft(r, '海報')
    before = versions(r)
    wrong = '剛剛的影片明天下午三點'                                          # wrong model frame: clarify/answer/f1, title null
    r.script[wrong] = cand('clarify', None, None, ANSWER, followup='answer', relates='f1')
    meeting = f'{ANSWER}開會'
    r.script[meeting] = cand('clarify', None, None, ANSWER, followup='answer', relates='f1')
    x, y = await r.say(wrong), await r.say(meeting)
    untouched = versions(r) == before and not r.tasks()
    bare = ANSWER + '。'                                                    # a clean bare slot answer (punctuation tolerated)
    r.script[bare] = cand('clarify', None, None, ANSWER, followup='answer', relates='f1')
    ok = await r.say(bare)
    named = f'海報{ANSWER}'                                                  # unique supported title: allowed
    return why(untouched and x.text == T['sem_pick'] and y.text == T['sem_pick']
               and '工作：海報' in ok.text and DEADLINE_SHOWN in ok.text,
               x.text, y.text, ok.text)


async def native_read_outcome_never_switches_but_a_plain_greeting_does(r):
    """Channel: the pause decision follows the ACTUAL declared tool effect (a successful read), not a name or wording."""
    await open_draft(r, '製作海報')
    scope = scope_of(r)
    inner = r.create

    async def create(**kw):
        items = kw['input'] if isinstance(kw['input'], list) else [{'role': 'user', 'content': kw['input']}]
        if any(isinstance(i, dict) and i.get('type') == 'function_call_output' for i in items):
            return await inner(**kw)
        data = json.loads(items[0]['content']) if str(items[0]['content']).startswith('{') else {}
        if data.get('question') == '你好':
            return SimpleNamespace(status='completed', output=[SimpleNamespace(
                type='function_call', name='capabilities', arguments='{}', call_id='cap-1', caller=None,
                model_dump=lambda **k: {'type': 'function_call', 'name': 'capabilities', 'call_id': 'cap-1', 'arguments': '{}'})],
                output_text='')
        return await inner(**kw)
    r.create = create
    with r.patches():
        read = await r.say('你好')                                         # greeting-shaped, but a read tool really succeeded
        kept = not td.has_paused_flow(r.store, scope, channel_id=CHANNEL) and '_read_only' not in read.result
        r.create = inner
        await r.say('你好')                                                # no tool: a genuine switch
    return why(kept and td.has_paused_flow(r.store, scope, channel_id=CHANNEL), read.text[:40])


def dm_native_read_preserves_active_and_paused_focus():
    from .check_settings_dialogue import _draft, _start_parser
    from .check_team_settings import acknowledge
    from team_storage import TeamStore
    from .ask_dm import answer_dm
    from . import ask_channel

    async def create(**kw):
        items = kw['input'] if isinstance(kw['input'], list) else [{'role': 'user', 'content': kw['input']}]
        if any(isinstance(i, dict) and i.get('type') == 'function_call_output' for i in items):
            return SimpleNamespace(status='completed', output=[], output_text='ok')
        return SimpleNamespace(status='completed', output=[SimpleNamespace(
            type='function_call', name='capabilities', arguments='{}', call_id='cap-1', caller=None,
            model_dump=lambda **k: {'type': 'function_call', 'name': 'capabilities', 'call_id': 'cap-1', 'arguments': '{}'})],
            output_text='')

    async def native_read(question, context, requester):
        client = SimpleNamespace(responses=SimpleNamespace(create=create))
        return {**await ask_channel.ask_question(client, 'offline', question, context, requester=requester), '_model_id': 'offline'}

    async def go(root):
        store = TeamStore(Path(root) / 'dm.sqlite3')
        store.configure_team('10', '30')
        out = {}

        async def turn(event, text, run, parse=None):
            req = {'guild_id': '10', 'member_id': '30', 'dm_channel_id': '500', 'bot_user_id': '99',
                   'event_key': 'message:' + event, 'question': text}
            result = await answer_dm(store.path, req, runner=run, settings_parser=parse)
            if not result.get('ok'):
                # a refused short answer (draft tool unavailable): the pinned focus of that very turn is the evidence
                with store.connection() as c:
                    row = c.execute('SELECT result_json FROM operation_requests WHERE idempotency_key=?',
                                    ('dm-conversation-event:message:' + event,)).fetchone()
                return result, {'kind': 'error:' + str(result.get('error_code')), 'paused': None, 'topic': None,
                                'focus': json.loads(row[0]).get('focus', {}) if row else {}}
            n = int(event) * 10
            acknowledge(store, result['delivery_id'], str(n))
            for i, did in enumerate(result.get('workflow_delivery_ids', [])):
                acknowledge(store, did, str(n + i + 1))
            with store.connection() as c:
                record = json.loads(c.execute('SELECT result_json FROM operation_requests WHERE idempotency_key=?',
                                              ('dm-conversation-event:message:' + event,)).fetchone()[0])
            return result, record
        trace = []

        async def step(event, text, run, parse=None):
            res, rec = await turn(event, text, run, parse)
            trace.append((event, rec.get('kind'), rec.get('paused'), (rec.get('focus') or {}).get('state'), rec.get('topic')))
            return res, rec
        await step('100', 'start', _draft, _start_parser)
        res, rec = await step('101', '你能做什麼', native_read)             # capabilities: a declared READ outcome
        out['read_active'] = rec.get('kind') == 'read' and rec.get('paused') is False and '_read_only' not in res
        _, rec = await step('102', '2小時', _draft)
        out['draft_continues'] = (rec.get('focus') or {}).get('state') == 'active' and rec.get('topic') == 'settings'
        _, rec = await step('103', '暫停設定', _draft)
        out['explicit_pause'] = rec.get('kind') == 'control_pause' and rec.get('paused') is True
        for event in ('104', '105'):
            res, rec = await step(event, '你能做什麼', native_read)
            out['read_keeps_paused_' + event] = rec.get('kind') == 'read' and rec.get('paused') is True and '_read_only' not in res
        _, rec = await step('106', '2小時', _draft)
        out['short_answer_stays_paused'] = (rec.get('focus') or {}).get('state') == 'paused'     # not re-bound to the draft
        out['trace'] = trace if not all(v for k, v in out.items()) else True
        return out
    with TemporaryDirectory() as root:
        out = asyncio.run(go(root))
    return why(all(out.values()), out)


def policy_core_is_pure_and_strict():
    E, Ev = fp.Entry, fp.Evidence

    def ev(raw, strips=(), hint=None):
        return Ev(raw, '9', strips, hint)
    flows = [E(('flow', 'a', 1), '製作海報', ('deadline',), None), E(('flow', 'b', 1), '拍攝影片', ('deadline',), None)]
    rival = [E(('flow', 'a', 1), '海報', ('deadline',), None), E(('flow', 'c', 1), '宣傳海報', ('deadline',), None)]
    distinct = [E(('flow', 'a', 1), '製作海報', ('deadline',), None), E(('flow', 'c', 1), '宣傳海報', ('deadline',), None)]
    dup = [E(('flow', 'a', 1), '製作海報', ('deadline',), None), E(('proposal', 'p', 2), '製作海報', ('deadline',), None)]
    edited = [E(('flow', 'a', 1), '製作海報', ('deadline',), 'edited'), E(('flow', 'b', 1), '拍攝影片', ('deadline',), None)]
    mixed = [E(('flow', 'a', 1), '製作海報', ('deadline',), None), E(('proposal', 'p', 2), '拍攝影片', ('deadline',), None)]
    said = ev('<@9> 剛剛的海報明天下午三點交', ('明天下午三點',))
    sweep = ev('剛剛的海報明天下午三點交', ('剛剛的海報明天下午三點交',))          # an arbitrary model span covering the title
    d = lambda *a, **k: fp.decide(*a, **k)       # noqa: E731
    return why(fp.residual(said) == '剛剛的海報交' and fp.residual(sweep, ['製作海報']) != ''   # a model span cannot erase a title
               and d(flows, said, field='deadline').entry.key == ('flow', 'a', 1)
               and d(rival, said).kind == 'ambiguous'                                   # 海報 may mean 宣傳海報: tie, fail closed
               and d(rival, '宣傳海報').entry.key == ('flow', 'c', 1)                    # the longer whole title subsumes 海報
               and d(distinct, '製作海報').entry.key == ('flow', 'a', 1)                 # distinct full titles stay usable
               and d(distinct, '海報').kind == 'ambiguous'
               and d(dup, '製作海報').kind == 'ambiguous'                                # duplicates across kinds
               and d(flows, '').kind == 'ambiguous' and d(flows[:1], '').kind == 'target'
               and d(flows, said, ref=('flow', 'b')).kind == 'conflict'                 # model ref disagrees
               and d(edited, said).kind == 'stale' and d(edited, said).reason == 'edited'
               and d(mixed, '').kind == 'ambiguous' and d(mixed, '拍攝影片').entry.key[0] == 'proposal'    # mixed scopes
               # explicit Reply: selects ONLY its own target; a title naming another/unknown draft is a conflict
               and d(flows, ev('剛剛的影片交'), reply=('flow', 'a')).kind == 'conflict'
               and d(flows[:1], ev('交', hint='影片'), reply=('flow', 'a')).kind == 'conflict'
               and d(flows[:1], ev('就抓好了', ('明天下午三點',)), reply=('flow', 'a')).kind == 'target'
               and d(flows, ev('海報交', hint='海報'), reply=('flow', 'a')).kind == 'target'
               and d(flows[:1], ev('不是小華是小明', ('小華', '小明')), reply=('flow', 'a')).kind == 'target'
               and fp.control('<@9> 先暫停任務。', '9') == 'pause' and fp.control('你是誰', '9') is None
               # transitions: reads/others never change paused vs active; controls/switch/reply/task do
               and [fp.transition(p, k) for p in (True, False) for k in ('read', 'other')] == [True, True, False, False]
               and fp.transition(False, 'switch') and not fp.transition(True, 'reply') and not fp.transition(True, 'control_resume')
               and fp.classify(read=True, switch=True) == 'read' and fp.classify(task=True, read=True) == 'task'
               and fp.classify(switch=True) == 'switch' and fp.classify(control='pause', reply=True) == 'control_pause',
               fp.residual(said))


def dm_pause_is_carried_across_read_only_turns():
    """DM adapter on the common core: select (unique/ambiguous), then transition (paused persists over any number of reads)."""
    found = [{'pending_id': 'p', 'pending_version': 1, 'reply_to_message_id': '900', 'sent_at': '2026-12-10T00:00:00.000Z',
              'expires_at': '2999-01-01T00:00:00.000Z'}]
    request = {'guild_id': '1', 'member_id': '2', 'dm_channel_id': '3', 'event_key': 'message:5', 'question': '2小時',
               'reply_to_message_id': None, 'source_channel_id': None}
    store = SimpleNamespace(now=lambda: '2026-12-10T00:10:00.000Z')

    def focus(previous, cands=found, waiting=False, restricted=False):
        with mock.patch.object(turns, '_prior_turn', return_value=previous), \
                mock.patch.object(turns, '_settings_candidates', return_value=(cands, waiting, restricted)), \
                mock.patch.object(turns, '_delivered_backend_answer', return_value=False):
            return turns.resolve_focus(store, None, request)['state']

    def chain(questions):                   # (question, topic, read) turns -> paused flag carried by each completed turn
        paused = False
        for question, topic, read in questions:
            kind = turns.event_kind({'question': question}, topic, read=read)
            paused = fp.transition(paused, kind)
        return paused, {'completed_at': '2026-12-10T00:05:00.000Z', 'paused': paused, 'topic': topic}
    kinds = [turns.event_kind({'question': q}, t, read=r) for q, t, r in
             (('暫停設定', 'general', False), ('組長是誰？', 'team_identity', True), ('你好', 'general', False), ('2小時', 'settings', False))]
    p1, prev1 = chain([('暫停設定', 'general', False), ('組長是誰？', 'team_identity', True), ('組長是誰', 'team_identity', True)])
    p2, prev2 = chain([('你好', 'general', False), ('組長是誰', 'team_identity', True)])
    p3, prev3 = chain([('2小時', 'settings', False), ('組長是誰', 'team_identity', True)])
    return why(kinds == ['control_pause', 'read', 'switch', 'task'] and p1 and p2 and not p3
               and focus(prev1) == 'paused' and focus(prev2) == 'paused'          # explicit pause / greeting survive any reads
               and focus(prev3) == 'active'                                       # identity interjection inside an active draft
               and focus({**prev1, 'paused': False}) == 'active'
               and focus(prev3, cands=found * 2) == 'selection_required'          # the shared select: two live drafts
               and focus(prev3, waiting=True) == 'selection_required' and focus(prev3, cands=[], waiting=True) == 'awaiting_delivery'
               and focus(prev3, restricted=True) == 'selection_required', kinds, p1, p2, p3)


SCENARIOS = (
    ('third_task_and_queries_pause_nothing_then_title_fills_only_the_named', third_task_and_queries_pause_nothing_then_title_fills_only_the_named),
    ('hidden_or_truncated_titles_are_never_guessed', hidden_or_truncated_titles_are_never_guessed),
    ('edited_first_root_never_retargets_to_the_remaining_draft', edited_first_root_never_retargets_to_the_remaining_draft),
    ('second_matching_title_or_wrong_model_ref_is_refused', second_matching_title_or_wrong_model_ref_is_refused),
    ('explicit_reply_wins_pause_suppresses_implicit_answers', explicit_reply_wins_and_pause_suppresses_implicit_answers_until_reply_or_resume),
    ('verified_resume_restores_one_focus', verified_resume_restores_one_focus),
    ('another_user_cannot_reach_or_learn_the_leaders_drafts', another_user_cannot_reach_or_learn_the_leaders_drafts),
    ('write_transaction_rechecks_implicit_selection', write_transaction_rechecks_implicit_selection),
    ('reply_naming_another_draft_never_fills_creates_or_cancels', reply_naming_another_draft_never_fills_creates_or_cancels),
    ('model_title_naming_no_live_draft_blocks_reply_and_implicit', model_title_naming_no_live_draft_blocks_reply_and_implicit),
    ('whole_title_inside_a_longer_title_is_a_tie', whole_title_inside_a_longer_title_is_a_tie),
    ('greeting_pauses_semantic_slots_but_queries_never_do', greeting_pauses_semantic_slots_but_queries_never_do),
    ('unbound_wording_never_updates_a_draft_without_title_evidence', unbound_wording_never_updates_a_draft_without_title_evidence),
    ('native_read_outcome_never_switches_but_a_plain_greeting_does', native_read_outcome_never_switches_but_a_plain_greeting_does),
)


async def walkthrough(root):
    checks = []

    def record(name, outcome, error=None):
        ok, facts = outcome if isinstance(outcome, tuple) else (bool(outcome), [])
        checks.append({'name': name, 'passed': ok, **({'facts': facts} if not ok else {}), **({'error': error} if error else {})})
    record('policy_core_is_pure_and_strict', policy_core_is_pure_and_strict())
    record('dm_pause_is_carried_across_read_only_turns', dm_pause_is_carried_across_read_only_turns())
    try:
        record('dm_native_read_preserves_active_and_paused_focus', await asyncio.to_thread(dm_native_read_preserves_active_and_paused_focus))
    except Exception as exc:
        record('dm_native_read_preserves_active_and_paused_focus', (False, []), f'{type(exc).__name__}: {str(exc)[:200]}')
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
