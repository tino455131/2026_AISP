"""P24 / TOOL09 regression: the follow-up DM of a still unanswered inquiry (``team_storage.followups``) on REAL stores, the REAL
scheduler/reminder chain (``schedule_tick``), the REAL outbox (claim -> content -> begin -> finish) and the REAL worker CLI.

Synthetic temp databases only: no network, keys, Discord, model or live data. The only fakes are the clock and "Discord" (a send is the
same ``finish_delivery`` receipt the Node worker records). Nothing here reads language: every outcome is decided from ids, versions,
roles, states, timestamps and receipts."""
import inspect
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from team_storage import followups, inquiries
from team_storage.common import StorageError, utc
from team_storage.task_reminders import SHARE_NOTICE, schedule_tick
from .check_scheduler import M, OTHER, OWNER, assign, at, edit, rows, version
from .check_task_reminders import attempt, tick as reminder_tick
from .check_task_resolution_runtime import EXAMPLE_SETTINGS, GUILD, LEADER, World

REPO = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------------------------------------ fixtures
def ts(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def configure(world, *, offsets=(60,), max_followups=2, interval=60, **extra):
    """Apply a real human-confirmed settings version (effective now)."""
    world.clock.advance(seconds=1)
    current = rows(world, 'SELECT COALESCE(MAX(version),0) AS v FROM team_settings')[0]['v']
    data = {**EXAMPLE_SETTINGS, 'remind_before_minutes': sorted(set(offsets)), 'max_followups': max_followups, **extra}
    if max_followups:
        data['followup_interval_minutes'] = interval
    pending = world.store.draft_action(world.team, LEADER, 'team_settings', data, base_version=current)
    event = world.store.confirm_action(world.team, pending['id'], LEADER, 'interaction:' + world.snowflake(), pending['payload_digest'], 1)
    return world.store.apply_settings(world.team, LEADER, event['id'])


def make(root, name, *, launch=True, scheduler=True, **kw):
    w = World(Path(root) / name, settings=None)
    configure(w, **kw)
    if scheduler:
        w.store.launch_scheduler()
    if launch:
        w.store.launch_followups()
    w.clock.advance(seconds=2)
    return w


def first_ack(w, name, *, owner=OWNER, hours=48, lead=59):
    """A real task whose reminder was dispatched by the real planner and ACKed by "Discord": starts the inquiry's clock. -> task id."""
    due = w.clock() + timedelta(hours=hours)
    t = assign(w, name, due, owner=owner)
    at(w, due - M(lead))
    reminder_tick(w)
    got = attempt(w)
    assert got is not None and got[1]['state'] == 'sent', got
    return t


def inquiry(w, task):
    return rows(w, 'SELECT * FROM inquiries WHERE task_id=? ORDER BY id', task)[0]


def ftick(w):
    return schedule_tick(w.store, {})


def ledger(w):
    return rows(w, 'SELECT * FROM task_followups ORDER BY created_at,seq,round,id')


def followup_deliveries(w):
    return rows(w, "SELECT d.*,a.content,a.destination_id,a.purpose,a.expires_at AS artifact_expires FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id "
                   "JOIN scheduled_jobs j ON j.id=d.job_id WHERE j.kind='followup' ORDER BY d.created_at,d.id")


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


def queued(root, name, **kw):
    """-> (world, task, the queued follow-up's delivery id, sent_at of the first ACK)."""
    w = make(root, name, **kw)
    t = first_ack(w, name)
    sent0 = ts(inquiry(w, t)['sent_at'])
    at(w, sent0 + M(60))
    r = ftick(w)
    assert r['followups']['queued'] == 1, r
    found = followup_deliveries(w)
    assert len(found) == 1, found
    return w, t, found[0]['id'], sent0


# ------------------------------------------------------------------------------------------------ scenarios
def basic_checks(root):
    f = {}
    w = make(root, 'basic')
    t = first_ack(w, 'basic')
    inq = inquiry(w, t)
    sent0 = ts(inq['sent_at'])
    f['the_first_ack_starts_the_clock_after_the_launch'] = inq['state'] == 'awaiting_reply' and inq['followup_count'] == 0 and inq['sent_at'] >= rows(w, 'SELECT launched_at FROM followup_launch')[0]['launched_at']
    at(w, sent0 + M(59))
    early = ftick(w)
    f['nothing_is_asked_before_sent_at_plus_interval'] = early['followups']['queued'] == 0 and not ledger(w)
    at(w, sent0 + M(60))
    due = ftick(w)
    f['one_followup_is_queued_at_sent_at_plus_interval'] = due['followups']['queued'] == 1 and len(ledger(w)) == 1
    again = ftick(w)
    f['a_second_pass_never_duplicates_the_logical_delivery'] = again['followups']['queued'] == 0 and len(ledger(w)) == 1 and len(followup_deliveries(w)) == 1
    row, delivery = ledger(w)[0], followup_deliveries(w)[0]
    job = rows(w, 'SELECT * FROM scheduled_jobs WHERE id=?', row['job_id'])[0]
    f['it_is_a_private_dm_task_notice_bound_to_the_same_inquiry_and_job'] = (
        delivery['transport_kind'] == 'dm' and delivery['purpose'] == 'task_notice' and delivery['destination_id'] == OWNER and delivery['inquiry_id'] == inq['id']
        and row['inquiry_id'] == inq['id'] and row['seq'] == 1 and row['round'] == 1 and row['state'] == 'pending' and job['kind'] == 'followup'
        and job['inquiry_id'] == inq['id'] and job['owner_user_id'] == OWNER and job['offsets_json'] is None
        and rows(w, 'SELECT visibility,private_owner_user_id FROM resources WHERE id=?', delivery['artifact_id']) == [{'visibility': 'owner_only', 'private_owner_user_id': OWNER}])
    f['the_proof_is_the_scheduler_binding_record'] = (
        rows(w, "SELECT actor_kind,job_id FROM operation_requests WHERE tool_name='workflow_delivery_v1' AND result_resource_id=?", delivery['artifact_id'])
        == [{'actor_kind': 'scheduler', 'job_id': job['id']}] and json.loads(rows(w, 'SELECT result_json FROM operation_requests WHERE result_resource_id=?', delivery['artifact_id'])[0]['result_json'])['kind'] == 'task_followup')
    f['the_text_carries_only_the_title_and_due_time'] = delivery['content'] == followups.render('basic', utc(rows(w, 'SELECT due_at FROM tasks WHERE id=?', t)[0]['due_at']), json.loads(rows(w, 'SELECT result_json FROM operation_requests WHERE result_resource_id=?', delivery['artifact_id'])[0]['result_json'])['display_zone'])

    unknown = attempt(w, ack=False)                       # an unresolved send: nothing is counted, same logical delivery / nonce
    f['an_unresolved_send_counts_nothing_and_keeps_the_same_delivery'] = (
        unknown[1]['state'] == 'delivery_unknown' and inquiry(w, t)['followup_count'] == 0 and len(followup_deliveries(w)) == 1
        and followup_deliveries(w)[0]['provider_nonce'] == delivery['provider_nonce'])
    w.clock.advance(seconds=2)
    claim, done = attempt(w)
    ack_at = rows(w, 'SELECT acked_at FROM task_followups')[0]['acked_at']
    f['only_the_real_ack_counts_it_once_and_sent_at_is_preserved'] = (
        done['state'] == 'sent' and inquiry(w, t)['followup_count'] == 1 and inquiry(w, t)['sent_at'] == inq['sent_at'] and ack_at
        and rows(w, 'SELECT state FROM task_followups')[0]['state'] == 'acked')
    w.store.finish_delivery(claim['id'], claim['lease_token'], message_id=w.snowflake())      # a duplicate / late receipt
    w.store.finish_delivery(claim['id'], claim['lease_token'], message_id=w.snowflake())
    f['a_duplicate_or_late_receipt_never_counts_twice'] = (inquiry(w, t)['followup_count'] == 1 and inquiry(w, t)['sent_at'] == inq['sent_at']
                                                          and rows(w, 'SELECT acked_at FROM task_followups')[0]['acked_at'] == ack_at)

    at(w, ts(ack_at) + M(59))
    wait = ftick(w)
    f['the_next_interval_is_measured_from_the_previous_real_ack'] = wait['followups']['queued'] == 0 and len(ledger(w)) == 1
    at(w, ts(ack_at) + M(60))
    second = ftick(w)
    f['the_second_followup_is_due_one_interval_after_the_ack'] = second['followups']['queued'] == 1 and [r['seq'] for r in ledger(w)] == [1, 2]
    attempt(w)
    at(w, w.clock() + timedelta(hours=10))
    capped = ftick(w)
    f['max_followups_caps_the_total_per_inquiry'] = capped['followups']['queued'] == 0 and inquiry(w, t)['followup_count'] == 2 and len(ledger(w)) == 2
    f['the_followup_never_touched_the_original_sent_at'] = inquiry(w, t)['sent_at'] == inq['sent_at']
    return f


def downtime_checks(root):
    f = {}
    w = make(root, 'downtime')
    t = first_ack(w, 'downtime')
    sent0 = ts(inquiry(w, t)['sent_at'])
    at(w, sent0 + timedelta(hours=10))                   # ten intervals missed (the worker was down)
    r = ftick(w)
    f['after_downtime_exactly_one_coalesced_followup_is_asked'] = r['followups']['queued'] == 1 and len(ledger(w)) == 1 and ledger(w)[0]['due_at'] < w.store.now()
    attempt(w)
    ack = ts(rows(w, 'SELECT acked_at FROM task_followups')[0]['acked_at'])
    burst = [ftick(w)['followups']['queued'] for _ in range(3)]
    f['no_burst_after_the_late_ack'] = burst == [0, 0, 0] and len(ledger(w)) == 1
    at(w, ack + M(59))
    f['the_next_one_waits_a_full_interval_from_the_real_ack'] = ftick(w)['followups']['queued'] == 0
    at(w, ack + M(60))
    f['and_then_it_is_asked_once'] = ftick(w)['followups']['queued'] == 1 and [r['seq'] for r in ledger(w)] == [1, 2]
    return f


def round_checks(root):
    """A missed / failed delivery never permanently kills later follow-ups, and never repeats in a loop."""
    f = {}
    w = make(root, 'rounds')
    t = first_ack(w, 'rounds')
    sent0 = ts(inquiry(w, t)['sent_at'])
    at(w, sent0 + M(60))
    f['round_1_is_queued'] = ftick(w)['followups']['queued'] == 1
    at(w, sent0 + M(121))                                # the first round was never ACKed and its validity (one interval) is over
    r = ftick(w)
    one = ledger(w)[0]
    f['an_expired_round_is_ended_and_its_delivery_and_job_stopped'] = (
        r['followups']['ended'] == 1 and r['followups']['queued'] == 0 and one['state'] == 'ended' and one['end_reason'] == 'expired'
        and rows(w, 'SELECT processing_state FROM deliveries WHERE id=?', one['delivery_id'])[0]['processing_state'] == 'stopped'
        and rows(w, 'SELECT state FROM scheduled_jobs WHERE id=?', one['job_id'])[0]['state'] == 'stale' and inquiry(w, t)['followup_count'] == 0)
    at(w, sent0 + M(180))
    f['a_failed_round_is_not_retried_sooner_than_one_interval_after_it_ended'] = ftick(w)['followups']['queued'] == 0 and len(ledger(w)) == 1
    at(w, sent0 + M(181))
    f['a_later_round_is_queued_for_the_same_slot'] = ftick(w)['followups']['queued'] == 1 and [(r['seq'], r['round']) for r in ledger(w)] == [(1, 1), (1, 2)]
    at(w, sent0 + M(242))
    ftick(w)
    at(w, sent0 + M(302))
    third = ftick(w)
    at(w, sent0 + M(363))
    ftick(w)
    f['rounds_are_bounded'] = third['followups']['queued'] == 1 and len(ledger(w)) == followups.MAX_ROUNDS and all(r['state'] == 'ended' for r in ledger(w))
    at(w, sent0 + timedelta(days=30))
    f['an_exhausted_slot_is_never_asked_again'] = ftick(w)['followups']['queued'] == 0 and len(ledger(w)) == followups.MAX_ROUNDS and inquiry(w, t)['followup_count'] == 0

    # the receipt of an ended round arrives LATE: it still counts, once, and nothing else is queued for that slot
    l = make(root, 'late-ack')
    lt = first_ack(l, 'late')
    original_sent = inquiry(l, lt)['sent_at']
    s0 = ts(original_sent)
    at(l, s0 + M(60))
    ftick(l)
    claim = l.store.claim_delivery()
    l.store.delivery_content(claim['id'], claim['lease_token'])
    l.store.start_delivery_attempt(claim['id'], claim['lease_token'])         # the send is in flight when its validity runs out
    at(l, s0 + M(121))
    ftick(l)
    ended = ledger(l)[0]
    l.store.finish_delivery(claim['id'], claim['lease_token'], message_id=l.snowflake())
    l.store.finish_delivery(claim['id'], claim['lease_token'], message_id=l.snowflake())
    f['a_late_receipt_of_an_ended_round_counts_exactly_once'] = (
        ended['state'] == 'ended' and inquiry(l, lt)['followup_count'] == 1 and rows(l, 'SELECT state FROM task_followups')[0]['state'] == 'acked'
        and inquiry(l, lt)['sent_at'] == original_sent and len(ledger(l)) == 1)
    at(l, l.clock() + M(30))
    f['and_it_does_not_trigger_a_new_round_for_the_same_slot'] = ftick(l)['followups']['queued'] == 0 and len(ledger(l)) == 1
    return f


def stop_checks(root):
    f = {}
    # answered (any recorded reply, including the one the progress PREVIEW records: needs clarification / awaiting confirmation)
    w = make(root, 'answered-before')
    t = first_ack(w, 'ab')
    sent0 = ts(inquiry(w, t)['sent_at'])
    done = inquiries.record_reply(w.store, w.scope(OWNER), task_id=t, optional=True)
    at(w, sent0 + M(60))
    f['an_answered_inquiry_is_never_followed_up'] = done['first'] is True and ftick(w)['followups']['queued'] == 0 and not ledger(w)
    w, t, d, _ = queued(root, 'answered-after')
    inquiries.record_reply(w.store, w.scope(OWNER), task_id=t, optional=True)
    f['a_reply_after_queuing_stops_the_queued_followup'] = not claimable(w, d)
    ftick(w)
    f['and_the_ledger_ends_it_as_closed_without_counting'] = (ledger(w)[0]['state'] == 'ended' and ledger(w)[0]['end_reason'] == 'closed'
                                                             and inquiry(w, t)['followup_count'] == 0)
    w, t, d, _ = queued(root, 'reassign')
    edit(w, t, {'owner_user_id': OTHER}, 'reassign')
    f['a_changed_owner_stops_it'] = not claimable(w, d)
    at(w, w.clock() + timedelta(hours=5))
    f['and_the_new_owner_is_never_given_the_old_inquiry'] = ftick(w)['followups']['queued'] == 0 and all(r['owner_user_id'] == OWNER for r in ledger(w))
    w, t, d, _ = queued(root, 'cancel')
    edit(w, t, {'status': 'cancelled'}, 'cancel')
    f['a_closed_task_stops_it'] = not claimable(w, d)
    o, ot, od, _ = queued(root, 'paused')
    with o.store.connection(write=True) as c:
        o.store._update_task_in_transaction(c, o.team, ot, LEADER, version(o, ot), {'description': 'wait for a leader decision'},
                                            event_key='pause:' + o.snowflake(), reason='pause', pause_reason='ACCESS_DENIED_USER')
    f['an_inactive_task_stops_it'] = rows(o, 'SELECT activation_state FROM tasks WHERE id=?', ot)[0]['activation_state'] == 'awaiting_leader_decision' and not claimable(o, od)
    w, t, d, _ = queued(root, 'description')
    edit(w, t, {'description': 'more detail'}, 'description')
    f['a_changed_task_version_stops_it'] = not claimable(w, d)

    # settings: only an APPLIED, human-confirmed version counts; every later change is re-derived
    w, t, d, _ = queued(root, 'settings-off')
    configure(w, max_followups=0)
    f['turning_followups_off_stops_the_queued_one'] = not claimable(w, d)
    w, t, d, _ = queued(root, 'settings-longer')
    configure(w, interval=240)
    f['a_longer_interval_makes_the_queued_one_not_yet_due'] = not claimable(w, d)
    w, t, d, _ = queued(root, 'settings-unrelated')
    configure(w, offsets=(60, 30))
    f['an_unrelated_settings_change_keeps_the_same_logical_followup'] = (
        claimable(w, d) and len(ledger(w)) == 1 and ftick(w)['followups']['queued'] == 0 and len(followup_deliveries(w)) == 1)
    g = make(root, 'settings-draft', max_followups=0)
    gt = first_ack(g, 'draft')
    gs = ts(inquiry(g, gt)['sent_at'])
    current = rows(g, 'SELECT MAX(version) AS v FROM team_settings')[0]['v']
    pending = g.store.draft_action(g.team, LEADER, 'team_settings', {**EXAMPLE_SETTINGS, 'max_followups': 2, 'followup_interval_minutes': 60}, base_version=current)
    g.store.confirm_action(g.team, pending['id'], LEADER, 'interaction:' + g.snowflake(), pending['payload_digest'], 1)      # confirmed, NOT applied
    at(g, gs + M(120))
    f['settings_that_are_not_applied_enable_nothing'] = ftick(g)['followups']['queued'] == 0 and not ledger(g)
    n = make(root, 'no-settings-followups', max_followups=0)
    nt = first_ack(n, 'nosettings')
    at(n, ts(inquiry(n, nt)['sent_at']) + M(500))
    f['max_followups_zero_means_none'] = ftick(n)['followups']['queued'] == 0

    # proof and audience
    w, t, d, _ = queued(root, 'proof')
    deleted = tamper(w, "DELETE FROM operation_requests WHERE tool_name='workflow_delivery_v1' AND result_resource_id=(SELECT artifact_id FROM deliveries WHERE id=?)", d)
    f['a_deleted_proof_denies_the_delivery'] = (not deleted) or not claimable(w, d)
    w, t, d, _ = queued(root, 'forged')
    altered = tamper(w, 'UPDATE artifacts SET content=content||? WHERE id=(SELECT artifact_id FROM deliveries WHERE id=?)', ' 多一行', d)
    f['altered_text_is_refused'] = (not altered) or not claimable(w, d)
    w, t, d, _ = queued(root, 'source')
    gone = tamper(w, "UPDATE sources SET availability='deleted' WHERE id=?", w.source)
    f['a_source_that_is_no_longer_present_denies_the_delivery'] = (not gone) or not claimable(w, d)
    w, t, d, _ = queued(root, 'recipient')
    moved = tamper(w, 'UPDATE artifacts SET destination_id=? WHERE id=(SELECT artifact_id FROM deliveries WHERE id=?)', OTHER, d)
    f['another_recipient_is_refused'] = (not moved) or not claimable(w, d)
    w, t, d, _ = queued(root, 'expiry')
    at(w, w.clock() + M(61))
    f['an_expired_followup_is_never_sent'] = not claimable(w, d)
    w, t, d, _ = queued(root, 'claim-ok')
    claim = w.store.claim_delivery(d)
    content = w.store.delivery_content(claim['id'], claim['lease_token'])
    f['a_valid_followup_passes_claim_content_and_begin_as_a_project_dm'] = (
        claim['delivery_authority'] == 'project' and claim['transport_kind'] == 'dm' and claim['private_owner_user_id'] == OWNER and claim['destination_id'] == OWNER
        and claim['visibility'] == 'owner_only' and bool(claim['sources']) and content and w.store.start_delivery_attempt(claim['id'], claim['lease_token']))
    # the follow-up is due at ~10:00 UTC = 18:00 Taipei: outside the team's only delivery window
    ww = make(root, 'windows', delivery_windows=[{'weekdays': list(range(7)), 'start': '00:00', 'end': '01:00'}], daily_summary_time='00:30')
    wt = first_ack(ww, 'windows')
    at(ww, ts(inquiry(ww, wt)['sent_at']) + M(60))
    ftick(ww)
    f['delivery_windows_are_ignored'] = len(ledger(ww)) == 1 and claimable(ww, ledger(ww)[0]['delivery_id'])
    return f


def barrier_checks(root):
    f = {}
    # not launched: nothing, and the tick answers exactly as before
    w = make(root, 'unlaunched', launch=False)
    t = first_ack(w, 'u')
    at(w, ts(inquiry(w, t)['sent_at']) + M(500))
    r = ftick(w)
    f['nothing_happens_before_the_launch'] = 'followups' not in r and not ledger(w) and w.store.run_followups() == {'launched': False, 'queued': 0, 'ended': 0, 'errors': 0}

    # the upgrade: two old (demo) inquiries exist and are ACKed BEFORE the launch; one of them gets another reminder AFTER it
    o = make(root, 'old', launch=False, offsets=(120, 59))
    due = o.clock() + timedelta(hours=96)
    old = [assign(o, 'old1', due), assign(o, 'old2', due)]
    at(o, due - M(119))
    reminder_tick(o)
    for _ in range(2):
        attempt(o)
    old_sent = {x: inquiry(o, x)['sent_at'] for x in old}
    o.clock.advance(minutes=30)                           # the upgrade: the real activation (worker launch) comes AFTER those ACKs
    first, second = o.store.launch_followups(), o.store.launch_followups()
    f['the_launch_is_once_and_immutable'] = (first['created'] is True and second['created'] is False and first['launched_at'] == second['launched_at']
                                             and not tamper(o, 'UPDATE followup_launch SET launched_at=?', '2000-01-01T00:00:00.000Z')
                                             and not tamper(o, 'DELETE FROM followup_launch'))
    at(o, due - M(58))
    reminder_tick(o)                                      # the SECOND offset of the same occurrence reuses the same open inquiry
    for _ in range(2):
        attempt(o)
    at(o, due + timedelta(days=3))
    r = ftick(o)
    f['old_inquiries_are_never_contacted_after_the_upgrade'] = r['followups']['queued'] == 0 and not ledger(o) and not followup_deliveries(o)
    f['a_later_reminder_of_an_old_inquiry_never_resurrects_it'] = (
        all(inquiry(o, x)['sent_at'] == old_sent[x] and inquiry(o, x)['state'] == 'awaiting_reply' for x in old) and ftick(o)['followups']['queued'] == 0)
    # a NEW inquiry first ACKed after the launch is followed up; the old ones still are not
    configure(o, offsets=(60,))                           # one offset only: no second reminder collides with the follow-up of the new inquiry
    nt = assign(o, 'new', o.clock() + timedelta(hours=48))
    nd = rows(o, 'SELECT due_at FROM tasks WHERE id=?', nt)[0]['due_at']
    at(o, ts(nd) - M(59))
    reminder_tick(o)
    attempt(o)
    at(o, ts(inquiry(o, nt)['sent_at']) + M(60))
    r = ftick(o)
    f['a_new_inquiry_after_the_launch_is_followed_up_and_old_ones_are_not'] = (
        r['followups']['queued'] == 1 and [x['inquiry_id'] for x in ledger(o)] == [inquiry(o, nt)['id']])

    # an inquiry whose sent_at is not backed by a real receipt (a stamped timestamp) is never followed up
    s = make(root, 'stamped')
    st = assign(s, 'stamped', s.clock() + timedelta(hours=48))
    due2 = ts(rows(s, 'SELECT due_at FROM tasks WHERE id=?', st)[0]['due_at'])
    at(s, due2 - M(59))
    reminder_tick(s)                                      # dispatched, never sent
    with s.store.connection(write=True) as c:
        c.execute('UPDATE inquiries SET sent_at=? WHERE task_id=?', (s.store.now(), st))
    at(s, s.clock() + M(200))
    f['an_arbitrary_sent_at_is_never_a_receipt'] = ftick(s)['followups']['queued'] == 0 and not ledger(s)
    return f


def collision_checks(root):
    f = {}
    # a reminder due at the SAME moment (additional offset, same inquiry): same tick, the reminder wins, the followup waits for its ACK + interval
    w = make(root, 'same-tick', offsets=(120, 59))
    due = w.clock() + timedelta(hours=48)
    t = assign(w, 'st', due)
    at(w, due - M(119))
    reminder_tick(w)
    attempt(w)
    sent0 = ts(inquiry(w, t)['sent_at'])
    at(w, due - M(59))                                     # == sent_at + 60: the followup AND the second reminder are due now
    r = ftick(w)
    f['a_due_reminder_in_the_same_tick_defers_the_followup'] = r['followups']['queued'] == 0 and not ledger(w) and len(rows(w, "SELECT 1 FROM deliveries WHERE state='queued'")) == 1
    _, ack = attempt(w)
    ack_at = ts(rows(w, "SELECT d.sent_at FROM deliveries d ORDER BY d.sent_at DESC LIMIT 1")[0]['sent_at'])
    f['the_reminder_is_delivered_and_keeps_the_original_sent_at'] = ack['state'] == 'sent' and ts(inquiry(w, t)['sent_at']) == sent0
    at(w, ack_at + M(59))
    f['no_followup_within_one_interval_of_the_latest_delivered_reminder'] = ftick(w)['followups']['queued'] == 0
    at(w, ack_at + M(60))
    f['then_one_followup_is_asked'] = ftick(w)['followups']['queued'] == 1 and ts(inquiry(w, t)['sent_at']) == sent0

    # a followup already in flight when a reminder fires is superseded (never two notices at once)
    v = make(root, 'in-flight', offsets=(120, 30))
    vdue = v.clock() + timedelta(hours=48)
    vt = assign(v, 'inflight', vdue)
    at(v, vdue - M(119))
    reminder_tick(v)
    attempt(v)
    vsent = ts(inquiry(v, vt)['sent_at'])
    at(v, vsent + M(60))
    f['the_followup_is_queued_first'] = ftick(v)['followups']['queued'] == 1
    fid = followup_deliveries(v)[0]['id']
    at(v, vdue - M(30))
    ftick(v)                                               # the reminder is dispatched in this tick
    f['a_reminder_that_appears_supersedes_the_followup'] = not claimable(v, fid)
    ftick(v)
    row = ledger(v)[0]
    f['and_the_ledger_ends_it_as_superseded_without_burning_a_round'] = (
        row['state'] == 'ended' and row['end_reason'] == 'superseded' and inquiry(v, vt)['followup_count'] == 0)
    got = attempt(v)
    f['the_reminder_itself_is_unaffected'] = got is not None and got[1]['state'] == 'sent'
    return f


def slot_checks(root):
    """One logical (inquiry, seq) advances ``followup_count`` ONCE, whichever real receipt arrives first; every real receipt is kept."""
    f = {}

    def two_rounds(name, max_followups):
        w = make(root, name, max_followups=max_followups)
        t = first_ack(w, name)
        s0 = ts(inquiry(w, t)['sent_at'])
        at(w, s0 + M(60))
        ftick(w)
        c1 = w.store.claim_delivery()
        w.store.delivery_content(c1['id'], c1['lease_token'])
        w.store.start_delivery_attempt(c1['id'], c1['lease_token'])      # round 1 is in flight and never finished in time
        at(w, s0 + M(121))
        ftick(w)                                                          # round 1 ends (expired); its delivery is stopped
        at(w, s0 + M(181))
        r = ftick(w)                                                      # round 2 of the SAME slot
        assert r['followups']['queued'] == 1 and [(x['seq'], x['round']) for x in ledger(w)] == [(1, 1), (1, 2)], ledger(w)
        return w, t, c1

    def message(w, delivery):
        return rows(w, 'SELECT provider_message_id FROM deliveries WHERE id=?', delivery)[0]['provider_message_id']

    # the OLD round's receipt arrives first, while round 2 is already leased: the slot counts once and round 2 is never sent
    w, t, c1 = two_rounds('slot-old-first', 1)
    c2 = w.store.claim_delivery()
    w.store.delivery_content(c2['id'], c2['lease_token'])                 # leased, content read, not begun
    old = w.snowflake()
    w.store.finish_delivery(c1['id'], c1['lease_token'], message_id=old)
    try:
        w.store.start_delivery_attempt(c2['id'], c2['lease_token'])
        begun = True
    except StorageError as exc:
        begun = exc.error_code != 'STALE_JOB'
    r1, r2 = ledger(w)
    f['old_receipt_first_counts_the_slot_once'] = inquiry(w, t)['followup_count'] == 1 and r1['state'] == 'acked' and message(w, r1['delivery_id']) == old
    f['and_the_pending_sibling_round_is_closed_and_refused_even_when_leased'] = (
        r2['state'] == 'ended' and r2['end_reason'] == 'closed' and not begun and not claimable(w, r2['delivery_id'])
        and rows(w, 'SELECT processing_state,state FROM deliveries WHERE id=?', r2['delivery_id']) == [{'processing_state': 'stopped', 'state': 'queued'}])
    at(w, w.clock() + timedelta(hours=10))
    f['no_further_followup_for_a_slot_that_was_delivered_and_capped'] = (
        ftick(w)['followups']['queued'] == 0 and len(ledger(w)) == 2 and len(followup_deliveries(w)) == 2 and inquiry(w, t)['followup_count'] == 1)

    # the NEW round is delivered first, then the late receipt of the old round: both real ids are kept, the count stays 1
    w, t, c1 = two_rounds('slot-new-first', 1)
    c2 = w.store.claim_delivery()
    w.store.delivery_content(c2['id'], c2['lease_token'])
    w.store.start_delivery_attempt(c2['id'], c2['lease_token'])
    new = w.snowflake()
    w.store.finish_delivery(c2['id'], c2['lease_token'], message_id=new)
    w.clock.advance(minutes=1)
    old = w.snowflake()
    w.store.finish_delivery(c1['id'], c1['lease_token'], message_id=old)
    w.store.finish_delivery(c1['id'], c1['lease_token'], message_id=w.snowflake())      # and a duplicate of it
    r1, r2 = ledger(w)
    f['new_receipt_first_then_a_late_old_receipt_counts_the_slot_once'] = (
        inquiry(w, t)['followup_count'] == 1 and r1['state'] == 'acked' and r2['state'] == 'acked'
        and message(w, r1['delivery_id']) == old and message(w, r2['delivery_id']) == new and old != new)
    at(w, w.clock() + timedelta(hours=10))
    f['and_nothing_more_is_asked_for_max_one'] = ftick(w)['followups']['queued'] == 0 and len(ledger(w)) == 2 and inquiry(w, t)['followup_count'] == 1

    # the next follow-up is never earlier than one interval after the LATEST real receipt, even a late one
    w, t, c1 = two_rounds('slot-anchor', 2)
    c2 = w.store.claim_delivery()
    w.store.delivery_content(c2['id'], c2['lease_token'])
    w.store.start_delivery_attempt(c2['id'], c2['lease_token'])
    w.store.finish_delivery(c2['id'], c2['lease_token'], message_id=w.snowflake())
    w.clock.advance(minutes=20)
    w.store.finish_delivery(c1['id'], c1['lease_token'], message_id=w.snowflake())
    latest = w.clock()
    at(w, latest + M(59))
    early = ftick(w)['followups']['queued']
    at(w, latest + M(60))
    f['the_next_followup_waits_one_interval_after_the_latest_real_receipt'] = (
        early == 0 and inquiry(w, t)['followup_count'] == 1 and ftick(w)['followups']['queued'] == 1 and ledger(w)[-1]['seq'] == 2)
    return f


def display_checks(root):
    f = {}
    w, t, d, _ = queued(root, 'copy')
    content = rows(w, 'SELECT a.content FROM deliveries x JOIN artifacts a ON a.id=x.artifact_id WHERE x.id=?', d)[0]['content']
    f['the_followup_copy_is_concise_keeps_the_privacy_line_and_has_no_quick_ack_hint'] = (
        content.startswith('📌 **進度追問**') and SHARE_NOTICE in content and '先回覆' not in content and '也可以' not in content and len(content.splitlines()) == 8)
    # the sealed text is only sent in the zone that is still the confirmed one; a moved zone replans without burning a round
    w, t, d, _ = queued(root, 'zone-moved')
    with patch('team_storage.time_display.zone_in', return_value='Asia/Tokyo'):
        stale = not claimable(w, d)
        ftick(w)
    first = ledger(w)[0]
    f['a_changed_display_zone_stops_the_sealed_text'] = stale and first['state'] == 'ended' and first['end_reason'] == 'superseded'
    at(w, ts(first['ended_at']) + M(59))
    early = ftick(w)['followups']['queued']
    at(w, ts(first['ended_at']) + M(60))
    again = ftick(w)['followups']['queued']
    f['and_it_is_replanned_with_the_current_zone_after_one_interval'] = (
        early == 0 and again == 1 and [(x['seq'], x['round']) for x in ledger(w)] == [(1, 1), (1, 2)] and claimable(w, ledger(w)[1]['delivery_id']))
    # a settings change that leaves the zone and eligibility alone keeps the very same logical followup
    w, t, d, _ = queued(root, 'zone-kept')
    configure(w, offsets=(60, 45), interval=60, max_followups=2)
    f['an_unrelated_settings_version_keeps_the_same_logical_followup_and_delivery'] = (
        claimable(w, d) and len(ledger(w)) == 1 and ftick(w)['followups']['queued'] == 0 and len(followup_deliveries(w)) == 1)
    return f


def reply_checks(root):
    f = {}
    w, t, d, sent0 = queued(root, 'reply')
    claim, done = attempt(w)
    msg = rows(w, 'SELECT provider_message_id FROM deliveries WHERE id=?', d)[0]['provider_message_id']
    inq = inquiry(w, t)
    ask = lambda message_id, member=OWNER: {'guild_id': GUILD, 'member_id': member, 'dm_channel_id': '500', 'event_key': 'message:1', 'bot_user_id': '99',
                                              'question': 'x', **({'inquiry_reply_message_id': message_id} if message_id else {})}
    bound = inquiries.reminder_reply(w.store, ask(msg))
    f['a_reply_to_the_followup_dm_binds_to_the_same_inquiry'] = bound == {'delivery_id': d, 'inquiry_id': inq['id'], 'task_id': t}
    f['only_the_owner_and_only_that_exact_message_bind'] = (inquiries.reminder_reply(w.store, ask(msg, OTHER)) is None
                                                            and inquiries.reminder_reply(w.store, ask('99999')) is None and inquiries.reminder_reply(w.store, ask(None)) is None)
    original = rows(w, "SELECT d.provider_message_id FROM deliveries d JOIN scheduled_jobs j ON j.id=d.job_id WHERE j.kind='reminder'")[0]['provider_message_id']
    f['a_reply_to_the_original_reminder_still_binds_to_the_same_inquiry'] = inquiries.reminder_reply(w.store, ask(original))['inquiry_id'] == inq['id']
    open_now = inquiries.open_candidates(w.store, w.scope(OWNER), inquiry_id=bound['inquiry_id'])
    f['the_bound_inquiry_is_an_open_candidate_for_the_existing_dialogue'] = len(open_now) == 1 and open_now[0]['inquiry_id'] == inq['id']
    recorded = inquiries.record_reply(w.store, w.scope(OWNER), inquiry_id=bound['inquiry_id'])
    f['the_reply_is_recorded_on_the_same_inquiry_and_ends_the_followups'] = recorded['first'] is True and recorded['inquiry_id'] == inq['id']
    at(w, w.clock() + timedelta(hours=10))
    f['after_the_reply_nothing_more_is_asked'] = ftick(w)['followups']['queued'] == 0 and len(ledger(w)) == 1 and inquiry(w, t)['followup_count'] == 1
    return f


def bounded_checks(root):
    f = {}
    w = make(root, 'bounded', max_followups=3)
    due = w.clock() + timedelta(hours=48)
    tasks = [assign(w, 'b%d' % i, due) for i in range(3)]
    at(w, due - M(59))
    reminder_tick(w)
    for _ in tasks:
        attempt(w)
    sent0 = ts(inquiry(w, tasks[0])['sent_at'])
    at(w, sent0 + M(30))
    with patch.object(followups, 'assess', wraps=followups.assess) as judged:
        r = ftick(w)
    f['inquiries_that_are_not_yet_due_are_never_evaluated'] = r['followups']['queued'] == 0 and judged.call_count == 0
    at(w, sent0 + M(60))
    with patch.object(followups, 'MAX_QUEUE_PER_TICK', 2):
        first = ftick(w)
        second = ftick(w)
        third = ftick(w)
    f['valid_work_per_pass_is_capped_and_the_rest_follows_never_skipped'] = (
        [first['followups']['queued'], second['followups']['queued'], third['followups']['queued']] == [2, 1, 0] and len(ledger(w)) == 3
        and len({r['inquiry_id'] for r in ledger(w)}) == 3)
    with patch.object(followups, 'assess', wraps=followups.assess) as judged:
        ftick(w)
    f['inquiries_with_a_pending_followup_are_never_evaluated_again'] = judged.call_count == 0
    one_pending = rows(w, "SELECT inquiry_id,count(*) AS n FROM task_followups WHERE state='pending' GROUP BY inquiry_id")
    f['at_most_one_pending_followup_per_inquiry'] = all(r['n'] == 1 for r in one_pending) and not tamper(
        w, "INSERT INTO task_followups SELECT 'dup',team_id,inquiry_id,task_id,owner_user_id,seq+1,1,job_id,delivery_id,due_at,expires_at,created_at,'pending',NULL,NULL,NULL FROM task_followups LIMIT 1")
    return f


def worker_checks(root):
    f = {}
    w = make(root, 'cli', launch=False, scheduler=False)
    path = str(w.store.path)

    def cli(op, request=None):
        done = subprocess.run([sys.executable, '-m', 'team_storage.cli', '--db', path, op], input=json.dumps(request or {}), cwd=REPO,
                              capture_output=True, text=True, timeout=120)
        line = [x for x in done.stdout.splitlines() if x.startswith('RESULT ')][-1]
        return json.loads(line[len('RESULT '):])
    before = cli('schedule', {'full': True})
    plain = cli('scheduler-launch')
    f['the_default_launch_command_never_launches_followups'] = (before['ok'] and 'followups' not in before['data'] and plain['ok'] and 'followups' not in plain['data']
                                                               and rows(w, 'SELECT count(*) AS n FROM followup_launch')[0]['n'] == 0)
    first, second = cli('scheduler-launch', {'followups': True}), cli('scheduler-launch', {'followups': True})
    launches = rows(w, 'SELECT launched_at FROM followup_launch')
    f['the_worker_flag_launches_once_and_idempotently'] = (first['data']['followups'] is True and second['data']['followups'] is True and len(launches) == 1
                                                           and first['data']['created'] is False and second['data']['created'] is False)
    other = cli('scheduler-launch', {'followups': 'yes'})
    f['only_a_literal_true_launches'] = other['ok'] and len(rows(w, 'SELECT launched_at FROM followup_launch')) == 1 and other['data'].get('followups') is None
    tick = cli('schedule')
    f['the_schedule_poll_reports_the_followup_pass_by_counts_only'] = (
        tick['ok'] and tick['data']['followups'] == {'launched': True, 'queued': 0, 'ended': 0, 'errors': 0})
    f['the_operation_is_not_a_cli_model_or_dm_route'] = all(
        'request_task_followup' not in (REPO / part).read_text(encoding='utf-8')
        for part in ('team_storage/cli.py', 'meeting_ai/tools.py', 'meeting_ai/ask_dm.py', 'meeting_ai/ask_channel.py', 'meeting_ai/tool_catalog.py')
        if (REPO / part).exists())

    # isolation: a failing follow-up pass never blocks the reminders and is reported by code only; a failing item is retried next poll
    p = make(root, 'isolation')
    pt = first_ack(p, 'iso')
    at(p, ts(inquiry(p, pt)['sent_at']) + M(60))

    def boom(*a, **k):
        raise StorageError('INTERNAL')
    original = p.store.run_followups
    p.store.run_followups = boom
    broken = schedule_tick(p.store, {})
    p.store.run_followups = original
    f['a_failing_followup_pass_is_reported_by_code_and_reminders_still_run'] = broken['launched'] is True and broken['followups'] == {'error': 'INTERNAL'}
    with patch.object(followups, 'request_task_followup', side_effect=RuntimeError('secret internal detail')):
        failed = schedule_tick(p.store, {})
    f['an_item_error_is_a_count_only'] = failed['followups']['errors'] == 1 and failed['followups']['queued'] == 0 and 'secret' not in json.dumps(failed)
    retried = schedule_tick(p.store, {})
    f['the_failed_item_is_retried_on_the_next_poll_without_duplicates'] = retried['followups']['queued'] == 1 and len(ledger(p)) == 1
    original_plan = p.store.replan_scheduled_jobs
    p.store.replan_scheduled_jobs = boom
    try:
        schedule_tick(p.store, {})
        raised = False
    except StorageError:
        raised = True
    p.store.replan_scheduled_jobs = original_plan
    f['a_failing_reminder_pass_still_runs_the_followup_pass_then_raises'] = raised
    source = inspect.getsource(followups)
    f['no_language_is_read_by_the_backend'] = all(token not in source for token in ('import re\n', 'from re ', 'fuzzy', 'difflib', 'regex', 'keyword'))
    return f


def migration_checks(root):
    f = {}
    w = make(root, 'migration', launch=False)
    f['the_migration_creates_the_empty_ledger_and_launches_nothing'] = (
        rows(w, 'SELECT count(*) AS n FROM task_followups')[0]['n'] == 0 and rows(w, 'SELECT count(*) AS n FROM followup_launch')[0]['n'] == 0
        and rows(w, "SELECT count(*) AS n FROM scheduled_jobs WHERE kind='followup'")[0]['n'] == 0
        and rows(w, 'SELECT MAX(version) AS v FROM schema_migrations')[0]['v'] == 11)
    return f


def main():
    facts = {}
    with TemporaryDirectory(prefix='aisp-p24-') as directory:
        for check in (migration_checks, basic_checks, downtime_checks, round_checks, slot_checks, display_checks, stop_checks, barrier_checks,
                      collision_checks, reply_checks, bounded_checks, worker_checks):
            facts.update(check(directory))
    print(json.dumps(facts, ensure_ascii=True, indent=2))
    return 0 if all(facts.values()) else 1


if __name__ == '__main__':
    sys.exit(main())
