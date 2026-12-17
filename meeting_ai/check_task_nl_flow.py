"""Offline walkthrough of P38-B natural-language task flows.

    python -m meeting_ai.check_task_nl_flow

Runs the PRODUCTION channel task runtime (meeting_ai.task_runtime + task_nl_runtime) with the
REAL installed TOOL04/TOOL05 modules (meeting_ai/task_tools) on temporary databases. Discord REST,
source ACL and the OpenAI candidate parser are FAKES (a fixed table of candidate answers); there
is no network, no API key, no real DB. "ACK" is a SIMULATED outbox receipt (claim -> start ->
finish with a synthetic message ID), not a real Discord send. The "model" step always calls the
offered task tool with empty arguments. Exit code 0 only if every named check passes.
"""
import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError
from team_storage.task_intent import Candidate
from .check_task_foundation import BOT, MEMBER, Walk
from .check_task_resolution_runtime import CHANNEL, GUILD, LEADER
from .task_runtime import bind_preview, build_channel_task_runtime, settle_pause, task_registry
from .tools import invoke_tool

OWNER = '32'                                  # display name 小華 (unique); 小明 matches 31 and 33
DUE_ROOT_DAY = '2026-12-10T07:00:00.000Z'     # 明天下午三點 said on 12/09 (Asia/Taipei)
DUE_NEXT_DAY = '2026-12-11T07:00:00.000Z'     # 明天下午三點 said on 12/10 (Asia/Taipei)

# Fake NLP: message body -> structured candidate (what a model MIGHT return; never authority).
NLP = {
    '將登入頁任務指派給小華': Candidate('assign', '登入頁任務', '小華'),
    '把登入頁交給小華，期限明天下午三點': Candidate('assign', '登入頁', '小華', '明天下午三點'),
    '建議把登入頁交給小華，期限明天下午三點': Candidate('assign', '登入頁', '小華', '明天下午三點'),
    '把報告交給小明，期限明天下午三點': Candidate('assign', '報告', '小明', '明天下午三點'),
    '把文件交給小華': Candidate('assign', '文件', '小華'),
    '把報告交給小明': Candidate('assign', '報告', '小明'),
    '把設計稿交給小華': Candidate('assign', '設計稿', '小華'),
    '將這個提案指派給小華': Candidate('assign', '這個提案', '小華'),
}


class Bot:
    def __init__(self, root, *, parser=True):
        self.w = Walk(Path(root), {})
        self.store = self.w.world.store
        self.reg = task_registry()                       # REAL installed modules
        self.present = {LEADER, OWNER, '31', '33'}
        self.parser = parser

    async def extract(self, raw):
        self.extract_calls = getattr(self, 'extract_calls', 0) + 1
        if not self.parser:
            return None                                  # e.g. no API key configured
        body = raw.split('>', 1)[1].strip() if raw.startswith('<@') else raw
        table = getattr(self, 'table', NLP)
        return table.get(body, Candidate('non_task')), {'model_id': 'fake-offline', 'parser_version': 'fixture'}

    async def fetch_member(self, user_id):
        return SimpleNamespace(user_id=user_id, is_bot=False, membership_state='active') if user_id in self.present else None

    @staticmethod
    async def owner_check(owner, sources):
        return SourceAccessResult('allow', None, sources)

    async def say(self, author, text, *, reply_to=None, channel=CHANNEL):
        mid = self.w.post(author, text, channel)
        req = {'guild_id': GUILD, 'channel_id': channel, 'member_id': author, 'event_key': 'message:' + mid,
               'message_id': mid, 'bot_user_id': BOT, 'question': text, 'transport': 'reply', 'private': False}
        if reply_to:
            req['reply_to_message_id'] = reply_to
        return await self.rerun(req)

    async def rerun(self, req, *, call_tool=True):
        """Process an ingress event (also: the SAME event again, as after a crash/restart)."""
        author, mid = req['member_id'], req['message_id']
        rt = await build_channel_task_runtime(self.store, self.w.context(author, mid, req['channel_id']), req, registry=self.reg[0],
                                              installed=self.reg[1], owner_checker=self.owner_check,
                                              fetch_member=self.fetch_member, extract=self.extract)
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

    async def turn(self, author, text, **kw):
        rt, req = await self.say(author, text, **kw)
        return rt, (self.deliver(rt, req) if rt.status_text else None)

    def tasks(self):
        return self.w.rows('SELECT * FROM tasks ORDER BY assigned_at')

    def sql(self, statement, *args):
        with self.store.connection(write=True) as c:
            c.execute(statement, args)


