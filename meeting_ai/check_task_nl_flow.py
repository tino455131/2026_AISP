"""Offline walkthrough of the P50 natural-language task state transitions.

    python -B -m meeting_ai.check_task_nl_flow

Runs the PRODUCTION channel task runtime (meeting_ai.task_runtime + task_nl_runtime + task_semantic) with the REAL
installed TOOL04/TOOL05 modules (meeting_ai/task_tools) on temporary databases. P50: the MODEL owns every language
decision, so the only fake here is the model itself: a scripted table "message body -> (Candidate, frame)" that is
handed to ``build_channel_task_runtime(routed=...)`` exactly like the native assign_task / create_task_proposal call is (an
UNTRUSTED candidate plus its frame, plus the draft refs the model was SHOWN; a body with no entry = the model made no
task call). The backend still decides identity, provenance, authorization, versions, freshness and idempotency, and no
check here depends on any wording. Discord REST and source ACL are fakes, "ACK" is a SIMULATED outbox receipt (claim ->
start -> finish with a synthetic message ID), not a real Discord send. No network, no API key, no real DB. After the
runtime, the "model" calls the offered task tool with empty arguments. Exit code 0 only if every named check passes.
"""
import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError
from team_storage.task_intent import Candidate
from .check_task_foundation import BOT, MEMBER, Walk
from .check_task_resolution_runtime import CHANNEL, GUILD, LEADER
from .native_stub import task_operation
from .task_nl_runtime import T
from .task_runtime import bind_preview, build_channel_task_runtime, settle_pause, task_registry
from .task_semantic import lane_context
from .tools import invoke_tool

OWNER = '32'                                  # display name 小華 (unique); 小明 matches 31 and 33
DUE_ROOT_DAY = '2026-12-10T07:00:00.000Z'     # 15:00 on 12/10 Asia/Taipei (said on 12/09)
DUE_NEXT_DAY = '2026-12-11T07:00:00.000Z'     # 15:00 on 12/11 Asia/Taipei (said on 12/10)
H_TOMORROW = '2026-12-10 15:00'               # the model's normalized local deadline for 明天下午三點 said on 12/09
H_NEXT = '2026-12-11 15:00'


def model(intent='assign', title=None, owner=None, deadline=None, *, stance='directive', conf='clear', hint=None,
          deferred=False, relates=None, followup='none', single=False):
    """Scripted MODEL BEHAVIOUR for one message: (Candidate, frame) as the native assign_task / create_task_proposal call would
    carry it. The legacy ``intent`` stays the scripting vocabulary; ``task_operation`` maps it to the operation the tool NAME
    selects (assign / propose; a clear ``clarify`` answer completing the leader's draft is an assign_task call)."""
    return (Candidate(task_operation(intent, followup), title, owner, deadline),
            {'stance': stance, 'confidence': conf, 'deadline_local': hint, 'deadline_deferred': deferred,
             'relates_to': relates, 'followup': followup, 'single_action': single})


