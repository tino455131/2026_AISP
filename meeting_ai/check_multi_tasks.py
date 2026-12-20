"""P0-B offline check: ONE message -> several independent tasks / proposals (channel ``create_tasks_batch`` and meeting TOOL03).

    ./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_multi_tasks

Real flows on a temporary SQLite DB (the rigs of ``check_text_meeting`` / ``check_meeting_summary`` / ``check_proposal_tools``): the REAL
ingress (``ask_channel._answer_request``), the REAL meeting commit (``meeting_summary.run_one``) and the REAL P61 approval. Only the edges
are fakes: the scripted model (it picks the native function call per question text), Discord REST / ACL, the simulated outbox ACK. No
network, no key, no live call. Exit code 0 only if every named check passes.
"""
import asyncio
import json
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from team_storage import task_batch, task_origin as origin, task_proposals as tp
from team_storage.common import StorageError
from . import ask_channel, meeting_summary, native_stub, task_batch_flow
from .check_task_semantic import cand
from .task_nl_runtime import T
from .check_meeting_summary import DESIGN, ended, job, mk, plan_of, public, services
from .check_proposal_tools import manage
from .check_task_foundation import BOT, THIRD
from .check_task_resolution_runtime import LEADER
from .check_task_semantic import why
from .check_text_meeting import MEMBER, OTHER, MeetingRig, turn

BATCH = 'create_tasks_batch'
LEAD = '<@32> 做海報，明天下午三點前；<@33> 寫講稿，後天下午五點前'
DUE_1, DUE_2 = '2026-12-10 15:00', '2026-12-11 17:00'


def item(title, *, owner=None, due_text=None, due=None, stance='directive', conf='clear', owner_ref=None, deferred=False):
    return {'title': title, 'owner_reference': owner, 'owner_ref': owner_ref, 'deadline_text': due_text, 'deadline_local': due,
            'stance': stance, 'confidence': conf, 'deadline_deferred': deferred}


def batch(*items):
    return (BATCH, json.dumps({'items': list(items)}, ensure_ascii=False))


def lead_items():
    return (item('做海報', owner='<@32>', due_text='明天下午三點前', due=DUE_1), item('寫講稿', owner='<@33>', due_text='後天下午五點前', due=DUE_2))


def base_of(r, mid):
    return tp.command_key(r.world.team, r.world.source, mid)


def slot_in(raw, fragment):
    at = raw.index(fragment)
    return task_batch.slot_of(at, at + len(fragment))


def child_id(r, mid, raw, fragment):
    return origin.assignment_task_id(r.world.team, base_of(r, mid) + ':' + slot_in(raw, fragment))


def manifests(r):
    return r.w.rows("SELECT * FROM operation_requests WHERE tool_name='task_batch_manifest_v1'")


def by_title(rows):
    return {x['title']: x for x in rows}


def props(r):
    return by_title(r.w.rows('SELECT * FROM task_proposals'))


# ------------------------------------------------------------------------------------------------ channel

async def ordinary_multi_creates_distinct_tasks_with_their_own_owners_and_deadlines(r):
    out = await turn(r, LEAD, [batch(*lead_items())])
    raw = f'<@{BOT}> {LEAD}'
    tasks = by_title(r.tasks())
    ok = (out.result.get('ok') and BATCH in r.names and set(tasks) == {'做海報', '寫講稿'} and not props(r) and len(manifests(r)) == 1
          and tasks['做海報']['owner_user_id'] == OTHER and tasks['寫講稿']['owner_user_id'] == THIRD
          and tasks['做海報']['due_at'].startswith('2026-12-10T07:00') and tasks['寫講稿']['due_at'].startswith('2026-12-11T09:00')
          and tasks['做海報']['id'] == child_id(r, out.mid, raw, '做海報') and tasks['寫講稿']['id'] == child_id(r, out.mid, raw, '寫講稿')
          and out.text.count('已建立正式任務') == 2 and '做海報' in out.text and '寫講稿' in out.text and out.text.startswith('這則訊息已拆成 2 項'))
    return why(ok, out.text, sorted(tasks), len(manifests(r)))


