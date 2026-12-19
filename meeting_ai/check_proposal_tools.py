"""Offline checks for P61: LLM-native proposal list + management (update / approve / dismiss) on top of the P60 work context.

    ./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_proposal_tools

The REAL path end to end: the P28 pipeline writes a post, proposals and questions (``check_meeting_summary``), the post is ACKed through the
real outbox, then a public mention/reply is answered by ``ask_channel._answer_request`` with a scripted model that, like a real one, can only
call the tools the request REGISTERED (``manage_proposals`` / ``list_proposals`` with their strict schema). Everything else is the real code:
P60 refs and pins, the sealed P15 resolver, the proposal writers, ``task_origin``, ``promote_in_transaction`` and the ledger. Only Discord
(members / ACL probe) and the model are fakes. No network, no key, no real DB. Exit code 0 only if every check passes.
"""
import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from pydantic import ValidationError

from team_storage import proposal_actions as pa, task_origin as origin
from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError
from . import ask_channel, meeting_summary, proposal_tools as pt
from .check_meeting_summary import NAMETAG_DUE, ended, job, mk, plan_of, services, stored_questions
from .check_model_context import _Grant
from .check_task_resolution_runtime import GUILD, LEADER
from .check_task_semantic import Rig, cand, why
from .check_text_meeting import MEMBER, OTHER, MeetingRig, scope_for, turn
from .check_work_context import ack_post, view
from .conversation_context import WORK_NOTE

MANAGE, LIST = pt.MANAGE_TOOL, pt.LIST_TOOL
THREE = [(MEMBER, '我可以做海報'), (MEMBER, '名牌我來'), (OTHER, '停車券我處理')]
LATER = '2026-12-20 17:00'


def three(P, E):
    return ([], [mk('propose_task', [E(1)], title='海報', owner_ref=P(MEMBER), commitment='volunteer'),
                 mk('propose_task', [E(2)], title='名牌', owner_ref=P(MEMBER), deadline_local=NAMETAG_DUE, commitment='volunteer'),
                 mk('propose_task', [E(3)], title='停車券', owner_ref=P(OTHER), commitment='volunteer')])


async def three_proposals(r):
    """A real P28 meeting with three proposals (海報: no due; 名牌: ready; 停車券: no due) and its ACKed public post."""
    await ended(r, THREE)
    await meeting_summary.run_one(r.store, services(r, plan_of(three))[0])
    return ack_post(r)


def args(*actions):
    base = {'title': None, 'owner_mention': None, 'deadline_local': None, 'resolved_questions': []}
    return json.dumps({'actions': [{**base, **a} for a in actions]}, ensure_ascii=False)


async def manage(r, text, build, *, author=LEADER, reply=None):
    """One public mention (optionally a Reply) whose scripted model calls ``manage_proposals`` with refs of THIS data's P60 state.
    ``build(refs)`` or ``build(refs, questions)`` (questions: title -> the wq refs the state shows for that proposal)."""
    work = (await view(r, author, reply)).work or {}
    refs = {p['title']: p['ref'] for p in work.get('proposals', [])}
    questions = {p['title']: [q['ref'] for q in work.get('questions', []) if q.get('proposal') == p['ref']] for p in work.get('proposals', [])}
    actions = build(refs, questions) if build.__code__.co_argcount == 2 else build(refs)
    return await turn(r, text, [(MANAGE, args(*actions))], author=author, extra={'reply_to_message_id': reply} if reply else None)


def proposals(r):
    return {p['title']: p for p in r.w.rows('SELECT * FROM task_proposals')}


def tasks_by_title(r):
    return {t['title']: t for t in r.tasks()}


# ------------------------------------------------------------------------------------------------ pure contract