class Bot:
    def __init__(self, root, *, calls_task=True):
        self.w = Walk(Path(root), {})
        self.store = self.w.world.store
        self.reg = task_registry()                       # REAL installed modules
        self.present = {LEADER, OWNER, '31', '33'}
        self.calls_task = calls_task                     # False: the model never makes a native task call
        self.script, self.routed_calls = {}, 0

    def route(self, context, req):
        """What the model's native task call would hand to the runtime for this message (None = no call made)."""
        entry = self.script.get(req['question'])
        if entry is None or not self.calls_task:
            return None
        self.routed_calls += 1
        candidate, frame = entry
        _, shown = lane_context(self.store, context.execution, req)      # exactly the drafts the model was shown
        return candidate, ({'frame': frame, 'pending': shown} if frame is not None else {})

    async def fetch_member(self, user_id):
        return SimpleNamespace(user_id=user_id, is_bot=False, membership_state='active') if user_id in self.present else None

    @staticmethod
    async def owner_check(owner, sources):
        return SourceAccessResult('allow', None, sources)

    async def say(self, author, text, scripted=None, *, reply_to=None, channel=CHANNEL, question=None):
        if scripted is not None:
            self.script[text if question is None else question] = scripted
        mid = self.w.post(author, text, channel)
        req = {'guild_id': GUILD, 'channel_id': channel, 'member_id': author, 'event_key': 'message:' + mid,
               'message_id': mid, 'bot_user_id': BOT, 'question': text if question is None else question,
               'transport': 'reply', 'private': False}
        if reply_to:
            req['reply_to_message_id'] = reply_to
        return await self.rerun(req)

    async def rerun(self, req, *, call_tool=True):
        """Process an ingress event (also: the SAME event again, as after a crash/restart)."""
        author, mid = req['member_id'], req['message_id']
        context = self.w.context(author, mid, req['channel_id'])
        rt = await build_channel_task_runtime(self.store, context, req, registry=self.reg[0], installed=self.reg[1],
                                              owner_checker=self.owner_check, fetch_member=self.fetch_member,
                                              routed=self.route(context, req))
        if rt.pause_pending:                       # the production chain (ask_channel) confirms a candidate switch after the run
            await settle_pause(self.store, rt, req)
        tool = rt.requester_hint.get('task_command', {}).get('tool')
        rt.tool_error = None
        if tool and call_tool:
            try:
                await invoke_tool(tool, '{}', rt.context)   # the "model" calls the offered tool, empty args
            except StorageError as exc:                    # production QA mapper reports a failure instead
                rt.tool_error = exc.error_code
        rt.mid = mid
        return rt, req

    def deliver(self, rt, req, *, ack=True):
        """prepare_reply(fixed text) -> bind question/preview -> SIMULATED ACK. Returns provider id."""
        out = self.store.prepare_reply(req, rt.status_text, provenance=rt.context.provenance.snapshot())
        bind_preview(self.store, rt, req, out)
        if not ack:
            return None
        claim = self.store.claim_delivery(out['delivery_id'])
        provider = self.w.world.snowflake()
        self.store.start_delivery_attempt(claim['id'], claim['lease_token'])
        self.store.finish_delivery(claim['id'], claim['lease_token'], message_id=provider)
        return provider

    async def turn(self, author, text, scripted=None, **kw):
        rt, req = await self.say(author, text, scripted, **kw)
        return rt, (self.deliver(rt, req) if rt.status_text else None)

    def tasks(self):
        return self.w.rows('SELECT * FROM tasks ORDER BY assigned_at')

    def flows(self):
        return self.w.rows("SELECT COUNT(*) AS n FROM operation_requests WHERE tool_name='task_nl_flow_v1'")[0]['n']

    def sql(self, statement, *args):
        with self.store.connection(write=True) as c:
            c.execute(statement, args)


@asynccontextmanager
async def other():
    """A second, independent bot/database (isolates sub-scenarios of one named check)."""
    with TemporaryDirectory() as root:
        yield Bot(root)


def snapshot(b):
    """Everything a task step could mutate: the operation ledger (flows, questions, plans), tasks and proposals."""
    return [[dict(r) for r in b.w.rows(sql)] for sql in (
        'SELECT * FROM operation_requests ORDER BY id', 'SELECT * FROM tasks ORDER BY id', 'SELECT * FROM task_proposals ORDER BY id')]


def inert(b, rt, before):
    """No status, no tool offered or called, no question/preview bound and NOTHING mutated (a silent no-op)."""
    return (rt.status_text is None and rt.requester_hint == {} and rt.tool_error is None and rt.question is None
            and rt.preview is None and snapshot(b) == before)


def saved(rt, title):
    """The ONE receipt of a persisted task: actual title / bold owner mention / deadline."""
    return (rt.status_text or '').startswith(f'✅ **已建立正式任務**\n\n工作：{title}\n主責：**<@') and '期限：' in rt.status_text