async def the_same_volunteer_with_two_jobs_gets_two_separate_review_proposals(r):
    text = '我來做海報，也會寫講稿'
    out = await turn(r, text, [batch(item('做海報', owner_ref='u1', stance='suggestion', conf='uncertain'),
                                     item('寫講稿', owner_ref='u1', stance='suggestion', conf='uncertain'))], author=MEMBER)
    p = props(r)
    keys = sorted(x['candidate_key'] for x in p.values())
    ok = (out.result.get('ok') and not r.tasks() and set(p) == {'做海報', '寫講稿'} and all(x['proposed_owner_user_id'] == MEMBER for x in p.values())
          and all(x['proposed_by'] == MEMBER and x['state'] == 'needs_clarification' for x in p.values())
          and len(set(keys)) == 2 and all(k.startswith(base_of(r, out.mid) + ':b') for k in keys) and out.text.count('待確認提案') == 2)
    return why(ok, out.text, {t: (x['proposed_owner_user_id'], x['state']) for t, x in p.items()}, keys)


async def an_incomplete_job_is_its_own_proposal_and_an_unanchored_one_is_reported_not_dropped(r):
    text = '<@32> 做海報，明天下午三點前；另外整理報表'
    out = await turn(r, text, [batch(item('做海報', owner='<@32>', due_text='明天下午三點前', due=DUE_1),
                                     item('整理報表', stance='suggestion', conf='uncertain'),
                                     item('寫講稿', owner='<@33>'))])          # the third title does not occur in the original
    tasks, p = by_title(r.tasks()), props(r)
    ok = (set(tasks) == {'做海報'} and set(p) == {'整理報表'} and p['整理報表']['state'] == 'needs_clarification'
          and len(manifests(r)) == 1 and len(json.loads(manifests(r)[0]['result_json'])['slots']) == 2
          and '找不到唯一對應的原文片段' in out.text and '第 3 項' in out.text and '寫講稿' not in out.text and out.text.startswith('這則訊息已拆成 2 項'))
    return why(ok, out.text, sorted(tasks), sorted(p))


async def overlapping_anchors_are_clarified_and_never_guessed_but_the_rest_still_works(r):
    text = '請整理海報資料，<@33> 寫講稿，後天下午五點前'
    out = await turn(r, text, [batch(item('整理海報', stance='suggestion', conf='uncertain'), item('海報資料', stance='suggestion', conf='uncertain'),
                                     item('寫講稿', owner='<@33>', due_text='後天下午五點前', due=DUE_2))])
    ok = (set(by_title(r.tasks())) == {'寫講稿'} and not props(r) and out.text.count('重複或重疊') == 2 and '第 1 項' in out.text
          and '第 2 項' in out.text and len(json.loads(manifests(r)[0]['result_json'])['slots']) == 1)
    return why(ok, out.text, sorted(by_title(r.tasks())), sorted(props(r)))


async def a_redelivery_or_a_different_resplit_never_duplicates_replaces_or_calls_the_model(r):
    out = await turn(r, LEAD, [batch(*lead_items())])
    tasks, calls = r.tasks(), len(r.calls)
    r.plan[LEAD] = [batch(item('做海報', owner='<@32>', due_text='明天下午三點前', due=DUE_1))]      # a model that would now split it otherwise
    again = await r.answer(out.req)
    other = await turn(r, LEAD, [batch(item('寫講稿', owner='<@33>', due_text='後天下午五點前', due=DUE_2),
                                       item('做海報', owner='<@32>', due_text='明天下午三點前', due=DUE_1))], mid=out.mid, post=False, ack=False)
    shown = all('做海報' in t and '寫講稿' in t and t.startswith('這則訊息已拆成 2 項') for t in (out.text, again.get('text', ''), other.text))
    ok = (shown and r.tasks() == tasks and len(r.tasks()) == 2 and len(r.calls) == calls and len(manifests(r)) == 1
          and not props(r))                                   # (the saved reply or the rows-built one: either way the SAME two rows)
    return why(ok, out.text, again.get('text'), other.text, len(r.tasks()), len(r.calls) - calls)


