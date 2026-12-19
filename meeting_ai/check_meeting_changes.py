"""Offline acceptance for P63 (a meeting's ``change_existing_review`` -> P53 stage + public preview + leader approval).

    ./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_meeting_changes

Same harness as ``check_meeting_summary`` (``MeetingRig`` = the real P27 end path, the real worker ``run_one``, the real outbox claim / content /
ACK, the real P53 ``inspect_change`` / ``act_change`` and the shared TOOL06 core). Only the edges are fakes: a scripted structured-output model,
a Discord permission / member table, and the Node layer (a click is the same storage calls ``voice_bot/src/task_change.js`` makes). The model's
only job is the structured items; no wording is parsed anywhere. Exit code 0 only if every check passes.
"""
import asyncio
import json
import sys
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from team_storage import task_change as tc
from team_storage.common import StorageError, utc
from team_storage.evidence import ProvenanceTracker, capture_project_evidence, read_project_history
from team_storage.tool_operations import ExecutionScope
from . import meeting_summary, meeting_summary_render as render
from .check_meeting_summary import CHANNEL, GUILD, LEADER, MEMBER, OTHER, counts, delete_line, ended, job, mk, public, said, services, why
from .check_text_meeting import MeetingRig

DEADLINE = '2026-12-25 17:00'
NOTE = render.STAGED_NOTE
NEUTRAL = render.CLARIFY['change']
OLD_NEXT = '（或要做的異動）'                                   # the pre-P63 "what to do next" wording


