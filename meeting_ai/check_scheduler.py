"""P22 regression: the persistent task reminder planner/dispatcher (``team_storage.scheduler``) on REAL stores.

Synthetic temp databases only: no network, keys, Discord or live data. Tasks, settings, progress and owner/due changes go through the
real store APIs; the only fakes are the injected handlers (a recorder, a failing one, a crashing one, one that queues a synthetic
delivery) and the controllable clock. Nothing here sends anything."""
import json
import re
import sqlite3
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from team_storage import TeamStore, migrations, scheduler
from team_storage.common import utc
from team_storage.membership import replace_members
from team_storage.settings import allowed_at
from .check_task_resolution_runtime import EXAMPLE_SETTINGS, GUILD, LEADER, START, World

OWNER, OTHER, THIRD = '31', '32', '33'
UTC_MS = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z')
DATA = {'shared_text': 'x', 'blockers': None, 'estimated_completion_at': None}
M = lambda n: timedelta(minutes=n)


# ------------------------------------------------------------------------------------------------ fixtures
def rows(world, sql, *args):
    c = sqlite3.connect(world.store.path)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(sql, args)]
    finally:
        c.close()


def jobs(world, task=None):
    sql = 'SELECT * FROM scheduled_jobs WHERE offsets_json IS NOT NULL' + (' AND task_id=?' if task else '') + ' ORDER BY scheduled_at,id'
    return rows(world, sql, *((task,) if task else ()))


def offs(job):
    return json.loads(job['offsets_json'])


def slots(world, task):
    return {r['offset_minutes']: r['outcome'] for r in rows(world, 'SELECT offset_minutes,outcome FROM scheduler_slots WHERE task_id=?', task)}


def version(world, task):
    return rows(world, 'SELECT version FROM tasks WHERE id=?', task)[0]['version']


def at(world, moment):
    assert moment >= world.clock()
    world.clock.value = moment


def settings(world, offsets, *, windows=None):
    """Apply a real confirmed settings version (effective now) with these reminder offsets."""
    world.clock.advance(seconds=1)
    current = rows(world, 'SELECT COALESCE(MAX(version),0) AS v FROM team_settings')[0]['v']
    data = {**EXAMPLE_SETTINGS, 'remind_before_minutes': sorted(set(offsets)), **({'delivery_windows': windows} if windows else {})}
    pending = world.store.draft_action(world.team, LEADER, 'team_settings', data, base_version=current)
    event = world.store.confirm_action(world.team, pending['id'], LEADER, 'interaction:' + world.snowflake(), pending['payload_digest'], 1)
    return world.store.apply_settings(world.team, LEADER, event['id'])


def assign(world, name, due, owner=OWNER):
    return world.store.assign_task(world.team, LEADER, name, name, owner, utc(due), source_ids=(world.source,),
                                   assignment_event_key='ev-' + name, owner_source_access='allow')['id']


def edit(world, task, changes, key):
    return world.store.update_task(world.team, task, LEADER, version(world, task), changes, event_key=key, reason='edit')


def new_world(root, name, offsets, *, windows=None, launch=True):
    world = World(Path(root) / name, settings=None)
    settings(world, offsets, windows=windows)
    if launch:
        world.store.launch_scheduler()
    return world


def confirmed_progress(world, task):
    base = version(world, task)
    draft = world.store.draft_action(world.team, OWNER, 'progress_share', {'status': 'in_progress', **DATA}, sources=(world.source,),
                                     destinations=(('dm', LEADER),), task_id=task, base_version=base)
    return draft


def record(world, task):
    draft = confirmed_progress(world, task)
    pending = rows(world, 'SELECT payload_digest,version FROM pending_actions WHERE id=?', draft['id'])[0]
    event = world.store.confirm_action(world.team, draft['id'], OWNER, 'interaction:' + world.snowflake(), pending['payload_digest'], pending['version'])
    return world.store.record_progress(world.team, task, OWNER, event['id'])


def refused(world, sql):
    try:
        with world.store.connection(write=True) as c:
            c.execute(sql)
    except sqlite3.DatabaseError as exc:
        return 'immutable' in str(exc)
    return False


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, store, c, fire):
        self.calls.append((fire.task['id'], fire.offsets, fire.job['owner_user_id']))

    def of(self, task):
        return [offsets for t, offsets, _ in self.calls if t == task]


