"""P54 regression: only OPEN tasks take part in duplicate comparison for NEW work (offline, real SQLite, synthetic data).

    ./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_task_duplicates

Real ``ask_channel._answer_request`` path (the P52 ``Chat`` rig: a scripted MODEL picks tools; the backend never reads wording).
Checked: the single status policy; a recurring assignment after a completed or a cancelled task with ``new_task=false`` is created;
an open or blocked task (even overdue) still blocks unless the model flags ``new_task``; an open + closed pair blocks; a same-event
replay after the task was closed does not duplicate; a task that becomes open between draft and the final write blocks AT the
write; closed tasks stay in the catalog, referable and explicitly reopenable; an incomplete (capped) catalog full of closed tasks
never vetoes clear new work; instructions and the stale refusal text. Exit code 0 only if every named check passes.
"""
import asyncio
import json
import sys
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from team_storage import task_ops as ops, task_status
from team_storage.common import utc
from . import task_nl_runtime
from .check_task_reference import Chat, REFERENCE_TOOL, ref_of, request, _items
from .check_task_resolution_runtime import LEADER
from .check_task_semantic import cand, why
from .meeting_tools.contract import DATA_NOTE
from .native_stub import task_arguments, task_tool_for
from .task_services import REFERENCE_INSTRUCTIONS, TASK_TOOL_GUIDE

TITLE = '每週週報'
TEXT = '每週週報交給小華，期限明天 15:00'
ASSIGN = request('assign', TITLE, '小華', '明天 15:00', hint='2026-12-10 15:00')


def put(r, title, *, status=None, days=3, due_ago=None):
    """A stored task (real low-level API), optionally moved to ``status`` / an overdue date. Same title twice is fine."""
    due = r.world.clock() + timedelta(days=days)
    task = r.store.assign_task(r.world.team, LEADER, title, title, '32', utc(due), source_ids=(r.world.source,),
                               assignment_event_key=f'seed-{title}-{len(r.tasks())}', owner_source_access='allow')
    move(r, task['id'], status, due_ago)
    return task['id']


def move(r, task_id, status=None, due_ago=None):
    sets, args = ['version=version+1'], []
    if status:
        sets.append('status=?')
        args.append(status)
        if status in ('completed', 'cancelled'):
            sets.append(('completed_at' if status == 'completed' else 'cancelled_at') + '=?')
            args.append(r.store.now())
    if due_ago is not None:
        sets.append('due_at=?')
        args.append(utc(r.world.clock() - timedelta(days=due_ago)))
    with r.store.connection(write=True) as c:
        c.execute('UPDATE tasks SET ' + ','.join(sets) + ' WHERE id=?', (*args, task_id))


def count(r, title=TITLE):
    return len([t for t in r.tasks() if t['title'] == title])


def statuses(r, title=TITLE):
    return sorted(t['status'] for t in r.tasks() if t['title'] == title)


async def recurring_after_completed_or_cancelled_creates_a_new_task(r):
    out = []
    for title, status, hour in ((TITLE, 'completed', 15), ('月報', 'cancelled', 16)):
        put(r, title, status=status)
        text = f'{title}交給小華，期限明天 {hour}:00'
        r.plan[text] = request('assign', title, '小華', f'明天 {hour}:00', hint=f'2026-12-10 {hour}:00')   # new_task=false
        await r.say(text)
        out.append(statuses(r, title))
    return why(out == [['completed', 'in_progress'], ['cancelled', 'in_progress']], out)


async def open_or_blocked_even_overdue_still_blocks_unless_explicitly_separate(r):
    put(r, TITLE, status='blocked', due_ago=5)                      # blocked AND overdue
    put(r, '週會', status=None, due_ago=3)                          # in_progress AND overdue
    r.plan[TEXT] = ASSIGN
    refusal = await r.say(TEXT)
    blocked = count(r)
    # a blocked task is NOT "進行中": the receipt is the short generic one and asks for no magic wording
    receipt = (task_nl_runtime.T['existing'] in refusal.text and '進行中' not in refusal.text and '另一個' not in refusal.text
               and '明確說明' not in refusal.text)
    other = '週會交給小華，期限明天 16:00'
    r.plan[other] = request('assign', '週會', '小華', '明天 16:00', hint='2026-12-10 16:00')
    await r.say(other)
    overdue = count(r, '週會')
    sep = '另外再開一個每週週報交給小華，期限明天 17:00'
    r.plan[sep] = request('assign', TITLE, '小華', '明天 17:00', hint='2026-12-10 17:00', new_task=True)
    await r.say(sep)
    return why((blocked, overdue, count(r)) == (1, 1, 2) and receipt, blocked, overdue, count(r), refusal.text)


async def open_and_closed_pair_blocks_and_new_task_overrides(r):
    put(r, TITLE, status='completed')
    put(r, TITLE)
    r.plan[TEXT] = ASSIGN
    await r.say(TEXT)
    blocked = count(r)
    sep = '再開一個每週週報交給小華，期限明天 16:00'
    r.plan[sep] = request('assign', TITLE, '小華', '明天 16:00', hint='2026-12-10 16:00', new_task=True)
    await r.say(sep)
    return why((blocked, count(r)) == (2, 3), blocked, count(r))


async def same_event_replay_after_closure_does_not_duplicate(r):
    r.plan[TEXT] = ASSIGN
    a = await r.say(TEXT)
    made = [t for t in r.tasks() if t['title'] == TITLE]
    if len(made) == 1:
        move(r, made[0]['id'], 'completed')
    replay = await r.answer(a.req)                                    # the SAME event again, the task is closed now
    return why(len(made) == 1 and count(r) == 1 and statuses(r) == ['completed'], statuses(r), replay.get('text', ''))


