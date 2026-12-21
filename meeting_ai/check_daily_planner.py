"""P30 regression: the daily summary receipt ledger and interval planner (``team_storage.daily_summary``) on REAL stores.

Synthetic temp databases only: no network, keys, Discord or live data. Messages enter through the real ingestion API
(``SQLiteStore.save_message`` / ``save_historical_message`` / ``delete_message``), settings through the real confirmed-settings path,
planning through the real ``plan_daily_summaries`` / ``schedule_tick`` / ``team_storage.cli`` paths; the only fake is the controllable clock
(plus two fault injections). Nothing here posts, queues a delivery or calls a model (that is P31)."""
import contextlib
import io
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from sqlite_api import SQLiteStore
from team_storage import TeamStore, cli as cli_module, daily_summary
from team_storage.common import StorageError, identity, utc
from team_storage.daily_summary import DailySummaryMixin, record_receipt
from team_storage.task_reminders import schedule_tick
from .check_task_resolution_runtime import EXAMPLE_SETTINGS, GUILD, LEADER, World

G, CH = int(GUILD), 700
Z = lambda *a: datetime(*a, tzinfo=timezone.utc)
ISO = lambda *a: utc(Z(*a))


# ------------------------------------------------------------------------------------------------ fixtures
def at(world, moment):
    world.clock.value = moment


def apply(world, *, advance=True, effective_at=None, **changes):
    """A real confirmed settings version (effective now unless ``effective_at``)."""
    if advance:
        world.clock.advance(seconds=1)
    current = world.rows('SELECT COALESCE(MAX(version),0) AS v FROM team_settings')[0]['v']
    pending = world.store.draft_action(world.team, LEADER, 'team_settings', {**EXAMPLE_SETTINGS, **changes}, base_version=current)
    event = world.store.confirm_action(world.team, pending['id'], LEADER, 'interaction:' + world.snowflake(), pending['payload_digest'], 1)
    return world.store.apply_settings(world.team, LEADER, event['id'], effective_at=effective_at)


def source_of(channel):
    return identity(identity('guild', GUILD), 'channel', str(channel))


def add_source(world, channel, availability='present'):
    with world.store.connection(write=True) as c:
        _, source = world.store.scope(c, GUILD, str(channel))
        if availability != 'present':
            c.execute('UPDATE sources SET availability=? WHERE id=?', (availability, source))
    return source


def make(root, name, *, channels=(), start=None, **changes):
    world = World(Path(root) / name, settings=None)
    for channel in channels:
        add_source(world, channel)
    if start is not None:
        at(world, start)
    apply(world, **changes)
    world.archive = SQLiteStore(world.store.path, clock=world.clock)        # the REAL ingestion API, on the same fake clock
    return world


def ingest(world, message_id, *, ch=CH, created=None, how='live', text='hello', user=31):
    created = created.isoformat() if isinstance(created, datetime) else (created or world.clock().isoformat())    # '+00:00' form on purpose
    if how == 'live':
        world.archive.save_message(message_id, G, ch, user, text, created)
    else:
        world.archive.save_historical_message(message_id, G, ch, user, text, created, None)


def raw_message(world, message_id, ch, created, *, deleted=False):
    """A stored message that has NO receipt (written before the ledger existed)."""
    c = sqlite3.connect(world.store.path)
    try:
        c.execute('INSERT INTO messages(message_id,guild_id,channel_id,user_id,content,created_at,edited_at,deleted_at) VALUES (?,?,?,?,?,?,NULL,?)',
                  (message_id, G, ch, 31, 'old', created, '2026-12-09T17:00:00Z' if deleted else None))
        c.commit()
    finally:
        c.close()


def windows(world, source=None):
    sql = 'SELECT * FROM daily_summary_windows' + (' WHERE source_id=?' if source else '') + ' ORDER BY source_id,window_start'
    return world.rows(sql, *((source,) if source else ()))


def bounds(rows):
    return [(r['window_start'], r['window_end']) for r in rows]


def contiguous(rows):
    return bool(rows) and all(a['window_end'] == b['window_start'] for a, b in zip(rows, rows[1:]))


def receipts(world):
    return {r['message_id']: r for r in world.rows('SELECT * FROM source_message_receipts ORDER BY message_id')}


def job_of(world, window):
    rows = world.rows('SELECT * FROM scheduled_jobs WHERE id=?', window['id'])
    return rows[0] if rows else None


def refused(statement, *args, path):
    c = sqlite3.connect(path)
    try:
        c.execute(statement, args)
        c.commit()
    except sqlite3.DatabaseError:
        return True
    finally:
        c.close()
    return False