async def main_path(b):
    rt, q = await b.turn(LEADER, '將登入頁任務指派給小華', model('assign', '登入頁', '小華', single=True))
    asked = '期限' in rt.status_text and '工作：登入頁' in rt.status_text and not b.tasks()
    # No Reply: a slot answer only refreshes the draft's preview; a task needs the leader's exact check-mark Reply.
    rt, p = await b.turn(LEADER, '明天下午三點', model('clarify', None, None, '明天下午三點', hint=H_TOMORROW,
                                                     relates='f1', followup='answer'))
    previewed = '✅' in rt.status_text and not b.tasks()
    rt, _ = await b.turn(LEADER, '✅', reply_to=p)
    t = b.tasks()
    return asked and previewed and len(t) == 1 and (t[0]['title'], t[0]['owner_user_id'], t[0]['due_at']) == ('登入頁', OWNER, DUE_ROOT_DAY) \
        and saved(rt, '登入頁')


async def single_turn(b):
    text = '把登入頁交給小華，期限明天下午三點'
    rt, req = await b.say(LEADER, text, model('assign', '登入頁', '小華', '明天下午三點', hint=H_TOMORROW, single=True))
    t = b.tasks()                                                   # clear leader directive: written at once, no ✅ needed
    first = len(t) == 1 and (t[0]['title'], t[0]['owner_user_id'], t[0]['due_at']) == ('登入頁', OWNER, DUE_ROOT_DAY) \
        and saved(rt, '登入頁') and OWNER in rt.status_text
    again, _ = await b.rerun(req)                                   # same event after a restart: sealed replay, no 2nd task
    weak = '把註冊頁交給小華，期限明天下午四點'                       # the model did NOT vouch for a single action: draft only
    rt2, _ = await b.say(LEADER, weak, model('assign', '註冊頁', '小華', '明天下午四點', hint='2026-12-10 16:00', single=False))
    return first and saved(again, '登入頁') and len(b.tasks()) == 1 and '✅' in rt2.status_text


async def member_suggestion(b):
    text = '把登入頁交給小華，期限明天下午三點'
    rt1, _ = await b.turn(MEMBER, text, model('assign', '登入頁', '小華', '明天下午三點', hint=H_TOMORROW, single=True))
    hedged = '建議把登入頁交給小華，期限明天下午三點'
    rt2, p2 = await b.turn(LEADER, hedged, model('propose', '登入頁', '小華', '明天下午三點', hint=H_TOMORROW,
                                                 stance='suggestion', conf='uncertain'))
    rows = b.w.rows('SELECT proposed_owner_user_id, proposed_due_at FROM task_proposals')
    forged, _ = await b.say(MEMBER, '✅', reply_to=p2)               # a member can never confirm the leader's draft
    return (not b.tasks() and len(rows) == 1 and rows[0]['proposed_owner_user_id'] == OWNER and rows[0]['proposed_due_at']
            and rt1.status_text.startswith('【待確認任務提案') and '我不確定' in rt2.status_text and not b.tasks()
            and (forged.status_text is None or '工作：' not in forged.status_text))


async def ambiguous_name(b):
    rt, q = await b.turn(LEADER, '把報告交給小明，期限明天下午三點', model('assign', '報告', '小明', '明天下午三點', hint=H_TOMORROW, single=True))
    asks_owner = '主責' in rt.status_text and not b.tasks()
    await b.turn(LEADER, '<@31>', model('clarify', None, '<@31>', None, relates='f1', followup='answer'), reply_to=q)
    t = b.tasks()
    first = len(t) == 1 and t[0]['owner_user_id'] == '31' and t[0]['due_at'] == DUE_ROOT_DAY
    rt, q2 = await b.turn(LEADER, '把文件交給小明', model('assign', '文件', '小明', single=True))
    bare, _ = await b.say(LEADER, '小華', model('clarify', None, '小華', None, relates='f1', followup='answer'))   # no Reply
    return asks_owner and first and len(b.tasks()) == 1          # a bare name without Reply never completes a task