def scratch(world):
    """A test-only table the fake handlers write to, to prove the handler's own writes roll back or commit with the job."""
    c = sqlite3.connect(world.store.path, isolation_level=None)
    try:
        c.execute('CREATE TABLE scratch (x INTEGER)')
    finally:
        c.close()


class Crash(BaseException):
    """Not an Exception: simulates the worker process dying inside a handler."""


def run(world, handler, store=None):
    return (store or world.store).run_scheduler({'reminder': handler})


def verdict(world, job_id):
    with world.store.connection() as c:
        return scheduler.job_verdict(world.store, c, c.execute('SELECT * FROM scheduled_jobs WHERE id=?', (job_id,)).fetchone())


# ------------------------------------------------------------------------------------------------ scenarios
def launch_checks(root):
    w = World(Path(root) / 'launch', settings=None)
    facts = {}
    settings(w, [60, 10])
    base = w.clock()
    old = assign(w, 'old', base + timedelta(hours=5))
    rec = Recorder()
    out = run(w, rec)
    facts['nothing_planned_before_launch'] = (out['plan']['launched'] is False and not jobs(w) and not rec.calls
                                              and not rows(w, 'SELECT 1 FROM scheduler_occurrences'))
    facts['no_production_handler_and_default_dispatch_touches_nothing'] = scheduler.REGISTRY == {} and w.store.dispatch_scheduled_jobs() == []
    first = w.store.launch_scheduler()
    restarted = TeamStore(w.store.path, clock=w.clock, initialize=False)
    second = restarted.launch_scheduler()
    facts['launch_is_one_time_transactional_and_durable'] = (first['created'] is True and first['prelaunch_tasks'] == 1
                                                              and second == {'launched_at': first['launched_at'], 'created': False})
    facts['launch_and_prelaunch_set_are_immutable'] = (refused(w, 'DELETE FROM scheduler_prelaunch_tasks')
                                                       and refused(w, 'UPDATE scheduler_launch SET launched_at=launched_at')
                                                       and refused(w, 'DELETE FROM scheduler_launch'))
    new = assign(w, 'new', base + timedelta(hours=5))
    run(w, rec)
    facts['only_the_new_task_is_planned'] = {j['task_id'] for j in jobs(w)} == {new} and len(jobs(w, new)) == 2
    edit(w, old, {'title': 'old again'}, 'o1')
    edit(w, old, {'due_at': utc(base + timedelta(hours=9))}, 'o2')
    edit(w, old, {'status': 'cancelled'}, 'o3')
    edit(w, old, {'status': 'in_progress', 'due_at': utc(base + timedelta(hours=10))}, 'o4')
    run(w, rec)
    at(w, base + timedelta(hours=10) - M(59))
    run(w, rec)
    facts['prelaunch_task_stays_excluded_after_edit_reopen_and_new_due'] = not jobs(w, old) and not rec.of(old)
    facts['legacy_job_without_plan_columns_is_never_touched'] = _legacy_untouched(root)
    return facts


def _legacy_untouched(root):
    w = new_world(root, 'legacy', [60])
    t = assign(w, 'legacy', w.clock() + timedelta(hours=2))
    version_now = rows(w, 'SELECT MAX(version) AS v FROM team_settings')[0]['v']
    with w.store.connection(write=True) as c:           # shaped like every pre-v4 producer (e.g. contact-failed): no plan columns
        w.store.insert(c, 'scheduled_jobs', id='legacy-job', team_id=w.team, kind='reminder', task_id=t, settings_version=version_now,
                       task_version=1, scheduled_at=w.clock().isoformat().replace('+00:00', 'Z'), state='queued', dedupe_key='legacy-job')
    rec = Recorder()
    run(w, rec)
    legacy = rows(w, "SELECT state,dispatched_at,offsets_json FROM scheduled_jobs WHERE id='legacy-job'")[0]
    ledger = [r['version'] for r in rows(w, 'SELECT version FROM schema_migrations ORDER BY version')]
    checksum = rows(w, 'SELECT checksum FROM schema_migrations WHERE version=4')[0]['checksum']
    columns = {r['name'] for r in rows(w, 'PRAGMA table_info(scheduled_jobs)')}
    return (legacy == {'state': 'queued', 'dispatched_at': None, 'offsets_json': None} and not rec.calls and ledger == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]
            and checksum == sha256(Path(migrations.SCHEDULER_SCHEMA).read_text(encoding='utf-8').encode()).hexdigest()
            and {'owner_user_id', 'due_at', 'offsets_json', 'expires_at', 'dispatched_at'} <= columns)