# ------------------------------------------------------------------------------------------------ checks
def ledger_checks(root):
    """Real ingress + launch floor + seed-once + no backlog flood + late arrivals + no-activity only after a real read."""
    w = make(root, 'ledger', timezone='Asia/Taipei', daily_summary_time='00:30')      # 00:30 Taipei = 16:30Z; effective 11:00:01Z
    s700, s701, facts = source_of(CH), add_source(w, 701), {}
    at(w, Z(2026, 12, 9, 16, 0))
    ingest(w, 101)                                                                    # before the floor
    ingest(w, 107, ch=701, created='2026-12-09T16:05:00Z')                            # before the floor, 'Z' form
    at(w, Z(2026, 12, 9, 17, 0))
    raw_message(w, 102, CH, '2026-12-09T16:45:00+00:00')                              # stored, no receipt, inside the open interval
    raw_message(w, 103, CH, '2026-12-08T20:00:00+00:00')                              # stored, no receipt, older than the floor
    raw_message(w, 104, CH, '2026-12-09T16:50:00+00:00', deleted=True)                # stored, no receipt, already deleted
    before = w.store.plan_daily_summaries()
    tick = schedule_tick(w.store, {})
    facts['nothing_is_planned_before_the_launch'] = (
        before['launched'] is False and not windows(w) and not w.rows('SELECT 1 FROM daily_summary_anchors')
        and not w.rows("SELECT 1 FROM scheduled_jobs WHERE kind='daily_summary'") and 'daily_summary' not in tick)
    w.store.launch_daily_summary()
    first = w.store.plan_daily_summaries()
    anchor, got = w.rows('SELECT * FROM daily_summary_anchors')[0], receipts(w)
    facts['launch_floor_is_the_previous_daily_boundary_and_no_window_is_open_yet'] = (
        first['launched'] and first['teams'] == 1 and first['created'] == 0 and not windows(w)
        and (anchor['floor_at'], anchor['reference_at'], anchor['settings_version']) == (ISO(2026, 12, 9, 16, 30), ISO(2026, 12, 9, 17, 0), 1))
    facts['seed_covers_only_the_open_interval_once'] = (
        anchor['seeded_messages'] == 1 and set(got) == {101, 107, 102} and (got[102]['origin'], got[102]['first_received_at']) == ('seed', ISO(2026, 12, 9, 16, 45))
        and got[101]['origin'] == 'live' and w.store.plan_daily_summaries()['created'] == 0 and len(receipts(w)) == 3)
    facts['receipts_store_canonical_utc_whatever_form_the_message_used'] = (
        got[101]['created_at'] == ISO(2026, 12, 9, 16, 0) and got[107]['created_at'] == ISO(2026, 12, 9, 16, 5)
        and got[101]['first_received_at'] == ISO(2026, 12, 9, 16, 0))
    at(w, Z(2026, 12, 9, 17, 10))
    ingest(w, 105, how='backfill', created='2026-12-01T00:00:00+00:00')              # an old-history re-import after the launch
    ingest(w, 108, ch=701, how='backfill', created='2026-12-01T00:00:00+00:00')
    at(w, Z(2026, 12, 9, 18, 0))
    ingest(w, 106)                                                                    # a genuine post-launch message
    at(w, Z(2026, 12, 10, 16, 31))
    p1 = w.store.plan_daily_summaries()
    w700, w701 = windows(w, s700), windows(w, s701)
    job = job_of(w, w700[0]) if w700 else None
    facts['one_closed_window_per_source_and_no_history_flood'] = (
        p1['created'] == 2 and len(windows(w)) == 2 and bounds(w700) == bounds(w701) == [(ISO(2026, 12, 9, 16, 30), ISO(2026, 12, 10, 16, 30))])
    facts['activity_found_means_pending_with_a_daily_job_for_the_worker'] = (
        p1['pending'] == 1 and (w700[0]['state'], w700[0]['read_complete'], w700[0]['settings_version']) == ('pending', 0, 1)
        and job is not None and (job['kind'], job['state'], job['source_id'], job['scheduled_at'], job['dedupe_key']) ==
        ('daily_summary', 'queued', s700, w700[0]['window_end'], 'daily:' + w700[0]['id']))
    facts['prefloor_and_reimported_history_never_counts_and_no_activity_needs_a_real_read'] = (
        p1['no_activity'] == 1 and (w701[0]['state'], w701[0]['read_complete'], w701[0]['last_error_code']) == ('no_activity', 1, None)
        and job_of(w, w701[0]) is None)
    closed = dict(w701[0])
    act = {r['source_id']: r for r in w.rows('SELECT * FROM source_activity')}
    facts['source_activity_tracks_complete_reads_and_the_newest_member_message'] = (
        act[s700]['scanned_through_at'] == act[s701]['scanned_through_at'] == ISO(2026, 12, 10, 16, 30)
        and (act[s700]['last_member_message_id'], act[s700]['last_member_message_at']) == ('106', ISO(2026, 12, 9, 18, 0))
        and (act[s701]['last_member_message_id'], act[s701]['last_member_message_at']) == (None, None))
    at(w, Z(2026, 12, 10, 17, 0))
    ingest(w, 110, ch=701, how='backfill', created='2026-12-10T10:00:00+00:00')      # created INSIDE the closed interval, received after it
    at(w, Z(2026, 12, 11, 16, 31))
    p2 = w.store.plan_daily_summaries()
    w701b = windows(w, s701)
    facts['late_message_enters_the_next_interval_and_never_mutates_a_closed_one'] = (
        p2['created'] == 2 and w701b[0] == closed and w701b[1]['state'] == 'pending' and job_of(w, w701b[1]) is not None
        and receipts(w)[110]['first_received_at'] == ISO(2026, 12, 10, 17, 0) and receipts(w)[110]['origin'] == 'backfill'
        and contiguous(w701b) and contiguous(windows(w, s700)))
    calls, real = [], w.store.connection

    def spy(*, write=False):
        calls.append(write)
        return real(write=write)

    with mock.patch.object(w.store, 'connection', spy):
        idle = w.store.plan_daily_summaries()
    facts['an_idle_tick_is_read_only_and_plans_nothing'] = idle['idle'] == 1 and idle['created'] == 0 and bool(calls) and not any(calls)
    return facts