async def cross_day(b):
    rt, q = await b.turn(LEADER, '把報告交給小明，期限明天下午三點', model('assign', '報告', '小明', '明天下午三點', hint=H_TOMORROW, single=True))
    b.w.world.clock.advance(hours=10)                               # deadline pinned to THIS message's own event time
    rt, p = await b.turn(LEADER, '<@32>', model('clarify', None, '<@32>', None, relates='f1', followup='answer'), reply_to=q)
    late = '✅' in rt.status_text and not b.tasks()                  # hours later: only a preview, never a silent write
    await b.turn(LEADER, '✅', reply_to=p)
    rt, q = await b.turn(LEADER, '把文件交給小華', model('assign', '文件', '小華', single=True))
    await b.turn(LEADER, '明天下午三點', model('clarify', None, None, '明天下午三點', hint=H_NEXT, relates='f1', followup='answer'),
                 reply_to=q)                                        # pinned to the ANSWER message
    return late and [t['due_at'] for t in b.tasks()] == [DUE_ROOT_DAY, DUE_NEXT_DAY]


async def correction_pause_resume_cancel(b):
    rt, q = await b.turn(LEADER, '把報告交給小明，期限明天下午三點', model('assign', '報告', '小明', '明天下午三點', hint=H_TOMORROW, single=True))
    rt, p = await b.turn(LEADER, '不是小明，是小華', model('clarify', None, '小華', None, relates='f1', followup='correction'), reply_to=q)
    not_silent = not b.tasks() and '✅' in rt.status_text           # a correction is never a silent write
    await b.turn(LEADER, '✅', reply_to=p)
    corrected = not_silent and [t['owner_user_id'] for t in b.tasks()] == [OWNER]
    rt, q = await b.turn(LEADER, '把文件交給小華', model('assign', '文件', '小華', single=True))
    pause, _ = await b.say(LEADER, '先等一下', model('clarify', followup='pause'))
    before = snapshot(b)                                           # (the pause barrier is already recorded)
    paused, _ = await b.say(LEADER, '明天下午三點', model('clarify', None, None, '明天下午三點', hint=H_TOMORROW,
                                                         relates='f1', followup='answer'))
    still_one = len(b.tasks()) == 1 and pause.status_text == T['pause_set'] and inert(b, paused, before)
    rt, q2 = await b.turn(LEADER, '回到任務', model('clarify', followup='resume'))
    resumed_q = rt.question is not None and q2 is not None
    rt, p2 = await b.turn(LEADER, '明天下午三點', model('clarify', None, None, '明天下午三點', hint=H_TOMORROW, relates='f1', followup='answer'),
                          reply_to=q2)
    resumed_q = resumed_q and '✅' in rt.status_text and len(b.tasks()) == 1   # after a resume: preview only
    await b.turn(LEADER, '✅', reply_to=p2)
    resumed = resumed_q and len(b.tasks()) == 2
    rt, q3 = await b.turn(LEADER, '把設計稿交給小華', model('assign', '設計稿', '小華', single=True))
    cancel, _ = await b.say(LEADER, '先不要指派了', model('cancel', relates='f1', followup='cancel'))
    after, _ = await b.say(LEADER, '明天下午三點', model('clarify', None, None, '明天下午三點', hint=H_TOMORROW,
                                                         relates='f1', followup='answer'))
    return corrected and still_one and resumed and cancel.status_text == T['cancelled'] and len(b.tasks()) == 2 \
        and after.status_text is None


async def ambiguity(b):
    await b.turn(LEADER, '把文件交給小華', model('assign', '文件', '小華', single=True))
    await b.turn(LEADER, '把設計稿交給小華', model('assign', '設計稿', '小華', single=True))
    ans = lambda ref: model('clarify', None, None, '明天下午三點', hint=H_TOMORROW, relates=ref, followup='answer')
    guessed, _ = await b.say(LEADER, '明天下午三點', ans('f1'))      # two waiting drafts, no Reply: never a guessed draft
    unnamed, _ = await b.say(LEADER, '明天下午三點', ans(None))
    two_flows = guessed.status_text == T['sem_pick'] and unnamed.status_text == T['sem_pick'] and not b.tasks()
    async with other() as c:                                       # a member's proposal is not a draft to be filled
        await c.turn(MEMBER, '簡報由小華負責', model('propose', '簡報', '小華', stance='suggestion'))
        before = c.w.rows('SELECT id, version, proposed_due_at FROM task_proposals')
        await c.turn(LEADER, '把文件交給小華', model('assign', '文件', '小華', single=True))
        await c.say(LEADER, '明天下午三點', ans('f1'))
        proposal_kept = before and c.w.rows('SELECT id, version, proposed_due_at FROM task_proposals') == before and not c.tasks()
    return two_flows and bool(proposal_kept)