def plan_checks(root):
    w = new_world(root, 'plan', [120, 60, 0])
    facts = {}
    due = w.clock() + timedelta(hours=5)
    t = assign(w, 'plan', due)
    first = w.store.replan_scheduled_jobs()
    js = jobs(w, t)
    want = [(utc(due - M(120)), utc(due - M(60))), (utc(due - M(60)), utc(due)), (utc(due), utc(due + timedelta(seconds=60)))]
    facts['one_job_per_offset_with_utc_time_and_expiry_next_offset_or_due'] = (
        first['created'] == 3 and [(j['scheduled_at'], j['expires_at']) for j in js] == want and [offs(j) for j in js] == [[120], [60], [0]]
        and all(j['state'] == 'queued' and j['kind'] == 'reminder' and j['owner_user_id'] == OWNER and j['due_at'] == utc(due)
                and j['task_version'] == 1 and j['settings_version'] == 1 for j in js)
        and len({j['dedupe_key'] for j in js}) == 3)
    facts['all_planned_times_are_utc_with_millis'] = all(UTC_MS.fullmatch(x) for j in js for x in (j['scheduled_at'], j['expires_at'], j['due_at']))
    again = w.store.replan_scheduled_jobs()
    facts['replan_of_unchanged_inputs_changes_nothing'] = again['created'] == again['rebound'] == again['staled'] == 0 and len(jobs(w)) == 3
    ids = [j['id'] for j in js]
    settings(w, [])
    off = w.store.replan_scheduled_jobs()
    rec = Recorder()
    facts['empty_offsets_disable_every_job'] = (off['created'] == 0 and len(jobs(w)) == 3 and all(j['state'] == 'stale' for j in jobs(w))
                                                and run(w, rec)['jobs'] == [] and not rec.calls)
    settings(w, [120, 60, 0])
    w.store.replan_scheduled_jobs()
    back = jobs(w, t)
    facts['reenabled_settings_reuse_the_same_rows'] = ([j['id'] for j in back] == ids and all(j['state'] == 'queued' and j['settings_version'] == 3 for j in back)
                                                       and len(jobs(w)) == 3)
    return facts


def missed_checks(root):
    facts = {}
    w = new_world(root, 'missed', [1440, 60, 10])
    now = w.clock()
    due = now + M(30)
    t = assign(w, 'missed', due)
    w.store.replan_scheduled_jobs()
    js = jobs(w, t)
    combined = [j for j in js if offs(j) == [1440, 60]]
    future = [j for j in js if offs(j) == [10]]
    facts['missed_offsets_become_one_immediate_combined_job_and_future_offset_is_kept'] = (
        len(js) == 2 and len(combined) == 1 and combined[0]['scheduled_at'] == utc(now) and combined[0]['expires_at'] == utc(due - M(10))
        and len(future) == 1 and future[0]['scheduled_at'] == utc(due - M(10)) and future[0]['expires_at'] == utc(due))
    rec = Recorder()
    run(w, rec)
    run(w, rec)
    at(w, due - M(10) + timedelta(seconds=1))
    run(w, rec)
    at(w, due + M(5))
    run(w, rec)
    run(w, rec)
    facts['each_slot_fires_exactly_once_in_order'] = rec.of(t) == [(1440, 60), (10,)] and slots(w, t) == {1440: 'dispatched', 60: 'dispatched', 10: 'dispatched'}

    short = new_world(root, 'short', [60, 10])
    due = short.clock() + M(3)
    s = assign(short, 'short', due)
    short_rec = Recorder()
    run(short, short_rec)
    sj = jobs(short, s)
    facts['very_short_task_gets_one_immediate_reminder_for_every_missed_offset'] = (
        short_rec.of(s) == [(60, 10)] and len(sj) == 1 and sj[0]['expires_at'] == utc(due))

    gone = new_world(root, 'gone', [60])
    p = assign(gone, 'gone', gone.clock() - M(5))
    gone_rec = Recorder()
    run(gone, gone_rec)
    facts['already_overdue_new_task_plans_nothing'] = not jobs(gone, p) and not gone_rec.calls and not rows(gone, 'SELECT 1 FROM scheduler_occurrences')
    return facts


