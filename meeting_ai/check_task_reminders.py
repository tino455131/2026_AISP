"""P23 integration: the REAL planner (P22) + the REAL reminder handler/proof (``team_storage.task_reminders``) + the REAL outbox
(claim -> content -> begin -> finish) + the P21 inquiry cycle, on temp databases. The only fakes are the clock and "Discord": a
send is simulated by the same finish_delivery receipt the Node worker records. No network, keys or live data."""
import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from team_storage import inquiries, scheduler
from team_storage import TeamStore
from team_storage.common import canonical, digest, utc
from team_storage.membership import replace_members
from team_storage.settings import allowed_at
from team_storage.safe_text import safe_title
from team_storage.task_reminders import HANDLERS, PROOF_KIND, SHARE_NOTICE, TEXT_FORMAT, inert, render, render_for, schedule_tick
from .check_scheduler import M, OTHER, OWNER, THIRD, assign, at, edit, jobs, new_world, record, rows, settings, slots
from .check_task_resolution_runtime import GUILD, START, World

REPO = Path(__file__).resolve().parents[1]


def tick(world, store=None):
    return (store or world.store).run_scheduler(HANDLERS)


def deliveries(world):
    return rows(world, 'SELECT * FROM deliveries WHERE job_id IS NOT NULL ORDER BY created_at,id')   # the planner's own reminder DMs


def inquiry_rows(world):
    return rows(world, 'SELECT * FROM inquiries ORDER BY id')


def attempt(world, *, ack=True, error='DELIVERY_UNKNOWN', retry_after=1, store=None, delivery_id=None):
    """claim -> content -> begin -> finish, exactly what the Node worker records. -> (claim, finish result) or None."""
    s = store or world.store
    claim = s.claim_delivery(delivery_id)
    if claim is None:
        return None
    s.delivery_content(claim['id'], claim['lease_token'])
    s.start_delivery_attempt(claim['id'], claim['lease_token'])
    if ack:
        return claim, s.finish_delivery(claim['id'], claim['lease_token'], message_id=world.snowflake())
    return claim, s.finish_delivery(claim['id'], claim['lease_token'], error_code=error, retry_after=retry_after)


def tamper(world, sql, *args):
    """Direct SQL against the stored rows. False = the database itself refused (also a fail-closed outcome)."""
    c = sqlite3.connect(world.store.path, isolation_level=None)
    try:
        c.execute(sql, args)
        return True
    except sqlite3.DatabaseError:
        return False
    finally:
        c.close()


def fresh(root, name, offsets=(60,), *, owner=OWNER):
    """A launched team with ONE task whose reminder was dispatched into a queued delivery with its backend binding record (not yet claimed)."""
    w = new_world(root, name, list(offsets))
    due = w.clock() + timedelta(hours=5)
    task = assign(w, name, due, owner=owner)
    at(w, due - M(59))
    tick(w)
    found = deliveries(w)
    assert len(found) == 1, found
    return w, task, found[0], due


