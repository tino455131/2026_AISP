"""P25 regression: event DMs to the CURRENT leader (``team_storage.leader_events``) on REAL stores, the REAL scheduler/reminder
chain, the REAL outbox (claim -> content -> begin -> finish) and the REAL worker CLI.

Synthetic temp databases only: no network, keys, Discord, model or live data. The only fakes are the clock and "Discord" (a send is
the same ``finish_delivery`` receipt the Node worker records, a rejection the same ``DISCORD_REJECTED_<code>``). Nothing here reads
language: every outcome is decided from ids, versions, roles, statuses, receipts and codes."""
import json
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

from team_storage import leader_events, task_ops as ops
from team_storage.common import StorageError, digest, utc
from team_storage.membership import observe_member
from team_storage.safe_text import safe_title
from team_storage.task_reminders import schedule_tick
from .check_scheduler import M, OTHER, OWNER, THIRD, assign, at, edit, rows, version
from .check_task_reminders import attempt, tick as reminder_tick
from .check_task_resolution_runtime import EXAMPLE_SETTINGS, GUILD, LEADER, World

REPO = Path(__file__).resolve().parents[1]
NEW_LEADER = '32'
SCHEDULE = {'kind': 'daily', 'time': '09:00'}


# ------------------------------------------------------------------------------------------------ fixtures
def configure(world, events, *, offsets=(1440,), windows=None, **extra):
    """Apply a real human-confirmed settings version (effective now)."""
    world.clock.advance(seconds=1)
    current = rows(world, 'SELECT COALESCE(MAX(version),0) AS v FROM team_settings')[0]['v']
    data = {**EXAMPLE_SETTINGS, 'remind_before_minutes': sorted(set(offsets)), 'leader_report_events': list(events), **extra}
    if windows:
        data['delivery_windows'] = windows
    pending = world.store.draft_action(world.team, LEADER, 'team_settings', data, base_version=current)
    event = world.store.confirm_action(world.team, pending['id'], LEADER, 'interaction:' + world.snowflake(), pending['payload_digest'], 1)
    return world.store.apply_settings(world.team, LEADER, event['id'])


def make(root, name, events, *, launch=True, scheduler=True, native=False, **extra):
    """A team whose settings select ``events``; the scheduler (unless ``scheduler=False``) and the event reports (unless
    ``launch=False``) are launched. ``native=True`` applies the settings through the REAL native flow (draft -> preview ->
    confirmation -> apply: a verified zone proof, so local times show in Asia/Taipei) with the fixture settings patched."""
    thresholds = {}
    if 'no_response' in events:
        thresholds['no_response_report_after_minutes'] = 120
    if 'contact_failed' in events:
        thresholds['contact_failed_after_minutes'] = 120
    if native:
        patched = {'remind_before_minutes': [1440], 'leader_report_events': list(events), **thresholds, **extra}
        if 'windows' in patched:
            patched['delivery_windows'] = patched.pop('windows')
        with patch.dict(EXAMPLE_SETTINGS, patched):
            w = World(Path(root) / name)
    else:
        w = World(Path(root) / name, settings=None)
        configure(w, events, **{**thresholds, **extra})
    if scheduler:
        w.store.launch_scheduler()
    if launch:
        w.store.launch_leader_events()
    w.clock.advance(seconds=2)
    return w


def report(world, task, status='in_progress', text='進度 `x`', blockers=None, owner=OWNER):
    """A real TOOL07-shaped progress: draft -> owner confirmation -> recorded (what the confirmed button does)."""
    draft = world.store.draft_action(world.team, owner, 'progress_share',
                                     {'status': status, 'shared_text': text, 'blockers': blockers, 'estimated_completion_at': None},
                                     sources=(world.source,), destinations=(('dm', LEADER),), task_id=task, base_version=version(world, task))
    pending = rows(world, 'SELECT payload_digest,version FROM pending_actions WHERE id=?', draft['id'])[0]
    event = world.store.confirm_action(world.team, draft['id'], owner, 'interaction:' + world.snowflake(), pending['payload_digest'], pending['version'])
    world.clock.advance(seconds=1)
    return world.store.record_progress(world.team, task, owner, event['id'])


def complete(world, task, actor, role):
    """The REAL narrow TOOL06 ``complete`` transition (``task_ops._apply_complete``, the one shared transaction)."""
    with world.store.connection(write=True) as c:
        row = c.execute('SELECT * FROM tasks WHERE id=?', (task,)).fetchone()
        ops._apply_complete(world.store, c, team=world.team, actor=actor, role=role, task=row, task_id=task, expected_version=row['version'],
                            sources=world.store.source_ids(c, task, world.team), provenance=None, event_key='tool-update:' + world.snowflake(),
                            reason=ops.COMPLETE_REASON + role, evidence_id=None)
    world.clock.advance(seconds=1)


def run(world):
    return world.store.run_leader_events()


def sent(world):
    return rows(world, 'SELECT e.id AS event_id,e.event_key,e.reasons_json,e.leader_user_id,d.id AS delivery_id,d.state,d.processing_state,'
                       'a.content,a.destination_id,a.expires_at FROM leader_events e JOIN deliveries d ON d.job_id=e.job_id '
                       'JOIN artifacts a ON a.id=d.artifact_id ORDER BY e.created_at,e.id')


def reasons(row):
    return json.loads(row['reasons_json'])