def downtime_checks(root):
    facts = {}
    w = new_world(root, 'downtime', [120, 60, 0])
    due = w.clock() + timedelta(hours=5)
    t = assign(w, 'down', due)
    w.store.replan_scheduled_jobs()
    at(w, due - M(30))                                   # the worker was down for the 120 and most of the 60 window
    rec = Recorder()
    run(w, rec)
    states = {offs(j)[0]: (j['state'], j['last_error_code']) for j in jobs(w, t)}
    facts['after_downtime_only_the_latest_window_fires_older_ones_expire'] = (
        rec.of(t) == [(60,)] and states[120] == ('cancelled', 'EXPIRED') and states[0][0] == 'queued'
        and slots(w, t) == {120: 'expired', 60: 'dispatched'})
    at(w, due + timedelta(seconds=10))
    run(w, rec)
    at(w, due + timedelta(hours=1))
    run(w, rec)
    facts['offset_zero_fires_on_the_first_tick_inside_its_grace_and_nothing_catches_up_later'] = rec.of(t) == [(60,), (0,)] and slots(w, t)[0] == 'dispatched'

    late = new_world(root, 'late', [120, 60, 0])
    due = late.clock() + timedelta(hours=6)
    t = assign(late, 'late', due)
    late.store.replan_scheduled_jobs()
    at(late, due + timedelta(seconds=90))                # nobody ran until after the offset-0 grace
    late_rec = Recorder()
    run(late, late_rec)
    run(late, late_rec)
    facts['expired_reminders_are_never_caught_up_including_offset_zero_after_grace'] = (
        not late_rec.calls and slots(late, t) == {120: 'expired', 60: 'expired', 0: 'expired'}
        and all(j['state'] == 'cancelled' for j in jobs(late, t)))
    return facts


def progress_checks(root):
    facts = {}
    w = new_world(root, 'progress', [240, 30])
    due = w.clock() + timedelta(hours=6)
    t, d = assign(w, 'p-task', due), assign(w, 'p-draft', due)
    w.store.replan_scheduled_jobs()
    at(w, due - M(250))
    record(w, t)                                         # confirmed formal progress: bumps the task version
    confirmed_progress(w, d)                             # a draft nobody confirmed is NOT progress
    plan = w.store.replan_scheduled_jobs()
    facts['confirmed_progress_rebinds_the_same_jobs_without_new_rows'] = (
        plan['rebound'] == 2 and plan['created'] == 0 and len(jobs(w, t)) == 2 and all(j['task_version'] == version(w, t) == 2 for j in jobs(w, t)))
    rec = Recorder()
    at(w, due - M(239))
    run(w, rec)
    skipped = [j for j in jobs(w, t) if offs(j) == [240]][0]
    facts['progress_within_three_hours_skips_only_that_occurrence'] = (
        not rec.of(t) and slots(w, t) == {240: 'skipped_progress'} and skipped['state'] == 'cancelled'
        and skipped['last_error_code'] == 'SKIPPED_RECENT_PROGRESS' and rec.of(d) == [(240,)])
    at(w, due - M(29))
    run(w, rec)
    facts['later_offset_is_not_suppressed_and_unconfirmed_drafts_never_count'] = rec.of(t) == [(30,)] and rec.of(d) == [(240,), (30,)]
    return facts