def happy_checks(root):
    facts = {}
    w = World(Path(root) / 'native')                    # native, human-confirmed settings (zone Asia/Taipei, offset 60)
    w.store.launch_scheduler()
    title = '活動 `<@31>` 名稱'
    due = w.clock() + timedelta(minutes=150)
    t = assign(w, title, due)
    tick(w)
    facts['nothing_is_queued_before_the_offset_time'] = not deliveries(w)
    at(w, due - M(59))
    tick(w)
    tick(w)
    d = deliveries(w)
    art = rows(w, "SELECT * FROM artifacts WHERE purpose='task_notice'")[0]
    proof = rows(w, "SELECT * FROM operation_requests WHERE tool_name='workflow_delivery_v1' AND result_resource_id=?", art['id'])[0]
    facts['one_bound_source_bearing_owner_only_delivery_per_job'] = (
        len(d) == 1 and art['purpose'] == 'task_notice' and art['destination_kind'] == 'dm' and art['destination_id'] == OWNER
        and json.loads(proof['result_json'])['kind'] == PROOF_KIND and d[0]['inquiry_id'] and d[0]['job_id']
        and rows(w, 'SELECT visibility,private_owner_user_id FROM resources WHERE id=?', art['id']) == [{'visibility': 'owner_only', 'private_owner_user_id': OWNER}]
        and [r['source_id'] for r in rows(w, 'SELECT source_id FROM resource_sources WHERE resource_id=?', art['id'])] == [w.source])
    local = due.astimezone(ZoneInfo('Asia/Taipei')).strftime('%Y/%m/%d %H:%M')
    expected = '\n'.join(['📌 **任務提醒**', '', '工作：' + safe_title(title), '期限：' + local, '',
                          '目前進度如何？請直接回覆這則訊息，說明這項任務的進度。', '', '確認後，' + SHARE_NOTICE + '。'])
    facts['text_is_the_approved_template_with_escaped_title_local_due_and_share_notice'] = (
        art['content'] == expected and '`' not in art['content'].replace('\\`', '') and '<@31>' not in art['content'] and 'UTC' not in art['content']
        and art['content'].startswith('📌 **任務提醒**\n\n工作：活動 ') and '\n\n確認後，本次提交的任務進度將分享給有來源權限的組長。' in art['content'])
    facts['new_proof_carries_the_text_format_marker_and_the_old_text_stays_reproducible'] = (
        json.loads(proof['result_json']).get('text_format') == TEXT_FORMAT == 2
        and render_for({k: v for k, v in json.loads(proof['result_json']).items() if k != 'text_format'}, title)
        == render(title, json.loads(proof['result_json'])['due_at'], json.loads(proof['result_json'])['display_zone'], json.loads(proof['result_json'])['answered'])
        and render_for(json.loads(proof['result_json']), title) == art['content']
        and '【任務提醒】' + inert(title) in render(title, json.loads(proof['result_json'])['due_at'], json.loads(proof['result_json'])['display_zone'], False))
    claim = w.store.claim_delivery()
    facts['claim_hands_the_node_acl_flow_the_owner_and_all_task_sources'] = (
        claim['delivery_authority'] == 'project' and claim['destination_kind'] == 'dm' and claim['destination_id'] == OWNER
        and claim['visibility'] == 'owner_only' and claim['private_owner_user_id'] == OWNER and [s['id'] for s in claim['sources']] == [w.source]
        and claim['provider_nonce'] == d[0]['provider_nonce'])
    w.store.start_delivery_attempt(claim['id'], claim['lease_token'])
    w.store.finish_delivery(claim['id'], claim['lease_token'], error_code='DELIVERY_UNKNOWN', retry_after=1)
    facts['unknown_result_starts_no_clock_and_keeps_the_job_retrying'] = (
        inquiry_rows(w)[0]['sent_at'] is None and rows(w, 'SELECT state FROM scheduled_jobs WHERE id=?', d[0]['job_id'])[0]['state'] == 'retry_pending'
        and w.store.claim_delivery() is None)
    at(w, w.clock() + timedelta(seconds=2))
    again = w.store.claim_delivery()
    mid = w.snowflake()
    w.store.start_delivery_attempt(again['id'], again['lease_token'])
    sent = w.store.finish_delivery(again['id'], again['lease_token'], message_id=mid)
    facts['retry_uses_the_same_delivery_and_nonce_and_only_the_ack_starts_the_clock'] = (
        again['id'] == claim['id'] and again['provider_nonce'] == claim['provider_nonce'] and again['attempt_no'] == 2 and sent['state'] == 'sent'
        and inquiry_rows(w)[0]['sent_at'] is not None and len(deliveries(w)) == 1
        and rows(w, 'SELECT state FROM scheduled_jobs WHERE id=?', d[0]['job_id'])[0]['state'] == 'completed')
    found = inquiries.reminder_reply(w.store, {'guild_id': GUILD, 'member_id': OWNER, 'inquiry_reply_message_id': mid})
    facts['discord_reply_to_the_sent_reminder_resolves_the_inquiry_for_its_owner_only'] = (
        found is not None and found['task_id'] == t and found['delivery_id'] == claim['id']
        and inquiries.reminder_reply(w.store, {'guild_id': GUILD, 'member_id': THIRD, 'inquiry_reply_message_id': mid}) is None)
    return facts