def code(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except StorageError as exc:
        return str(exc.error_code)
    return None


# ------------------------------------------------------------------------------------------------ fixtures

def seed(r, title, owner, days=5):
    due = utc(r.world.clock() + timedelta(days=days))
    return r.store.assign_task(r.world.team, LEADER, title, title, owner, due, source_ids=(r.world.source,),
                               assignment_event_key='seed-' + title, owner_source_access='allow')['id']


def task(r, task_id):
    return r.w.rows('SELECT * FROM tasks WHERE id=?', task_id)[0]


def script(make):
    def build(data):
        people = {p['label']: p['ref'] for p in data['people']}
        P = lambda uid: people['<@%s>' % uid]  # noqa: E731
        E = lambda n: {'line': n, 'author_ref': data['lines'][n - 1]['author_ref']}  # noqa: E731
        ref = {t['title']: t['ref'] for t in data['tasks']['items']}
        items, questions = make(P, E, ref)
        return {'contract_version': 3, 'summary_parts': [said('摘要')], 'decisions': [], 'open_questions': questions, 'items': items}
    return build


def change(P, E, ref, who, title, lines, **values):
    return mk('change_existing_review', [E(n) for n in lines], requested_by_ref=P(who), task_ref=ref[title],
              change={'action': 'cancel', 'owner_ref': None, 'deadline_local': None, **values})


async def run(r, make, *, task_changes=True, deny=(), flaky=()):
    svc, _ = services(r, script(make), deny=deny)
    svc.task_changes = task_changes
    if flaky:                                                      # a member lookup that raises (a transient Discord failure) for these ids
        inner = svc.member

        async def member(uid):
            if str(uid) in flaky:
                raise TimeoutError
            return await inner(uid)
        svc.member = member
    return await meeting_summary.run_one(r.store, svc)


def stages(r):
    return [json.loads(x['result_json']) for x in r.w.rows('SELECT result_json FROM operation_requests WHERE tool_name=? ORDER BY idempotency_key', tc.STAGE_TOOL)]


def plans(r):
    return r.w.rows('SELECT * FROM operation_requests WHERE tool_name=?', tc.PLAN_TOOL)


def previews(r):
    rows = r.w.rows("SELECT d.id,d.state,d.provider_message_id AS pid,d.transport_kind AS transport,d.reply_to_message_id AS reply_to,"
                    "d.requester_user_id AS requester,a.content,a.destination_id AS dest,a.meeting_id,a.purpose,o.result_json FROM deliveries d "
                    "JOIN artifacts a ON a.id=d.artifact_id JOIN operation_requests o ON o.team_id=d.team_id AND "
                    "o.idempotency_key='workflow-delivery:'||d.id WHERE o.tool_name='workflow_delivery_v1' AND o.result_json LIKE '%task_change_preview%' "
                    "ORDER BY d.created_at,d.id")
    return [{**dict(d), 'proposal': json.loads(d['result_json'])['proposal_id']} for d in rows]


def send(r, did):
    """The outbox path of one send: claim (proof re-derived) -> buttons -> begin -> Discord ACK. -> (provider id, controls)."""
    claim = r.store.claim_delivery(did)
    controls = tc.change_controls(r.store, claim['id'], claim['lease_token'])
    provider = r.world.snowflake()
    r.store.start_delivery_attempt(claim['id'], claim['lease_token'])
    r.store.finish_delivery(claim['id'], claim['lease_token'], message_id=provider)
    return provider, controls


def click(r, proposal, provider, action, *, actor=LEADER, owner_access=None):
    """What ``task_change.js`` does after Discord proved the clicker + the bot over exactly the sealed sources."""
    stage = next(s for s in stages(r) if s['proposal_id'] == proposal)
    binding = r.w.rows('SELECT request_digest FROM operation_requests WHERE tool_name=? AND idempotency_key=?',
                       tc.PREVIEW_TOOL, tc.PREVIEW_PREFIX + proposal)[0]['request_digest']
    ids = sorted(stage['source_ids'])
    return tc.act_change(r.store, {'guild_id': GUILD, 'actor_id': actor, 'proposal_id': proposal, 'message_id': provider, 'channel_id': str(CHANNEL),
                                   'event_id': r.world.snowflake(), 'action': action, 'binding': binding, 'authorized_source_ids': ids,
                                   'owner_access': owner_access, 'owner_checked_source_ids': ids if owner_access else []})


def summary_ack(r):
    post = public(r)
    return post[0]['content'], r.ack(post[0]['id']), post[0]['id']


def prestage(r, mid, task_id, version, actor=LEADER):
    """A P53 proposal of the SAME evidence message made earlier through the channel command path (``stage_change``)."""
    team, source = r.world.team, r.world.source
    tracker = ProvenanceTracker(team)
    tracker.observe(read_project_history(r.store, GUILD, str(CHANNEL), limit=1, message_id=mid))
    ref = capture_project_evidence(r.store, tracker, source, mid, expected_author_id=actor)
    scope = ExecutionScope(GUILD, team, 'user', actor, 'message:' + mid, (source,))
    return tc.stage_change(r.store, scope, task_id=task_id, expected_version=version, action='cancel', evidence_id=ref.id,
                           provenance=tracker.snapshot(), allowed_source_ids=(source,))


# ------------------------------------------------------------------------------------------------ scenarios

async def distinct_changes_wait_for_the_ack_then_each_gets_one_preview_and_one_leader_decision(r):
    a, b = seed(r, '甲任務', MEMBER), seed(r, '乙任務', OTHER)
    await ended(r, [(LEADER, '甲任務不用做了'), (LEADER, f'乙任務改給 <@{MEMBER}>'), (OTHER, '也許可以研究資料來源')])

    def make(P, E, ref):
        return ([change(P, E, ref, LEADER, '甲任務', [1]),
                 change(P, E, ref, LEADER, '乙任務', [2], action='reassign', owner_ref=P(MEMBER)),
                 mk('propose_task', [E(3)], title='研究資料來源', note='主責與期限未定')], [])
    base_a, base_b = task(r, a), task(r, b)
    out = await run(r, make)
    text = public(r)[0]['content']
    early = (len(stages(r)), len(plans(r)), len(previews(r)))                     # recorded, nothing queued before the ACK
    untouched = task(r, a) == base_a and task(r, b) == base_b
    _, summary_provider, _ = summary_ack(r)
    shown = previews(r)
    by_task = {s['task_id']: s for s in stages(r)}
    exact = all(p['content'] == tc.preview_text(next(s for s in stages(r) if s['proposal_id'] == p['proposal'])) for p in shown)
    shape = (len(shown) == 2 and all(p['transport'] == 'reply' and p['reply_to'] == summary_provider and not p['meeting_id']
                                    and p['dest'] == str(CHANNEL) and p['purpose'] == 'announcement' for p in shown))
    sent = {p['proposal']: send(r, p['id']) for p in shown}
    buttons = all(c is not None and c['kind'] == 'task_change' and c['proposal_id'] == k for k, (_, c) in sent.items())
    cancel, reassign = by_task[a]['proposal_id'], by_task[b]['proposal_id']
    bad_role = tc.inspect_change(r.store, {'guild_id': GUILD, 'actor_id': MEMBER, 'proposal_id': cancel, 'message_id': sent[cancel][0],
                                           'channel_id': str(CHANNEL)})['state']
    approved = click(r, cancel, sent[cancel][0], 'yes')
    repeat = click(r, cancel, sent[cancel][0], 'yes')
    rejected = click(r, reassign, sent[reassign][0], 'no')
    ok = (out.get('state') == 'completed' and early == (2, 2, 0) and untouched and text.count(NOTE) == 1 and '已送出' not in text
          and '預覽會在' not in text and OLD_NEXT not in text and '標示「待組長確認」' in text
          and shape and exact and buttons and bad_role == 'not_leader' and approved['state'] == 'applied' and repeat['state'] == 'applied'
          and task(r, a)['status'] == 'cancelled' and rejected['state'] == 'rejected' and task(r, b)['owner_user_id'] == OTHER
          and all(s['proposer_id'] == LEADER for s in stages(r)) and counts(r)['task_proposals'] == 1 and len(public(r)) == 1
          and job(r)['state'] == 'completed')
    return why(ok, out, early, bad_role, approved['state'], repeat['state'], rejected['state'])


async def a_member_owner_proposes_as_themselves_and_a_stranger_gets_a_neutral_line_without_task_facts(r):
    a, b = seed(r, '甲任務', MEMBER), seed(r, '乙任務', MEMBER)
    await ended(r, [(MEMBER, '甲任務我這邊不用做了'), (OTHER, '乙任務取消吧')])

    def make(P, E, ref):
        return [change(P, E, ref, MEMBER, '甲任務', [1]), change(P, E, ref, OTHER, '乙任務', [2])], []
    out = await run(r, make)
    text, _, _ = summary_ack(r)
    shown = previews(r)
    one = stages(r)
    provider, _ = send(r, shown[0]['id'])
    by_proposer = tc.inspect_change(r.store, {'guild_id': GUILD, 'actor_id': MEMBER, 'proposal_id': one[0]['proposal_id'], 'message_id': provider,
                                              'channel_id': str(CHANNEL)})['state']
    ok = (out.get('state') == 'completed' and len(one) == 1 and one[0]['proposer_id'] == MEMBER and one[0]['task_id'] == a
          and len(shown) == 1 and shown[0]['requester'] == MEMBER and NEUTRAL in text and '乙任務' not in text and f'<@{OTHER}>' not in text
          and by_proposer == 'not_leader' and task(r, b)['status'] != 'cancelled')
    return why(ok, out, [s['proposer_id'] for s in one], by_proposer, text[-200:])


async def two_changes_of_one_task_ask_and_an_unrelated_change_still_goes_ahead(r):
    a, b = seed(r, '甲任務', MEMBER), seed(r, '乙任務', MEMBER)
    await ended(r, [(LEADER, '甲任務取消'), (LEADER, '甲任務期限改一下'), (LEADER, '乙任務取消')])

    def make(P, E, ref):
        return [change(P, E, ref, LEADER, '甲任務', [1]),
                change(P, E, ref, LEADER, '甲任務', [2], action='change_deadline', deadline_local=DEADLINE),
                change(P, E, ref, LEADER, '乙任務', [3])], []
    out = await run(r, make)
    text, _, _ = summary_ack(r)
    one = stages(r)
    ok = (out.get('state') == 'completed' and len(one) == 1 and one[0]['task_id'] == b and text.count(NEUTRAL) == 1 and '（共 2 項）' in text and len(previews(r)) == 1
          and text.count(NOTE) == 1
          and task(r, a)['status'] != 'cancelled')
    return why(ok, out, [s['task_id'] for s in one], text.count(NEUTRAL))


async def a_linked_open_question_an_ambiguous_origin_and_a_missing_mention_are_not_staged(r):
    a, b, c = seed(r, '甲任務', MEMBER), seed(r, '乙任務', MEMBER), seed(r, '丙任務', OTHER)
    await ended(r, [(LEADER, '甲任務要取消嗎'), (LEADER, '乙任務取消'), (LEADER, '乙任務真的取消'), (LEADER, '丙任務交給大家'), (MEMBER, '好')])

    def make(P, E, ref):
        return ([change(P, E, ref, LEADER, '甲任務', [1]),
                 change(P, E, ref, LEADER, '乙任務', [2, 3]),
                 change(P, E, ref, LEADER, '丙任務', [4, 5], action='reassign', owner_ref=P(MEMBER))],
                [{'parts': [said('甲任務到底取消嗎？')], 'candidates': [], 'evidence': [E(1)], 'item_index': 0}])
    out = await run(r, make)
    text, _, _ = summary_ack(r)
    result = json.loads(job(r)['result_json'])
    reasons = result['reasons']
    states = {str(i['index']): i['state'] for i in result['items']}
    ok = (out.get('state') == 'completed' and not stages(r) and not plans(r) and not previews(r) and text.count(NEUTRAL) == 1 and '（共 3 項）' in text and NOTE not in text and OLD_NEXT not in text
          and reasons.get('0') == ['OPEN_QUESTION'] and reasons.get('1') == ['NO_OWN_EVIDENCE'] and states.get('2') == 'change_clarify'
          and all(task(r, t)['status'] != 'cancelled' for t in (a, b)) and task(r, c)['owner_user_id'] == OTHER)
    return why(ok, out, reasons, states)


async def a_revoked_proposer_grant_is_only_a_neutral_line(r):
    a = seed(r, '甲任務', MEMBER)
    await ended(r, [(MEMBER, '甲任務我不做了')])
    out = await run(r, lambda P, E, ref: ([change(P, E, ref, MEMBER, '甲任務', [1])], []), deny=(MEMBER,))
    text, _, _ = summary_ack(r)
    return why(out.get('state') == 'completed' and not stages(r) and not previews(r) and NEUTRAL in text and '甲任務' not in text
               and task(r, a)['status'] != 'cancelled', out, text[-160:])


async def retries_and_a_repeated_ack_never_duplicate_a_stage_a_preview_or_a_summary(r):
    a = seed(r, '甲任務', MEMBER)
    await ended(r, [(LEADER, '甲任務取消')])
    out = await run(r, lambda P, E, ref: ([change(P, E, ref, LEADER, '甲任務', [1])], []))
    before = (len(stages(r)), len(plans(r)), len(previews(r)), len(public(r)))
    again = await run(r, lambda P, E, ref: ([change(P, E, ref, LEADER, '甲任務', [1])], []))
    _, provider, did = summary_ack(r)
    with r.store.connection(write=True) as c:                      # the same ACK delivered to the hook once more
        tc.on_delivery_finished(r.store, c, did, provider, None)
    ok = (out.get('state') == 'completed' and again == {'idle': True} and before == (1, 1, 0, 1)
          and (len(stages(r)), len(plans(r)), len(previews(r)), len(public(r))) == (1, 1, 1, 1) and task(r, a)['status'] != 'cancelled')
    return why(ok, out, again, before, len(previews(r)))


async def evidence_or_task_that_changes_fails_closed_before_the_send_and_at_the_click(r):
    a, b = seed(r, '甲任務', MEMBER), seed(r, '乙任務', MEMBER)
    _, _, mids = await ended(r, [(LEADER, '甲任務取消'), (LEADER, '乙任務取消')])
    out = await run(r, lambda P, E, ref: ([change(P, E, ref, LEADER, '甲任務', [1]), change(P, E, ref, LEADER, '乙任務', [2])], []))
    summary_ack(r)
    first, second = previews(r)
    p_first = next(s for s in stages(r) if s['proposal_id'] == first['proposal'])
    sent_first, _ = send(r, first['id'])
    r.edit(mids[0] if p_first['task_id'] == a else mids[1], '改過了')                       # the proposing command is edited after the send
    stale = click(r, first['proposal'], sent_first, 'yes')
    delete_line(r, mids[1] if p_first['task_id'] == a else mids[0])                       # the other one is deleted before it is ever sent
    blocked = r.store.claim_delivery(second['id'])
    ok = (out.get('state') == 'completed' and stale['state'] == 'stale' and task(r, p_first['task_id'])['status'] != 'cancelled' and blocked is None)
    return why(ok, out, stale, blocked)


async def evidence_already_handled_by_another_proposal_is_not_staged_again(r):
    a = seed(r, '甲任務', MEMBER)
    _, _, mids = await ended(r, [(LEADER, '甲任務取消')])
    prior = prestage(r, mids[0], a, task(r, a)['version'])
    out = await run(r, lambda P, E, ref: ([change(P, E, ref, LEADER, '甲任務', [1])], []))
    text, _, _ = summary_ack(r)
    ok = (out.get('state') == 'completed' and [s['proposal_id'] for s in stages(r)] == [prior['proposal_id']] and not plans(r)
          and not previews(r) and render.CLARIFY['handled'] in text)
    return why(ok, out, len(stages(r)), text[-160:])


async def the_channel_entrance_after_a_meeting_stage_is_refused_for_that_task_only(r):
    a, b = seed(r, '甲任務', MEMBER), seed(r, '乙任務', MEMBER)
    _, _, mids = await ended(r, [(LEADER, '甲任務取消')])
    out = await run(r, lambda P, E, ref: ([change(P, E, ref, LEADER, '甲任務', [1])], []))
    staged = len(stages(r))
    same_task = code(prestage, r, mids[0], a, task(r, a)['version'])            # the channel command path, same message + same task
    unchanged = len(stages(r))
    other_task = code(prestage, r, mids[0], b, task(r, b)['version'])           # the SAME message about a DIFFERENT task stays legitimate
    ok = (out.get('state') == 'completed' and staged == 1 and same_task == 'VERSION_CONFLICT' and unchanged == 1 and other_task is None
          and len(stages(r)) == 2)
    return why(ok, out, staged, same_task, unchanged, other_task, len(stages(r)))


async def one_failed_member_lookup_costs_only_that_change_never_the_meeting(r):
    a, b = seed(r, '甲任務', MEMBER), seed(r, '乙任務', MEMBER)
    await ended(r, [(LEADER, '甲任務取消'), (LEADER, f'乙任務改給 <@{OTHER}>'), (OTHER, '也許可以研究資料來源')])

    def make(P, E, ref):
        return ([change(P, E, ref, LEADER, '甲任務', [1]),
                 change(P, E, ref, LEADER, '乙任務', [2], action='reassign', owner_ref=P(OTHER)),
                 mk('propose_task', [E(3)], title='研究資料來源', note='主責與期限未定')], [])
    out = await run(r, make, flaky=(OTHER,))
    text, _, _ = summary_ack(r)
    one = stages(r)
    ok = (out.get('state') == 'completed' and job(r)['state'] == 'completed' and [s['task_id'] for s in one] == [a] and len(previews(r)) == 1
          and text.count(NEUTRAL) == 1 and text.count(NOTE) == 1 and counts(r)['task_proposals'] == 1 and len(public(r)) == 1
          and task(r, b)['owner_user_id'] == MEMBER)
    return why(ok, out, job(r).get('state'), [s['task_id'] for s in one])


async def with_the_flag_off_a_change_is_only_listed_exactly_as_before(r):
    a = seed(r, '甲任務', MEMBER)
    await ended(r, [(LEADER, '甲任務取消')])
    out = await run(r, lambda P, E, ref: ([change(P, E, ref, LEADER, '甲任務', [1])], []), task_changes=False)
    text, _, _ = summary_ack(r)
    ok = (out.get('state') == 'completed' and '待組長審核的異動' in text and '甲任務' in text and NOTE not in text and NEUTRAL not in text
          and OLD_NEXT in text
          and not stages(r) and not plans(r) and not previews(r) and task(r, a)['status'] != 'cancelled')
    return why(ok, out, text[-200:])


SCENARIOS = (
    ('distinct_changes_after_ack_each_one_preview_and_decision', distinct_changes_wait_for_the_ack_then_each_gets_one_preview_and_one_leader_decision),
    ('member_owner_proposes_stranger_neutral', a_member_owner_proposes_as_themselves_and_a_stranger_gets_a_neutral_line_without_task_facts),
    ('same_task_twice_asks_unrelated_goes_ahead', two_changes_of_one_task_ask_and_an_unrelated_change_still_goes_ahead),
    ('open_question_ambiguous_origin_missing_mention', a_linked_open_question_an_ambiguous_origin_and_a_missing_mention_are_not_staged),
    ('revoked_proposer_grant_neutral', a_revoked_proposer_grant_is_only_a_neutral_line),
    ('retries_and_repeated_ack_idempotent', retries_and_a_repeated_ack_never_duplicate_a_stage_a_preview_or_a_summary),
    ('edited_or_deleted_evidence_fails_closed', evidence_or_task_that_changes_fails_closed_before_the_send_and_at_the_click),
    ('already_handled_evidence_not_staged', evidence_already_handled_by_another_proposal_is_not_staged_again),
    ('channel_entrance_after_meeting_stage_refused_per_task', the_channel_entrance_after_a_meeting_stage_is_refused_for_that_task_only),
    ('failed_member_lookup_isolated_to_its_change', one_failed_member_lookup_costs_only_that_change_never_the_meeting),
    ('flag_off_is_the_legacy_listing', with_the_flag_off_a_change_is_only_listed_exactly_as_before),
)


async def walkthrough(root):
    checks = []
    for index, (name, scenario) in enumerate(SCENARIOS):
        try:
            rig = MeetingRig(Path(root) / f'w{index}')
            with rig.patches():
                ok, facts = await scenario(rig)
            checks.append({'name': name, 'passed': ok, **({'facts': facts} if not ok else {})})
        except Exception as exc:           # type + short message only: offline fixtures, no secrets
            checks.append({'name': name, 'passed': False, 'error': f'{type(exc).__name__}: {str(exc)[:200]}'})
    return checks


def main():
    with TemporaryDirectory() as root:
        checks = asyncio.run(walkthrough(root))
    for check in checks:
        print(('PASS ' if check['passed'] else 'FAIL ') + check['name'] + ('' if check['passed'] else ' ' + json.dumps(
            {k: v for k, v in check.items() if k not in ('name', 'passed')}, ensure_ascii=True, default=str)))
    passed = all(c['passed'] for c in checks)
    print(json.dumps({'passed': passed, 'checks': len(checks)}))
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