def contract_checks():
    schema = pt.ManageProposalsArgs.model_json_schema()
    action = schema['$defs']['ProposalAction']
    good = json.loads(args({'ref': 'wp1', 'action': 'approve'}))
    bad = []
    for value in ({'actions': []}, {'actions': [good['actions'][0]] * 6}, {**good, 'extra': 1}, {'actions': [{**good['actions'][0], 'extra': 1}]},
                  {'actions': [{**good['actions'][0], 'action': 'delete'}]}, {'actions': [{**good['actions'][0], 'ref': ''}]},
                  {'actions': [{**good['actions'][0], 'resolved_questions': 'wq1'}]},
                  {'actions': [{k: v for k, v in good['actions'][0].items() if k != 'title'}]}):
        try:
            pt.ManageProposalsArgs.model_validate_json(json.dumps(value))
            bad.append(value)
        except ValidationError:
            pass
    ok = (not bad and pt.ManageProposalsArgs.model_validate_json(json.dumps(good)).actions[0].action == 'approve'
          and schema['additionalProperties'] is False and action['additionalProperties'] is False
          and set(action['required']) == set(action['properties']) == {'ref', 'action', 'title', 'owner_mention', 'deadline_local', 'resolved_questions'}
          and action['properties']['action']['enum'] == ['update', 'approve', 'dismiss'] and schema['required'] == ['actions'])
    # the list / receipts are Traditional Chinese facts: no id, no link
    listed = pt.render_list({'complete': False, 'proposals': [
        {'title': '名牌', 'origin': 'meeting', 'owner': '31', 'due': '2026/12/20 16:00', 'missing': [], 'open_question': True},
        {'title': '海報', 'origin': 'direct', 'owner': None, 'due': None, 'missing': ['owner', 'due_at']}]})
    shown = (listed.count('\n') >= 3 and '〔會議〕' in listed and '〔直接提出〕' in listed and '尚有未解決的問題' in listed and '還缺：主責、期限' in listed
             and '資料齊全，待組長確認' in listed and '名單不完整' in listed and '<@31>' in listed and 'http' not in listed)
    empty = pt.render_list({'complete': True, 'proposals': []}) == pt.TEXT['empty']
    clock = SimpleNamespace(format=lambda v, missing=None: str(v))
    lines = [pt.receipt(clock, {'action': a, 'title': '名牌', 'owner': '31', 'due': 'D', 'state': 'ready', 'missing_fields': []})
             for a in ('approve', 'update', 'dismiss')]
    receipts = lines[0].startswith('已確認提案「名牌」') and lines[1].startswith('已更新提案') and lines[2] == '已駁回提案「名牌」。'
    refusals = (all(pt.refusal(k, '名牌', count=2) for k in pt.REFUSE) and '還缺：期限' in pt.refusal('missing', None, ['due_at'])
                and '尚有 2 項' in pt.refusal('blocked', None, count=2) and pt.refusal('blocked') == pt.REFUSE['stale'])
    # the prompt texts agree with the backend: the list may be partial and the tool still usable; the state is no "never write" note
    consistent = ('名單不完整時不要呼叫' not in pt.MANAGE_DESCRIPTION and 'complete=false' in pt.MANAGE_DESCRIPTION
                  and 'resolved_questions' in pt.MANAGE_DESCRIPTION and 'acknowledge' not in pt.MANAGE_DESCRIPTION
                  and '不能因此建立' not in WORK_NOTE and 'manage_proposals' in WORK_NOTE and '不要用 assign_task' in pt.PROPOSAL_INSTRUCTIONS
                  and 'stale' in pt.MANAGE_DESCRIPTION)
    return why(ok and shown and empty and receipts and refusals and consistent, ok, shown, empty, receipts, refusals, consistent, bad)


# ------------------------------------------------------------------------------------------------ real pipeline

async def the_leader_mixed_batch_promotes_fills_and_dismisses_with_separate_receipts(r):
    """'名牌那個確認，海報明天下午五點前完成，停車券先不用' in ONE message and ONE native call."""
    await three_proposals(r)
    before = {t: (p['version'], p['state']) for t, p in proposals(r).items()}
    out = await manage(r, '名牌那個確認，海報明天下午五點前完成，停車券先不用', lambda x: [
        {'ref': x['名牌'], 'action': 'approve'}, {'ref': x['海報'], 'action': 'approve', 'deadline_local': LATER},
        {'ref': x['停車券'], 'action': 'dismiss'}])
    props, tasks, meeting = proposals(r), tasks_by_title(r), job(r)['meeting_id']
    ledger = r.w.rows("SELECT idempotency_key FROM operation_requests WHERE tool_name='task_proposal_command_v1' AND instr(idempotency_key,':')>0")
    slots = [k['idempotency_key'].rsplit(':', 1)[-1] for k in ledger if k['idempotency_key'].count(':') >= 2]
    ok = (MANAGE in r.names and out.result.get('ok') and out.text.count('\n') == 3 and '已確認提案「名牌」' in out.text
          and '已確認提案「海報」' in out.text and '已駁回提案「停車券」' in out.text and 'http' not in out.text
          and set(tasks) == {'名牌', '海報'} and len(r.tasks()) == 2 and len(props) == 3
          and {t: p['state'] for t, p in props.items()} == {'名牌': 'assigned', '海報': 'assigned', '停車券': 'dismissed'}
          and tasks['海報']['due_at'].startswith('2026-12-20T09:00') and tasks['名牌']['owner_user_id'] == MEMBER
          and all(tasks[t]['proposal_id'] == props[t]['id'] and tasks[t]['meeting_id'] == meeting and tasks[t]['assigned_by'] == LEADER
                  for t in tasks)
          and all(tasks[t]['id'] == origin.assignment_task_id(r.world.team, props[t]['candidate_key']) for t in tasks)   # the proposal's own origin
          and tasks['名牌']['id'] != tasks['海報']['id'] and len({p['id'] for p in props.values()}) == 3
          and props['海報']['version'] == before['海報'][0] + 2 and props['名牌']['version'] == before['名牌'][0] + 1       # fill + approve / approve
          and len(slots) == 3 and len(set(slots)) == 3)
    return why(ok, out.text, {t: p['state'] for t, p in props.items()}, sorted(tasks))