async def stale_questions(b):
    rt, req = await b.say(LEADER, '把文件交給小華', model('assign', '文件', '小華', single=True))
    b.deliver(rt, req, ack=False)                                  # question stored but never ACKed
    r1, _ = await b.say(LEADER, '明天下午三點', model('clarify', None, None, '明天下午三點', hint=H_TOMORROW, relates='f1', followup='answer'))
    rt, q = await b.turn(LEADER, '把設計稿交給小華', model('assign', '設計稿', '小華', single=True))
    artifact = b.w.rows('SELECT artifact_id FROM deliveries WHERE provider_message_id=?', q)[0]['artifact_id']
    b.sql('UPDATE artifacts SET invalidated_at=? WHERE id=?', b.store.now(), artifact)
    r2, _ = await b.say(LEADER, '明天下午三點', model('clarify', None, None, '明天下午三點', hint=H_TOMORROW, relates='f1', followup='answer'),
                        reply_to=q)
    r3, _ = await b.say(LEADER, '✅', reply_to=q)                   # the check mark on an invalidated question
    return (not b.tasks() and '工作：' not in (r1.status_text or '') and '工作：' not in (r2.status_text or '')
            and r3.status_text == T['sem_stale'])


async def proposal_promotion(b):
    rt, preview = await b.turn(MEMBER, '提案：登入頁；主責：<@32>；期限：明天下午三點',
                               model('propose', '登入頁', '<@32>', '明天下午三點', hint=H_TOMORROW, stance='suggestion'))
    pid = rt.outcome['proposal_id']
    rt, q = await b.turn(LEADER, '將這個提案指派給小華', model('assign', None, '小華', single=True), reply_to=preview)
    asks_deadline = '期限' in rt.status_text and not b.tasks()      # proposed due is NOT silently adopted
    await b.turn(LEADER, '後天下午三點', model('clarify', None, None, '後天下午三點', hint=H_NEXT, relates='f1', followup='answer'),
                 reply_to=q)
    t = b.tasks()
    state = b.w.rows('SELECT state FROM task_proposals WHERE id=?', pid)[0]['state']
    return asks_deadline and len(t) == 1 and t[0]['proposal_id'] == pid and state == 'assigned' and t[0]['due_at'] == DUE_NEXT_DAY


async def existing_task(b):
    text = '把登入頁交給小華，期限明天下午三點'
    script = model('assign', '登入頁', '小華', '明天下午三點', hint=H_TOMORROW, single=True)
    await b.turn(LEADER, text, script)
    rt, _ = await b.turn(LEADER, text, script)
    return len(b.tasks()) == 1 and rt.status_text == T['existing']