def registration_checks(root):
    """Real ingress: sources are registered from TRUSTED metadata only (kind + parent kept, never mixed), and no message is lost when the
    source row appears after its first message."""
    w = make(root, 'register', timezone='Asia/Taipei', daily_summary_time='00:30')
    w.store.launch_daily_summary()
    facts = {}
    at(w, Z(2026, 12, 9, 12, 0))
    w.archive.restore_live_sources(G, [dict(id=712, kind='text_channel'), dict(id=713, kind='private_thread', parent_channel_id=712),
                                       dict(id=714, kind='private_thread'), dict(id=715, kind='forum'), dict(id='x', kind='text_channel'),
                                       dict(id=717, kind='text_channel', parent_channel_id=712)])
    w.archive.restore_live_sources(11, [dict(id=716, kind='text_channel')])                      # a guild with no team: nothing is invented
    ingest(w, 801, ch=712)
    ingest(w, 802, ch=713)                                                                        # humans only, never an @bot
    got = {r['channel_id']: r for r in w.rows('SELECT * FROM sources WHERE channel_id IN (?,?,?,?,?,?,?)', '712', '713', '714', '715', 'x', '716', '717')}
    facts['trusted_metadata_registers_missing_sources_keeping_thread_kind_and_parent'] = (
        set(got) == {'712', '713'} and (got['712']['kind'], got['712']['parent_channel_id'], got['712']['availability'], got['712']['created_at']) ==
        ('text_channel', None, 'present', ISO(2026, 12, 9, 12, 0)) and (got['713']['kind'], got['713']['parent_channel_id']) == ('private_thread', '712')
        and got['712']['id'] != got['713']['id'] and not w.rows("SELECT 1 FROM teams WHERE guild_id='11'"))
    at(w, Z(2026, 12, 9, 16, 31))
    w.store.plan_daily_summaries()
    a, b = windows(w, source_of(712)), windows(w, source_of(713))
    want = [(utc(Z(2026, 12, 9, 11, 0, 1)), ISO(2026, 12, 9, 16, 30))]
    facts['each_registered_source_gets_its_own_window_and_activity'] = (
        bounds(a) == bounds(b) == want and a[0]['state'] == b[0]['state'] == 'pending' and a[0]['id'] != b[0]['id']
        and job_of(w, a[0])['source_id'] == source_of(712) and job_of(w, b[0])['source_id'] == source_of(713))
    at(w, Z(2026, 12, 9, 20, 0))
    ingest(w, 803, ch=720)                                                                        # a message BEFORE its source row exists
    at(w, Z(2026, 12, 10, 20, 0))
    w.archive.restore_live_sources(G, [dict(id=720, kind='text_channel')])                        # registered a day later
    at(w, Z(2026, 12, 11, 16, 31))
    w.store.plan_daily_summaries()
    late = windows(w, source_of(720))
    facts['a_source_registered_after_its_first_message_starts_at_that_messages_interval'] = (
        bounds(late) == [(ISO(2026, 12, 9, 16, 30), ISO(2026, 12, 10, 16, 30)), (ISO(2026, 12, 10, 16, 30), ISO(2026, 12, 11, 16, 30))]
        and [r['state'] for r in late] == ['pending', 'no_activity'] and late[0]['read_complete'] == 0)
    return facts