async def the_frozen_manifest_and_the_single_batch_rule_are_enforced_by_storage(r):
    out = await turn(r, LEAD, [batch(*lead_items())])
    base, team = base_of(r, out.mid), r.world.team

    def code(fn):
        try:
            fn()
        except StorageError as exc:
            return exc.error_code
        return None
    with r.store.connection(write=True) as c:
        record = task_batch.read_manifest(r.store, c, team, base)
        slots = record['slots']
        same = task_batch.freeze(r.store, c, team, LEADER, base, slots, record['content_digest'])[1] is False
        shape = code(lambda: task_batch.freeze(r.store, c, team, LEADER, base, slots[:1], record['content_digest']))
        digest = code(lambda: task_batch.freeze(r.store, c, team, LEADER, base, slots, 'other'))
        actor = code(lambda: task_batch.freeze(r.store, c, team, MEMBER, base, slots, record['content_digest']))
        overlap = code(lambda: task_batch.freeze(r.store, c, team, LEADER, 'free-base', ['b0-5', 'b3-8'], 'd'))
        plain = code(lambda: task_batch.assert_unbatched(r.store, c, team, base))
        other_plain = code(lambda: task_batch.assert_unbatched(r.store, c, team, 'free-base'))
        unfrozen = code(lambda: task_batch.require_slot(r.store, c, team, base, 'b900-905'))
        forged = code(lambda: task_batch.split_root(base + ':not-a-slot'))
    ok = (len(slots) == 2 and same and shape == digest == actor == 'VERSION_CONFLICT' and overlap == 'INVALID_ARGUMENT'
          and plain == 'VERSION_CONFLICT' and other_plain is None and unfrozen == 'INVALID_EVIDENCE' and forged == 'INVALID_EVIDENCE')
    return why(ok, same, shape, digest, actor, overlap, plain, other_plain, unfrozen, forged)


async def the_leader_approves_each_sibling_separately_even_with_the_same_owner_and_deadline(r):
    text = '我來做海報，也會寫講稿'
    out = await turn(r, text, [batch(item('做海報', owner_ref='u1', stance='suggestion', conf='uncertain'),
                                     item('寫講稿', owner_ref='u1', stance='suggestion', conf='uncertain'))], author=MEMBER)
    before = props(r)
    later = '2026-12-20 17:00'
    first = await manage(r, '做海報確認，期限十二月二十號下午五點', lambda x: [{'ref': x['做海報'], 'action': 'approve', 'deadline_local': later}])
    mid = {t: (p['state'], p['version']) for t, p in props(r).items()}
    second = await manage(r, '寫講稿也確認，期限十二月二十號下午五點', lambda x: [{'ref': x['寫講稿'], 'action': 'approve', 'deadline_local': later}])
    p, tasks = props(r), by_title(r.tasks())
    ok = (len(before) == 2 and '已確認提案「做海報」' in first.text and '已確認提案「寫講稿」' in second.text
          and mid['做海報'][0] == 'assigned' and mid['寫講稿'][0] == 'needs_clarification'          # approving one sibling leaves the other untouched
          and {t: x['state'] for t, x in p.items()} == {'做海報': 'assigned', '寫講稿': 'assigned'} and set(tasks) == {'做海報', '寫講稿'}
          and tasks['做海報']['id'] != tasks['寫講稿']['id'] and all(tasks[t]['owner_user_id'] == MEMBER for t in tasks)
          and all(tasks[t]['id'] == origin.assignment_task_id(r.world.team, p[t]['candidate_key']) and tasks[t]['proposal_id'] == p[t]['id'] for t in tasks)
          and all(tasks[t]['due_at'].startswith('2026-12-20T09:00') for t in tasks))             # same owner AND same deadline: still two tasks
    return why(ok, first.text, second.text, {t: x['state'] for t, x in p.items()}, sorted(tasks))