def outcome(root, name, events, action, **extra):
    """-> (number of event DMs, their reasons) after ``action(world, task)`` on a fresh team with one task owned by OWNER."""
    w = make(root, name, events, **extra)
    t = assign(w, name, w.clock() + timedelta(hours=5))
    action(w, t)
    run(w)
    found = sent(w)
    return len(found), [reasons(r) for r in found]


def reminder_world(root, name, events, *, owner=OWNER):
    """A launched team whose ONE task has its reminder dispatched (queued, not yet sent): -> (world, task, delivery id, due)."""
    w = make(root, name, events)
    due = w.clock() + timedelta(hours=26)
    t = assign(w, name, due, owner=owner)
    at(w, due - M(1439))
    reminder_tick(w)
    d = rows(w, "SELECT d.id FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id WHERE a.purpose='task_notice'")
    assert len(d) == 1, d
    return w, t, d[0]['id'], due


def tamper(world, sql, *args):
    c = sqlite3.connect(world.store.path, isolation_level=None)
    try:
        c.execute(sql, args)
        return True
    except sqlite3.DatabaseError:
        return False
    finally:
        c.close()


def claimable(world, delivery_id):
    return world.store.claim_delivery(delivery_id) is not None


# ------------------------------------------------------------------------------------------------ scenarios
def basic_checks(root):
    facts = {}
    narrow = [{'weekdays': list(range(7)), 'start': '00:00', 'end': '01:00'}]      # 10:00 UTC = 18:00 Taipei: outside every window
    w = make(root, 'basic', ['blocked', 'progress_updated', 'task_completed'], native=True, windows=narrow, daily_summary_time='00:30')
    title = '活動 `<@31>` 名稱'
    other = assign(w, '別的任務', w.clock() + timedelta(hours=9))
    due = w.clock() + timedelta(hours=5)
    t = assign(w, title, due)
    report(w, t, 'blocked', text='卡在 `<@31>`', blockers='缺資料')
    first = run(w)
    again = run(w)
    found = sent(w)
    facts['blocked_progress_is_ONE_dm_naming_blocked_and_progress_updated'] = (
        len(found) == 1 and reasons(found[0]) == ['blocked', 'progress_updated'] and first['queued'] == 1 and again['queued'] == 0)
    d = found[0]
    local = due.astimezone(ZoneInfo('Asia/Taipei')).strftime('%Y/%m/%d %H:%M')
    facts['text_is_compact_zh_with_reason_task_owner_channel_local_due_detail_and_evidence'] = (
        d['content'].startswith('📣 **組長通知：遇到阻礙、進度更新**\n\n工作：' + safe_title(title, 80, ellipsis=True))
        and '主責：<@' + OWNER + '>' in d['content'] and '頻道：<#700>' in d['content'] and '期限：' + local in d['content']
        and '進度狀態：受阻' in d['content'] and '阻礙：缺資料' in d['content'] and '依據：主責已確認分享的進度回報 ' in d['content']
        and 'UTC' not in d['content'] and safe_title('別的任務') not in d['content'] and '`<@31>`' not in d['content'])
    claim = w.store.claim_delivery(d['delivery_id'])
    facts['claim_is_owner_only_source_bearing_dm_to_the_current_leader_and_ignores_delivery_windows'] = (
        claim is not None and claim['delivery_authority'] == 'project' and claim['destination_kind'] == 'dm' and claim['destination_id'] == LEADER
        and claim['visibility'] == 'owner_only' and claim['private_owner_user_id'] == LEADER and [s['id'] for s in claim['sources']] == [w.source]
        and claim['requester_user_id'] == LEADER)
    content = w.store.delivery_content(claim['id'], claim['lease_token'])
    w.store.start_delivery_attempt(claim['id'], claim['lease_token'])
    done = w.store.finish_delivery(claim['id'], claim['lease_token'], message_id=w.snowflake())
    facts['content_begin_and_ack_work_and_a_sent_event_is_never_claimed_again'] = (
        content == d['content'] and done['state'] == 'sent' and w.store.claim_delivery(d['delivery_id']) is None and run(w)['queued'] == 0)
    facts['no_dm_for_a_task_nobody_reported_on'] = not [r for r in sent(w) if other in r['event_key']]
    return facts