def tweak_checks(root):
    facts = {}
    w = new_world(root, 'tweak', [60, 10])
    base = w.clock()
    due = base + timedelta(hours=2)
    t = assign(w, 'tweak', due)
    w.store.replan_scheduled_jobs()
    at(w, due - M(59))
    rec = Recorder()
    run(w, rec)
    edit(w, t, {'title': 'renamed'}, 'f1')
    settings(w, [90, 60, 10])
    run(w, rec)
    ten = [j for j in jobs(w, t) if offs(j) == [10]][0]
    facts['settings_and_title_changes_never_repeat_a_consumed_slot_or_catch_up_a_new_past_offset'] = (
        rec.of(t) == [(60,)] and not [j for j in jobs(w, t) if offs(j) == [90]] and slots(w, t) == {60: 'dispatched'}
        and ten['state'] == 'queued' and ten['settings_version'] == 2 and ten['task_version'] == version(w, t))
    edit(w, t, {'owner_user_id': OTHER}, 'f2')
    held = Recorder()
    run(w, held)
    facts['owner_change_pauses_everything_until_the_leader_activates'] = not held.calls and all(j['state'] == 'stale' for j in jobs(w, t) if j['owner_user_id'] == OWNER and offs(j) == [10])
    w.store.activate_task(w.team, t, LEADER, version(w, t), owner_access='allow', event_key='f3')
    run(w, rec)
    facts['new_owner_is_a_new_assignment_with_one_combined_missed_reminder'] = (
        rec.calls[1:] == [(t, (90, 60), OTHER)] and any(j['owner_user_id'] == OTHER and offs(j) == [10] and j['state'] == 'queued' for j in jobs(w, t)))
    edit(w, t, {'owner_user_id': OWNER}, 'f4')
    w.store.activate_task(w.team, t, LEADER, version(w, t), owner_access='allow', event_key='f5')
    run(w, rec)
    back = [j for j in jobs(w, t) if j['owner_user_id'] == OWNER and offs(j) == [10]][0]
    facts['returning_to_the_old_owner_does_not_repeat_the_consumed_slot'] = len(rec.calls) == 2 and back['state'] == 'queued' and slots(w, t)[60] == 'dispatched'
    new_due = due + timedelta(hours=3)
    edit(w, t, {'due_at': utc(new_due)}, 'f6')
    run(w, rec)
    fresh = [j for j in jobs(w, t) if j['due_at'] == utc(new_due)]
    facts['new_due_plans_future_offsets_only_and_retires_the_old_ones'] = (
        sorted(offs(j)[0] for j in fresh) == [10, 60, 90] and all(j['state'] == 'queued' for j in fresh) and len(rec.calls) == 2
        and all(j['state'] in ('stale', 'completed', 'cancelled') for j in jobs(w, t) if j['due_at'] == utc(due)))
    return facts


def stale_checks(root):
    facts = {}
    w = new_world(root, 'stale', [60])
    due = w.clock() + timedelta(hours=6)
    names = ('g-cancelled', 'g-awaiting', 'g-revoked', 'g-edited', 'g-versioned', 'g-ok')
    ids = {n: assign(w, n, due, owner=OTHER if n == 'g-revoked' else OWNER) for n in names}
    w.store.replan_scheduled_jobs()
    edit(w, ids['g-cancelled'], {'status': 'cancelled'}, 's1')
    edit(w, ids['g-awaiting'], {'owner_user_id': THIRD}, 's2')
    edit(w, ids['g-edited'], {'title': 'edited'}, 's3')
    record(w, ids['g-versioned'])                        # version bump that no scheduler job heard about
    replace_members(w.store, GUILD, ['30', '31', '33'])  # the owner of g-revoked left the team
    at(w, due - M(59))
    rec = Recorder()
    direct = w.store.dispatch_scheduled_jobs({'reminder': rec})        # NO replan: only the stored plan and live checks decide
    by_task = {j['task_id']: j for j in jobs(w)}
    facts['without_a_replan_changed_revoked_or_versioned_jobs_never_fire'] = (
        {r['job_id']: r['reason'] for r in direct if r['outcome'] == 'stale'} == {by_task[ids['g-versioned']]['id']: 'TASK_CHANGED', by_task[ids['g-revoked']]['id']: 'OWNER_REVOKED'}
        and [c[0] for c in rec.calls] == [ids['g-ok']])
    run(w, rec)
    fired = {c[0] for c in rec.calls}
    facts['replan_rebinds_unchanged_plans_and_still_skips_closed_paused_and_revoked_tasks'] = (
        fired == {ids['g-ok'], ids['g-edited'], ids['g-versioned']} and len(rec.calls) == 3)
    w.store.run_scheduler({'reminder': rec})
    facts['inactive_tasks_have_no_live_jobs_left'] = not [j for j in jobs(w) if j['task_id'] in (ids['g-cancelled'], ids['g-awaiting'], ids['g-revoked']) and j['state'] in ('queued', 'retry_pending', 'running')]
    return facts