async def a_redelivered_event_replays_its_receipts_whatever_the_model_now_says(r):
    await three_proposals(r)
    first = await manage(r, '名牌確認，海報明天五點前完成，停車券先不用', lambda x: [
        {'ref': x['名牌'], 'action': 'approve'}, {'ref': x['海報'], 'action': 'approve', 'deadline_local': LATER},
        {'ref': x['停車券'], 'action': 'dismiss'}])
    snapshot = ([(t['id'], t['version']) for t in r.tasks()], {t: (p['state'], p['version']) for t, p in proposals(r).items()})
    creates = r.creates
    again = await r.answer(first.req)                                           # the SAME event delivered again
    r.plan[first.req['question']] = [(MANAGE, args({'ref': 'wp1', 'action': 'dismiss'}, {'ref': 'wp2', 'action': 'dismiss'}))]
    changed = await r.answer(first.req)                                         # ... and the model would now say something else
    after = ([(t['id'], t['version']) for t in r.tasks()], {t: (p['state'], p['version']) for t, p in proposals(r).items()})
    later = await meeting_summary.run_one(r.store, services(r, plan_of(three))[0])      # a later summary pass of the same meeting

    async def deny_leader(db, guild, member, bounded, requested, *, permission_client=None):
        return (SourceAccessResult('deny', 'ACCESS_DENIED_USER') if str(member) == LEADER else SourceAccessResult('allow', None, tuple(requested)))
    with mock.patch.object(ask_channel, 'check_source_set', deny_leader):         # the replay needs a FRESH grant
        denied = await r.answer(first.req)
    with mock.patch.object(pa, 'recorded', side_effect=RuntimeError('db')):        # an unreadable record: no "already processed" claim either
        unreadable = await r.answer(first.req)
    ok = (again.get('ok') and changed.get('ok') and again['text'] == first.text and changed['text'] == first.text    # the exact saved receipts
          and first.text.count('\n') == 3 and r.creates == creates and snapshot == after and len(r.tasks()) == 2
          and later == {'idle': True} and no_leak(denied) and no_leak(unreadable) and r.creates == creates)
    return why(ok, first.text, again.get('text'), changed.get('text'), r.creates, creates, later, denied, unreadable)


def no_leak(result):
    """A fail-closed answer: a typed failure, no text, no delivery, none of the saved titles."""
    dump = json.dumps(result, ensure_ascii=False)
    return (result.get('ok') is False and result.get('error_code') == 'PERMISSION_UNVERIFIED' and 'text' not in result
            and 'delivery_id' not in result and not any(t in dump for t in ('名牌', '海報', '停車券', '已處理')))


async def a_leadership_transfer_denies_the_replay_of_the_old_leaders_receipts(r):
    await three_proposals(r)
    first = await manage(r, '名牌確認，海報明天五點前完成，停車券先不用', lambda x: [
        {'ref': x['名牌'], 'action': 'approve'}, {'ref': x['海報'], 'action': 'approve', 'deadline_local': LATER},
        {'ref': x['停車券'], 'action': 'dismiss'}])
    creates, tasks = r.creates, [(t['id'], t['version']) for t in r.tasks()]
    r.store.configure_team(GUILD, MEMBER)                                       # leadership moves to someone else
    after = await r.answer(first.req)                                           # the old leader's message is delivered again
    dump = json.dumps(after, ensure_ascii=False)
    # (any typed refusal is fine here: the point is that no saved title / old delivery / model run comes out)
    ok = (after.get('ok') is False and 'text' not in after and 'delivery_id' not in after and not any(t in dump for t in ('名牌', '海報', '停車券'))
          and r.creates == creates and tasks == [(t['id'], t['version']) for t in r.tasks()])
    return why(ok, after)


async def a_transfer_denies_the_whole_replay_of_a_mixed_batch_even_if_a_subset_is_still_theirs(r):
    await three_proposals(r)
    r.store.configure_team(GUILD, MEMBER)                                       # MEMBER leads (and proposed 海報 and 名牌)
    first = await manage(r, '海報後天前完成，名牌確認', lambda x: [
        {'ref': x['海報'], 'action': 'update', 'deadline_local': LATER}, {'ref': x['名牌'], 'action': 'approve'}], author=MEMBER)
    creates, tasks = r.creates, [(t['id'], t['version']) for t in r.tasks()]
    r.store.configure_team(GUILD, LEADER)                                       # MEMBER is only a proposer again: the update row alone would look fine
    after = await r.answer(first.req)
    dump = json.dumps(after, ensure_ascii=False)
    ok = ('已更新提案「海報」' in first.text and '已確認提案「名牌」' in first.text and after.get('ok') is False and 'text' not in after
          and 'delivery_id' not in after and not any(t in dump for t in ('名牌', '海報', '停車券'))
          and r.creates == creates and tasks == [(t['id'], t['version']) for t in r.tasks()])
    return why(ok, first.text, after)


