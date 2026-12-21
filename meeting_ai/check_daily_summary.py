"""P31 regression: the daily summary worker (``meeting_ai.daily_summary`` + ``team_storage.daily_summary_jobs``) on REAL stores.

Synthetic temp databases only: no network, keys, Discord or live data. Messages enter through the real ingestion API, windows through the real
P30 planner, sending through the real outbox storage methods (claim / content / begin / finish). The only fakes are the model adapter (a
deterministic structured-notes generator that cites real refs), the bot's live access decision and the controllable clock."""
import asyncio
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from team_storage import daily_summary_jobs as jobs
from team_storage.access_policy import Decision, SourceAccessResult
from team_storage.common import StorageError, utc
from team_storage.evidence import ProjectSnapshot
from team_storage.tool_operations import scheduler_scope
from . import daily_summary as ds
from .check_daily_planner import CH, G, ISO, Z, add_source, apply, at, ingest, make, source_of, windows
from .check_task_resolution_runtime import GUILD, LEADER


class Auth:
    """The bot's own live decision per call (a queue of decisions, then ``default``); records exactly which source was asked about."""

    def __init__(self, *queue, default='allow'):
        self.queue, self.default, self.calls = list(queue), default, []

    async def __call__(self, source_id):
        self.calls.append(source_id)
        decision = self.queue.pop(0) if self.queue else self.default
        if decision == 'allow':
            return SourceAccessResult(Decision.ALLOW, authorized_source_ids=(source_id,))
        if decision == 'deny':
            return SourceAccessResult(Decision.DENY, 'SOURCE_UNAVAILABLE_BOT')
        return SourceAccessResult(Decision.UNKNOWN, 'PERMISSION_UNVERIFIED')


class Adapter:
    """Structured notes that cite REAL refs of the input (map) or of the input entries (reduce). A message whose text is 'FAIL' fails the call."""

    def __init__(self):
        self.calls, self.hook, self.error, self.bad = [], None, None, False

    async def complete(self, *, instructions, data, schema):
        self.calls.append(data)
        if self.hook:
            self.hook(data)
        if self.error is not None:
            raise self.error
        if data['task'] == 'map':
            if any(m['text'] == 'FAIL' for m in data['messages']):
                raise RuntimeError('provider detail that must never leak')
            refs = [m['ref'] for m in data['messages']]
            if self.bad:
                return {'summary': [{'text': 'x', 'evidence': [10 ** 6]}], 'decisions': [], 'tasks': [], 'questions': []}
            return {'summary': [{'text': '整理第%d至%d則 @everyone `x` http://a.b' % (refs[0], refs[-1]), 'evidence': [refs[0]]}],
                    'decisions': [{'text': '決定採用方案', 'evidence': [refs[-1]]}] if len(refs) > 1 else [],
                    'tasks': [{'text': '整理文件', 'evidence': [refs[0]]}], 'questions': [{'text': '預算尚未確定', 'evidence': sorted({refs[0], refs[-1]})}]}
        out = {name: [{'text': i['text'], 'evidence': i['evidence']} for i in data['items'] if i['section'] == name] for name in ds.SECTIONS}
        return {name: out[name][:ds.SECTIONS[name][0]] for name in ds.SECTIONS}


def services(auth=None, adapter=None):
    return ds.Services(authorize=auth or Auth(), adapter=adapter or Adapter(), bot_user_id='9001', guild_id=GUILD)


def run(w, svc):
    return asyncio.run(ds.run_one(w.store, svc))


def prepare(root, name, count=5, *, texts=None, channels=(), extra=None, leader_lines=()):
    """A configured team with ``count`` human messages in the window [11:00:01Z, 16:30Z) of source 700, planned at 16:31Z (one pending window).
    ``leader_lines`` = ``[(message_id, text)]`` more messages authored by the team leader (the author of a formal assignment)."""
    w = make(root, name, channels=channels, timezone='Asia/Taipei', daily_summary_time='00:30')
    w.store.launch_daily_summary()
    w.archive.save_user_names([(31, 'alice'), (32, 'bob')])
    at(w, Z(2026, 12, 9, 12, 0))
    for i in range(count):
        ingest(w, 1000 + i, text=texts[i] if texts else 'message %d' % i, user=31 + i % 2)
        w.clock.advance(seconds=1)
    for mid, text in leader_lines:
        ingest(w, mid, text=text, user=int(LEADER))
        w.clock.advance(seconds=1)
    for ch, mid, text in (extra or ()):
        ingest(w, mid, ch=ch, text=text)
    at(w, Z(2026, 12, 9, 16, 31))
    w.store.plan_daily_summaries()
    return w


def win(w, ch=CH):
    return windows(w, source_of(ch))[0]


def due(w, guild=GUILD):
    return jobs.has_due(w.store, guild)


def job(w, window):
    return w.rows('SELECT * FROM scheduled_jobs WHERE id=?', window['id'])[0]


def summaries(w):
    return w.rows("SELECT * FROM artifacts WHERE purpose='summary' ORDER BY id")


def send(w, message_id='555'):
    """The real outbox storage path: claim -> content -> begin -> finish(ACK). -> (item, text) or None when nothing is claimable."""
    item = w.store.claim_delivery()
    if item is None:
        return None
    text = w.store.delivery_content(item['id'], item['lease_token'])
    w.store.start_delivery_attempt(item['id'], item['lease_token'])
    w.store.finish_delivery(item['id'], item['lease_token'], message_id=message_id)
    return item, text


def edit(w, mid, text, minute):
    w.archive.save_message(mid, G, CH, 31, text, '2026-12-09T12:00:00+00:00', edited_at='2026-12-09T16:%02d:00+00:00' % minute)