async def denial_question_and_quote_items_are_reported_never_written_and_never_frozen(r):
    text = '<@32> 做海報，明天下午三點前；<@33> 不用寫講稿'
    out = await turn(r, text, [batch(item('做海報', owner='<@32>', due_text='明天下午三點前', due=DUE_1),
                                     item('寫講稿', owner='<@33>', stance='other'))])
    slots = json.loads(manifests(r)[0]['result_json'])['slots']
    only = await turn(r, '誰來寫講稿？', [batch(item('寫講稿', stance='other'), item('誰來', stance='other'))])
    ok = (set(by_title(r.tasks())) == {'做海報'} and not props(r) and len(manifests(r)) == 1 and len(slots) == 1
          and '第 2 項' in out.text and '否定、詢問、引述' in out.text and len(r.tasks()) == 1
          and '沒有建立任何任務或提案' in only.text and '第 1 項' in only.text and '第 2 項' in only.text)      # nothing frozen for an all-"other" message
    return why(ok, out.text, only.text, len(manifests(r)))


async def the_same_deadline_phrase_may_repeat_verbatim_for_each_job(r):
    text = '<@32> 做海報，明天下午三點前；<@33> 寫講稿，明天下午三點前'
    out = await turn(r, text, [batch(item('做海報', owner='<@32>', due_text='明天下午三點前', due=DUE_1),
                                     item('寫講稿', owner='<@33>', due_text='明天下午三點前', due=DUE_1))])
    tasks = by_title(r.tasks())
    ok = (set(tasks) == {'做海報', '寫講稿'} and all(t['due_at'].startswith('2026-12-10T07:00') for t in tasks.values())
          and tasks['做海報']['owner_user_id'] == OTHER and tasks['寫講稿']['owner_user_id'] == THIRD and not props(r))
    return why(ok, out.text, sorted(tasks))


async def a_failed_read_back_after_the_commit_never_says_nothing_was_created(r):
    with mock.patch.object(task_batch_flow, 'clock_for', side_effect=RuntimeError('read-back')):
        out = await turn(r, LEAD, [batch(*lead_items())])
    ok = (len(r.tasks()) == 2 and out.result.get('ok') and '無法完整讀回' in out.text and '沒有建立任何' not in out.text
          and len(manifests(r)) == 1)
    return why(ok, out.text, len(r.tasks()))


async def an_outer_timeout_after_the_commit_is_reported_as_unconfirmed_never_as_nothing_happened(r):
    real = task_batch.commit_group

    def slow(*args, **kwargs):
        done = real(*args, **kwargs)           # the write COMMITS ...
        time.sleep(2.5)                        # ... and the thread is still busy when the request's own timeout fires
        return done
    with mock.patch.object(ask_channel, 'ASK_TIMEOUT', 1.5), mock.patch.object(task_batch, 'commit_group', slow):
        out = await turn(r, LEAD, [batch(*lead_items())])
    await asyncio.sleep(3.0)
    ok = (out.result.get('ok') is False and out.result.get('error_code') == ask_channel.TASK_CHANGE_UNCONFIRMED
          and len(r.tasks()) == 2 and not out.provider)
    return why(ok, out.result, len(r.tasks()))


async def a_reply_to_a_batch_receipt_resolves_to_no_object_and_ordinary_replies_are_untouched(r):
    out = await turn(r, LEAD, [batch(*lead_items())])
    plain = await turn(r, '你好')
    tasks, calls = r.tasks(), len(r.calls)
    reply = await turn(r, '海報那個改成後天', None, extra={'reply_to_message_id': out.provider})
    ordinary = await turn(r, '謝謝', None, extra={'reply_to_message_id': plain.provider})
    ok = (out.provider and plain.provider and reply.text == T['reply_batch'] and len(r.calls) == calls + 1 and ordinary.text != T['reply_batch']
          and r.tasks() == tasks and not props(r) and not any(w in reply.text for w in ('海報', '講稿', '<@')))
    return why(ok, reply.text, ordinary.text, len(r.calls) - calls)