def repair_checks(root):
    """A receipt that cannot be written is never silently lost, never becomes 'no activity', and is repaired without a history scan."""
    w = make(root, 'repair', timezone='Asia/Taipei', daily_summary_time='00:30')
    w.store.launch_daily_summary()
    facts = {}

    def fault(*args, **kwargs):
        raise sqlite3.OperationalError('injected receipt fault')

    at(w, Z(2026, 12, 9, 12, 0))
    with mock.patch.object(daily_summary, 'record_receipt', fault):
        ingest(w, 600)
        ingest(w, 601, created='2026-12-01T00:00:00+00:00')                                      # older than the floor
        ingest(w, 602)
    w.archive.delete_message(602, G, channel_id=CH)                                              # deleted before the repair
    stored = {r['message_id'] for r in w.archive.get_channel_message_list(G, CH)}
    gaps = w.rows('SELECT message_id,noted_at FROM source_receipt_gaps ORDER BY message_id')
    facts['a_failed_receipt_keeps_the_message_and_leaves_a_stable_retry_marker'] = (
        {600, 601} <= stored and 602 not in stored and not receipts(w) and gaps == [{'message_id': m, 'noted_at': ISO(2026, 12, 9, 12, 0)} for m in (600, 601, 602)])
    at(w, Z(2026, 12, 9, 16, 31))
    with mock.patch.object(daily_summary, 'record_receipt', fault):                              # the repair itself still fails
        p1 = w.store.plan_daily_summaries()
    row = windows(w, source_of(CH))[0]
    facts['an_open_gap_blocks_no_activity_and_keeps_the_same_interval'] = (
        (row['state'], row['read_complete'], row['last_error_code']) == ('retry_pending', 0, 'PLAN_LEDGER_INCOMPLETE') and p1['retry_pending'] == 1
        and len(w.rows('SELECT 1 FROM source_receipt_gaps')) == 3 and job_of(w, row) is None
        and not w.rows('SELECT 1 FROM source_activity WHERE scanned_through_at IS NOT NULL'))
    at(w, Z(2026, 12, 9, 16, 35))
    p2 = w.store.plan_daily_summaries()
    got, row = receipts(w), windows(w, source_of(CH))[0]
    facts['repair_writes_the_stable_receipt_only_for_eligible_messages_and_recovers_the_window'] = (
        set(got) == {600} and got[600]['first_received_at'] == ISO(2026, 12, 9, 12, 0) and not w.rows('SELECT 1 FROM source_receipt_gaps')
        and p2['recovered'] == 1 and p2['created'] == 0 and (row['state'], row['read_complete'], row['last_error_code']) == ('pending', 0, None)
        and job_of(w, row) is not None and len(windows(w)) == 1)
    with mock.patch.object(daily_summary, 'record_receipt', fault), mock.patch.object(daily_summary, 'mark_gap', fault):
        try:
            ingest(w, 603)
            aborted = False
        except sqlite3.OperationalError:
            aborted = True
    facts['when_not_even_the_marker_can_be_written_the_message_transaction_aborts'] = (
        aborted and 603 not in {r['message_id'] for r in w.archive.get_channel_message_list(G, CH)} and 603 not in receipts(w))

    n = make(root, 'noarchive', timezone='Asia/Taipei', daily_summary_time='00:30')
    n.store.launch_daily_summary()
    at(n, Z(2026, 12, 9, 16, 31))
    c = sqlite3.connect(n.store.path)
    c.execute('ALTER TABLE messages RENAME TO messages_away')
    c.commit()
    c.close()
    n.store.plan_daily_summaries()
    gone = windows(n, source_of(CH))[0]
    c = sqlite3.connect(n.store.path)
    c.execute('ALTER TABLE messages_away RENAME TO messages')
    c.commit()
    c.close()
    at(n, Z(2026, 12, 9, 16, 35))
    again = n.store.plan_daily_summaries()
    back = windows(n, source_of(CH))[0]
    facts['an_unreadable_archive_is_never_no_activity_and_the_same_interval_recovers'] = (
        (gone['state'], gone['read_complete'], gone['last_error_code']) == ('retry_pending', 0, 'PLAN_READ_FAILED')
        and again['recovered'] == 1 and (back['id'], back['state'], back['read_complete']) == (gone['id'], 'no_activity', 1))
    return facts