def subscription_checks(root):
    facts = {}
    ok = lambda name, events, action, want, **extra: outcome(root, name, events, action, **extra) == want   # noqa: E731
    facts['progress_updated_only_names_progress_updated'] = ok('s1', ['progress_updated'], lambda w, t: report(w, t), (1, [['progress_updated']]))
    facts['blocked_only_ignores_ordinary_progress'] = ok('s2', ['blocked'], lambda w, t: report(w, t), (0, []))
    facts['blocked_only_names_blocked_for_a_blocked_report'] = ok('s3', ['blocked'], lambda w, t: report(w, t, 'blocked', blockers='b'), (1, [['blocked']]))
    facts['tool07_completed_is_progress_updated_and_task_completed_in_one_dm'] = ok(
        's4', ['progress_updated', 'task_completed'], lambda w, t: report(w, t, 'completed'), (1, [['progress_updated', 'task_completed']]))
    facts['tool07_completed_with_only_task_completed_selected'] = ok('s5', ['task_completed'], lambda w, t: report(w, t, 'completed'), (1, [['task_completed']]))
    facts['owner_tool06_completion_is_task_completed_only'] = ok(
        's6', ['progress_updated', 'blocked', 'task_completed'], lambda w, t: complete(w, t, OWNER, 'owner'), (1, [['task_completed']]))
    existing = ['blocked', 'overdue', 'no_response', 'progress_updated', 'contact_failed']
    facts['existing_five_selections_never_imply_task_completed_for_tool06'] = ok(
        's7', existing, lambda w, t: complete(w, t, OWNER, 'owner'), (0, []), no_response_report_after_minutes=30, contact_failed_after_minutes=30)
    facts['existing_five_selections_still_report_tool07_completed_as_progress_only'] = ok(
        's8', existing, lambda w, t: report(w, t, 'completed'), (1, [['progress_updated']]), no_response_report_after_minutes=30, contact_failed_after_minutes=30)
    facts['leader_triggered_completion_is_skipped'] = ok('s9', ['task_completed'], lambda w, t: complete(w, t, LEADER, 'leader'), (0, []))
    w = make(root, 's11', ['progress_updated', 'task_completed'])
    mine = assign(w, 'mine', w.clock() + timedelta(hours=5), owner=LEADER)
    report(w, mine, 'completed', owner=LEADER)
    complete_second = assign(w, 'mine2', w.clock() + timedelta(hours=5), owner=LEADER)
    complete(w, complete_second, LEADER, 'owner')
    facts['actions_on_the_leaders_own_tasks_are_skipped'] = run(w)['queued'] == 0 and not sent(w)
    facts['empty_selection_reports_nothing'] = ok('s12', [], lambda w, t: report(w, t, 'blocked', blockers='b'), (0, []))
    scheduled = make(root, 's13', ['progress_updated'], leader_report_mode='scheduled', leader_report_schedule=SCHEDULE)
    st = assign(scheduled, 'sched', scheduled.clock() + timedelta(hours=5))
    report(scheduled, st)
    facts['scheduled_mode_sends_no_event_dm'] = run(scheduled)['queued'] == 0 and not sent(scheduled)
    both = make(root, 's14', ['progress_updated'], leader_report_mode='both', leader_report_schedule=SCHEDULE)
    bt = assign(both, 'both', both.clock() + timedelta(hours=5))
    report(both, bt)
    facts['both_mode_sends_the_event_dm'] = run(both)['queued'] == 1
    return facts


def timer_checks(root):
    facts = {}
    # overdue: keyed by task + owner + due, never by version; progress later does not make a second one
    w = make(root, 'overdue', ['overdue'])
    due = w.clock() + M(30)
    t = assign(w, 'late', due)
    leader_task = assign(w, 'leaders', due, owner=LEADER)
    facts['nothing_before_the_due_time'] = run(w)['queued'] == 0
    at(w, due + M(1))
    run(w)
    found = sent(w)
    facts['overdue_is_reported_once_per_task_owner_due_even_for_a_leader_owned_task'] = (
        len(found) == 2 and all(reasons(r) == ['overdue'] for r in found) and {r['event_key'] for r in found} == {
            'overdue:%s:%s:%s' % (t, OWNER, due.strftime('%Y-%m-%dT%H:%M:%S.000Z')), 'overdue:%s:%s:%s' % (leader_task, LEADER, due.strftime('%Y-%m-%dT%H:%M:%S.000Z'))})
    mine = [r for r in found if t in r['event_key']][0]
    report(w, t)                                                            # version moves, status stays in_progress
    run(w)
    facts['later_progress_neither_duplicates_nor_stops_the_overdue_dm'] = len(sent(w)) == 2 and claimable(w, mine['delivery_id'])
    # no historical flood: a task already overdue when the reports launch is never reported
    h = World(Path(root) / 'history', settings=None)
    configure(h, ['overdue', 'progress_updated'])
    h.store.launch_scheduler()
    old = assign(h, 'old', h.clock() + M(10))
    report(h, old)
    at(h, h.clock() + M(20))
    h.store.launch_leader_events()
    h.clock.advance(seconds=5)
    facts['events_before_the_launch_are_never_reported'] = run(h)['queued'] == 0 and not sent(h)
    fresh_task = assign(h, 'fresh', h.clock() + M(5))
    report(h, fresh_task)
    facts['changes_after_the_launch_count_even_on_tasks_that_existed_before'] = run(h)['queued'] == 1 and reasons(sent(h)[0]) == ['progress_updated']

    # no_response: only from an ACKed DM, independent of follow-ups, ended by a reply
    n, t, did, due = reminder_world(root, 'noresp', ['no_response'])
    facts['unsent_reminder_starts_no_clock'] = run(n)['queued'] == 0
    attempt(n, ack=True, delivery_id=did)
    inquiry = rows(n, 'SELECT * FROM inquiries')[0]
    at(n, n.clock() + M(119))
    early = run(n)['queued']
    at(n, n.clock() + M(2))
    run(n)
    found = sent(n)
    facts['no_response_fires_once_after_its_own_threshold_from_the_acked_dm'] = (
        early == 0 and len(found) == 1 and reasons(found[0]) == ['no_response'] and inquiry['sent_at'] is not None
        and '超過 120 分鐘仍未收到回覆' in found[0]['content'] and '訊息 ID ' in found[0]['content'])
    n.store.note_progress_reply(n.team, inquiry['id'], OWNER, 'late-reply')
    facts['a_late_reply_stops_the_queued_no_response_dm'] = not claimable(n, found[0]['delivery_id'])
    r, t, did, due = reminder_world(root, 'replied', ['no_response'])
    attempt(r, ack=True, delivery_id=did)
    r.store.note_progress_reply(r.team, rows(r, 'SELECT id FROM inquiries')[0]['id'], OWNER, 'early-reply')
    at(r, r.clock() + M(130))
    facts['a_reply_before_the_threshold_means_no_report'] = run(r)['queued'] == 0
    u, t, did, due = reminder_world(root, 'unknownsend', ['no_response'])
    attempt(u, ack=False, error='DELIVERY_UNKNOWN', retry_after=1, delivery_id=did)
    at(u, u.clock() + M(300))
    facts['an_unconfirmed_send_never_counts_as_no_response'] = run(u)['queued'] == 0 and rows(u, 'SELECT sent_at FROM inquiries')[0]['sent_at'] is None
    return facts