def chain_checks(root):
    facts = {}
    w = new_world(root, 'chain', [120, 60])
    due = w.clock() + timedelta(hours=5)
    t = assign(w, 'chain', due)
    at(w, due - M(119))
    tick(w)
    first = attempt(w)
    sent_at = inquiry_rows(w)[0]['sent_at']
    reply = inquiries.record_reply(w.store, w.scope(actor=OWNER), inquiry_id=inquiry_rows(w)[0]['id'])
    at(w, due - M(59))
    tick(w)
    tick(w)
    second = attempt(w)
    texts = [r['content'] for r in rows(w, 'SELECT a.content FROM artifacts a JOIN deliveries d ON d.artifact_id=a.id ORDER BY d.created_at,d.id')]
    inq = inquiry_rows(w)
    facts['every_offset_gets_exactly_one_dm_and_reuses_the_open_inquiry'] = (
        first and second and len(deliveries(w)) == 2 and len({d['provider_nonce'] for d in deliveries(w)}) == 2 and len(inq) == 1
        and [d['state'] for d in deliveries(w)] == ['sent', 'sent'] and all(j['state'] == 'completed' for j in jobs(w, t)))
    facts['repeat_keeps_the_first_ack_time_and_an_answered_cycle'] = (
        reply['first'] and inq[0]['sent_at'] == sent_at and inq[0]['state'] == 'reply_received' and inq[0]['followup_count'] == 0
        and texts[0] == texts[1] and '先前已回覆' not in texts[0] and SHARE_NOTICE in texts[1]
        and all(x.startswith('📌 **任務提醒**\n\n工作：') for x in texts))
    return facts


def window_and_missed_checks(root):
    facts = {}
    weekday = START.astimezone(ZoneInfo('Asia/Taipei')).weekday()
    windows = [{'weekdays': [(weekday + 3) % 7], 'start': '03:00', 'end': '04:00'}]
    w = new_world(root, 'windows', [60], windows=windows)
    due = w.clock() + timedelta(hours=2)
    assign(w, 'windows', due)
    at(w, due - M(59))
    tick(w)
    sent = attempt(w)
    facts['planner_reminder_is_delivered_outside_the_delivery_windows'] = (
        not allowed_at(w.clock(), 'Asia/Taipei', windows) and sent is not None and sent[1]['state'] == 'sent')

    m = new_world(root, 'missed', [1440, 60, 10])
    due = m.clock() + M(30)
    t = assign(m, 'missed', due)
    tick(m)
    first = attempt(m)
    at(m, due - M(9))
    tick(m)
    second = attempt(m)
    facts['new_short_task_gets_one_immediate_combined_dm_then_the_future_offset'] = (
        first is not None and second is not None and len(deliveries(m)) == 2 and slots(m, t) == {1440: 'dispatched', 60: 'dispatched', 10: 'dispatched'}
        and len(inquiry_rows(m)) == 1)
    return facts


def retry_checks(root):
    facts = {}
    w, t, d, due = fresh(root, 'retry')
    nonce = d['provider_nonce']
    seen = []
    for _ in range(3):
        got = attempt(w, ack=False, retry_after=1)
        seen.append((got[0]['id'], got[0]['provider_nonce'], got[0]['attempt_no']))
        at(w, w.clock() + timedelta(seconds=2))
    facts['unknown_results_retry_the_same_logical_message_and_nonce'] = (
        [x[:2] for x in seen] == [(d['id'], nonce)] * 3 and [x[2] for x in seen] == [1, 2, 3] and len(deliveries(w)) == 1
        and inquiry_rows(w)[0]['sent_at'] is None)
    at(w, due + timedelta(seconds=1))                    # the job's deadline passed: the outbox stops, nothing new is created
    tick(w)
    facts['retries_end_at_the_job_deadline_and_nothing_new_is_queued'] = (
        w.store.claim_delivery() is None and rows(w, 'SELECT processing_state FROM deliveries')[0]['processing_state'] == 'stopped'
        and len(deliveries(w)) == 1 and inquiry_rows(w)[0]['sent_at'] is None)
    return facts