async def a_reply_to_an_unsealed_batch_receipt_fails_closed_too(r):
    with mock.patch.object(task_batch, 'bind_receipt', side_effect=StorageError('INVALID_EVIDENCE')):      # the seal failed after the reply
        out = await turn(r, LEAD, [batch(*lead_items())])
    plain = await turn(r, '你好')
    tasks, calls = r.tasks(), len(r.calls)
    reply = await turn(r, '海報那個改成後天', None, extra={'reply_to_message_id': out.provider})
    ordinary = await turn(r, '謝謝', None, extra={'reply_to_message_id': plain.provider})
    ok = (out.provider and not r.w.rows("SELECT 1 FROM operation_requests WHERE tool_name='task_batch_receipt_v1'")
          and reply.text == T['reply_blocked'] and len(r.calls) == calls + 1 and ordinary.text != T['reply_blocked']
          and r.tasks() == tasks and not any(w in reply.text for w in ('海報', '講稿', '<@')))
    return why(ok, reply.text, ordinary.text, len(r.calls) - calls)


async def a_reply_bound_to_one_proposal_never_offers_the_batch_function(r):
    text = '海報可以由小華在明天下午三點前做'
    task = cand('propose', '海報', '小華', '明天下午三點', stance='suggestion', conf='uncertain', hint=DUE_1)['task_candidate']
    prop = await turn(r, text, [('create_task_proposal', json.dumps(native_stub.task_arguments(task), ensure_ascii=False))], author=MEMBER)
    first_names = list(r.names)
    await turn(r, '改成後天下午五點', None, author=MEMBER, extra={'reply_to_message_id': prop.provider})
    ok = prop.provider and BATCH in first_names and BATCH not in r.names and 'update_task' not in r.names
    return why(ok, first_names, r.names)


# ------------------------------------------------------------------------------------------------ meeting (TOOL03) + the same origin in chat

MEETING_LINE = (LEADER, LEAD)


def two_assignments(P, E):
    return [], [mk('assign', [E(1)], title='做海報', owner_ref=P(OTHER), requested_by_ref=P(LEADER), deadline_local='2026-12-20 17:00'),
                mk('assign', [E(1)], title='寫講稿', owner_ref=P(THIRD), requested_by_ref=P(LEADER), deadline_local='2026-12-21 17:00')]


async def the_meeting_splits_one_message_by_verbatim_anchors_and_the_chat_then_adds_nothing(r):
    _s, _e, mids = await ended(r, [MEETING_LINE])
    out = await meeting_summary.run_one(r.store, services(r, plan_of(two_assignments))[0])
    tasks, done = by_title(r.tasks()), job(r)
    first_ids = {t: x['id'] for t, x in tasks.items()}
    ok_meeting = (out.get('state') == 'completed' and set(tasks) == {'做海報', '寫講稿'} and not props(r) and len(manifests(r)) == 1
                  and tasks['做海報']['owner_user_id'] == OTHER and tasks['寫講稿']['owner_user_id'] == THIRD
                  and tasks['做海報']['id'] == child_id(r, mids[0], LEAD, '做海報') and tasks['寫講稿']['id'] == child_id(r, mids[0], LEAD, '寫講稿')
                  and done['state'] == 'completed' and len(public(r)) == 1 and '做海報' in public(r)[0]['content'])
    again = await meeting_summary.run_one(r.store, services(r, plan_of(two_assignments))[0])
    calls = len(r.calls)
    chat = await turn(r, LEAD, [batch(item('做海報', owner='<@32>'), item('寫講稿', owner='<@33>'))], mid=mids[0], post=False)   # the SAME origin, in chat
    ok_chat = (again == {'idle': True} and len(r.calls) == calls and {t: x['id'] for t, x in by_title(r.tasks()).items()} == first_ids
               and len(r.tasks()) == 2 and not props(r) and chat.text.startswith('這則訊息已拆成 2 項') and '做海報' in chat.text and len(manifests(r)) == 1)
    return why(ok_meeting and ok_chat, out, sorted(tasks), chat.text, len(r.tasks()))


async def a_meeting_whose_split_differs_from_the_frozen_one_writes_nothing(r):
    _s, _e, mids = await ended(r, [MEETING_LINE])
    with r.store.connection(write=True) as c:               # the chat (or an earlier run) already froze ANOTHER shape for this origin message
        task_batch.freeze(r.store, c, r.world.team, LEADER, base_of(r, mids[0]), ['b0-2', 'b3-5'], 'x')
    out = await meeting_summary.run_one(r.store, services(r, plan_of(two_assignments))[0])
    ok = out.get('state') == 'completed' and not r.tasks() and not props(r) and len(manifests(r)) == 1
    return why(ok, out, len(r.tasks()), len(props(r)))