async def refusals(b):
    full = model('assign', '文件', '小華', '明天下午三點', hint=H_TOMORROW)           # a complete DRAFT (not auto-written)
    rt, p = await b.turn(LEADER, '把文件交給小華，期限明天下午三點', full)
    b.sql('UPDATE messages SET content=?, edited_at=? WHERE message_id=?', f'<@{BOT}> 把文件交給小明', b.store.now(), int(rt.mid))
    edited, _ = await b.say(LEADER, '✅', reply_to=p)
    ok = not b.tasks() and edited.status_text == T['sem_edited']
    async with other() as c:                                       # edited source, then a slot answer
        rt, q = await c.turn(LEADER, '把文件交給小華', model('assign', '文件', '小華', single=True))
        c.sql('UPDATE messages SET content=?, edited_at=? WHERE message_id=?', f'<@{BOT}> 把文件交給小明', c.store.now(), int(rt.mid))
        late, _ = await c.say(LEADER, '明天下午三點', model('clarify', None, None, '明天下午三點', hint=H_TOMORROW,
                                                           relates='f1', followup='answer'), reply_to=q)
        ok = ok and not c.tasks() and '工作：' not in (late.status_text or '')
    async with other() as c:                                       # edited after it was judged: nothing may act on the new text
        changed, _ = await c.say(LEADER, '把文件交給小華，期限明天下午三點', question='把文件交給小明，期限明天下午三點',
                                 scripted=model('assign', '文件', '小明', '明天下午三點', hint=H_TOMORROW, single=True))
        ok = ok and not c.tasks() and changed.status_text == T['sem_changed'] and c.flows() == 0
    async with other() as c:
        rt, q = await c.turn(LEADER, '把設計稿交給小華', model('assign', '設計稿', '小華', single=True))
        c.present.discard(OWNER)                                  # owner no longer a Discord human member
        absent, _ = await c.say(LEADER, '明天下午三點', model('clarify', None, None, '明天下午三點', hint=H_TOMORROW,
                                                             relates='f1', followup='answer'), reply_to=q)
        ok = ok and not c.tasks() and '沒有建立' in (absent.status_text or '')
    async with other() as c:
        rt, q = await c.turn(LEADER, '將登入頁任務指派給小華', model('assign', '登入頁', '小華', single=True))
        c.sql("UPDATE teams SET leader_user_id='31' WHERE id=?", c.w.world.team)
        demoted, _ = await c.say(LEADER, '明天下午三點', model('clarify', None, None, '明天下午三點', hint=H_TOMORROW,
                                                             relates='f1', followup='answer'), reply_to=q)
        ok = ok and not c.tasks() and (demoted.status_text is None or '沒有' in demoted.status_text)
    return ok


async def deadline_never_guessed(b):
    past = '把登入頁交給小華，期限昨天下午三點'
    r1, _ = await b.say(LEADER, past, model('assign', '登入頁', '小華', '昨天下午三點', hint='2026-12-08 15:00', single=True))
    loose = '把文件交給小華，期限明天'
    r2, _ = await b.say(LEADER, loose, model('assign', '文件', '小華', '明天', hint='明天', single=True))   # not the exact format
    free = '把設計稿交給小華，期限下週'
    r3, _ = await b.say(LEADER, free, model('assign', '設計稿', '小華', '下週', hint=None, single=True))  # no normalized value
    return not b.tasks() and all('期限' in (r.status_text or '') for r in (r1, r2, r3))


async def no_task_call(b):
    b.calls_task = False                                           # the model answered in plain text: no native task call
    b.script['把登入頁交給小華，期限明天下午三點'] = model('assign', '登入頁', '小華', '明天下午三點', hint=H_TOMORROW, single=True)
    rt, _ = await b.say(LEADER, '把登入頁交給小華，期限明天下午三點')
    plain, _ = await b.say(LEADER, '今天討論了什麼？')
    b.calls_task = True                                            # a call whose frame is missing/invalid acts on nothing
    broken, _ = await b.say(LEADER, '把文件交給小華，期限明天下午三點', (Candidate('assign', '文件', '小華', '明天下午三點'), None))
    return (not b.tasks() and rt.status_text is None and plain.status_text is None and broken.status_text is None
            and b.flows() == 0 and b.routed_calls == 1)