def tamper_checks(root):
    facts = {}
    cases = {
        'deleted_proof': lambda w, d, a: tamper(w, "DELETE FROM operation_requests WHERE tool_name='workflow_delivery_v1'"),
        'other_text': lambda w, d, a: tamper(w, 'UPDATE artifacts SET content=?,content_digest=? WHERE id=?', 'hello', digest('hello'), a['id']),
        'other_recipient': lambda w, d, a: tamper(w, 'UPDATE artifacts SET destination_id=? WHERE id=?', OTHER, a['id']),
        'sources_removed': lambda w, d, a: tamper(w, 'DELETE FROM resource_sources WHERE resource_id=?', a['id']),
        'job_owner': lambda w, d, a: tamper(w, 'UPDATE scheduled_jobs SET owner_user_id=? WHERE id=?', OTHER, d['job_id']),
        'job_unlinked': lambda w, d, a: tamper(w, 'UPDATE deliveries SET job_id=NULL WHERE id=?', d['id']),
        'inquiry_unlinked': lambda w, d, a: tamper(w, 'UPDATE deliveries SET inquiry_id=NULL WHERE id=?', d['id']),
        'visibility_widened': lambda w, d, a: tamper(w, "UPDATE resources SET visibility='source_readers' WHERE id=?", a['id']),
        'recipient_requester': lambda w, d, a: tamper(w, 'UPDATE deliveries SET requester_user_id=? WHERE id=?', OTHER, d['id']),
        'later_deadline': lambda w, d, a: tamper(w, 'UPDATE artifacts SET expires_at=? WHERE id=?', '2999-01-01T00:00:00.000Z', a['id']),
        'purpose_changed': lambda w, d, a: tamper(w, "UPDATE artifacts SET purpose='summary' WHERE id=?", a['id']),
        # the format marker is bound to the new template: dropping it (to force the old text rules) or bumping it fails closed
        'format_marker_removed': lambda w, d, a: tamper(w, "UPDATE operation_requests SET result_json=json_remove(result_json,'$.text_format') WHERE tool_name='workflow_delivery_v1'"),
        'format_marker_changed': lambda w, d, a: tamper(w, "UPDATE operation_requests SET result_json=json_set(result_json,'$.text_format',3) WHERE tool_name='workflow_delivery_v1'"),
    }
    for name, apply in cases.items():
        w, _, d, _ = fresh(root, 'tamper-' + name)
        art = rows(w, 'SELECT * FROM artifacts WHERE id=?', d['artifact_id'])[0]
        applied = apply(w, d, art)
        facts['tampered_' + name + '_fails_closed'] = (not applied) or (w.store.claim_delivery() is None and not rows(w, "SELECT 1 FROM deliveries WHERE state='sent'"))
    w, _, d, _ = fresh(root, 'tamper-proof-body')
    body = json.loads(rows(w, "SELECT result_json FROM operation_requests WHERE tool_name='workflow_delivery_v1'")[0]['result_json'])
    forged = tamper(w, "UPDATE operation_requests SET result_json=? WHERE tool_name='workflow_delivery_v1'", canonical({**body, 'display_zone': 'Asia/Taipei'}))
    facts['tampered_proof_body_fails_closed'] = (not forged) or w.store.claim_delivery() is None
    w, _, d, _ = fresh(root, 'tamper-extra-source')
    with w.store.connection(write=True) as c:
        _, other = w.store.scope(c, GUILD, '701')
    art = rows(w, 'SELECT id FROM artifacts')[0]['id']
    added = tamper(w, 'INSERT INTO resource_sources(resource_id,team_id,source_id) VALUES (?,?,?)', art, w.team, other)
    facts['tampered_extra_source_fails_closed'] = (not added) or w.store.claim_delivery() is None
    w, _, d, _ = fresh(root, 'untouched')
    facts['an_untouched_delivery_is_claimable'] = w.store.claim_delivery() is not None
    return facts