def contact_checks(root):
    facts = {}

    def failing(name, codes):
        """One reminder whose DM attempts end with these codes, each ``gap`` minutes apart. -> (world, delivery id)."""
        w, t, did, due = reminder_world(root, name, ['contact_failed'])
        for gap, code in codes:
            at(w, w.clock() + M(gap) + timedelta(seconds=2))
            attempt(w, ack=False, error=code, retry_after=1, delivery_id=did)
        return w, did

    D = 'DISCORD_REJECTED_50007'
    w, did = failing('definite', [(0, D), (60, D)])
    facts['a_definite_rejection_shorter_than_the_threshold_is_not_reported'] = run(w)['queued'] == 0
    at(w, w.clock() + M(62))
    attempt(w, ack=False, error=D, retry_after=1, delivery_id=did)
    run(w)
    found = sent(w)
    facts['a_sustained_definite_rejection_is_reported_once_with_evidence'] = (
        len(found) == 1 and reasons(found[0]) == ['contact_failed'] and '錯誤碼 50007' in found[0]['content']
        and '這不代表主責未回覆或已讀' in found[0]['content'] and run(w)['queued'] == 0)
    u, _ = failing('unknown-resets', [(0, D), (60, 'DELIVERY_UNKNOWN'), (70, D), (60, D)])
    facts['an_unknown_outcome_resets_the_sustained_window'] = run(u)['queued'] == 0
    # conservative: ANY unknown attempt may have delivered the DM, so even a later 130-minute run of definite rejections is not reported
    x, _ = failing('unknown-disqualifies', [(0, D), (60, 'DELIVERY_UNKNOWN'), (70, D), (130, D)])
    facts['any_unknown_attempt_disqualifies_the_notice_even_after_a_long_definite_run'] = run(x)['queued'] == 0 and not sent(x)
    w2, _ = failing('paused-evidence', [(0, D), (125, D)])
    tamper(w2, "UPDATE deliveries SET processing_state='paused',hold_reason='access_denied' WHERE inquiry_id IS NOT NULL")
    facts['paused_evidence_is_never_reported'] = run(w2)['queued'] == 0
    w3, _ = failing('stopped-evidence', [(0, D), (125, D)])
    tamper(w3, "UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE inquiry_id IS NOT NULL")
    facts['stopped_evidence_is_never_reported'] = run(w3)['queued'] == 0
    w4, _ = failing('ack-elsewhere', [(0, D), (125, D)])
    task_id, inquiry_id = (lambda r: (r['task_id'], r['inquiry_id']))(rows(
        w4, "SELECT a.task_id,d.inquiry_id FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id WHERE a.purpose='task_notice'")[0])
    with w4.store.connection(write=True) as c:                          # another DM of the SAME inquiry that Discord accepted
        w4.store.resource(c, 'ack-art', w4.team, 'artifact', visibility='owner_only', owner=OWNER, sources=(w4.source,))
        w4.store.insert(c, 'artifacts', id='ack-art', team_id=w4.team, purpose='task_notice', task_id=task_id, content='x', destination_kind='dm',
                        destination_id=OWNER, content_digest=digest('x'))
        w4.store.insert(c, 'deliveries', id='ack-del', team_id=w4.team, artifact_id='ack-art', inquiry_id=inquiry_id, state='sent',
                        available_at='2026-12-09T10:00:00.000Z', provider_nonce='na', dedupe_key='ack-other', created_at='2026-12-09T10:00:00.000Z',
                        transport_kind='dm', requester_user_id=OWNER, provider_message_id='123456789012345678', sent_at='2026-12-09T10:00:00.000Z')
    facts['an_inquiry_with_an_acked_dm_never_gets_a_contact_failed_alert'] = run(w4)['queued'] == 0 and not sent(w4)
    s, _ = failing('rate-limited', [(0, 'DISCORD_REJECTED_429'), (121, 'DISCORD_REJECTED_429')])
    facts['rate_limits_are_not_a_definite_rejection'] = run(s)['queued'] == 0
    k, _ = failing('only-unknown', [(0, 'DELIVERY_UNKNOWN'), (121, 'DELIVERY_UNKNOWN')])
    facts['unknown_only_is_never_contact_failed_or_no_response'] = run(k)['queued'] == 0
    a, did = failing('later-ack', [(0, D), (60, D)])
    at(a, a.clock() + M(1))
    attempt(a, ack=True, delivery_id=did)
    at(a, a.clock() + M(200))
    facts['a_later_ack_ends_it'] = run(a)['queued'] == 0
    # a private query answer failing definitively is never reported (only official task notices are)
    q, _ = failing('private-query', [])
    with q.store.connection(write=True) as c:
        q.store.resource(c, 'qa-private', q.team, 'artifact', visibility='owner_only', owner=OWNER, sources=(q.source,))
        q.store.insert(c, 'artifacts', id='qa-private', team_id=q.team, purpose='query_answer', content='x', destination_kind='dm', destination_id=OWNER,
                       content_digest='d', expires_at='2099-01-01T00:00:00.000Z')
        q.store.insert(c, 'deliveries', id='del-private', team_id=q.team, artifact_id='qa-private', state='delivery_failed', available_at='2026-01-01T00:00:00.000Z',
                       provider_nonce='np', dedupe_key='answer:private', created_at='2026-01-01T00:00:00.000Z', transport_kind='dm',
                       requester_user_id=OWNER, last_error=D)
    at(q, q.clock() + M(500))
    facts['private_query_failures_are_never_reported_to_the_leader'] = run(q)['queued'] == 0

    # both subscriptions: a contact_failed that was queued but never sent (the retry then got a real ACK) must not suppress the
    # independent no_response clock that the ACK starts
    b = make(root, 'contact-then-ack', ['no_response', 'contact_failed'], no_response_report_after_minutes=2, contact_failed_after_minutes=3)
    due = b.clock() + timedelta(hours=26)
    assign(b, 'cta', due)
    at(b, due - M(1439))
    reminder_tick(b)
    did = rows(b, "SELECT d.id FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id WHERE a.purpose='task_notice'")[0]['id']
    attempt(b, ack=False, error=D, retry_after=1, delivery_id=did)
    at(b, b.clock() + M(4))
    attempt(b, ack=False, error=D, retry_after=1, delivery_id=did)
    run(b)
    contact = sent(b)
    at(b, b.clock() + timedelta(seconds=5))
    attempt(b, ack=True, delivery_id=did)                                  # the retry succeeds: a real provider ACK
    acked = rows(b, 'SELECT sent_at FROM inquiries')[0]['sent_at']
    facts['the_queued_contact_failed_is_stopped_by_the_ack'] = (
        len(contact) == 1 and reasons(contact[0]) == ['contact_failed'] and acked is not None and not claimable(b, contact[0]['delivery_id']))
    at(b, b.clock() + M(1))
    early = run(b)['queued']
    at(b, b.clock() + M(2))
    run(b)
    found = [r for r in sent(b) if r['event_key'].startswith('no_response:')]
    facts['a_later_ack_starts_an_independent_no_response_clock_despite_the_stopped_contact_failed_row'] = (
        early == 0 and len(found) == 1 and reasons(found[0]) == ['no_response'] and claimable(b, found[0]['delivery_id'])
        and len([r for r in sent(b) if r['event_key'].startswith('contact_failed:')]) == 1 and run(b)['queued'] == 0)
    return facts