async def task_opened_between_draft_and_final_write_blocks_at_the_write(r):
    put(r, '影片拍攝', status='completed')
    text = '把影片拍攝交給小華，期限明天早上九點'
    draft = cand('assign', '影片拍攝', '小華', '明天早上九點', hint='2026-12-10 09:00')['task_candidate']
    r.plan[text] = (task_tool_for(draft), task_arguments(draft))        # the native assign_task call (not single_action: a draft)
    a = await r.say(text)                                              # only a closed twin exists: a draft is allowed
    drafted = '任務草稿' in a.text and count(r, '影片拍攝') == 1
    put(r, '影片拍攝')                                                  # an open twin appears before the check mark
    b = await r.say('✅', reply_to=a.provider, bare=True)
    return why(drafted and count(r, '影片拍攝') == 2 and statuses(r, '影片拍攝') == ['completed', 'in_progress']
               and '已建立正式任務' not in b.text, a.text, b.text, statuses(r, '影片拍攝'))


async def closed_tasks_stay_listed_referable_and_explicitly_reopenable(r):
    tid = put(r, '年度盤點', status='completed')
    ask = '年度盤點後來怎麼樣了'
    r.plan[ask] = (REFERENCE_TOOL, ref_of('年度盤點'))
    a = await r.say(ask)
    shown = [i for i in _items(r.state) if i['title'] == '年度盤點']
    due = utc(r.world.clock() + timedelta(days=5))
    reopen = '請重新開啟年度盤點'
    r.plan[reopen] = ('update_task', lambda s: {**ref_of('年度盤點')(s), 'action': 'reopen', 'new_owner_mention': None, 'due_at': due})
    b = await r.say(reopen)
    row = r.w.rows('SELECT status FROM tasks WHERE id=?', tid)[0]
    return why(shown and shown[0].get('status') == 'completed' and '年度盤點' in a.text and '已完成' in a.text
               and row['status'] == 'in_progress' and len(r.tasks()) == 1, a.text, b.text, row)


async def incomplete_catalog_of_closed_tasks_never_vetoes_clear_new_work(r):
    for n in range(26):
        put(r, f'舊任務{n:02d}', days=n + 1)
    with r.store.connection(write=True) as c:
        c.execute("UPDATE tasks SET status='completed',completed_at=?,version=version+1", (r.store.now(),))
    text = '新專案交給小華，期限明天 15:00'
    r.plan[text] = request('assign', '新專案', '小華', '明天 15:00', hint='2026-12-10 15:00')
    await r.say(text)
    block = (r.state or {}).get('task_candidates', {})
    return why(block.get('complete') is False and count(r, '新專案') == 1 and len(r.tasks()) == 27, block.get('complete'), len(r.tasks()))


def one_policy_and_clear_instructions():
    text = task_nl_runtime.T['existing']
    return why(ops.OPEN is task_status.OPEN and ops.CLOSED is task_status.CLOSED and ops.STATUSES == task_status.STATUSES
               and task_status.DUPLICATE_STATUSES == ('in_progress', 'blocked') == ops.OPEN
               and all(w not in task_nl_runtime.T[k] for k in ('existing', 'update') for w in ('不支援', '尚未支援', 'update_task', 'new_task', '進行中', '另一個'))
               and all('completed' in s and 'in_progress' in s for s in (REFERENCE_INSTRUCTIONS, DATA_NOTE))
               and 'in_progress' in TASK_TOOL_GUIDE, text)


SCENARIOS = (
    ('recurring_assignment_after_completed_or_cancelled_creates_a_new_task', recurring_after_completed_or_cancelled_creates_a_new_task),
    ('open_or_blocked_even_overdue_blocks_unless_new_task_is_explicit', open_or_blocked_even_overdue_still_blocks_unless_explicitly_separate),
    ('open_plus_closed_pair_blocks_and_explicit_separate_creates', open_and_closed_pair_blocks_and_new_task_overrides),
    ('same_event_replay_after_closure_does_not_duplicate', same_event_replay_after_closure_does_not_duplicate),
    ('open_twin_after_draft_blocks_at_the_final_write', task_opened_between_draft_and_final_write_blocks_at_the_write),
    ('closed_tasks_stay_listed_referable_and_explicitly_reopenable', closed_tasks_stay_listed_referable_and_explicitly_reopenable),
    ('incomplete_catalog_of_closed_tasks_never_vetoes_clear_new_work', incomplete_catalog_of_closed_tasks_never_vetoes_clear_new_work),
)


async def walkthrough(root):
    checks = []

    def record(name, outcome, error=None):
        ok, facts = outcome if isinstance(outcome, tuple) else (bool(outcome), [])
        checks.append({'name': name, 'passed': ok, **({'facts': facts} if not ok else {}), **({'error': error} if error else {})})
    record('one_status_policy_and_clear_instructions_without_stale_refusal', one_policy_and_clear_instructions())
    for index, (name, scenario) in enumerate(SCENARIOS):
        try:
            rig = Chat(Path(root) / f'w{index}')
            with rig.patches():
                record(name, await scenario(rig))
        except Exception as exc:                     # type + short message only: offline fixtures, no secrets
            record(name, (False, []), f'{type(exc).__name__}: {str(exc)[:200]}')
    return checks


def main():
    with TemporaryDirectory() as root:
        checks = asyncio.run(walkthrough(root))
    for check in checks:
        print(('PASS ' if check['passed'] else 'FAIL ') + check['name'] + ('' if check['passed'] else ' ' + json.dumps(
            {k: v for k, v in check.items() if k not in ('name', 'passed')}, ensure_ascii=True)))
    passed = all(c['passed'] for c in checks)
    print(json.dumps({'all_passed': passed, 'checks': len(checks)}))
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