def cutoff_checks(root):
    """A delayed first plan and a repair that spans a cut-off keep each message in the interval it really belongs to."""
    facts = {}
    w = make(root, 'delayed', timezone='Asia/Taipei', daily_summary_time='00:30')
    at(w, Z(2026, 12, 9, 17, 0))
    w.store.launch_daily_summary()                                                    # floor 12-09T16:30Z
    raw_message(w, 901, CH, '2026-12-09T16:45:00+00:00')                              # stored with no receipt, in the first interval
    raw_message(w, 902, CH, '2026-12-10T20:00:00+00:00')                              # ... and one in the SECOND interval
    at(w, Z(2026, 12, 11, 16, 31))                                                    # the first plan is delayed across two cuts
    w.store.plan_daily_summaries()
    got, rows = receipts(w), windows(w, source_of(CH))
    facts['delayed_first_plan_seeds_each_message_at_its_own_created_time'] = (
        (got[901]['origin'], got[901]['first_received_at']) == ('seed', ISO(2026, 12, 9, 16, 45))
        and (got[902]['origin'], got[902]['first_received_at']) == ('seed', ISO(2026, 12, 10, 20, 0))
        and bounds(rows) == [(ISO(2026, 12, 9, 16, 30), ISO(2026, 12, 10, 16, 30)), (ISO(2026, 12, 10, 16, 30), ISO(2026, 12, 11, 16, 30))]
        and [r['state'] for r in rows] == ['pending', 'pending'])

    g = make(root, 'cutoff', channels=(701,), timezone='Asia/Taipei', daily_summary_time='00:30')
    g.store.launch_daily_summary()

    def fault(*args, **kwargs):
        raise sqlite3.OperationalError('injected receipt fault')

    at(g, Z(2026, 12, 9, 16, 29))
    with mock.patch.object(daily_summary, 'record_receipt', fault):
        ingest(g, 910)                                                                # gap noted just BEFORE the 16:30Z cut-off
    at(g, Z(2026, 12, 9, 16, 31))
    ingest(g, 911, ch=701)                                                            # the next normal message, just AFTER it
    ingest(g, 910)                                                                    # a duplicate ingestion of the marked message
    at(g, Z(2026, 12, 9, 16, 32))
    g.store.plan_daily_summaries()                                                    # the repair runs only now
    got = receipts(g)
    a, b = windows(g, source_of(CH))[0], windows(g, source_of(701))[0]
    facts['a_repair_keeps_the_marker_time_across_a_cutoff_and_not_a_newer_receipts'] = (
        got[910]['first_received_at'] == ISO(2026, 12, 9, 16, 29) and got[911]['first_received_at'] == ISO(2026, 12, 9, 16, 31)
        and not g.rows('SELECT 1 FROM source_receipt_gaps') and a['state'] == 'pending' and b['state'] == 'no_activity')

    # one channel's persistent receipt fault stays that channel's problem (planner + closed floor + repair order)
    h = make(root, 'channels', channels=(712, 713), timezone='Asia/Taipei', daily_summary_time='00:30')
    h.store.launch_daily_summary()
    real = daily_summary.record_receipt

    def only(channels):
        def wrapped(c, **kw):
            found = c.execute('SELECT channel_id FROM messages WHERE guild_id=? AND message_id=?', (kw['guild_id'], kw['message_id'])).fetchone()
            if found and found[0] in channels:
                raise sqlite3.OperationalError('injected receipt fault')
            return real(c, **kw)
        return wrapped

    at(h, Z(2026, 12, 9, 12, 0))
    with mock.patch.object(daily_summary, 'record_receipt', only({CH})):
        ingest(h, 950, ch=CH)                                                         # a gap in 700 ...
        ingest(h, 951, ch=712)                                                        # ... a healthy message in 712 ... (713 stays quiet)
        at(h, Z(2026, 12, 9, 16, 31))
        p1 = h.store.plan_daily_summaries()                                           # ... and the repair of 700 still fails
    by = {ch: windows(h, source_of(ch))[0] for ch in (CH, 712, 713)}
    facts['one_channels_persistent_receipt_fault_never_blocks_the_healthy_channels'] = (
        (by[CH]['state'], by[CH]['read_complete'], by[CH]['last_error_code']) == ('retry_pending', 0, 'PLAN_LEDGER_INCOMPLETE')
        and by[712]['state'] == 'pending' and (by[713]['state'], by[713]['read_complete']) == ('no_activity', 1)
        and p1['created'] == 3 and p1['retry_pending'] == 1 and p1['pending'] == 1 and p1['no_activity'] == 1)
    at(h, Z(2026, 12, 9, 16, 35))
    h.store.plan_daily_summaries()
    got = receipts(h)
    facts['the_repair_keeps_its_own_stable_time_although_another_channels_window_is_already_closed'] = (
        got[950]['first_received_at'] == ISO(2026, 12, 9, 12, 0) and windows(h, source_of(CH))[0]['state'] == 'pending'
        and windows(h, source_of(712))[0]['state'] == 'pending' and not h.rows('SELECT 1 FROM source_receipt_gaps'))

    s = make(root, 'starvation', channels=(712,), timezone='Asia/Taipei', daily_summary_time='00:30')
    s.store.launch_daily_summary()
    at(s, Z(2026, 12, 9, 12, 0))
    with mock.patch.object(daily_summary, 'record_receipt', fault):
        for mid in (960, 961, 962):
            ingest(s, mid, ch=CH)                                                     # three persistent gaps in 700 ...
        ingest(s, 963, ch=712)                                                        # ... one in 712
    at(s, Z(2026, 12, 9, 16, 31))
    with mock.patch.object(daily_summary, 'MAX_REPAIRS_PER_PASS', 1), mock.patch.object(daily_summary, 'record_receipt', only({CH})):
        s.store.plan_daily_summaries()
    left = {r['channel_id'] for r in s.rows('SELECT channel_id FROM source_receipt_gaps')}
    facts['a_persistent_failure_in_one_channel_never_starves_the_repair_of_another'] = (
        left == {CH} and 963 in receipts(s) and windows(s, source_of(712))[0]['state'] == 'pending'
        and windows(s, source_of(CH))[0]['last_error_code'] == 'PLAN_LEDGER_INCOMPLETE')
    return facts