def stale_checks(root):
    facts = {}
    runs = {
        'title_edit': lambda w, t: edit(w, t, {'title': 'renamed'}, 'x1'),
        'confirmed_progress': lambda w, t: (record(w, t), w.store.replan_scheduled_jobs()),
        'settings_change': lambda w, t: settings(w, [60, 30]),
        'cancelled': lambda w, t: edit(w, t, {'status': 'cancelled'}, 'x2'),
        'owner_left': lambda w, t: replace_members(w.store, GUILD, ['30', '31']),
        'new_due': lambda w, t: edit(w, t, {'due_at': utc(w.clock() + timedelta(hours=9))}, 'x3'),
    }
    for name, change in runs.items():
        w, t, d, _ = fresh(root, 'stale-' + name, owner=OTHER if name == 'owner_left' else OWNER)
        change(w, t)
        blocked = w.store.claim_delivery() is None
        tick(w)
        facts['changed_after_commit_' + name + '_never_delivers_the_old_message'] = (
            blocked and w.store.claim_delivery() is None and not rows(w, "SELECT 1 FROM deliveries WHERE state='sent'")
            and (name == 'new_due' or len(deliveries(w)) == 1))
    return facts


def quiet_checks(root):
    facts = {}
    w = new_world(root, 'quiet-old', [60])
    due = w.clock() + timedelta(hours=6)
    t = assign(w, 'quiet-old', due)
    record(w, t)                                          # confirmed progress long before the reminder
    at(w, due - M(59))
    tick(w)
    facts['progress_older_than_three_hours_does_not_suppress'] = len(deliveries(w)) == 1

    q = new_world(root, 'quiet-recent', [60])
    due = q.clock() + timedelta(hours=6)
    t = assign(q, 'quiet-recent', due)
    at(q, due - M(120))
    record(q, t)
    at(q, due - M(59))
    tick(q)
    tick(q)
    facts['progress_within_three_hours_skips_the_occurrence_without_a_message'] = (
        not deliveries(q) and slots(q, t) == {60: 'skipped_progress'} and not inquiry_rows(q))
    return facts


def concurrency_checks(root):
    facts = {}
    w = new_world(root, 'concurrent', [60])
    due = w.clock() + timedelta(hours=5)
    ids = [assign(w, 'c%d' % i, due) for i in range(3)]
    at(w, due - M(59))
    other = TeamStore(w.store.path, clock=w.clock, initialize=False)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda s: tick(w, s), [w.store, other, w.store, other]))
    found = deliveries(w)
    facts['concurrent_workers_queue_one_delivery_per_task'] = (
        len(found) == 3 and len({d['provider_nonce'] for d in found}) == 3 and len(inquiry_rows(w)) == 3 and len({j['task_id'] for j in jobs(w)}) == 3
        and len(rows(w, "SELECT 1 FROM operation_requests WHERE tool_name='workflow_delivery_v1'")) == 3)
    with ThreadPoolExecutor(4) as pool:
        claims = list(pool.map(lambda s: s.claim_delivery(), [w.store, other, w.store, other, w.store, other]))
    got = [c['id'] for c in claims if c]
    facts['concurrent_claims_never_hand_out_one_delivery_twice'] = len(got) == len(set(got)) == 3
    return facts


def starvation_checks(root):
    w = new_world(root, 'starve', [60])
    due = w.clock() + timedelta(hours=5)
    for i in range(25):
        assign(w, 's%02d' % i, due)
    at(w, due - M(59))
    tick(w)
    tick(w)                                               # one dispatch pass handles at most 20 jobs
    ordered = sorted(deliveries(w), key=lambda d: (d['available_at'], d['id']))      # the outbox's own claim order
    for d in ordered[:22]:
        tamper(w, "DELETE FROM operation_requests WHERE tool_name='workflow_delivery_v1' AND result_resource_id=?", d['artifact_id'])
    first, second = w.store.claim_delivery(), w.store.claim_delivery()
    return {'blocked_head_rows_are_stopped_and_cannot_starve_valid_deliveries': (
        len(ordered) == 25 and first is None and second is not None and second['id'] in {d['id'] for d in ordered[22:]}
        and len(rows(w, "SELECT 1 FROM deliveries WHERE processing_state='stopped'")) == 22)}