def stale_checks(root):
    facts = {}

    def queued(name, events=('progress_updated', 'blocked'), status='in_progress'):
        w = make(root, name, list(events))
        t = assign(w, name, w.clock() + timedelta(hours=5))
        report(w, t, status, blockers='b' if status == 'blocked' else None)
        run(w)
        found = sent(w)
        assert len(found) == 1, found
        return w, t, found[0]['delivery_id']

    w, t, d = queued('reassign')
    edit(w, t, {'owner_user_id': OTHER}, 'reassign')
    facts['reassignment_stops_the_queued_report'] = not claimable(w, d)
    w, t, d = queued('cancel', status='blocked')
    edit(w, t, {'status': 'cancelled'}, 'cancel')
    facts['cancelled_task_stops_it'] = not claimable(w, d)
    w, t, d = queued('closed', status='blocked')
    complete(w, t, OWNER, 'owner')
    facts['a_blocked_report_is_stale_once_the_task_is_completed'] = not claimable(w, d)
    # a REAL pause (the store's own leader decision path). Overdue is not version-keyed, so the pause is the ONLY thing that can stop it
    def overdue_queued(name):
        o = make(root, name, ['overdue'])
        ot = assign(o, name, o.clock() + M(30))
        at(o, o.clock() + M(31))
        run(o)
        found = sent(o)
        assert len(found) == 1, found
        return o, ot, found[0]['delivery_id']
    control, _, control_delivery = overdue_queued('pause-control')
    o, ot, od = overdue_queued('paused')
    with o.store.connection(write=True) as c:
        o.store._update_task_in_transaction(c, o.team, ot, LEADER, version(o, ot), {'description': 'wait for a leader decision'},
                                            event_key='pause:' + o.snowflake(), reason='pause', pause_reason='ACCESS_DENIED_USER')
    state = rows(o, 'SELECT activation_state,activation_reason FROM tasks WHERE id=?', ot)[0]
    facts['paused_task_stops_it'] = (state == {'activation_state': 'awaiting_leader_decision', 'activation_reason': 'ACCESS_DENIED_USER'}
                                     and claimable(control, control_delivery) and not claimable(o, od))
    w, t, d = queued('moved-on', status='blocked')
    report(w, t, 'in_progress')
    facts['a_newer_report_makes_the_blocked_report_stale'] = not claimable(w, d)
    w, t, d = queued('settings')
    before = len(sent(w))
    configure(w, ['progress_updated', 'blocked'])
    run(w)
    facts['a_new_settings_version_stops_it_and_never_replays'] = not claimable(w, d) and len(sent(w)) == before and run(w)['queued'] == 0
    w, t, d = queued('handover')
    w.store.configure_team(GUILD, NEW_LEADER)
    epochs = rows(w, 'SELECT version,leader_user_id FROM leader_epochs WHERE team_id=? ORDER BY version', w.team)
    facts['leader_transfer_stops_the_old_leaders_report_and_logs_the_epoch'] = (
        not claimable(w, d) and len(epochs) == 2 and epochs[-1]['leader_user_id'] == NEW_LEADER and run(w)['queued'] == 0)
    again = rows(w, 'SELECT count(*) AS n FROM leader_epochs')[0]['n']
    w.store.configure_team(GUILD, NEW_LEADER)
    facts['reselecting_the_same_leader_logs_no_new_epoch'] = rows(w, 'SELECT count(*) AS n FROM leader_epochs')[0]['n'] == again
    w, t, d = queued('expiry')
    at(w, w.clock() + timedelta(hours=25))
    facts['an_event_older_than_24_hours_is_never_sent'] = not claimable(w, d) and run(w)['queued'] == 0
    w, t, d = queued('proof')
    deleted = tamper(w, "DELETE FROM operation_requests WHERE tool_name='workflow_delivery_v1' AND result_resource_id=(SELECT artifact_id FROM deliveries WHERE id=?)", d)
    facts['a_deleted_proof_denies_the_delivery'] = (not deleted) or not claimable(w, d)
    w, t, d = queued('forged-text')
    altered = tamper(w, 'UPDATE artifacts SET content=content||? WHERE id=(SELECT artifact_id FROM deliveries WHERE id=?)', ' 多一行', d)
    facts['altered_text_is_refused'] = (not altered) or not claimable(w, d)
    legacy = make(root, 'legacy', [])
    lt = assign(legacy, 'legacy', legacy.clock() + timedelta(hours=5))
    with legacy.store.connection(write=True) as c:                       # shaped like the retired contact-failure producer: no proof
        legacy.store.resource(c, 'legacy-art', legacy.team, 'artifact', visibility='owner_and_leader', owner=OWNER, sources=(legacy.source,))
        legacy.store.insert(c, 'artifacts', id='legacy-art', team_id=legacy.team, purpose='leader_report', task_id=lt, content='x', destination_kind='dm',
                            destination_id=LEADER, content_digest=digest('x'))
        legacy.store.insert(c, 'deliveries', id='legacy-del', team_id=legacy.team, artifact_id='legacy-art', state='queued', available_at='2026-01-01T00:00:00.000Z',
                            provider_nonce='nl', dedupe_key='legacy', created_at='2026-01-01T00:00:00.000Z', transport_kind='dm', requester_user_id=LEADER)
    facts['an_unproven_legacy_leader_report_is_denied'] = not claimable(legacy, 'legacy-del')
    return facts