def reliability_checks(root):
    facts = {}
    w = new_world(root, 'threads', [60])
    due = w.clock() + timedelta(hours=2)
    t = assign(w, 'threads', due)
    w.store.replan_scheduled_jobs()
    at(w, due - M(59))
    other = TeamStore(w.store.path, clock=w.clock, initialize=False)
    rec = Recorder()
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda store: store.run_scheduler({'reminder': rec}), [w.store, other, w.store, other]))
    facts['concurrent_workers_fire_one_job_once'] = rec.of(t) == [(60,)] and len(jobs(w, t)) == 1 and len(rows(w, 'SELECT 1 FROM scheduler_slots')) == 1

    r = new_world(root, 'retry', [60])
    due = r.clock() + timedelta(hours=2)
    t = assign(r, 'retry', due)
    r.store.replan_scheduled_jobs()
    at(r, due - M(59))
    seen = []

    scratch(r)

    def flaky(store, c, fire):
        seen.append(fire.offsets)
        c.execute('INSERT INTO scratch VALUES (?)', (len(seen),))
        if len(seen) == 1:
            raise RuntimeError('upstream detail that must not leak')

    run(r, flaky)
    job = jobs(r, t)[0]
    facts['failed_handler_rolls_back_its_writes_and_retries_with_a_lease_backoff'] = (
        len(seen) == 1 and job['state'] == 'retry_pending' and job['attempts'] == 1 and job['last_error_code'] == 'HANDLER_FAILED'
        and job['dispatched_at'] is None and not rows(r, 'SELECT 1 FROM scratch') and not slots(r, t))
    run(r, flaky)
    facts['leased_job_is_not_retried_hot'] = len(seen) == 1
    at(r, r.clock() + timedelta(seconds=11))
    run(r, flaky)
    done = jobs(r, t)[0]
    facts['retry_after_backoff_fires_once_and_consumes_the_slot'] = (len(seen) == 2 and done['state'] == 'completed' and done['attempts'] == 2
                                                                     and slots(r, t) == {60: 'dispatched'} and [x['x'] for x in rows(r, 'SELECT x FROM scratch')] == [2])
    run(r, flaky)
    facts['consumed_slot_is_not_repeated'] = len(seen) == 2

    k = new_world(root, 'crash', [60])
    due = k.clock() + timedelta(hours=2)
    t = assign(k, 'crash', due)
    k.store.replan_scheduled_jobs()
    at(k, due - M(59))

    scratch(k)

    def dies(store, c, fire):
        c.execute('INSERT INTO scratch VALUES (1)')
        raise Crash()

    crashed = False
    try:
        run(k, dies)
    except Crash:
        crashed = True
    survivor = jobs(k, t)[0]
    before = (not slots(k, t), not rows(k, 'SELECT 1 FROM scratch'))     # snapshot BEFORE any recovery run
    after = Recorder()
    run(k, after)
    facts['worker_crash_leaves_the_job_unconsumed_and_a_later_worker_fires_it'] = (
        crashed and survivor['state'] == 'queued' and survivor['dispatched_at'] is None and before == (True, True)
        and after.of(t) == [(60,)] and slots(k, t) == {60: 'dispatched'})

    s = new_world(root, 'late-start', [60])
    due = s.clock() + M(150)
    t = assign(s, 'late-start', due)
    first = Recorder()
    run(s, first)
    at(s, s.clock() + M(90))
    run(s, first)
    run(s, first)
    facts['run_scheduler_alone_fires_a_job_planned_earlier_exactly_once'] = first.of(t) == [(60,)] and slots(s, t) == {60: 'dispatched'}

    p = new_world(root, 'paging', [60])
    ids = [assign(p, 'page-%d' % i, p.clock() + M(150)) for i in range(3)]
    summary = p.store.replan_scheduled_jobs(limit=1)
    facts['replan_pages_through_every_task_so_none_is_starved'] = summary['tasks'] == 3 and {j['task_id'] for j in jobs(p)} == set(ids)

    e = new_world(root, 'expired-kept', [120, 60])
    due = e.clock() + timedelta(hours=5)
    t = assign(e, 'expired-kept', due)
    e.store.replan_scheduled_jobs()
    at(e, due - M(30))
    settings(e, [120, 60, 10])                       # a later offset is added while the old jobs are pending but expired
    e.store.replan_scheduled_jobs()
    later = Recorder()
    run(e, later)
    facts['added_later_offset_does_not_revive_expired_pending_jobs'] = later.of(t) == [(60,)] and slots(e, t) == {120: 'expired', 60: 'dispatched'}
    return facts