async def two_meeting_items_without_distinct_verbatim_anchors_still_ask_instead_of_guessing(r):
    await ended(r, [(LEADER, f'<@{MEMBER}> 請在 2026-12-20 17:00 前{DESIGN}')])
    def plan(P, E):
        return [], [mk('assign', [E(1)], title=DESIGN, owner_ref=P(MEMBER), requested_by_ref=P(LEADER), deadline_local='2026-12-20 17:00'),
                    mk('propose_task', [E(1)], title='另一件事')]          # the second "task" has no source anchor: an invented fan-out
    out = await meeting_summary.run_one(r.store, services(r, plan_of(plan))[0])
    text = (public(r) or [{'content': ''}])[0]['content']
    return why(out.get('state') == 'completed' and not r.tasks() and not props(r) and not manifests(r) and '同一則訊息' in text, out, text[:120])


SCENARIOS = (
    ('ordinary_multi_distinct_owners_and_deadlines', ordinary_multi_creates_distinct_tasks_with_their_own_owners_and_deadlines),
    ('same_volunteer_two_jobs_two_proposals', the_same_volunteer_with_two_jobs_gets_two_separate_review_proposals),
    ('incomplete_is_its_own_proposal_unanchored_is_reported', an_incomplete_job_is_its_own_proposal_and_an_unanchored_one_is_reported_not_dropped),
    ('overlapping_anchors_clarified_rest_works', overlapping_anchors_are_clarified_and_never_guessed_but_the_rest_still_works),
    ('redelivery_and_resplit_never_duplicate', a_redelivery_or_a_different_resplit_never_duplicates_replaces_or_calls_the_model),
    ('frozen_manifest_and_single_batch_rule_in_storage', the_frozen_manifest_and_the_single_batch_rule_are_enforced_by_storage),
    ('siblings_approved_separately_same_owner_and_due', the_leader_approves_each_sibling_separately_even_with_the_same_owner_and_deadline),
    ('other_stance_items_reported_never_written_never_frozen', denial_question_and_quote_items_are_reported_never_written_and_never_frozen),
    ('same_deadline_phrase_may_repeat_verbatim', the_same_deadline_phrase_may_repeat_verbatim_for_each_job),
    ('failed_read_back_never_says_nothing_created', a_failed_read_back_after_the_commit_never_says_nothing_was_created),
    ('outer_timeout_after_commit_is_unconfirmed', an_outer_timeout_after_the_commit_is_reported_as_unconfirmed_never_as_nothing_happened),
    ('reply_to_batch_receipt_resolves_to_no_object', a_reply_to_a_batch_receipt_resolves_to_no_object_and_ordinary_replies_are_untouched),
    ('reply_to_unsealed_batch_receipt_fails_closed', a_reply_to_an_unsealed_batch_receipt_fails_closed_too),
    ('bound_single_proposal_never_offers_batch', a_reply_bound_to_one_proposal_never_offers_the_batch_function),
    ('meeting_split_then_chat_same_origin_no_duplicate', the_meeting_splits_one_message_by_verbatim_anchors_and_the_chat_then_adds_nothing),
    ('meeting_with_other_shape_than_frozen_writes_nothing', a_meeting_whose_split_differs_from_the_frozen_one_writes_nothing),
    ('meeting_without_distinct_anchors_still_collides', two_meeting_items_without_distinct_verbatim_anchors_still_ask_instead_of_guessing),
)


async def walkthrough(root):
    checks = []

    def record(name, outcome, error=None):
        ok, facts = outcome if isinstance(outcome, tuple) else (bool(outcome), [])
        checks.append({'name': name, 'passed': ok, **({'facts': facts} if not ok else {}), **({'error': error} if error else {})})
    for index, (name, scenario) in enumerate(SCENARIOS):
        try:
            rig = MeetingRig(Path(root) / f'w{index}')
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