def cutover_checks(root):
    facts = {}
    w = make(root, 'before-launch', ['progress_updated'], launch=False)
    t = assign(w, 'before', w.clock() + timedelta(hours=5))
    report(w, t)
    facts['nothing_is_detected_before_the_one_time_launch'] = run(w) == {'launched': False, 'queued': 0, 'errors': 0}
    w.clock.advance(minutes=1)
    first, second = w.store.launch_leader_events(), w.store.launch_leader_events()
    facts['launch_is_once_and_immutable'] = (first['created'] is True and second['created'] is False and first['launched_at'] == second['launched_at']
                                             and not tamper(w, 'UPDATE leader_event_launch SET launched_at=?', '2000-01-01T00:00:00.000Z')
                                             and not tamper(w, 'DELETE FROM leader_event_launch'))
    w.clock.advance(seconds=2)
    facts['a_deploy_does_not_flood_with_earlier_events'] = run(w)['queued'] == 0
    report(w, t)
    facts['the_next_change_after_the_launch_is_reported'] = run(w)['queued'] == 1

    s = make(root, 'settings-change', ['overdue'])
    st = assign(s, 'sc', s.clock() + timedelta(hours=5))
    report(s, st)                                                         # progress_updated is not selected yet
    configure(s, ['overdue', 'progress_updated'])
    s.clock.advance(seconds=2)
    facts['enabling_a_flag_later_does_not_replay_older_events'] = run(s)['queued'] == 0
    report(s, st)
    facts['the_enabled_flag_reports_new_changes'] = run(s)['queued'] == 1

    h = make(root, 'handover-flood', ['progress_updated'])
    ht = assign(h, 'hf', h.clock() + timedelta(hours=5))
    report(h, ht)
    h.store.configure_team(GUILD, NEW_LEADER)
    h.clock.advance(seconds=2)
    facts['a_leader_change_does_not_hand_the_new_leader_the_old_events'] = run(h)['queued'] == 0 and not sent(h)

    z = rows(w, 'SELECT count(*) AS n FROM leader_epochs')[0]['n']
    facts['the_epoch_log_is_append_only'] = z >= 1 and not tamper(w, 'DELETE FROM leader_epochs') and not tamper(w, 'UPDATE leader_epochs SET started_at=?', 'x')
    return facts