async def a_proposers_own_update_replays_exactly_after_a_fresh_check(r):
    await three_proposals(r)
    first = await manage(r, '海報我後天傍晚前做', lambda x: [{'ref': x['海報'], 'action': 'update', 'deadline_local': LATER}], author=MEMBER)
    creates = r.creates
    again = await r.answer(first.req)
    return why(again.get('ok') and again['text'] == first.text and r.creates == creates, first.text, again)


async def a_failure_after_a_committed_action_is_never_a_retryable_failure(r):
    await three_proposals(r)

    async def boom(*_a, **_k):
        raise StorageError('UPSTREAM_UNAVAILABLE')
    with mock.patch.object(ask_channel, '_prepare_reply', boom):               # the reply cannot be prepared AFTER the commit
        done = await manage(r, '名牌確認', lambda x: [{'ref': x['名牌'], 'action': 'approve'}])
    with mock.patch.object(ask_channel, '_prepare_reply', boom):               # the same event again: a REPLAY whose reply cannot be prepared
        replayed = await r.answer(done.req)
    with mock.patch.object(ask_channel, '_prepare_reply', boom):               # a refusal before any transaction is NOT "maybe written"
        refused = await manage(r, '海報確認', lambda x: [{'ref': x['海報'], 'action': 'approve'}])
    ok = (done.result.get('ok') is False and done.result.get('error_code') == ask_channel.TASK_CHANGE_UNCONFIRMED
          and 'text' not in done.result and len(r.tasks()) == 1 and refused.result.get('error_code') == 'UPSTREAM_UNAVAILABLE'
          and replayed.get('error_code') == ask_channel.TASK_CHANGE_UNCONFIRMED and 'text' not in replayed)       # never the meeting code
    return why(ok, done.result, replayed, refused.result)


async def a_concurrent_reprocessing_with_a_changed_batch_cannot_act_on_other_proposals(r):
    """Two processings of ONE message race (the second does not yet see the first's records): the first committed action binds the batch."""
    await three_proposals(r)
    first = await manage(r, '名牌確認', lambda x: [{'ref': x['名牌'], 'action': 'approve'}])
    refs = {p['title']: p['ref'] for p in ((await view(r)).work or {}).get('proposals', [])}
    r.plan[first.req['question']] = [(MANAGE, args({'ref': refs['海報'], 'action': 'dismiss'}, {'ref': refs['停車券'], 'action': 'dismiss'}))]
    with mock.patch.object(pa, 'recorded', lambda store, scope: ([], None)):
        racing = await r.answer(first.req)
    props = proposals(r)
    ok = (racing.get('ok') and props['海報']['state'] == 'needs_clarification'
          and props['停車券']['state'] == 'needs_clarification' and props['名牌']['state'] == 'assigned' and len(r.tasks()) == 1)
    return why(ok, racing.get('text'), {t: p['state'] for t, p in props.items()})


async def a_partial_record_replays_only_what_was_done_and_says_so(r):
    await three_proposals(r)
    first = await manage(r, '名牌確認，停車券不用', lambda x: [{'ref': x['名牌'], 'action': 'approve'},
                                                         {'ref': x['停車券'], 'action': 'approve'}])      # 停車券 lacks its due: refused
    # a crash after the first write: no delivery was ever cached for this event, so the replay helper itself is exercised
    scope = scope_for(r, first.mid, LEADER)
    text = await pt.replay(r.store, scope, _Grant('allow'))
    ok = ('已確認提案「名牌」' in first.text and '還缺' in first.text and text.startswith(pt.TEXT['header'] % 1)
          and '\n1. 已確認提案「名牌」' in text and '2.' not in text and '還缺' not in text and text.endswith(pt.TEXT['replay_note'])
          and len(r.tasks()) == 1)
    try:
        await pt.replay(r.store, scope, _Grant('deny'))
        raised = None
    except StorageError as exc:
        raised = exc.error_code
    return why(ok and raised == 'PERMISSION_UNVERIFIED', first.text, text, raised)


async def roles_decide_who_may_update_approve_or_dismiss(r):
    provider = await three_proposals(r)
    up = await manage(r, '海報我後天傍晚前做', lambda x: [{'ref': x['海報'], 'action': 'update', 'deadline_local': LATER}], author=MEMBER)
    bad = await manage(r, '名牌確認', lambda x: [{'ref': x['名牌'], 'action': 'approve'}, {'ref': x['名牌'], 'action': 'dismiss'}], author=MEMBER)
    other = await manage(r, '我的確認', lambda x: [{'ref': x['停車券'], 'action': 'approve'}], author=OTHER)    # OTHER sees ONLY their own proposal
    props = proposals(r)
    ok = ('已更新提案「海報」' in up.text and props['海報']['state'] == 'ready' and props['海報']['proposed_due_at'] and not r.tasks()
          and bad.text.count('同一個提案') == 2 and props['名牌']['state'] == 'ready' and props['名牌']['version'] == 1
          and other.text.count('沒有權限') == 1 and props['停車券']['state'] == 'needs_clarification' and props['停車券']['version'] == 1
          and provider)
    return why(ok, up.text, bad.text, other.text, {t: (p['state'], p['version']) for t, p in props.items()})