def after_generation(world):
    return world.store.settings_generation()


def generation_checks(root):
    """A settings change that enables reminders must reach a task that has NO live job (offsets [] -> [60], 35s before the slot)."""
    facts = {}
    w = new_world(root, 'ch', [])
    due = w.clock() + M(61)
    t = assign(w, 'ch', due)
    first = schedule_tick(w.store, {})
    w.clock.advance(seconds=24)
    settings(w, [60])
    again = schedule_tick(w.store, {'generation': first['generation']})
    steady = schedule_tick(w.store, {'generation': again['generation']})
    facts['settings_generation_change_plans_everything_once_and_steady_polls_do_not'] = (
        first['generation'] != again['generation'] and again['planned'] == 1 and steady['planned'] == 0 and steady['generation'] == again['generation']
        and len(jobs(w, t)) == 1)
    w.clock.advance(seconds=37)
    fired = [schedule_tick(w.store, {'generation': again['generation']})['dispatched'] for _ in range(2)]
    facts['reminder_enabled_35_seconds_before_its_slot_is_delivered_once'] = fired == [1, 0] and len(deliveries(w)) == 1

    old = new_world(root, 'ch-changed-only', [])
    old_task = assign(old, 'old', old.clock() + M(61))
    old.store.replan_scheduled_jobs(changed_only=True)
    old.clock.advance(seconds=24)
    settings(old, [60])
    old.store.replan_scheduled_jobs(changed_only=True)
    facts['without_the_generation_a_changed_only_poll_would_miss_it'] = not jobs(old, old_task)
    return facts


def cutover_checks(root):
    facts = {}
    w = World(Path(root) / 'cutover')
    due = w.clock() + timedelta(hours=5)
    old = assign(w, 'old', due)
    w.store.launch_scheduler()
    new = assign(w, 'new', due)
    at(w, due - M(59))
    tick(w)
    tasks = {r['task_id'] for r in rows(w, 'SELECT a.task_id FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id WHERE d.job_id IS NOT NULL')}
    edit(w, old, {'title': 'old edited'}, 'c1')
    tick(w)
    facts['only_tasks_created_after_launch_are_notified_even_after_edit'] = tasks == {new} and old not in {j['task_id'] for j in jobs(w)}
    facts['no_handler_is_ever_auto_registered_for_other_callers'] = scheduler.REGISTRY == {} and w.store.dispatch_scheduled_jobs() == []

    c = new_world(root, 'cli', [60], launch=False)
    path = str(c.store.path)

    def cli(op, request=None):
        done = subprocess.run([sys.executable, '-m', 'team_storage.cli', '--db', path, op], input=json.dumps(request or {}), cwd=REPO,
                              capture_output=True, text=True, timeout=120)
        line = [x for x in done.stdout.splitlines() if x.startswith('RESULT ')][-1]
        return json.loads(line[len('RESULT '):])
    before = cli('schedule', {'full': True})
    first, second = cli('scheduler-launch'), cli('scheduler-launch')
    after = cli('schedule')
    facts['cli_schedule_plans_nothing_until_the_worker_launches_once'] = (
        before['ok'] and {k: v for k, v in before['data'].items() if k != 'generation'} == {'launched': False, 'planned': 0, 'dispatched': 0}
        and isinstance(before['data']['generation'], str) and before['data']['generation'] == after_generation(c) and first['data']['created'] is True
        and second['data']['created'] is False and after['data']['launched'] is True and cli('maintenance')['ok'])
    return facts


def main():
    facts = {}
    with TemporaryDirectory(prefix='aisp-p23-') as directory:
        for check in (happy_checks, chain_checks, window_and_missed_checks, retry_checks, tamper_checks, stale_checks, quiet_checks,
                      concurrency_checks, starvation_checks, generation_checks, cutover_checks):
            facts.update(check(directory))
    print(json.dumps(facts, ensure_ascii=True, indent=2))
    return 0 if all(facts.values()) else 1


if __name__ == '__main__':
    sys.exit(main())