def worker_checks(root):
    facts = {}
    w = make(root, 'cli', ['progress_updated'], launch=False, scheduler=False)
    path = str(w.store.path)

    def cli(op, request=None):
        done = subprocess.run([sys.executable, '-m', 'team_storage.cli', '--db', path, op], input=json.dumps(request or {}), cwd=REPO,
                              capture_output=True, text=True, timeout=120)
        line = [x for x in done.stdout.splitlines() if x.startswith('RESULT ')][-1]
        return json.loads(line[len('RESULT '):])
    before = cli('schedule', {'full': True})
    first, second = cli('scheduler-launch'), cli('scheduler-launch')
    facts['the_worker_command_launches_both_once_and_reports_it'] = (
        before['ok'] and 'leader_events' not in before['data'] and first['data']['created'] is True and first['data']['leader_events'] is True
        and second['data']['created'] is False and second['data']['leader_events'] is True)
    # the subprocess runs on the REAL clock: move the synthetic one to it (after the launch), then wait until real time has caught up
    w.clock.value = datetime.now(timezone.utc)
    t = assign(w, 'cli', w.clock() + timedelta(hours=5))
    report(w, t)
    time.sleep(max(0.0, (w.clock() - datetime.now(timezone.utc)).total_seconds()) + 0.3)
    tick = cli('schedule')
    facts['one_schedule_poll_detects_and_queues_the_event'] = tick['ok'] and tick['data']['leader_events']['queued'] == 1 and len(sent(w)) == 1
    facts['the_maintenance_command_no_longer_queues_contact_failures'] = cli('maintenance')['ok'] and len(sent(w)) == 1

    # a failing event pass never blocks the reminder pass, and a failing reminder pass never blocks the event pass
    p = make(root, 'isolation', ['progress_updated'])
    pt = assign(p, 'iso', p.clock() + timedelta(hours=5))
    report(p, pt)

    def boom(*a, **k):
        raise StorageError('INTERNAL')
    original = p.store.run_leader_events
    p.store.run_leader_events = boom
    broken = schedule_tick(p.store, {})
    p.store.run_leader_events = original
    facts['a_failing_event_pass_is_reported_and_reminders_still_run'] = broken['launched'] is True and broken['leader_events'] == {'error': 'INTERNAL'}
    original_plan = p.store.replan_scheduled_jobs
    p.store.replan_scheduled_jobs = boom
    try:
        schedule_tick(p.store, {})
        raised = False
    except StorageError:
        raised = True
    p.store.replan_scheduled_jobs = original_plan
    facts['a_failing_reminder_pass_still_runs_the_event_pass_then_raises'] = raised and len(sent(p)) == 1
    facts['two_passes_never_duplicate_an_event'] = run(p)['queued'] == 0 and run(p)['queued'] == 0 and len(sent(p)) == 1

    # an event dispatch error is visible as a count (no content) and retried; the reminder pass is unaffected
    e = make(root, 'event-errors', ['progress_updated'])
    et = assign(e, 'err', e.clock() + timedelta(hours=5))
    report(e, et)
    with patch.object(leader_events, 'queue_event', side_effect=RuntimeError('secret internal detail')):
        failed = schedule_tick(e.store, {})
    facts['an_event_dispatch_error_is_a_count_only_and_reminders_still_run'] = (
        failed['launched'] is True and failed['leader_events']['errors'] == 1 and failed['leader_events']['queued'] == 0
        and 'secret' not in json.dumps(failed))
    retried = schedule_tick(e.store, {})
    facts['the_failed_event_is_retried_on_the_next_poll'] = retried['leader_events']['queued'] == 1 and retried['leader_events']['errors'] == 0
    return facts


def revision_checks(root):
    """Only the CURRENT revision of a task is ever reported (a newer report/completion supersedes the older one before AND after queuing)."""
    facts = {}
    w = make(root, 'abc', ['blocked', 'progress_updated'])
    t = assign(w, 'abc', w.clock() + timedelta(hours=5))
    report(w, t, 'blocked', blockers='舊阻礙A', text='A')
    report(w, t, 'in_progress', text='B')
    report(w, t, 'blocked', blockers='新阻礙C', text='C')
    run(w)
    found = sent(w)
    facts['blocked_then_in_progress_then_blocked_before_a_poll_reports_only_the_current_one'] = (
        len(found) == 1 and reasons(found[0]) == ['blocked', 'progress_updated'] and '新阻礙C' in found[0]['content']
        and '舊阻礙A' not in found[0]['content'] and run(w)['queued'] == 0)
    s = make(root, 'superseded', ['blocked', 'progress_updated'])
    st = assign(s, 'superseded', s.clock() + timedelta(hours=5))
    report(s, st, 'blocked', blockers='舊')
    run(s)
    old = sent(s)[0]['delivery_id']
    report(s, st, 'in_progress')
    run(s)
    new = [r for r in sent(s) if r['delivery_id'] != old]
    facts['a_queued_report_is_stopped_when_a_newer_revision_supersedes_it'] = (
        not claimable(s, old) and len(new) == 1 and reasons(new[0]) == ['progress_updated'] and claimable(s, new[0]['delivery_id']))

    c = make(root, 'twice', ['task_completed'])
    ct = assign(c, 'twice', c.clock() + timedelta(hours=5))
    complete(c, ct, OWNER, 'owner')
    edit(c, ct, {'status': 'in_progress', 'due_at': utc(c.clock() + timedelta(hours=9))}, 'reopen')
    complete(c, ct, OWNER, 'owner')
    run(c)
    latest = rows(c, "SELECT id FROM task_changes WHERE task_id=? AND reason='tool_update:complete:owner' ORDER BY new_version DESC", ct)
    facts['complete_reopen_complete_before_a_poll_announces_only_the_latest_completion'] = (
        len(latest) == 2 and [r['event_key'] for r in sent(c)] == ['completion:' + latest[0]['id']] and run(c)['queued'] == 0)
    q = make(root, 'completion-superseded', ['task_completed'])
    qt = assign(q, 'cs', q.clock() + timedelta(hours=5))
    complete(q, qt, OWNER, 'owner')
    run(q)
    first = sent(q)[0]['delivery_id']
    edit(q, qt, {'status': 'in_progress', 'due_at': utc(q.clock() + timedelta(hours=9))}, 'reopen')
    facts['a_queued_completion_is_stopped_by_a_reopen'] = not claimable(q, first)
    complete(q, qt, OWNER, 'owner')
    run(q)
    facts['the_new_completion_after_the_reopen_is_reported'] = len(sent(q)) == 2 and run(q)['queued'] == 0
    return facts