async def a_member_cannot_approve_or_dismiss_even_their_own_proposal(r):
    await three_proposals(r)
    out = await manage(r, '名牌確認，海報不用了', lambda x: [{'ref': x['名牌'], 'action': 'approve'}, {'ref': x['海報'], 'action': 'dismiss'}], author=MEMBER)
    ok = out.text.count('沒有權限') == 2 and not r.tasks() and all(p['version'] == 1 for p in proposals(r).values())
    return why(ok, out.text)


async def forged_or_foreign_refs_act_on_nothing_and_create_nothing(r):
    await three_proposals(r)
    before = {t: (p['state'], p['version']) for t, p in proposals(r).items()}
    out = await manage(r, '全部確認', lambda x: [{'ref': 'wm1', 'action': 'approve'}, {'ref': 'wp9', 'action': 'approve'},
                                              {'ref': 'wq1', 'action': 'dismiss'}, {'ref': 'f1', 'action': 'dismiss'}])
    real = proposals(r)['名牌']['id']
    long_id = await turn(r, '全部確認', [(MANAGE, args({'ref': real, 'action': 'approve'}))])        # a raw id is not even a valid argument
    ok = (out.text.count('無法唯一確認') == 4 and not r.tasks() and before == {t: (p['state'], p['version']) for t, p in proposals(r).items()}
          and len(proposals(r)) == 3 and real not in out.text and long_id.text == 'ok')
    return why(ok, out.text, long_id.text)


async def owner_must_come_from_the_message_and_incomplete_approval_is_atomic(r):
    await three_proposals(r)
    miss = await manage(r, '海報確認', lambda x: [{'ref': x['海報'], 'action': 'approve'}])                       # no due: missing, nothing applied
    forged = await manage(r, '海報確認', lambda x: [{'ref': x['海報'], 'action': 'approve', 'deadline_local': LATER,
                                                  'owner_mention': f'<@{OTHER}>'}])                       # OTHER is not mentioned in the message
    again = proposals(r)['海報']
    named = await manage(r, f'海報改給 <@{OTHER}>，明天五點前完成並確認', lambda x: [
        {'ref': x['海報'], 'action': 'approve', 'deadline_local': LATER, 'owner_mention': f'<@{OTHER}>'}])
    task = tasks_by_title(r).get('海報', {})
    ok = ('還缺：期限' in miss.text and '主責必須是這則訊息裡提及的成員' in forged.text and again['version'] == 1 and again['state'] == 'needs_clarification'
          and not again['proposed_due_at'] and '已確認提案「海報」' in named.text and task.get('owner_user_id') == OTHER
          and task.get('due_at', '').startswith('2026-12-20T09:00') and len(r.tasks()) == 1)
    return why(ok, miss.text, forged.text, named.text, again['version'])


async def a_failed_approval_leaves_no_half_applied_update(r):
    await three_proposals(r)

    async def nobody(_one, _guild, _user):
        return None                                                            # the fresh human-member read finds nobody
    with mock.patch.object(ask_channel, 'fetch_member', nobody):
        out = await manage(r, '海報明天五點前完成並確認', lambda x: [{'ref': x['海報'], 'action': 'approve', 'deadline_local': LATER}])
    p = proposals(r)['海報']
    ok = ('沒有處理' in out.text and p['version'] == 1 and not p['proposed_due_at'] and p['state'] == 'needs_clarification' and not r.tasks())
    return why(ok, out.text, p['version'], p['proposed_due_at'])


def question_states(r):
    return {q['ordinal']: (q['status'], q['version'], q['proposal_id']) for q in r.w.rows('SELECT * FROM meeting_questions')}