# ------------------------------------------------------------------------------------------------ checks
def happy_checks(root):
    """One window -> one artifact + one logical delivery, in the original channel, no human requester, evidence and freshness; ACK publishes it."""
    w = prepare(root, 'happy', 5)
    facts, auth, adapter = {}, Auth(), Adapter()
    window = win(w)
    facts['planned_activity_is_due'] = window['state'] == 'pending' and due(w)
    result = run(w, services(auth, adapter))
    window, delivery = win(w), w.rows('SELECT * FROM deliveries')[0]
    art = summaries(w)
    text = art[0]['content'] if art else ''
    facts['one_artifact_one_delivery_to_the_original_channel_without_a_human_requester'] = (
        result['state'] == 'ready' and len(art) == 1 and len(w.rows('SELECT 1 FROM deliveries')) == 1 and art[0]['destination_kind'] == 'channel'
        and art[0]['destination_id'] == str(CH) and delivery['requester_user_id'] is None and delivery['transport_kind'] == 'channel'
        and delivery['dedupe_key'] == 'workflow:daily-summary:' + window['id'] and (window['state'], window['read_complete']) == ('ready', 1)
        and (window['artifact_id'], window['delivery_id']) == (art[0]['id'], delivery['id']) and job(w, window)['state'] == 'queued'
        and job(w, window)['lease_token'] is None)
    seen = [m['text'] for call in adapter.calls for m in call['messages']]
    facts['the_model_sees_only_the_window_messages_and_the_bot_check_names_only_that_source'] = (
        seen == ['message %d' % i for i in range(5)] and auth.calls == [source_of(CH)] * 2
        and all(set(call) == {'task', 'zone', 'window', 'messages'} for call in adapter.calls)
        and [m['author'] for m in adapter.calls[0]['messages']] == ['alice', 'bob', 'alice', 'bob', 'alice']          # visible names only, no codes
        and all(set(m) == {'ref', 'time', 'author', 'text'} for m in adapter.calls[0]['messages']))
    facts['post_is_concise_inert_and_labelled_in_the_windows_local_time'] = (
        text.startswith('📋 每日摘要｜12/09 19:00–12/10 00:30（Asia/Taipei）\n【摘要】\n• ') and '【討論中的待辦】' in text and '【決議】' in text and '【未解問題】' in text
        and '涵蓋' not in text and '產生於' not in text and '〔' not in text and '@' not in text and '`' not in text and '://' not in text and '＠' in text
        and len(text.encode('utf-16-le')) // 2 <= 1900 and not w.rows('SELECT 1 FROM tasks') and not w.rows('SELECT 1 FROM task_proposals'))
    refs = w.rows('SELECT r.message_id FROM resource_evidence e JOIN source_refs r ON r.id=e.source_ref_id WHERE e.resource_id=?', art[0]['id'])
    proof = json.loads(w.rows("SELECT result_json FROM operation_requests WHERE idempotency_key=?", 'workflow-delivery:' + delivery['id'])[0]['result_json'])
    facts['evidence_and_the_window_manifest_are_sealed_in_the_proof'] = (
        {r['message_id'] for r in refs} == {'1000', '1004'} and proof['manifest']['count'] == 5 and proof['window']['id'] == window['id']
        and proof['window']['end'] == window['window_end'] and proof['format'] == 2 and set(proof['manifest']) == {'digest', 'count', 'facts'})
    facts['a_second_run_and_a_restart_do_nothing'] = (run(w, services())['idle'] is True and not due(w) and len(summaries(w)) == 1
                                                      and len(w.rows('SELECT 1 FROM deliveries')) == 1)
    sent = send(w)
    window = win(w)
    facts['the_outbox_ack_publishes_the_window_and_completes_the_job'] = (
        sent is not None and sent[0]['delivery_authority'] == 'service' and sent[1] == text and window['state'] == 'published'
        and job(w, window)['state'] == 'completed' and w.rows('SELECT state FROM deliveries')[0]['state'] == 'sent')
    edit(w, 1001, 'changed after the ACK', 40)
    facts['a_sent_summary_is_never_regenerated'] = (not due(w) and run(w, services())['idle'] is True and len(summaries(w)) == 1
                                                    and send(w) is None)
    return facts


def large_checks(root):
    """More than 100 messages are split, reduced and fully covered: every message is shown to the model once, nothing is truncated."""
    w = prepare(root, 'large', 250)
    adapter = Adapter()
    result = run(w, services(adapter=adapter))
    maps = sorted((c for c in adapter.calls if c['task'] == 'map'), key=lambda c: c['messages'][0]['ref'])      # the maps run concurrently
    refs = [m['ref'] for c in maps for m in c['messages']]
    text = summaries(w)[0]['content']
    proof = json.loads(w.rows("SELECT result_json FROM operation_requests WHERE idempotency_key LIKE 'workflow-delivery:%'")[0]['result_json'])
    facts = {'a_window_over_100_messages_is_chunked_reduced_and_never_truncated': (
        result['state'] == 'ready' and [c['task'] for c in adapter.calls] == ['map', 'map', 'map', 'reduce'] and [len(c['messages']) for c in maps] == [100, 100, 50]
        and refs == list(range(1, 251)) and '涵蓋' not in text and proof['manifest']['count'] == 250 and len(text.encode('utf-16-le')) // 2 <= 1900)}
    return facts


def failure_checks(root):
    """Model / output errors back off on the SAME interval with fixed codes, leak nothing, and finish with exactly one artifact."""
    w = prepare(root, 'retry', 3, texts=['a', 'FAIL', 'c'])
    facts, adapter = {}, Adapter()
    first = run(w, services(adapter=adapter))
    window = win(w)
    facts['a_model_error_is_a_fixed_code_and_backs_off_the_same_window'] = (
        first == {'window': window['id'], 'state': 'retry_pending', 'code': 'MODEL_FAILED'} and (window['state'], window['read_complete'], window['last_error_code']) ==
        ('retry_pending', 0, 'MODEL_FAILED') and job(w, window)['state'] == 'retry_pending' and job(w, window)['attempts'] == 1
        and 'provider' not in json.dumps(first) and not summaries(w) and not w.rows('SELECT 1 FROM deliveries'))
    facts['no_run_before_the_backoff_and_the_probe_is_idle'] = run(w, services(adapter=adapter))['idle'] is True and not due(w)
    edit(w, 1001, 'fixed', 32)                                           # the message is fixed (edited) -> the same window now succeeds
    w.clock.advance(seconds=61)
    again = run(w, services(adapter=adapter))
    window = win(w)
    facts['the_retry_runs_after_the_backoff_and_creates_exactly_one_logical_delivery'] = (
        again['state'] == 'ready' and job(w, window)['attempts'] == 2 and len(summaries(w)) == 1 and len(w.rows('SELECT 1 FROM deliveries')) == 1)
    bad = prepare(root, 'bad-output', 2)
    bad_adapter = Adapter()
    bad_adapter.bad = True
    out = run(bad, services(adapter=bad_adapter))
    facts['an_output_with_an_unknown_evidence_ref_is_refused_and_never_posted'] = (
        out['code'] == 'OUTPUT_INVALID' and not summaries(bad) and win(bad)['state'] == 'retry_pending')
    keep = prepare(root, 'keep-retrying', 2, texts=['FAIL', 'x'])
    states = []
    for turn in range(8):                                                 # many failures over ~14 h: the window is never given up on
        states.append(run(keep, services())['state'])
        if turn < 7:
            keep.clock.advance(hours=2)
    window = win(keep)
    lease = keep.rows('SELECT lease_until FROM scheduled_jobs WHERE id=?', window['id'])[0]['lease_until']
    delay = datetime.fromisoformat(lease.replace('Z', '+00:00')) - keep.clock()
    facts['transient_failures_stay_retryable_with_a_bounded_backoff_for_the_whole_freshness_period'] = (
        set(states) == {'retry_pending'} and job(keep, window)['state'] == 'retry_pending' and job(keep, window)['attempts'] == 8
        and window['state'] == 'retry_pending' and timedelta(0) < delay <= timedelta(seconds=jobs.BACKOFF_SECONDS[-1]))
    edit(keep, 1000, 'fixed', 45)
    keep.clock.advance(hours=2)
    healed = run(keep, services())
    facts['the_original_window_finally_succeeds_with_one_logical_delivery'] = (
        healed['state'] == 'ready' and len(summaries(keep)) == 1 and len(keep.rows('SELECT 1 FROM deliveries')) == 1)
    old = prepare(root, 'expired', 2)
    at(old, Z(2026, 12, 10, 12, 0))
    ingest(old, 1100)
    at(old, Z(2026, 12, 10, 16, 31))
    old.store.plan_daily_summaries()
    at(old, Z(2026, 12, 12, 20, 0))                                       # the first window is older than the freshness period, the second is not
    adapter = Adapter()
    first = run(old, services(adapter=adapter))
    second = run(old, services(adapter=adapter))
    w1, w2 = windows(old, source_of(CH))
    facts['a_window_too_old_to_be_news_is_abandoned_without_a_model_call_and_never_blocks_the_next'] = (
        first.get('idle') is True and (w1['state'], w1['last_error_code']) == ('retry_pending', 'EXPIRED') and job(old, w1)['state'] == 'stale'
        and second['state'] == 'ready' and w2['state'] == 'ready' and len(adapter.calls) == 1)
    return facts


def access_checks(root):
    """The bot's live right is proven before any message is read and again after generation; deny / unknown never posts."""
    facts = {}
    for name, decision, code in (('deny', 'deny', 'SOURCE_UNAVAILABLE_BOT'), ('unknown', 'unknown', 'PERMISSION_UNVERIFIED')):
        w = prepare(root, 'acl-' + name, 3)
        adapter = Adapter()
        result = run(w, services(Auth(decision), adapter))
        facts['revoked_or_unverified_access_reads_nothing_and_retries_later_' + name] = (
            result['code'] == code and not adapter.calls and not summaries(w) and win(w)['state'] == 'retry_pending' and job(w, win(w))['state'] == 'retry_pending')
    w = prepare(root, 'acl-late', 3)
    adapter, auth = Adapter(), Auth('allow', 'deny')
    result = run(w, services(auth, adapter))
    facts['access_withdrawn_during_generation_blocks_the_post'] = (
        result['code'] == 'SOURCE_UNAVAILABLE_BOT' and len(adapter.calls) == 1 and auth.calls == [source_of(CH)] * 2 and not summaries(w)
        and not w.rows('SELECT 1 FROM deliveries'))
    return facts


def staleness_checks(root):
    """Edits / deletes during generation, after generation and before send block stale content; the SAME delivery is re-sealed when safe."""
    facts = {}
    w = prepare(root, 'edit-during', 3)
    adapter = Adapter()
    adapter.hook = lambda data: edit(w, 1001, 'edited while the model worked', 33) if len(adapter.calls) == 1 else None
    first = run(w, services(adapter=adapter))
    w.clock.advance(seconds=61)
    second = run(w, services(adapter=adapter))
    facts['an_edit_during_generation_is_caught_and_the_retry_uses_fresh_evidence'] = (
        first['code'] == 'HISTORY_CHANGED' and second['state'] == 'ready' and len(summaries(w)) == 1
        and 'edited while the model worked' in [m['text'] for m in adapter.calls[-1]['messages']])
    d = Adapter()
    d2 = prepare(root, 'delete-during', 3)
    d.hook = lambda data: d2.archive.delete_message(1002, G, channel_id=CH) if len(d.calls) == 1 else None
    one = run(d2, services(adapter=d))
    d2.clock.advance(seconds=61)
    two = run(d2, services(adapter=d))
    facts['a_delete_during_generation_is_caught_and_the_retry_reads_the_remaining_messages'] = (
        one['code'] == 'HISTORY_CHANGED' and two['state'] == 'ready' and len(d.calls[-1]['messages']) == 2 and len(summaries(d2)) == 1)

    r = prepare(root, 'recover', 4, channels=(701,))                              # 701 has no activity: only the 700 window is pending
    run(r, services())
    old_artifact, delivery = summaries(r)[0]['id'], r.rows('SELECT * FROM deliveries')[0]
    ingest(r, 1960, ch=701)                                                       # an unrelated message in ANOTHER source ...
    r.archive.save_message(1960, G, 701, 31, 'unrelated edit', '2026-12-09T16:31:00+00:00', edited_at='2026-12-09T16:35:00+00:00')
    ingest(r, 1970)                                                               # ... and a new message of this source (the NEXT interval)
    r.archive.save_message(1970, G, CH, 31, 'edited later', '2026-12-09T16:31:00+00:00', edited_at='2026-12-09T16:36:00+00:00')
    with r.store.connection() as c:
        unaffected = r.store._eligible(c, c.execute('SELECT * FROM deliveries').fetchone())
    facts['unrelated_channel_activity_never_blocks_an_unsent_summary'] = unaffected is True
    edit(r, 1001, 'edited after queueing, before the send', 37)
    none = r.store.claim_delivery()
    stopped = r.rows('SELECT processing_state,hold_reason FROM deliveries')[0]
    facts['an_edit_before_the_send_stops_the_unsent_delivery_stale'] = none is None and (stopped['processing_state'], stopped['hold_reason']) == ('stopped', 'stale')
    adapter = Adapter()
    healed = run(r, services(adapter=adapter))
    deliveries, art = r.rows('SELECT * FROM deliveries'), summaries(r)
    sent = send(r)
    facts['recovery_reseals_the_same_logical_delivery_with_fresh_evidence'] = (
        healed['state'] == 'recovered' and len(deliveries) == 1 and deliveries[0]['id'] == delivery['id'] and deliveries[0]['provider_nonce'] == delivery['provider_nonce']
        and deliveries[0]['dedupe_key'] == delivery['dedupe_key'] and len(art) == 2 and deliveries[0]['artifact_id'] != old_artifact
        and r.rows('SELECT superseded_at FROM artifacts WHERE id=?', old_artifact)[0]['superseded_at'] is not None
        and 'edited after queueing, before the send' in [m['text'] for m in adapter.calls[0]['messages']]
        and sent is not None and win(r)['state'] == 'published' and win(r)['artifact_id'] == deliveries[0]['artifact_id'])
    a = prepare(root, 'ambiguous', 3)
    run(a, services())
    item = a.store.claim_delivery()
    a.store.start_delivery_attempt(item['id'], item['lease_token'])                 # an attempt that may have reached Discord ...
    a.clock.advance(minutes=5)                                                       # ... whose worker died (lease expired)
    edit(a, 1001, 'edited after an ambiguous attempt', 38)
    a.store.claim_delivery()
    result = run(a, services())
    facts['an_ambiguous_attempt_fails_closed_without_a_second_message_or_key'] = (
        result.get('idle') is True and win(a)['last_error_code'] == 'AMBIGUOUS_SEND' and job(a, win(a))['state'] == 'stale'
        and len(summaries(a)) == 1 and len(a.rows('SELECT 1 FROM deliveries')) == 1 and a.rows('SELECT processing_state FROM deliveries')[0]['processing_state'] == 'stopped')
    e = prepare(root, 'emptied', 2)
    e.archive.delete_message(1000, G, channel_id=CH)
    e.archive.delete_message(1001, G, channel_id=CH)
    out = run(e, services())
    facts['a_window_whose_messages_are_all_gone_is_an_honest_no_activity_with_no_post'] = (
        out['state'] == 'no_activity' and (win(e)['state'], win(e)['read_complete']) == ('no_activity', 1) and not summaries(e))
    return facts


def isolation_checks(root):
    """One failing source never blocks another; per source the oldest unfinished window goes first."""
    w = prepare(root, 'isolation', 2, texts=['FAIL', 'x'], channels=(701,), extra=[(701, 1800, 'fine'), (701, 1801, 'fine too')])
    adapter = Adapter()
    first, second, third = run(w, services(adapter=adapter)), run(w, services(adapter=adapter)), run(w, services(adapter=adapter))
    a, b = win(w, CH), win(w, 701)
    per_call = [{m['text'] for m in call['messages']} for call in adapter.calls]
    facts = {'a_failing_source_never_blocks_another_source': (
        {first['state'], second['state']} == {'ready', 'retry_pending'} and third.get('idle') is True and (a['state'], b['state']) == ('retry_pending', 'ready')
        and sorted(map(sorted, per_call)) == [['FAIL', 'x'], ['fine', 'fine too']])}
    sent = send(w)
    art = summaries(w)
    facts['a_post_goes_to_its_own_source_with_only_that_sources_evidence'] = (
        sent is not None and win(w, 701)['state'] == 'published' and len(art) == 1 and art[0]['destination_id'] == '701'
        and w.rows('SELECT DISTINCT source_id FROM resource_sources WHERE resource_id=?', art[0]['id']) == [{'source_id': source_of(701)}]
        and {r['source_id'] for r in w.rows('SELECT source_id FROM resource_evidence WHERE resource_id=?', art[0]['id'])} == {source_of(701)})
    at(w, Z(2026, 12, 10, 12, 0))
    ingest(w, 1810, ch=CH)
    ingest(w, 1811, ch=701)
    at(w, Z(2026, 12, 10, 16, 31))
    w.store.plan_daily_summaries()
    w.clock.advance(hours=2)
    run(w, services())                                                            # the oldest window of 700 (retrying) is the only one of 700 eligible
    run(w, services())                                                            # 700 is in its backoff again: 701's second window goes
    later = windows(w, source_of(CH))
    facts['per_source_the_oldest_unfinished_window_keeps_its_order'] = (
        len(later) == 2 and later[0]['state'] == 'retry_pending' and later[1]['state'] == 'pending' and job(w, later[1])['attempts'] == 0
        and any(x['state'] in ('ready', 'processing') for x in windows(w, source_of(701))[1:]))
    return facts


def lease_checks(root):
    """Leases: a held window is not claimed twice, a crashed worker burns an attempt, a stale token changes nothing."""
    w = prepare(root, 'lease', 2)
    foreign = ds.Services(authorize=Auth(), adapter=Adapter(), bot_user_id='9001', guild_id='99')
    facts = {'a_worker_of_another_guild_never_sees_leases_or_mutates_these_windows': (
        not due(w, '99') and due(w) and jobs.claim(w.store, '99') is None and run(w, foreign).get('idle') is True
        and win(w)['state'] == 'pending' and job(w, win(w))['attempts'] == 0 and job(w, win(w))['state'] == 'queued')}
    first = jobs.claim(w.store, GUILD)
    facts['a_leased_window_is_not_claimed_twice'] = first is not None and jobs.claim(w.store, GUILD) is None and not due(w)
    w.clock.advance(seconds=jobs.LEASE_SECONDS + 1)
    facts['a_crashed_worker_lease_expires_and_the_window_is_recovered_with_an_attempt_burned'] = (
        due(w) and run(w, services())['state'] == 'ready' and job(w, win(w))['attempts'] == 2)
    facts['a_stale_token_can_neither_release_nor_fail_nor_seal'] = (
        jobs.release(w.store, win(w)['id'], first['token'], 'X') is None and jobs.fail(w.store, win(w)['id'], first['token'], 'X') is None
        and len(summaries(w)) == 1 and win(w)['state'] == 'ready')
    return facts


def settings_checks(root):
    """A settings change or a narrow delivery window never stales / holds an earlier interval's summary; a tampered proof stops it."""
    w = prepare(root, 'settings', 3)
    run(w, services())
    narrow = [{'weekdays': list(range(7)), 'start': '03:00', 'end': '03:30'}]
    apply(w, timezone='Asia/Taipei', daily_summary_time='03:00', delivery_windows=narrow)
    sent = send(w)
    facts = {'a_later_settings_version_and_delivery_windows_do_not_block_an_earlier_interval': (
        sent is not None and sent[0]['delivery_authority'] == 'service' and win(w)['state'] == 'published' and win(w)['settings_version'] == 1)}
    t = prepare(root, 'tamper', 3)
    run(t, services())
    c = sqlite3.connect(t.store.path)
    c.execute("UPDATE operation_requests SET request_digest='0' WHERE idempotency_key LIKE 'workflow-delivery:%'")
    c.commit()
    c.close()
    facts['a_tampered_proof_is_never_sent'] = t.store.claim_delivery() is None
    m = prepare(root, 'window-mismatch', 3)
    run(m, services())
    c = sqlite3.connect(m.store.path)
    c.execute('UPDATE daily_summary_windows SET window_end=? WHERE id=?', ('2026-12-09T16:30:00.001Z', win(m)['id']))
    c.commit()
    c.close()
    facts['a_window_row_that_no_longer_matches_the_proof_is_never_sent'] = m.store.claim_delivery() is None
    return facts


def candidate_checks(root):
    """The claim list is filtered in SQL BEFORE its LIMIT: outbox-owned ``ready`` windows never mask a pending window of another source."""
    channels = tuple(range(701, 723))
    w = prepare(root, 'many-sources', 0, channels=channels, extra=[(ch, 3000 + ch, 'm') for ch in channels])
    states = [run(w, services())['state'] for _ in channels]               # 22 sources, 20 candidates per list
    ready = [x for ch in channels for x in windows(w, source_of(ch)) if x['state'] == 'ready']
    facts = {'twenty_two_sources_are_all_served_though_the_first_twenty_windows_wait_for_the_outbox': (
        states == ['ready'] * 22 and len(ready) == 22 and run(w, services()).get('idle') is True)}
    return facts


def recovery_checks(root):
    """A recovered window that reads empty closes cleanly; a source with an unavailable (``unknown``) state is retried, not abandoned."""
    z = prepare(root, 'recover-empty', 2)
    run(z, services())
    old_artifact = summaries(z)[0]['id']
    z.archive.delete_message(1000, G, channel_id=CH)
    z.archive.delete_message(1001, G, channel_id=CH)
    z.store.claim_delivery()                                              # the outbox notices the stale delivery and stops it
    out = run(z, services())
    window, delivery = win(z), z.rows('SELECT * FROM deliveries')[0]
    facts = {'a_recovered_window_that_reads_empty_invalidates_the_unsent_post_and_completes': (
        out['state'] == 'no_activity' and (window['state'], window['read_complete']) == ('no_activity', 1) and job(z, window)['state'] == 'completed'
        and z.rows('SELECT invalidated_at FROM artifacts WHERE id=?', old_artifact)[0]['invalidated_at'] is not None
        and (delivery['processing_state'], delivery['hold_reason'], delivery['state']) == ('stopped', 'stale', 'queued') and not due(z) and send(z) is None)}
    at(z, Z(2026, 12, 10, 12, 0))
    ingest(z, 1200)
    at(z, Z(2026, 12, 10, 16, 31))
    z.store.plan_daily_summaries()
    facts['the_next_window_of_that_source_is_not_blocked'] = run(z, services())['state'] == 'ready' and windows(z, source_of(CH))[1]['state'] == 'ready'
    u = prepare(root, 'unavailable-source', 3)
    with u.store.connection(write=True) as c:
        c.execute("UPDATE sources SET availability='unknown' WHERE id=?", (source_of(CH),))
    adapter = Adapter()
    first = run(u, services(adapter=adapter))
    facts['an_unavailable_active_source_is_a_temporary_failure_retried_on_the_same_window'] = (
        first['code'] == 'SOURCE_UNAVAILABLE' and not adapter.calls and (win(u)['state'], win(u)['last_error_code']) == ('retry_pending', 'SOURCE_UNAVAILABLE')
        and job(u, win(u))['state'] == 'retry_pending' and not summaries(u))
    with u.store.connection(write=True) as c:
        c.execute("UPDATE sources SET availability='present' WHERE id=?", (source_of(CH),))
    u.clock.advance(seconds=61)
    facts['the_source_comes_back_and_the_original_window_is_summarised'] = run(u, services(adapter=adapter))['state'] == 'ready' and len(summaries(u)) == 1
    gone = prepare(root, 'deleted-source', 2)
    with gone.store.connection(write=True) as c:
        c.execute("UPDATE sources SET availability='deleted' WHERE id=?", (source_of(CH),))
    stopped = run(gone, services())
    facts['a_deleted_source_stops_the_window_for_good'] = (stopped['state'] == 'stopped' and stopped['code'] == 'SOURCE_INVALID' and not summaries(gone)
                                                           and job(gone, win(gone))['state'] == 'stale')
    facts.update(revoked_checks(root))
    return facts


def revoked_checks(root):
    """A bot ACL revoke (the outbox HOLDS the unsent post as ``access_denied``) never wedges the source: once the post is too old / expired the
    held delivery is stopped (never reactivated or sent), its window is retired and the next window of the source goes on."""
    def held(name, *, plan_next=True):
        w = prepare(root, name, 3)
        run(w, services())
        item = w.store.claim_delivery()
        w.store.hold_delivery(item['id'], item['lease_token'], 'access_denied', retry_after=30)      # exactly what the Node adapter does on deny
        if plan_next:
            at(w, Z(2026, 12, 10, 12, 0))
            ingest(w, 1300)
            at(w, Z(2026, 12, 10, 16, 31))
            w.store.plan_daily_summaries()
        return w

    facts = {}
    fresh = held('revoked-fresh', plan_next=False)                          # held right now: fresh and unexpired, the outbox keeps owning it
    facts['a_held_delivery_is_left_to_the_outbox_while_it_is_fresh'] = (
        fresh.rows('SELECT processing_state FROM deliveries')[0]['processing_state'] == 'paused' and not due(fresh)
        and run(fresh, services()).get('idle') is True and win(fresh)['state'] == 'ready' and job(fresh, win(fresh))['state'] == 'queued')
    a = held('revoked-expired')
    delivery = a.rows('SELECT * FROM deliveries')[0]
    at(a, Z(2026, 12, 10, 16, 32))                                          # the artifact has expired, the window is still young
    first, second = run(a, services()), run(a, services())
    w1, w2 = windows(a, source_of(CH))
    delivery = a.rows('SELECT * FROM deliveries WHERE id=?', delivery['id'])[0]
    facts['an_expired_held_post_is_retired_and_the_next_window_of_the_source_proceeds'] = (
        first.get('idle') is True and (w1['state'], w1['last_error_code']) == ('retry_pending', 'DELIVERY_STOPPED') and job(a, w1)['state'] == 'stale'
        and (delivery['processing_state'], delivery['hold_reason'], delivery['state']) == ('stopped', 'stale', 'queued')
        and second['state'] == 'ready' and w2['state'] == 'ready' and a.store.claim_delivery() is not None)
    b = held('revoked-old')
    at(b, Z(2026, 12, 12, 20, 0))                                           # window 1 is older than the freshness period, window 2 is not
    first, second = run(b, services()), run(b, services())
    w1, w2 = windows(b, source_of(CH))
    facts['a_held_post_older_than_the_freshness_period_is_abandoned_as_expired_and_never_sent'] = (
        first.get('idle') is True and (w1['state'], w1['last_error_code']) == ('retry_pending', 'EXPIRED') and job(b, w1)['state'] == 'stale'
        and b.rows('SELECT processing_state FROM deliveries WHERE id=?', w1['delivery_id'])[0]['processing_state'] == 'stopped'
        and second['state'] == 'ready' and w2['state'] == 'ready')
    return facts


def legacy_checks(root):
    """A ``daily_summary`` job WITHOUT a planner window keeps every former rule, including the settings-version guard."""
    w = make(root, 'legacy-job', timezone='Asia/Taipei', daily_summary_time='00:30')
    source = source_of(CH)
    with w.store.connection(write=True) as c:
        w.store.insert(c, 'scheduled_jobs', id='legacy-job', team_id=w.team, kind='daily_summary', source_id=source, settings_version=1,
                       scheduled_at=w.store.now(), state='running', dedupe_key='legacy-job', lease_token='lease', lease_until=w.store.later(600))
        version = c.execute('SELECT history_version FROM sources WHERE id=?', (source,)).fetchone()[0]
    scope = scheduler_scope(w.store, job_id='legacy-job', lease_token='lease')
    w.store.queue_source_summary(scope, 'legacy text', snapshot=ProjectSnapshot(w.team, ((source, version),)))
    with w.store.connection() as c:
        before = w.store._eligible(c, c.execute('SELECT * FROM deliveries').fetchone())
    apply(w, timezone='Asia/Taipei', daily_summary_time='03:00')
    with w.store.connection() as c:
        after = w.store._eligible(c, c.execute('SELECT * FROM deliveries').fetchone())
    try:
        scheduler_scope(w.store, job_id='legacy-job', lease_token='lease')
        refused = False
    except StorageError as exc:
        refused = exc.error_code == 'STALE_JOB'
    return {'a_daily_job_without_a_window_keeps_the_settings_guard_and_the_service_path': before is True and after is False and refused}


# ------------------------------------------------------------------------------------------------ P68: public facts
class FormalAdapter(Adapter):
    """Like ``Adapter``, but its ``tasks`` also repeat the message that carries a formal task record (the duplicate the backend must drop)."""

    async def complete(self, *, instructions, data, schema):
        out = await super().complete(instructions=instructions, data=data, schema=schema)
        formal = [m['ref'] for m in data.get('messages', ()) if m.get('formal')]
        if data['task'] == 'map' and formal:
            out['tasks'] = [{'text': '做海報', 'evidence': formal[:1]}, {'text': '整理文件', 'evidence': [data['messages'][0]['ref']]}]
        return out


def window_rows(w):
    window = win(w)
    with w.store.connection() as c:
        floor = c.execute('SELECT floor_at FROM daily_summary_anchors WHERE team_id=?', (w.team,)).fetchone()[0]
        return jobs.read_window(c, G, CH, source_of(CH), utc(floor), window['window_start'], window['window_end'])


def read_facts(w):
    rows = window_rows(w)
    with w.store.connection() as c:
        return jobs.read_facts(c, w.team, G, CH, source_of(CH), rows)


def assign_from(w, message_id, *, key='seed', title='海報', owner='31'):
    """A REAL formal assignment (the leader's own window message is the captured, still-current original evidence)."""
    rows = window_rows(w)
    with w.store.connection(write=True) as c:
        snapshot, ids = jobs.capture_evidence(c, w.store, w.team, G, CH, source_of(CH), rows, [str(message_id)])
    return w.store.assign_task(w.team, LEADER, title, title, owner, '2099-01-01T00:00:00Z', source_ids=(source_of(CH),), assignment_event_key=key,
                               source_ref_id=ids[0], provenance=snapshot, owner_source_access='allow')


def answer(w, name, reply_to, *, kind='channel', dest=str(CH), state='sent', transport='reply', sources=None, visibility='source_readers',
           invalid=False, provider=None):
    """The stored shape of the bot's answer to one human message (``store.prepare_reply`` + the outbox ACK), one knob per way it can NOT count."""
    with w.store.connection(write=True) as c:
        w.store.resource(c, name, w.team, 'artifact', visibility=visibility, owner='31' if visibility != 'source_readers' else None,
                         sources=sources or (source_of(CH),))
        w.store.insert(c, 'artifacts', id=name, team_id=w.team, purpose='query_answer', content='answer', destination_kind=kind, destination_id=dest,
                       content_digest='d' + name, expires_at='2030-01-01T00:00:00.000Z', **({'invalidated_at': w.store.now()} if invalid else {}))
        w.store.insert(c, 'deliveries', id='del-' + name, team_id=w.team, artifact_id=name, state=state, available_at=w.store.now(), provider_nonce=name,
                       dedupe_key='answer:' + name, created_at=w.store.now(), transport_kind=transport, reply_to_message_id=str(reply_to),
                       requester_user_id='31', contact_failure_reported=0,
                       **({'provider_message_id': str(provider), 'sent_at': w.store.now()} if state == 'sent'
                          else {'processing_state': 'stopped', 'hold_reason': 'cancelled'}))      # an unsent one is parked: the outbox never claims it here


def edit_leader(w, mid, text):
    w.archive.save_message(mid, G, CH, int(LEADER), text, '2026-12-09T12:00:04+00:00', edited_at='2026-12-09T16:50:00+00:00')


def facts_checks(root):
    """P68: the positive public-reply flag, the event-time formal task facts (reused from ``meeting_operations``), the markers the model gets,
    the separate formal section, and the facts digest that is re-proved at the seal and at delivery."""
    out = {}
    w = prepare(root, 'facts', 8, channels=(701,), leader_lines=[(1500, '@alice 請做海報')])
    task = assign_from(w, 1500)
    answer(w, 'a0', 1000, provider=9000)                                                       # the ONLY kinds that count: a delivered public reply
    answer(w, 'a1', 1001, kind='dm', dest='31', visibility='owner_only', provider=9001)        # a private (DM) answer
    answer(w, 'a2', 1002, dest='701', provider=9002)                                           # into another channel
    answer(w, 'a3', 1003, state='queued')                                                      # never ACKed
    answer(w, 'a4', 1004, transport='channel', provider=9004)                                  # not a reply to that message
    answer(w, 'a5', 1005, invalid=True, provider=9005)                                         # invalidated artifact
    answer(w, 'a6', 1006, sources=(source_of(CH), source_of(701)), provider=9006)              # the answer resource also lives in another source
    answer(w, 'a7', 1007, provider=9007)
    got = read_facts(w)
    out['the_public_reply_flag_is_positive_only_and_single_source_acked_public'] = got['replied'] == ['1000', '1007']
    ops = got['operations']
    out['the_formal_fact_is_the_verified_assignment_with_event_time_owner_due_status'] = (
        len(ops) == 1 and (ops[0]['kind'], ops[0]['action'], ops[0]['message_ids'], ops[0]['owner_user_id'], ops[0]['title']) == ('assigned', None, ['1500'], '31', '海報')
        and ops[0]['due_at'] and ops[0]['status'] in ds.STATUS_LABELS and got['more'] is False)
    version = w.rows('SELECT version FROM tasks WHERE id=?', task['id'])[0]['version']
    w.store.update_task(w.team, task['id'], LEADER, version, {'status': 'cancelled'}, event_key='later-change', reason='dm_change')
    later = read_facts(w)['operations']
    out['a_later_change_never_rewrites_the_event_time_fact'] = len(later) == 1 and later[0]['status'] == ops[0]['status'] != 'cancelled'

    adapter = FormalAdapter()
    result = run(w, services(adapter=adapter))
    text = summaries(w)[0]['content'] if summaries(w) else ''
    line = '• 指派「海報」 · 負責 alice · 截止 01/01 08:00 · ' + ds.STATUS_LABELS[ops[0]['status']]
    heading = '【%s】' % ds.FORMAL_LABEL
    seen = [m for call in adapter.calls if call['task'] == 'map' for m in call['messages']]
    out['the_model_gets_two_boolean_markers_only_and_never_the_fact_values'] = (
        result['state'] == 'ready' and {m['text'] for m in seen if m.get('public_reply')} == {'message 0', 'message 7'}
        and [m['text'] for m in seen if m.get('formal')] == ['@alice 請做海報'] and all(set(m) <= {'ref', 'time', 'author', 'text', 'public_reply', 'formal'} for m in seen)
        and all(m.get('public_reply', True) is True and m.get('formal', True) is True for m in seen)
        and all(set(call) == {'task', 'zone', 'window', 'messages'} for call in adapter.calls if call['task'] == 'map'))
    out['the_formal_section_is_separate_deterministic_and_the_duplicate_model_todo_is_dropped'] = (
        heading + '\n' + line in text and text.index(heading) < text.index('【討論中的待辦】') and '做海報' not in text and '整理文件' in text
        and '@' not in text and len(text.encode('utf-16-le')) // 2 <= 1900)
    art = summaries(w)[0]
    delivery = w.rows("SELECT d.* FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id WHERE a.purpose='summary'")[0]
    proof = json.loads(w.rows('SELECT result_json FROM operation_requests WHERE idempotency_key=?', 'workflow-delivery:' + delivery['id'])[0]['result_json'])
    refs = {r['message_id'] for r in w.rows('SELECT r.message_id FROM resource_evidence e JOIN source_refs r ON r.id=e.source_ref_id WHERE e.resource_id=?', art['id'])}
    out['the_facts_digest_is_sealed_in_the_proof_and_the_formal_message_is_evidence'] = (
        proof['format'] == 2 and proof['manifest']['facts'] == jobs.facts_digest(read_facts(w)) and '1500' in refs
        and not w.rows('SELECT 1 FROM task_proposals') and len(w.rows('SELECT 1 FROM tasks')) == 1)

    answer(w, 'a8', 1002, provider=9008)                                                       # a NEW public reply after the seal, before the send
    none = w.store.claim_delivery()
    stopped = w.rows('SELECT processing_state,hold_reason FROM deliveries WHERE id=?', delivery['id'])[0]
    adapter2 = FormalAdapter()
    healed = run(w, services(adapter=adapter2))
    sent = send(w)
    again = json.loads(w.rows('SELECT result_json FROM operation_requests WHERE idempotency_key=?', 'workflow-delivery:' + delivery['id'])[0]['result_json'])
    out['a_changed_fact_after_the_seal_stops_the_unsent_post_and_it_is_resealed_with_fresh_facts'] = (
        none is None and (stopped['processing_state'], stopped['hold_reason']) == ('stopped', 'stale') and healed['state'] == 'recovered'
        and {m['text'] for call in adapter2.calls if call['task'] == 'map' for m in call['messages'] if m.get('public_reply')} == {'message 0', 'message 2', 'message 7'}
        and sent is not None and win(w)['state'] == 'published' and again['manifest']['facts'] != proof['manifest']['facts'] and again['revision'] == 2)

    with w.store.connection() as c:                                                           # a proof sealed before the facts existed stays valid
        rows = window_rows(w)
        args = (rows, w.team, G, str(CH), source_of(CH))
        now = jobs.read_facts(c, *args[1:3], args[3], args[4], rows)
        out['a_format_1_proof_is_judged_by_its_messages_only_and_a_format_2_proof_needs_its_facts'] = (
            jobs.manifest_matches(c, {'format': 1, 'manifest': jobs.manifest_of(rows)}, *args)
            and jobs.manifest_matches(c, {'format': 2, 'manifest': jobs.manifest_of(rows, now)}, *args)
            and not jobs.manifest_matches(c, {'format': 2, 'manifest': jobs.manifest_of(rows)}, *args))

    r = prepare(root, 'facts-race', 3)                                                         # a reply that lands DURING generation
    racer = Adapter()
    racer.hook = lambda data: answer(r, 'late', 1001, provider=9100) if len(racer.calls) == 1 else None
    first = run(r, services(adapter=racer))
    r.clock.advance(seconds=61)
    second = run(r, services(adapter=racer))
    out['a_reply_during_generation_is_caught_at_the_seal_and_the_retry_marks_it'] = (
        first['code'] == 'HISTORY_CHANGED' and second['state'] == 'ready'
        and [m['text'] for m in racer.calls[-1]['messages'] if m.get('public_reply')] == ['message 1'])

    d = prepare(root, 'facts-deleted-post', 2)                                                # the bot's own post deleted in Discord
    answer(d, 'gone', 1000, provider=9200)
    before = read_facts(d)['replied']
    d.archive.delete_message(9200, G, channel_id=CH)
    out['a_deleted_bot_post_is_never_counted'] = before == ['1000'] and read_facts(d)['replied'] == []

    e = prepare(root, 'facts-edited', 2, leader_lines=[(1500, '@alice 請做海報')])           # the original of the assignment was edited
    assign_from(e, 1500)
    kept = read_facts(e)['operations']
    edit_leader(e, 1500, 'edited afterwards')
    out['an_edited_original_drops_the_formal_fact'] = len(kept) == 1 and read_facts(e)['operations'] == []

    s = prepare(root, 'facts-edited-question', 2)                                              # an answer to a question that was edited since
    answer(s, 'old', 1000, provider=9300)
    before = read_facts(s)['replied']
    edit(s, 1000, 'edited after the answer', 41)
    out['a_reply_to_an_edited_question_is_stale_and_never_flagged'] = before == ['1000'] and read_facts(s)['replied'] == []
    return out


def render_checks(root):
    """The formal section is bounded with an explicit overflow line, inert, and never pushes the post over the Discord limit."""
    fact = lambda n: {'kind': 'changed', 'action': 'reopen', 'task_id': 't%d' % n, 'message_ids': ['1'], 'owner_user_id': '31',      # noqa: E731
                      'due_at': '2099-01-01T00:00:00Z', 'status': 'completed', 'title': '標題' * 30}              # the longest label + status
    names = {'31': '@everyone' + 'x' * 40}
    seven = {'operations': [fact(n) for n in range(7)], 'more': False, 'replied': []}
    lines = ds.formal_lines(seven, names, 'Asia/Taipei')
    five = ds.formal_lines({**seven, 'operations': seven['operations'][:5]}, names, 'Asia/Taipei')
    cut = ds.formal_lines({**seven, 'operations': seven['operations'][:2], 'more': True}, names, 'Asia/Taipei')
    both = ds.formal_lines({**seven, 'more': True}, names, 'Asia/Taipei')
    notes = {name: [{'text': '字' * limit, 'evidence': [1]} for _ in range(cap)] for name, (cap, limit) in ds.SECTIONS.items()}
    post = ds.render(window={'window_start': ISO(2026, 12, 9, 11, 0, 1), 'window_end': ISO(2026, 12, 9, 16, 30)}, zone='Asia/Taipei', notes=notes,
                     facts=seven, names=names)
    plain = ds.render(window={'window_start': ISO(2026, 12, 9, 11, 0, 1), 'window_end': ISO(2026, 12, 9, 16, 30)}, zone='Asia/Taipei',
                      notes={**notes, 'tasks': []}, facts={'operations': [], 'more': False, 'replied': []}, names={})
    keep = {'summary': [], 'decisions': [], 'tasks': [{'text': 'a', 'evidence': [1]}, {'text': 'b', 'evidence': [1, 2]}, {'text': 'c', 'evidence': [3]}],
            'questions': []}
    dropped = ds.drop_formal_duplicates(keep, {1})
    return {
        'at_most_five_formal_lines_and_an_explicit_overflow_line': (
            len(lines) == 7 and lines[-1] == '• 另有2項未列出' and len(five) == 6 and not any('另有' in x for x in five)
            and cut[-1] == '• 另有更多項未列出' and both[-1] == '• 另有2項以上未列出'),
        'formal_lines_are_short_inert_and_name_nobody_to_ping': (
            all(len(x) <= 92 for x in lines[1:6]) and not any('@' in x or '<' in x for x in lines) and '＠everyone' in lines[1]
            and ds.formal_lines({'operations': [], 'more': False}, names, 'Asia/Taipei') == []),
        'a_full_discord_username_is_kept_and_a_legacy_not_started_status_has_no_label': (
            ('n' * 32) in ds.formal_line({**fact(0), 'status': 'not_started'}, {'31': 'n' * 32}, 'Asia/Taipei')
            and '尚未開始' not in ds.formal_line({**fact(0), 'status': 'not_started'}, names, 'Asia/Taipei')
            and not ds.formal_line({**fact(0), 'status': 'not_started'}, names, 'Asia/Taipei').endswith(' · ')
            and 'not_started' not in ds.STATUS_LABELS),
        'a_full_post_with_the_formal_section_stays_under_the_discord_limit': len(post.encode('utf-16-le')) // 2 <= ds.MAX_DISCORD_UNITS
        and '【%s】' % ds.FORMAL_LABEL in post and '【%s】' % ds.FORMAL_LABEL not in plain and '操作當時' in ds.FORMAL_LABEL,
        'a_model_todo_is_dropped_only_when_every_cited_message_is_formal': (
            [i['text'] for i in dropped['tasks']] == ['b', 'c'] and ds.drop_formal_duplicates(keep, set()) is keep and dropped['summary'] == []),
    }


def main():
    facts = {}
    with TemporaryDirectory(prefix='aisp-p31-') as directory:
        for check in (happy_checks, large_checks, failure_checks, access_checks, staleness_checks, isolation_checks, candidate_checks,
                      recovery_checks, lease_checks, settings_checks, legacy_checks, facts_checks, render_checks):
            facts.update(check(directory))
    print(json.dumps(facts, ensure_ascii=True, indent=2))
    return 0 if all(facts.values()) else 1


if __name__ == '__main__':
    sys.exit(main())