def failure_checks(root):
    """Per-source failures are distinguished, never become 'no activity', never block another source, and retry the same interval."""
    w = make(root, 'fail', channels=(701, 702, 703, 704), timezone='Asia/Taipei', daily_summary_time='00:30')
    ids, facts = {ch: source_of(ch) for ch in (CH, 701, 702, 703, 704)}, {}
    with w.store.connection(write=True) as c:
        c.execute("UPDATE sources SET availability='unknown' WHERE id=?", (ids[702],))
        c.execute("UPDATE sources SET availability='deleted' WHERE id=?", (ids[703],))
    w.store.launch_daily_summary()
    at(w, Z(2026, 12, 9, 12, 0))
    ingest(w, 201)
    at(w, Z(2026, 12, 9, 16, 31))
    real = daily_summary._count_activity

    def flaky(c, guild, channel_id, *rest):
        if str(channel_id) == '704':
            raise sqlite3.OperationalError('injected read failure')
        return real(c, guild, channel_id, *rest)

    with mock.patch.object(daily_summary, '_count_activity', flaky):
        p1 = w.store.plan_daily_summaries()
    by = {ch: windows(w, ids[ch]) for ch in ids}
    state = lambda ch: (by[ch][0]['state'], by[ch][0]['read_complete'], by[ch][0]['last_error_code']) if by[ch] else None
    facts['failures_are_distinguished_and_never_recorded_as_no_activity'] = (
        state(CH) == ('pending', 0, None) and state(701) == ('no_activity', 1, None)
        and state(702) == ('retry_pending', 0, 'PLAN_SOURCE_UNAVAILABLE') and state(704) == ('retry_pending', 0, 'PLAN_READ_FAILED')
        and by[703] == [] and p1['created'] == 4 and p1['retry_pending'] == 2 and p1['errors'] == 0
        and not job_of(w, by[702][0]) and not job_of(w, by[704][0]))
    keep = {ch: bounds(by[ch]) for ch in (702, 704)}
    with w.store.connection(write=True) as c:
        c.execute("UPDATE sources SET availability='present' WHERE id=?", (ids[702],))
    at(w, Z(2026, 12, 9, 16, 35))
    p2 = w.store.plan_daily_summaries()
    again = {ch: windows(w, ids[ch]) for ch in (702, 704)}
    facts['the_same_interval_is_retried_and_recovers_without_a_second_row'] = (
        p2['recovered'] == 2 and p2['created'] == 0 and p2['no_activity'] == 2 and all(len(again[ch]) == 1 for ch in again)
        and {ch: bounds(again[ch]) for ch in again} == keep and all(again[ch][0]['read_complete'] == 1 and again[ch][0]['state'] == 'no_activity' for ch in again)
        and windows(w, ids[703]) == [])
    real_judge = DailySummaryMixin._judge

    def boom(c, guild, source, floor, start, end):
        if source['channel_id'] == '701':
            raise StorageError('BOOM')
        return real_judge(c, guild, source, floor, start, end)

    at(w, Z(2026, 12, 10, 16, 31))
    with mock.patch.object(DailySummaryMixin, '_judge', staticmethod(boom)):
        p3 = w.store.plan_daily_summaries()
    missing = len(windows(w, ids[701]))
    p4 = w.store.plan_daily_summaries()
    facts['one_failing_source_never_blocks_the_others_and_is_planned_next_pass'] = (
        p3['errors'] == 1 and p3['error_codes'] == ['BOOM'] and p3['created'] == 3 and missing == 1
        and p4['created'] == 1 and len(windows(w, ids[701])) == 2 and contiguous(windows(w, ids[701]))
        and all(len(windows(w, ids[ch])) == 2 for ch in (CH, 702, 704)))
    nope = World(Path(root) / 'nosettings', settings=None)
    nope.store.launch_daily_summary()
    skipped = nope.store.plan_daily_summaries()
    facts['a_team_without_confirmed_settings_is_skipped'] = (
        skipped['launched'] and skipped['teams'] == 0 and skipped['created'] == 0 and skipped['errors'] == 0
        and not nope.rows('SELECT 1 FROM daily_summary_anchors') and not windows(nope))
    return facts


def grid_checks(root):
    """Catch-up across restarts, a new source, the exact split at a settings change (and no stale daily job), future cut-offs."""
    facts = {}
    w = make(root, 'catchup', timezone='Asia/Taipei', daily_summary_time='00:30')
    w.store.launch_daily_summary()
    at(w, Z(2026, 12, 12, 17, 0))
    p = w.store.plan_daily_summaries()
    q = TeamStore(w.store.path, clock=w.clock).plan_daily_summaries()                 # a restarted worker
    rows = windows(w, source_of(CH))
    want = [(utc(Z(2026, 12, 9, 11, 0, 1)), ISO(2026, 12, 9, 16, 30)), (ISO(2026, 12, 9, 16, 30), ISO(2026, 12, 10, 16, 30)),
            (ISO(2026, 12, 10, 16, 30), ISO(2026, 12, 11, 16, 30)), (ISO(2026, 12, 11, 16, 30), ISO(2026, 12, 12, 16, 30))]
    facts['restart_catches_up_contiguously_and_replans_nothing'] = (
        p['created'] == 4 and q['created'] == 0 and bounds(rows) == want and contiguous(rows) and all(r['state'] == 'no_activity' for r in rows)
        and TeamStore(w.store.path, clock=w.clock).plan_daily_summaries()['created'] == 0)
    at(w, Z(2026, 12, 12, 20, 0))
    late = add_source(w, 705)
    at(w, Z(2026, 12, 13, 16, 31))
    w.store.plan_daily_summaries()
    facts['a_new_source_starts_in_the_interval_it_appeared_in'] = bounds(windows(w, late)) == [(ISO(2026, 12, 12, 16, 30), ISO(2026, 12, 13, 16, 30))]

    s = make(root, 'split', timezone='Asia/Taipei', daily_summary_time='00:30')
    s.store.launch_daily_summary()
    at(s, Z(2026, 12, 9, 20, 0))
    ingest(s, 401)
    at(s, Z(2026, 12, 10, 16, 30))                                                    # exactly on the boundary: the window ending now is closed
    s.store.plan_daily_summaries()
    src = source_of(CH)
    second = windows(s, src)[1]
    apply(s, advance=False, timezone='Asia/Taipei', daily_summary_time='03:00')       # effective == the job's scheduled_at
    facts['settings_change_never_stales_the_daily_job_of_an_earlier_interval'] = (
        second['state'] == 'pending' and job_of(s, second)['state'] == 'queued' and job_of(s, second)['scheduled_at'] == second['window_end']
        and windows(s, src)[1] == second)
    at(s, Z(2026, 12, 10, 19, 1))
    s.store.plan_daily_summaries()
    at(s, Z(2026, 12, 11, 19, 5))
    s.store.plan_daily_summaries()
    apply(s, effective_at=Z(2026, 12, 12, 5), timezone='Asia/Taipei', daily_summary_time='06:00')
    at(s, Z(2026, 12, 12, 4, 0))
    early = s.store.plan_daily_summaries()
    n_before = len(windows(s, src))
    at(s, Z(2026, 12, 12, 5, 1))
    s.store.plan_daily_summaries()
    at(s, Z(2026, 12, 12, 22, 1))
    s.store.plan_daily_summaries()
    final = windows(s, src)
    facts['settings_change_splits_exactly_at_effective_at_and_future_cutoffs_are_never_planned'] = (
        early['created'] == 0 and n_before == 4 and contiguous(final) and [(r['window_start'], r['window_end'], r['settings_version']) for r in final] == [
            (utc(Z(2026, 12, 9, 11, 0, 1)), ISO(2026, 12, 9, 16, 30), 1), (ISO(2026, 12, 9, 16, 30), ISO(2026, 12, 10, 16, 30), 1),
            (ISO(2026, 12, 10, 16, 30), ISO(2026, 12, 10, 19, 0), 2), (ISO(2026, 12, 10, 19, 0), ISO(2026, 12, 11, 19, 0), 2),
            (ISO(2026, 12, 11, 19, 0), ISO(2026, 12, 12, 5, 0), 2), (ISO(2026, 12, 12, 5, 0), ISO(2026, 12, 12, 22, 0), 3)])
    return facts