async def a_linked_open_question_blocks_unless_a_scoped_confirmation_covers_it(r):
    await stored_questions(r)                                                  # 名牌 has a pending linked question (cautious_answer)
    ack_post(r)
    work = (await view(r)).work
    standalone = [q['ref'] for q in work['questions'] if 'proposal' not in q]
    plain = await manage(r, '名牌確認', lambda x: [{'ref': x['名牌'], 'action': 'approve'}])
    held, tasks_plain, questions_plain = proposals(r)['名牌'], len(r.tasks()), question_states(r)          # snapshot BEFORE any later action
    wrong = await manage(r, '名牌確認，其他疑問沒關係', lambda x: [{'ref': x['名牌'], 'action': 'approve', 'resolved_questions': standalone}])
    junk = await manage(r, '名牌確認', lambda x: [{'ref': x['名牌'], 'action': 'approve', 'resolved_questions': ['wq99']}])
    unchanged = (proposals(r)['名牌']['version'], len(r.tasks()), question_states(r))
    good = await manage(r, '名牌確認，連同那個疑問一起結案', lambda x, q: [{'ref': x['名牌'], 'action': 'approve', 'resolved_questions': q['名牌']}])
    after = question_states(r)
    linked = [k for k, v in after.items() if v[2] is not None]
    ok = ('尚有 1 項未解決的問題' in plain.text and held['state'] == 'ready' and held['version'] == 1 and tasks_plain == 0
          and all(v[0] == 'pending' for v in questions_plain.values())
          and '沒有處理' in wrong.text and '沒有處理' in junk.text and unchanged == (1, 0, questions_plain)
          and '已確認提案「名牌」' in good.text and tasks_by_title(r).get('名牌') and proposals(r)['名牌']['state'] == 'assigned'
          and len(linked) == 1 and after[linked[0]][0] == 'resolved' and after[linked[0]][1] == 2
          and [v[0] for k, v in after.items() if k not in linked] == ['pending'])    # only the confirmed one closed
    return why(ok, plain.text, wrong.text, junk.text, good.text, after)


async def dismissing_a_proposal_closes_its_linked_questions_atomically(r):
    await stored_questions(r)
    ack_post(r)
    out = await manage(r, '名牌先不用', lambda x: [{'ref': x['名牌'], 'action': 'dismiss'}])
    states = question_states(r)
    linked = [k for k, v in states.items() if v[2] is not None]
    ok = ('已駁回提案「名牌」' in out.text and proposals(r)['名牌']['state'] == 'dismissed' and len(linked) == 1
          and states[linked[0]][0] == 'dismissed' and [v[0] for k, v in states.items() if k not in linked] == ['pending'])
    return why(ok, out.text, states)


async def an_overdue_proposal_can_never_become_a_task(r):
    await three_proposals(r)
    r.world.clock.advance(minutes=60 * 24 * 30)                                # the proposals aged past their deadlines
    old = await manage(r, '名牌確認', lambda x: [{'ref': x['名牌'], 'action': 'approve'}])
    newly = await manage(r, '海報明天五點前完成並確認', lambda x: [{'ref': x['海報'], 'action': 'approve', 'deadline_local': LATER}])
    props = proposals(r)
    ok = ('期限已過' in old.text and not r.tasks() and props['名牌']['state'] == 'ready' and props['名牌']['version'] == 1
          and '沒有處理' in newly.text and props['海報']['version'] == 1 and not props['海報']['proposed_due_at'])
    return why(ok, old.text, newly.text, {t: (p['state'], p['version']) for t, p in props.items()})


async def an_owner_without_access_gets_a_paused_task_and_the_public_text_says_nothing(r):
    await three_proposals(r)

    async def deny_owner(db, guild, member, bounded, requested, *, permission_client=None):
        return (SourceAccessResult('deny', 'ACCESS_DENIED_USER') if str(member) == MEMBER else SourceAccessResult('allow', None, tuple(requested)))
    with mock.patch.object(ask_channel, 'check_source_set', deny_owner):
        out = await manage(r, '名牌確認', lambda x: [{'ref': x['名牌'], 'action': 'approve'}])
    task = tasks_by_title(r).get('名牌', {})
    ok = ('已確認提案「名牌」' in out.text and task.get('activation_state') != 'active'
          and not any(w in out.text for w in ('暫停', '權限', '存取', '風險', '提醒')))
    return why(ok, out.text, task.get('activation_state'))


async def a_revoked_requester_gets_no_state_and_nothing_is_written(r):
    await three_proposals(r)
    refs = {p['title']: p['ref'] for p in ((await view(r)).work or {}).get('proposals', [])}

    async def deny_leader(db, guild, member, bounded, requested, *, permission_client=None):
        return (SourceAccessResult('deny', 'ACCESS_DENIED_USER') if str(member) == LEADER else SourceAccessResult('allow', None, tuple(requested)))
    with mock.patch.object(ask_channel, 'check_source_set', deny_leader):
        out = await turn(r, '名牌確認', [(MANAGE, args({'ref': refs['名牌'], 'action': 'approve'}))])
    ok = not r.tasks() and all(p['version'] == 1 for p in proposals(r).values()) and ('無法' in out.text or out.text == 'ok' or not out.result.get('ok'))
    return why(ok, out.text, out.result.get('error_code'))