def discovery_checks(root):
    """Discovery filters in SQL and pages through everything relevant: reported / inapplicable rows never starve a valid later one."""
    facts = {}
    with patch.object(leader_events, 'PAGE', 1), patch.object(leader_events, 'MAX_QUEUE_PER_TICK', 1):
        w = make(root, 'many', ['progress_updated'])
        tasks = [assign(w, 'many%d' % i, w.clock() + timedelta(hours=5)) for i in range(4)]
        for t in tasks:
            report(w, t)
        queued = [run(w)['queued'] for _ in range(5)]
        facts['one_valid_report_per_pass_still_drains_every_change_in_order_with_nothing_starved'] = (
            queued == [1, 1, 1, 1, 0] and len(sent(w)) == 4 and len({r['event_key'] for r in sent(w)}) == 4)
        v = make(root, 'inapplicable', ['progress_updated'])
        gone = [assign(v, 'gone%d' % i, v.clock() + timedelta(hours=5), owner=THIRD) for i in range(3)]
        for t in gone:
            report(v, t, owner=THIRD)
        observe_member(v.store, GUILD, THIRD, active=False)              # their reports are discovered but can never be sent
        kept = assign(v, 'kept', v.clock() + timedelta(hours=5))
        report(v, kept)
        counter = {'write': 0}
        real = v.store.connection

        def counting(*, write=False):
            counter['write'] += bool(write)
            return real(write=write)
        v.store.connection = counting
        first = run(v)
        v.store.connection = real
        facts['inapplicable_rows_ahead_do_not_hide_a_valid_later_one_and_cost_no_write_lock'] = (
            first['queued'] == 1 and first['errors'] == 0 and [r['event_key'] for r in sent(v)][0].startswith('progress:') and counter['write'] == 1)
        v.store.connection = counting
        counter['write'] = 0
        again = run(v)
        v.store.connection = real
        facts['an_idle_pass_over_reported_and_inapplicable_rows_takes_no_write_transaction'] = again['queued'] == 0 and counter['write'] == 0
    return facts


def settings_checks(root):
    from meeting_ai.settings_contract import SettingsPatch
    from team_storage.settings_glossary import EVENT_FIELDS, FIELDS
    from team_storage.settings_presentation import EVENTS, _value
    from team_storage.store import TeamStore
    facts = {}
    base = {**EXAMPLE_SETTINGS, 'leader_report_events': ['task_completed']}
    facts['task_completed_is_a_separate_enum_value_everywhere'] = (
        SettingsPatch.model_validate({'leader_report_events': ['task_completed']}, strict=True).leader_report_events == ['task_completed']
        and TeamStore.validate_settings(base) is base and len(EVENTS) == 6 and EVENT_FIELDS['task_completed'] == 'leader_report_events'
        and _value('leader_report_events', ['task_completed']) == '任務完成'
        and '任務完成' in FIELDS['leader_report_events']['meaning'])
    try:
        TeamStore.validate_settings({**base, 'leader_report_events': ['task_done']})
        unknown = False
    except StorageError as exc:
        unknown = exc.error_code == 'INVALID_ARGUMENT'
    facts['unknown_event_names_are_still_refused'] = unknown
    w = make(root, 'enroll', ['blocked', 'overdue', 'no_response', 'progress_updated', 'contact_failed'])
    configure(w, ['blocked', 'overdue', 'no_response', 'progress_updated', 'contact_failed'], no_response_report_after_minutes=30, contact_failed_after_minutes=30)
    latest = rows(w, 'SELECT leader_report_events FROM team_settings ORDER BY version DESC')
    facts['saved_settings_are_never_auto_enrolled_into_task_completed'] = all('task_completed' not in json.loads(r['leader_report_events']) for r in latest)
    return facts


def main():
    facts = {}
    with TemporaryDirectory(prefix='aisp-p25-') as directory:
        for check in (settings_checks, basic_checks, subscription_checks, revision_checks, discovery_checks, timer_checks, contact_checks,
                      stale_checks, cutover_checks, worker_checks):
            facts.update(check(directory))
    print(json.dumps(facts, ensure_ascii=True, indent=2))
    return 0 if all(facts.values()) else 1


if __name__ == '__main__':
    sys.exit(main())