async def main_path(b):
    rt, q = await b.turn(LEADER, '將登入頁任務指派給小華')
    asked = rt.status_text.startswith('已收到組長指派「登入頁」') and '期限' in rt.status_text and not b.tasks()
    rt, _ = await b.turn(LEADER, '明天下午三點')                    # no Discord reply needed: unique ACKed focus
    t = b.tasks()
    return asked and len(t) == 1 and (t[0]['title'], t[0]['owner_user_id'], t[0]['due_at']) == ('登入頁', OWNER, DUE_ROOT_DAY) \
        and rt.status_text.startswith('已依組長明確指令保存正式任務「登入頁」')


async def single_turn(b):
    rt, _ = await b.turn(LEADER, '把登入頁交給小華，期限明天下午三點')
    return len(b.tasks()) == 1 and '保存正式任務' in rt.status_text


async def member_suggestion(b):
    rt1, _ = await b.turn(MEMBER, '把登入頁交給小華，期限明天下午三點')
    rt2, _ = await b.turn(LEADER, '建議把登入頁交給小華，期限明天下午三點')
    rows = b.w.rows('SELECT proposed_owner_user_id, proposed_due_at FROM task_proposals')
    return (not b.tasks() and len(rows) == 2 and all(r['proposed_owner_user_id'] == OWNER and r['proposed_due_at'] for r in rows)
            and rt1.status_text.startswith('【待確認任務提案'))


async def ambiguous_name(b):
    rt, q = await b.turn(LEADER, '把報告交給小明，期限明天下午三點')
    asks_mention = '@主責成員' in rt.status_text
    rt2, _ = await b.say(LEADER, '小華')                             # bare name without reply: not accepted
    rt3, _ = await b.turn(LEADER, '<@31>', reply_to=q)
    t = b.tasks()
    return asks_mention and '回覆' in rt2.status_text and len(t) == 1 and t[0]['owner_user_id'] == '31'


async def cross_day(b):
    rt, q = await b.turn(LEADER, '把報告交給小明，期限明天下午三點')   # deadline pinned to THIS message
    b.w.world.clock.advance(hours=10)
    await b.turn(LEADER, '<@32>', reply_to=q)
    rt, q = await b.turn(LEADER, '把文件交給小華')
    await b.turn(LEADER, '明天下午三點', reply_to=q)                 # pinned to the ANSWER message
    return [t['due_at'] for t in b.tasks()] == [DUE_ROOT_DAY, DUE_NEXT_DAY]


async def correction_pause_resume_cancel(b):
    rt, q = await b.turn(LEADER, '把報告交給小明，期限明天下午三點')
    await b.turn(LEADER, '不是小明，是小華', reply_to=q)
    corrected = [t['owner_user_id'] for t in b.tasks()] == [OWNER]
    rt, q = await b.turn(LEADER, '把文件交給小華')
    await b.say(LEADER, '你好')                                     # topic switch pauses short-answer focus
    paused, _ = await b.say(LEADER, '明天下午三點')
    still_one = len(b.tasks()) == 1 and '暫停' in (paused.status_text or '')   # fixed text, nothing filled
    rt, q2 = await b.turn(LEADER, '回到任務')
    await b.turn(LEADER, '明天下午三點')
    resumed = len(b.tasks()) == 2 and rt.question is not None
    rt, q3 = await b.turn(LEADER, '把設計稿交給小華')
    cancel, _ = await b.say(LEADER, '先不要指派了')
    await b.say(LEADER, '明天下午三點')
    return corrected and still_one and resumed and '取消' in cancel.status_text and len(b.tasks()) == 2


async def ambiguity(b):
    await b.turn(LEADER, '把文件交給小華')
    await b.turn(LEADER, '把設計稿交給小華')
    rt, _ = await b.say(LEADER, '明天下午三點')
    two_flows = '多個' in rt.status_text and not b.tasks()
    with TemporaryDirectory() as other:
        c = Bot(other)
        await c.turn(LEADER, '提案：簡報')                            # leader's own ACKed proposal preview
        await c.turn(LEADER, '把文件交給小華')
        rt, _ = await c.say(LEADER, '明天下午三點')
        flow_and_proposal = '多個' in rt.status_text and not c.tasks()
    return two_flows and flow_and_proposal


async def stale_questions(b):
    rt, _ = await b.say(LEADER, '把文件交給小華')
    b.deliver(rt, _, ack=False)                                    # question stored but never ACKed
    r1, _ = await b.say(LEADER, '明天下午三點')
    rt, q = await b.turn(LEADER, '把設計稿交給小華')
    artifact = b.w.rows('SELECT artifact_id FROM deliveries WHERE provider_message_id=?', q)[0]['artifact_id']
    b.sql('UPDATE artifacts SET invalidated_at=? WHERE id=?', b.store.now(), artifact)
    r2, _ = await b.say(LEADER, '明天下午三點', reply_to=q)
    return not b.tasks() and r1.status_text is None and '失效' in r2.status_text