async def the_list_tool_is_factual_complete_and_leaks_nothing(r):
    await stored_questions(r)
    ack_post(r)
    out = await turn(r, '現在有哪些待確認的提案？', [(LIST, '{}')])
    ids = [p['id'] for p in r.w.rows('SELECT id FROM task_proposals')] + [r.world.team, r.world.source]
    ok = (LIST in r.names and out.text.startswith('待確認的提案（共 2 項）：') and '「名牌」' in out.text and '「海報」' in out.text
          and '〔會議〕' in out.text and '尚有未解決的問題' in out.text and '還缺：期限' in out.text and 'http' not in out.text
          and not any(i in out.text for i in ids) and 'wp' not in out.text and not r.tasks())
    return why(ok, out.text)


async def the_tools_exist_only_for_a_public_message_event(r):
    await three_proposals(r)
    normal = await turn(r, '你好')
    names = set(r.names)
    await turn(r, '再問一次', extra={'message_id': '1'})                         # not the message of its own event
    other = set(r.names)
    await turn(r, '第三次', extra={'message_id': None})                          # no message event at all (slash-like)
    third = set(r.names)
    ok = normal.result.get('ok') and {MANAGE, LIST} <= names and not ({MANAGE, LIST} & other) and not ({MANAGE, LIST} & third)
    return why(ok, sorted(names & {MANAGE, LIST}), sorted(other & {MANAGE, LIST}), sorted(third & {MANAGE, LIST}))


# ------------------------------------------------------------------------------------------------ direct proposal (single ACKed preview)

class ProposalRig(Rig):
    """The plain task rig whose scripted model can call ``manage_proposals`` (only when the request REGISTERED it)."""

    def __init__(self, root):
        super().__init__(root)
        self.steps = {}

    async def create(self, **kw):
        items = kw['input'] if isinstance(kw['input'], list) else [{'role': 'user', 'content': kw['input']}]
        done = any(isinstance(i, dict) and i.get('type') == 'function_call_output' for i in items)
        user = items[0]['content']
        data = json.loads(user) if str(user).startswith('{') else {'question': user, 'requester': {}}
        names = [t.get('name') for t in kw.get('tools', [])]
        step = None if done else self.steps.get(data.get('question'))
        if step is not None and step[0] in names:
            self.calls.append(data.get('question'))
            self.names = names
            name, arguments = step
            call = SimpleNamespace(type='function_call', name=name, arguments=arguments, call_id='call-%d' % len(self.calls), caller=None,
                                   model_dump=lambda **k: {'type': 'function_call', 'name': name, 'call_id': 'x', 'arguments': arguments})
            return SimpleNamespace(status='completed', output=[call], output_text='')
        return await super().create(**kw)


async def a_reply_to_one_acked_direct_preview_approves_exactly_that_proposal(r):
    text = '海報可以由小華在明天下午三點前做'
    r.script[text] = cand('propose', '海報', '小華', '明天下午三點', stance='suggestion', conf='uncertain', hint='2026-12-10 15:00')
    a = await r.say(text, author='31')
    work = (await view(r, LEADER, a.provider)).work or {}
    refs = {p['title']: p['ref'] for p in work.get('proposals', [])}
    question = '就這個，確認'
    r.steps[question] = (MANAGE, args({'ref': refs['海報'], 'action': 'approve'}))
    b = await r.say(question, reply_to=a.provider)
    prop = r.w.rows('SELECT * FROM task_proposals')[0]
    task = r.tasks()[0] if r.tasks() else {}
    again = await r.answer(b.req)
    ok = (work.get('reply', {}).get('kind') == 'proposal' and MANAGE in r.names and '已確認提案「海報」' in b.text and prop['state'] == 'assigned'
          and len(r.tasks()) == 1 and task.get('proposal_id') == prop['id'] and task.get('owner_user_id') == '32'
          and task.get('meeting_id') is None and task.get('id') == origin.assignment_task_id(r.world.team, prop['candidate_key'])
          and again.get('text') == b.text and len(r.tasks()) == 1)               # the exact saved receipt, no second effect
    return why(ok, b.text, again.get('text'), prop['state'])


async def an_explicit_reply_restricts_the_targets_on_the_backend_and_a_stale_one_selects_nothing(r):
    for title, text in (('海報', '海報可以由小華在明天下午三點前做'), ('網站首頁', '網站首頁可以由小華在明天下午三點前做')):
        r.script[text] = cand('propose', title, '小華', '明天下午三點', stance='suggestion', conf='uncertain', hint='2026-12-10 15:00')
    a = await r.say('海報可以由小華在明天下午三點前做', author='31')
    b = await r.say('網站首頁可以由小華在明天下午三點前做', author='31')

    async def reply_manage(question, title, replied):
        refs = {p['title']: p['ref'] for p in ((await view(r, LEADER, replied)).work or {}).get('proposals', [])}
        r.steps[question] = (MANAGE, args({'ref': refs[title], 'action': 'approve'}))
        return await r.say(question, reply_to=replied)
    elsewhere = await reply_manage('這個確認（回覆海報的預覽）', '網站首頁', a.provider)      # the OTHER proposal while replying to 海報's preview
    after_elsewhere = ({t: p['state'] for t, p in proposals(r).items()}, len(r.tasks()))
    chosen = await reply_manage('就這個確認', '海報', a.provider)
    stale = await reply_manage('再確認一次（回覆已過期的預覽）', '網站首頁', a.provider)    # 海報's preview is closed now; 網站首頁 is open
    props = proposals(r)
    ok = ('不在該範圍' in elsewhere.text and after_elsewhere == ({'海報': 'ready', '網站首頁': 'ready'}, 0)
          and '已確認提案「海報」' in chosen.text and props['海報']['state'] == 'assigned'
          and '已過期或已結案' in stale.text and props['網站首頁']['state'] == 'ready' and len(r.tasks()) == 1 and b.provider)
    return why(ok, elsewhere.text, chosen.text, stale.text, {t: p['state'] for t, p in props.items()})