async def same_event_retry(b):
    rt, q = await b.turn(LEADER, '把報告交給小明', model('assign', '報告', '小明', single=True))          # owner + deadline missing
    rt, req = await b.say(LEADER, '<@32>', model('clarify', None, '<@32>', None, relates='f1', followup='answer'),
                          reply_to=q)                              # answer recorded, reply "lost"
    again, _ = await b.rerun(req)                                  # same event after restart
    reasked = '還缺' in again.status_text and '期限' in again.status_text and not b.tasks()
    q2 = b.deliver(again, req)
    rt, p = await b.turn(LEADER, '明天下午三點', model('clarify', None, None, '明天下午三點', hint=H_TOMORROW, relates='f1',
                                                      followup='answer'), reply_to=q2)
    previewed = '✅' in rt.status_text and not b.tasks()           # multistep completion: preview, then the check mark
    done, req = await b.say(LEADER, '✅', reply_to=p)
    first = saved(done, '報告') and len(b.tasks()) == 1
    again, _ = await b.rerun(req)                                  # the completed event again: sealed receipt, no 2nd task
    return (reasked and previewed and first and len(b.tasks()) == 1 and saved(again, '報告')
            and again.status_text == done.status_text and again.outcome == {'kind': 'fixed', 'key': 'saved'}
            and again.requester_hint == {})


async def ordinary_question_stays_qa(b):
    asks = '誰負責登入頁？'
    rt, _ = await b.say(LEADER, asks)                              # the model made no task call
    q, _ = await b.say(LEADER, '登入頁是不是該交給小華？',
                       model('propose', '登入頁', '小華', stance='question', conf='uncertain'))   # a call that says "question"
    return (rt.status_text is None and q.status_text is None and not b.tasks() and b.flows() == 0)


async def tampered_routing_fails_closed(b):
    ans = model('clarify', None, None, '明天下午三點', hint=H_TOMORROW, relates='f1', followup='answer')
    await b.turn(LEADER, '將登入頁任務指派給小華', model('assign', '登入頁', '小華', single=True))
    await b.turn(LEADER, '把文件交給小華', model('assign', '文件', '小華', single=True))     # two pending in this channel
    b.sql("""UPDATE operation_requests SET result_json=json_set(result_json,'$.channel_id','999')
             WHERE id=(SELECT id FROM operation_requests WHERE tool_name='task_nl_question_v1' ORDER BY created_at LIMIT 1)""")
    before = snapshot(b)
    rt, _ = await b.say(LEADER, '明天下午三點', ans)               # must not treat the other one as unique
    after_rt = snapshot(b)
    plain, _ = await b.say(LEADER, '今天大家討論了什麼')
    # fail closed: either a fixed refusal text or silence, but in BOTH cases no tool, no task and no ledger change
    # (the two new events themselves may only add their own bookkeeping-free rows: compare tasks/proposals/ledger)
    refused_or_silent = rt.status_text is None or '沒有' in rt.status_text
    return (not b.tasks() and refused_or_silent and rt.requester_hint == {} and rt.tool_error is None
            and (rt.status_text is not None or rt.question is None and rt.preview is None)
            and after_rt == before and inert(b, plain, after_rt))


CHECKS = [
    ('nl_question_ack_short_deadline_one_task', main_path),
    ('full_fields_single_turn_task', single_turn),
    ('member_or_hedged_suggestion_only_proposal', member_suggestion),
    ('plain_name_ambiguity_asks_mention', ambiguous_name),
    ('per_field_deadline_pinned_across_day', cross_day),
    ('correction_pause_resume_cancel', correction_pause_resume_cancel),
    ('two_flows_or_flow_plus_proposal_ambiguous', ambiguity),
    ('unsent_or_deleted_question_no_write', stale_questions),
    ('proposal_reply_promotes_atomically', proposal_promotion),
    ('existing_task_no_duplicate', existing_task),
    ('edit_absent_owner_demoted_leader_refused', refusals),
    ('model_deadline_only_never_guessed', deadline_never_guessed),
    ('no_task_call_or_bad_frame_writes_nothing', no_task_call),
    ('same_event_retry_reasks_or_replays_success', same_event_retry),
    ('ordinary_question_stays_qa_without_task_call', ordinary_question_stays_qa),
    ('tampered_question_routing_fails_closed', tampered_routing_fails_closed),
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
    report = {'offline': True, 'network': False, 'model': 'scripted (Candidate, frame) per message, not OpenAI',
              'ack': 'simulated outbox receipt, not real Discord',
              'production_task_tools_installed': sorted(task_registry()[1]), 'checks': checks,
              'all_passed': all(c['passed'] for c in checks)}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['all_passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