async def proposal_promotion(b):
    rt, preview = await b.turn(MEMBER, '提案：登入頁；主責：<@32>；期限：明天下午三點')
    pid = rt.outcome['proposal_id']
    rt, q = await b.turn(LEADER, '將這個提案指派給小華', reply_to=preview)
    asks_deadline = '期限' in rt.status_text                       # proposed due is NOT silently adopted
    await b.turn(LEADER, '後天下午三點', reply_to=q)
    t = b.tasks()
    state = b.w.rows('SELECT state FROM task_proposals WHERE id=?', pid)[0]['state']
    return asks_deadline and len(t) == 1 and t[0]['proposal_id'] == pid and state == 'assigned'


async def existing_task(b):
    await b.turn(LEADER, '把登入頁交給小華，期限明天下午三點')
    rt, _ = await b.turn(LEADER, '把登入頁交給小華，期限明天下午三點')
    return len(b.tasks()) == 1 and '不支援改派' in rt.status_text


async def refusals(b):
    rt, q = await b.turn(LEADER, '把文件交給小華')
    b.sql('UPDATE messages SET content=?, edited_at=? WHERE message_id=?', f'<@{BOT}> 把文件交給小明', b.store.now(), int(rt.mid))
    edited, _ = await b.say(LEADER, '明天下午三點', reply_to=q)
    rt, q = await b.turn(LEADER, '把設計稿交給小華')
    b.present.discard(OWNER)                                      # owner no longer a Discord human member
    absent, _ = await b.say(LEADER, '明天下午三點', reply_to=q)
    b.present.add(OWNER)
    rt, q = await b.turn(LEADER, '將登入頁任務指派給小華')
    b.sql("UPDATE teams SET leader_user_id='31' WHERE id=?", b.w.world.team)
    demoted, _ = await b.say(LEADER, '明天下午三點', reply_to=q)
    return (not b.tasks() and '沒有建立' in edited.status_text and '沒有建立正式任務' in absent.status_text
            and (demoted.status_text is None or '沒有' in demoted.status_text))


async def no_parser(b):
    b.parser = False
    rt, _ = await b.say(LEADER, '把登入頁交給小華，期限明天下午三點')
    plain, _ = await b.say(LEADER, '今天討論了什麼？')
    return not b.tasks() and '無法可靠解析' in rt.status_text and plain.status_text is None


async def same_event_retry(b):
    rt, q = await b.turn(LEADER, '把報告交給小明')                    # owner + deadline missing
    rt, req = await b.say(LEADER, '<@32>', reply_to=q)                # answer recorded, reply "lost"
    again, _ = await b.rerun(req)                                     # same event after restart
    reasked = '還缺少期限' in again.status_text
    b.deliver(again, req)
    rt, req = await b.say(LEADER, '明天下午三點')
    again, _ = await b.rerun(req)
    return reasked and len(b.tasks()) == 1 and again.status_text.startswith('已依組長明確指令保存正式任務「報告」')


async def ordinary_question_stays_qa(b):
    b.parser = False
    rt, _ = await b.say(LEADER, '誰負責登入頁？')
    return rt.status_text is None and getattr(b, 'extract_calls', 0) == 0


async def tampered_routing_fails_closed(b):
    await b.turn(LEADER, '將登入頁任務指派給小華')
    await b.turn(LEADER, '把文件交給小華')                            # two pending in this channel
    b.sql("""UPDATE operation_requests SET result_json=json_set(result_json,'$.channel_id','999')
             WHERE id=(SELECT id FROM operation_requests WHERE tool_name='task_nl_question_v1' ORDER BY created_at LIMIT 1)""")
    rt, _ = await b.say(LEADER, '明天下午三點')                       # must not treat the other one as unique
    plain, _ = await b.say(LEADER, '今天大家討論了什麼')
    return not b.tasks() and '沒有' in (rt.status_text or '') and plain.status_text is None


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
    ('no_parser_fixed_text_and_plain_qa', no_parser),
    ('same_event_retry_reasks_or_replays_success', same_event_retry),
    ('ordinary_question_stays_qa_without_parser_call', ordinary_question_stays_qa),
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
    report = {'offline': True, 'network': False, 'nlp': 'fake candidate table, not OpenAI',
              'ack': 'simulated outbox receipt, not real Discord',
              'production_task_tools_installed': sorted(task_registry()[1]), 'checks': checks,
              'all_passed': all(c['passed'] for c in checks)}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['all_passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