def delivery_checks(root):
    facts = {}
    w = new_world(root, 'delivery', [60])
    due = w.clock() + timedelta(hours=2)
    t = assign(w, 'delivery', due)
    w.store.replan_scheduled_jobs()
    at(w, due - M(70))
    facts['job_verdict_waits_before_its_time'] = verdict(w, jobs(w, t)[0]['id']).decision == 'wait'
    at(w, due - M(59))
    queued = []

    def deliver(store, c, fire):                         # a synthetic, never-sent outbox row bound to the job
        tag = uuid.uuid4().hex[:10]
        now = store.now()
        store.resource(c, 'art-' + tag, fire.job['team_id'], 'artifact', sources=(w.source,))
        store.insert(c, 'artifacts', id='art-' + tag, team_id=fire.job['team_id'], purpose='task_notice', task_id=fire.task['id'], content='synthetic',
                     destination_kind='dm', destination_id=fire.job['owner_user_id'], content_digest='d' + tag)
        store.insert(c, 'deliveries', id='del-' + tag, team_id=fire.job['team_id'], artifact_id='art-' + tag, job_id=fire.job['id'], state='queued',
                     available_at=now, provider_nonce='n' + tag, dedupe_key='del-' + tag, created_at=now, transport_kind='dm')
        queued.append(tag)

    out = run(w, deliver)
    job = jobs(w, t)[0]
    run(w, deliver)
    facts['job_with_a_delivery_stays_queued_for_the_outbox_and_is_not_dispatched_twice'] = (
        out['jobs'][0]['delivery_queued'] is True and job['state'] == 'queued' and job['dispatched_at'] is not None and len(queued) == 1
        and slots(w, t) == {60: 'dispatched'} and len(rows(w, 'SELECT 1 FROM deliveries WHERE job_id=?', job['id'])) == 1)
    facts['dispatched_job_is_still_effective_inside_its_window'] = verdict(w, job['id']).decision == 'fire'
    settings(w, [90, 60])
    w.store.replan_scheduled_jobs()
    rebound = jobs(w, t)[0]
    facts['unchanged_plan_keeps_an_unsent_delivery_effective_across_a_settings_change'] = (
        rebound['settings_version'] == 2 and rebound['state'] == 'queued' and verdict(w, job['id']).decision == 'fire')
    at(w, due + timedelta(seconds=1))
    facts['job_verdict_reports_expiry_at_the_deadline'] = verdict(w, job['id']).decision == 'expired'
    settings(w, [90])
    w.store.replan_scheduled_jobs()
    removed = verdict(w, job['id'])
    facts['removing_the_offset_from_settings_makes_the_job_stale'] = removed.decision == 'stale' and removed.reason in ('OFFSET_REMOVED', 'SETTINGS_CHANGED')
    return facts


def window_checks(root):
    facts = {}
    weekday = START.astimezone(ZoneInfo('Asia/Taipei')).weekday()
    windows = [{'weekdays': [(weekday + 3) % 7], 'start': '03:00', 'end': '04:00'}]
    w = new_world(root, 'windows', [60], windows=windows)
    due = w.clock() + timedelta(hours=2)
    t = assign(w, 'windows', due)
    at(w, due - M(59))
    rec = Recorder()
    run(w, rec)
    facts['planner_ignores_delivery_windows'] = (not allowed_at(w.clock(), 'Asia/Taipei', windows) and rec.of(t) == [(60,)]
                                                 and json.loads(rows(w, 'SELECT delivery_windows FROM team_settings ORDER BY version DESC LIMIT 1')[0]['delivery_windows']) == windows)
    return facts


def main():
    facts = {}
    with TemporaryDirectory(prefix='aisp-p22-') as directory:
        for check in (launch_checks, plan_checks, missed_checks, downtime_checks, progress_checks, tweak_checks, stale_checks,
                      reliability_checks, delivery_checks, window_checks):
            facts.update(check(directory))
    print(json.dumps(facts, ensure_ascii=True, indent=2))
    return 0 if all(facts.values()) else 1


if __name__ == '__main__':
    sys.exit(main())