def dst_checks(root):
    """Windows follow the LOCAL daily time across DST: 23 h / 25 h days, a nonexistent local time moves forward, an ambiguous one is the first."""
    facts = {}
    spring = make(root, 'spring', start=Z(2027, 3, 10, 12, 0), timezone='America/New_York', daily_summary_time='02:30')
    spring.store.launch_daily_summary()
    at(spring, Z(2027, 3, 16, 12, 0))
    spring.store.plan_daily_summaries()
    got = windows(spring, source_of(CH))
    facts['spring_forward_has_a_23_hour_interval_and_a_forward_shifted_gap_time'] = (
        contiguous(got) and bounds(got) == [(utc(Z(2027, 3, 10, 12, 0, 1)), ISO(2027, 3, 11, 7, 30)), (ISO(2027, 3, 11, 7, 30), ISO(2027, 3, 12, 7, 30)),
                                            (ISO(2027, 3, 12, 7, 30), ISO(2027, 3, 13, 7, 30)), (ISO(2027, 3, 13, 7, 30), ISO(2027, 3, 14, 7, 30)),
                                            (ISO(2027, 3, 14, 7, 30), ISO(2027, 3, 15, 6, 30)), (ISO(2027, 3, 15, 6, 30), ISO(2027, 3, 16, 6, 30))])
    fall = make(root, 'fall', start=Z(2027, 11, 4, 12, 0), timezone='America/New_York', daily_summary_time='01:30')
    fall.store.launch_daily_summary()
    at(fall, Z(2027, 11, 9, 12, 0))
    fall.store.plan_daily_summaries()
    got = windows(fall, source_of(CH))
    facts['fall_back_has_a_25_hour_interval_and_the_first_ambiguous_time'] = (
        contiguous(got) and bounds(got) == [(utc(Z(2027, 11, 4, 12, 0, 1)), ISO(2027, 11, 5, 5, 30)), (ISO(2027, 11, 5, 5, 30), ISO(2027, 11, 6, 5, 30)),
                                            (ISO(2027, 11, 6, 5, 30), ISO(2027, 11, 7, 5, 30)), (ISO(2027, 11, 7, 5, 30), ISO(2027, 11, 8, 6, 30)),
                                            (ISO(2027, 11, 8, 6, 30), ISO(2027, 11, 9, 6, 30))])
    return facts