SCENARIOS = (
    ('mixed_batch_promotes_fills_dismisses_separate_receipts', the_leader_mixed_batch_promotes_fills_and_dismisses_with_separate_receipts, MeetingRig),
    ('redelivered_event_replays_exact_receipts_after_fresh_grant', a_redelivered_event_replays_its_receipts_whatever_the_model_now_says, MeetingRig),
    ('leadership_transfer_denies_replay_no_leak', a_leadership_transfer_denies_the_replay_of_the_old_leaders_receipts, MeetingRig),
    ('transfer_denies_whole_mixed_batch_replay', a_transfer_denies_the_whole_replay_of_a_mixed_batch_even_if_a_subset_is_still_theirs, MeetingRig),
    ('proposer_update_replays_exactly', a_proposers_own_update_replays_exactly_after_a_fresh_check, MeetingRig),
    ('failure_after_commit_is_never_retryable', a_failure_after_a_committed_action_is_never_a_retryable_failure, MeetingRig),
    ('changed_batch_of_the_same_command_cannot_act_on_other_proposals', a_concurrent_reprocessing_with_a_changed_batch_cannot_act_on_other_proposals, MeetingRig),
    ('partial_record_replays_only_what_was_done_and_says_so', a_partial_record_replays_only_what_was_done_and_says_so, MeetingRig),
    ('roles_update_approve_dismiss', roles_decide_who_may_update_approve_or_dismiss, MeetingRig),
    ('member_cannot_approve_or_dismiss', a_member_cannot_approve_or_dismiss_even_their_own_proposal, MeetingRig),
    ('forged_or_foreign_refs_act_on_nothing', forged_or_foreign_refs_act_on_nothing_and_create_nothing, MeetingRig),
    ('owner_from_message_and_atomic_missing', owner_must_come_from_the_message_and_incomplete_approval_is_atomic, MeetingRig),
    ('failed_approval_leaves_no_half_update', a_failed_approval_leaves_no_half_applied_update, MeetingRig),
    ('open_question_blocks_unless_scoped_confirmation_covers_it', a_linked_open_question_blocks_unless_a_scoped_confirmation_covers_it, MeetingRig),
    ('dismiss_closes_linked_questions_atomically', dismissing_a_proposal_closes_its_linked_questions_atomically, MeetingRig),
    ('overdue_never_becomes_a_task', an_overdue_proposal_can_never_become_a_task, MeetingRig),
    ('owner_without_access_paused_and_silent', an_owner_without_access_gets_a_paused_task_and_the_public_text_says_nothing, MeetingRig),
    ('revoked_requester_nothing_written', a_revoked_requester_gets_no_state_and_nothing_is_written, MeetingRig),
    ('list_tool_factual_complete_no_leak', the_list_tool_is_factual_complete_and_leaks_nothing, MeetingRig),
    ('tools_only_for_public_message_event', the_tools_exist_only_for_a_public_message_event, MeetingRig),
    ('reply_to_acked_direct_preview_approves_that_proposal', a_reply_to_one_acked_direct_preview_approves_exactly_that_proposal, ProposalRig),
    ('explicit_reply_restricts_targets_stale_reply_selects_nothing', an_explicit_reply_restricts_the_targets_on_the_backend_and_a_stale_one_selects_nothing, ProposalRig),
)


async def walkthrough(root):
    checks = []

    def record(name, outcome, error=None):
        ok, facts = outcome if isinstance(outcome, tuple) else (bool(outcome), [])
        checks.append({'name': name, 'passed': ok, **({'facts': facts} if not ok else {}), **({'error': error} if error else {})})
    record('contract_strict_bounded_factual_text', contract_checks())      # (the pure checks need no rig)
    for index, (name, scenario, rig_class) in enumerate(SCENARIOS):
        try:
            rig = rig_class(Path(root) / f'w{index}')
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
            {k: v for k, v in check.items() if k not in ('name', 'passed')}, ensure_ascii=True, default=str)))
    passed = all(c['passed'] for c in checks)
    print(json.dumps({'passed': passed, 'checks': len(checks)}))
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