def ingestion_checks(root):
    """The ingestion hook: stable first receipt, no empty / naive / deleted messages, never below a closed window, legacy databases unharmed."""
    w = make(root, 'ingest', channels=(701,), timezone='Asia/Taipei', daily_summary_time='00:30')
    facts = {}
    at(w, Z(2026, 12, 9, 12, 0))
    ingest(w, 301, created='2026-12-09T12:00:00+00:00')
    ingest(w, 302, created='2026-12-09T20:00:00+08:00')                               # the same instant written with an offset
    ingest(w, 303, created='2026-12-09T12:00:00')                                     # naive: cannot be placed on the grid
    ingest(w, 304, text='')
    w.archive.save_historical_message(305, G, CH, 31, '', '2026-12-09T12:00:00+00:00', None)   # a bot / webhook event: only the resume point moves
    got = receipts(w)
    facts['offsets_normalise_naive_empty_and_bot_style_events_get_no_receipt'] = (
        got[301]['created_at'] == got[302]['created_at'] == ISO(2026, 12, 9, 12, 0) and set(got) == {301, 302}
        and w.archive.get_last_backfilled_message_id(G, CH) == 305)
    first = dict(got[301])
    at(w, Z(2026, 12, 9, 12, 30))
    w.archive.save_message(301, G, CH, 31, 'edited', '2026-12-09T12:00:00+00:00', edited_at='2026-12-09T12:30:00+00:00')
    w.archive.save_historical_message(301, G, CH, 31, 'again', '2026-12-09T12:00:00+00:00', None)
    facts['first_receipt_is_stable_across_edit_backfill_and_redelivery'] = receipts(w)[301] == first and len(receipts(w)) == 2
    ingest(w, 310, ch=701)
    ingest(w, 311, ch=701)
    ingest(w, 313, ch=701)
    c = sqlite3.connect(w.store.path)                                                 # a tombstone whose message row was never marked deleted
    c.execute("INSERT INTO deleted_messages(message_id,guild_id,deleted_at) VALUES (313,?,'2026-12-09T12:35:00Z')", (G,))
    c.commit()
    c.close()
    w.archive.delete_message(310, G, channel_id=701)
    w.archive.update_message(311, G, '', '2026-12-09T12:40:00+00:00')
    w.store.launch_daily_summary()
    at(w, Z(2026, 12, 9, 16, 31))
    w.store.plan_daily_summaries()
    by = {ch: windows(w, source_of(ch)) for ch in (CH, 701)}
    facts['deleted_and_blanked_messages_do_not_count_but_their_receipts_stay'] = (
        by[CH][0]['state'] == 'pending' and by[701][0]['state'] == 'no_activity' and 310 in receipts(w) and 311 in receipts(w))
    at(w, Z(2026, 12, 9, 15, 0))                                                      # the clock steps BACK after the window closed
    ingest(w, 312)
    facts['a_closed_window_can_never_gain_a_receipt'] = receipts(w)[312]['first_received_at'] == ISO(2026, 12, 9, 16, 30)
    path = w.store.path
    facts['receipts_launch_and_anchors_are_immutable'] = all((
        refused('UPDATE source_message_receipts SET first_received_at=?', '2020-01-01T00:00:00.000Z', path=path),
        refused('DELETE FROM source_message_receipts', path=path),
        refused('UPDATE daily_summary_anchors SET floor_at=?', '2020-01-01T00:00:00.000Z', path=path),
        refused('DELETE FROM daily_summary_launch', path=path)))
    bare = sqlite3.connect(Path(root) / 'bare.sqlite3')
    bare.execute('CREATE TABLE messages (message_id INTEGER PRIMARY KEY, guild_id INTEGER, channel_id INTEGER, user_id INTEGER, content TEXT, '
                 'created_at TEXT, edited_at TEXT, deleted_at TEXT)')
    bare.execute("INSERT INTO messages VALUES (1,10,700,31,'x','2026-12-09T12:00:00+00:00',NULL,NULL)")
    legacy = record_receipt(bare, guild_id=10, message_id=1, origin='live', now=ISO(2026, 12, 9, 12, 0))
    tables = {r[0] for r in bare.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    bare.close()
    with w.store.connection(write=True) as c:
        c.execute('DROP TABLE source_message_receipts')
    w.archive.save_message(400, G, CH, 31, 'still stored', '2026-12-09T15:00:00+00:00')
    ro = SQLiteStore(path, read_only=True)
    facts['legacy_only_database_still_stores_and_reads_without_the_ledger'] = (
        legacy is False and tables == {'messages'} and 400 in {r['message_id'] for r in w.archive.get_channel_message_list(G, CH)}
        and any(r['message_id'] == 400 for r in ro.get_channel_message_list(G, CH)))
    return facts


def activation_checks(root):
    """The planner is wired into the real worker tick and launch command, dormant until the P31 activation asks for it."""
    facts = {}
    w = make(root, 'activation', timezone='Asia/Taipei', daily_summary_time='00:30')
    tick0 = schedule_tick(w.store, {})
    first, second = w.store.launch_daily_summary(), w.store.launch_daily_summary()
    tick1 = schedule_tick(w.store, {})
    with mock.patch.object(TeamStore, 'plan_daily_summaries', side_effect=StorageError('PLAN_FAILED')):
        tick2 = schedule_tick(w.store, {})
    facts['worker_tick_reports_the_planner_only_after_launch_and_isolates_its_failure'] = (
        tick0['launched'] is False and 'daily_summary' not in tick0 and first['created'] and not second['created']
        and first['launched_at'] == second['launched_at'] and tick1['daily_summary']['launched'] is True and 'generation' in tick1
        and tick2['daily_summary'] == {'error': 'PLAN_FAILED'} and 'planned' in tick2)
    cli = World(Path(root) / 'cli', settings=None)

    def run(request):
        out = io.StringIO()
        with mock.patch.object(sys, 'argv', ['cli', '--db', str(cli.store.path), 'scheduler-launch']), mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(request))), \
                contextlib.redirect_stdout(out):
            cli_module.main()
        return json.loads(out.getvalue().strip().split('RESULT ', 1)[1])

    plain = run({})
    launched_plain = bool(cli.rows('SELECT 1 FROM daily_summary_launch'))
    asked, again = run({'daily_summary': True}), run({'daily_summary': True})
    facts['launch_command_activates_the_planner_only_when_asked'] = (
        plain['ok'] and 'daily_summary' not in plain['data'] and not launched_plain and asked['data']['daily_summary'] is True
        and again['data']['daily_summary'] is True and len(cli.rows('SELECT 1 FROM daily_summary_launch')) == 1)
    return facts


def main():
    facts = {}
    with TemporaryDirectory(prefix='aisp-p30-') as directory:
        for check in (ledger_checks, registration_checks, repair_checks, cutoff_checks, failure_checks, grid_checks, dst_checks, ingestion_checks, activation_checks):
            facts.update(check(directory))
    print(json.dumps(facts, ensure_ascii=True, indent=2))
    return 0 if all(facts.values()) else 1


if __name__ == '__main__':
    sys.exit(main())
