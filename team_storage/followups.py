"""P24 / TOOL09 ``request_task_followup``: the follow-up DM to the owner of an inquiry that is still unanswered (spec 3.4.3, AC14), on the
existing durable outbox. Nothing here reads language, calls a model or is reachable by a person: the ONE operation,
``request_task_followup``, is called only by the worker's ``schedule`` tick (``schedule_tick`` -> ``run_followups``); it is not a
registered model tool, a CLI operation or a DM route (the name stays reserved in ``tool_extensions``).

Facts used are structure only: ids, versions, states, roles, timestamps, the confirmed settings row and REAL Discord receipts (a
delivery with a ``provider_message_id`` of a DM this bot sent). ``inquiries.sent_at`` alone is never a receipt: it must equal the
``sent_at`` of such a reminder delivery.

* One logical slot per inquiry: ``seq = followup_count + 1`` (``max_followups`` caps it) and at most ONE pending ledger row
  (``task_followups``, a partial unique index). Job, artifact and delivery ids derive from the ledger id, so a retry or a second worker
  can never queue a second logical delivery. Only the REAL ACK (``note_followup_acked``, called by ``finish_delivery``) increments
  ``followup_count`` once per logical ``(inquiry, seq)`` (guarded by ``count == seq - 1`` and "no other round of the slot ACKed"; every real
  receipt is still kept), however often the send is retried or a receipt arrives late or out of order.
* Due time: the latest REAL ACK of any task notice DM of this inquiry (first = ``sent_at``, then reminders and follow-ups alike: a
  follow-up never lands within one interval of a delivered reminder) or the end of an earlier failed round, plus
  ``followup_interval_minutes``. Rows are created only when due, so after downtime ONE coalesced follow-up is asked (if still eligible)
  and the next interval is measured from its real ACK: never a burst. A reminder delivery in flight (or a reminder job that is due)
  defers the follow-up; a reminder that appears after it stops it (``superseded``).
* A round that ends without an ACK (expired after one interval, stopped as stale) is retried later, at most ``MAX_ROUNDS`` times per
  slot and never sooner than one interval after it ended; an unresolved slot therefore cannot block later follow-ups for ever, nor
  repeat a failing send in a loop.
* Activation barrier: nothing happens before ``launch_followups`` (written by ``scheduler-launch`` with ``followups: true``, immutable)
  and only inquiries whose first ACK is at/after that instant are eligible, so the inquiries that exist at the upgrade are never
  contacted, now or later.
* ``assess`` is the single judge: the planner uses it to decide, ``verify`` re-runs it at claim, content and begin (the outbox's
  ``_eligible``), so a reply (needs-clarification / awaiting-confirmation included: ``state`` is then not ``awaiting_reply``), another
  owner, a closed / inactive / changed task, a lost source, an unconfirmed or changed settings row, a missing proof or an expiry stops
  the delivery (fail closed). ``delivery_windows`` are deliberately not consulted. The Discord side still live-checks the owner's and
  the bot's access to every source before any send.
"""
import json
from datetime import timedelta

from .common import StorageError, canonical, digest, identity, utc
from .safe_text import safe_title
from .scheduler import _dt, current_settings, plannable_reason
from .task_status import OPEN
# time_display and task_reminders are imported lazily: the store imports this module while loading

PROOF_KIND = 'task_followup'          # the proof kind in workflow_delivery_v1
PURPOSE = 'task_notice'
JOB_KIND = 'followup'
TEXT_FORMAT = 1
MAX_ROUNDS = 3                        # failed (expired / stale) rounds per slot before it is given up
PAGE = 200
MAX_QUEUE_PER_TICK = 100              # valid follow-ups written per pass; the rest follow on the next poll
TITLE_LIMIT = 80
LIVE = ('queued', 'running', 'retry_pending')
FIELDS = {'kind', 'followup_id', 'job_id', 'inquiry_id', 'task_id', 'task_version', 'owner', 'seq', 'round', 'due_at', 'expires_at',
          'display_zone', 'text_format'}
NOTICE = ("FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id "
          "JOIN scheduled_jobs j ON j.id=d.job_id AND j.team_id=d.team_id "
          "WHERE d.team_id=? AND d.inquiry_id=? AND d.state='sent' AND d.transport_kind='dm' AND d.sent_at IS NOT NULL "
          "AND d.provider_message_id<>'' AND d.provider_message_id NOT GLOB '*[^0-9]*' "
          "AND a.purpose='task_notice' AND a.destination_kind='dm' AND a.destination_id=? AND j.task_id=? AND j.kind IN ('reminder','followup')")


def ids(team, inquiry_id, seq, round_):
    fid = identity(team, 'task-followup', inquiry_id, seq, round_)
    rid = identity(fid, 'artifact')
    return fid, identity(fid, 'job'), rid, identity(rid, 'delivery')


# ------------------------------------------------------------------------------------------------ the judge

def context(c, team, now):
    """What may be followed up for ``team`` right now, or None: launched, active team, an effective HUMAN-CONFIRMED settings row with a
    positive ``max_followups`` and ``followup_interval_minutes``."""
    launch = c.execute('SELECT launched_at FROM followup_launch WHERE id=1').fetchone()
    if launch is None or not c.execute("SELECT 1 FROM teams WHERE id=? AND state='active'", (team,)).fetchone():
        return None
    settings = current_settings(c, team, now)
    if settings is None or not c.execute("SELECT 1 FROM confirmation_events WHERE id=? AND team_id=? AND action_kind='team_settings'",
                                         (settings['confirmation_event_id'], team)).fetchone():
        return None
    limit, minutes = settings['max_followups'], settings['followup_interval_minutes']
    if type(limit) is not int or limit <= 0 or type(minutes) is not int or minutes <= 0:
        return None
    return {'launch': utc(launch[0]), 'version': settings['version'], 'max': limit, 'interval': timedelta(minutes=minutes)}


def assess(store, c, team, inquiry_id, ctx, now):
    """The single judge. -> {'inquiry','task','owner','seq','due','sources','deferred'} or None (nothing may be sent). ``due`` is a UTC
    string; the caller compares it with ``now``. ``deferred`` is True while a regular reminder is in flight or due."""
    inquiry = c.execute('SELECT * FROM inquiries WHERE id=? AND team_id=?', (inquiry_id, team)).fetchone()
    if (inquiry is None or inquiry['state'] != 'awaiting_reply' or not inquiry['sent_at'] or utc(inquiry['sent_at']) < ctx['launch']
            or inquiry['followup_count'] >= ctx['max']):
        return None                                # answered (any kind), closed, from before the launch, or the cap is reached
    owner = str(inquiry['owner_id'])
    task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (inquiry['task_id'], team)).fetchone()
    if (task is None or str(task['owner_user_id']) != owner or task['version'] != inquiry['task_version'] or task['status'] not in OPEN
            or plannable_reason(c, task) is not None):
        return None                                # another owner, a changed/closed/inactive task, a revoked member, a prelaunch task
    first = c.execute('SELECT d.sent_at,j.kind ' + NOTICE + ' ORDER BY d.sent_at,d.id LIMIT 1', (team, inquiry['id'], owner, task['id'])).fetchone()
    if first is None or first['kind'] != 'reminder' or utc(first['sent_at']) != utc(inquiry['sent_at']):
        return None                                # the clock only ever starts from a Discord-accepted DM to the owner
    last = c.execute('SELECT MAX(d.sent_at) ' + NOTICE, (team, inquiry['id'], owner, task['id'])).fetchone()[0]
    ended = c.execute('SELECT MAX(ended_at) FROM task_followups WHERE inquiry_id=? AND team_id=?', (inquiry['id'], team)).fetchone()[0]
    anchor = max(utc(last), utc(ended) if ended else '')
    seq = inquiry['followup_count'] + 1
    if c.execute("SELECT COUNT(*) FROM task_followups WHERE inquiry_id=? AND seq=? AND state='ended' AND end_reason IN ('expired','stale')",
                 (inquiry['id'], seq)).fetchone()[0] >= MAX_ROUNDS:
        return None
    sources = sorted(store.source_ids(c, task['id'], team))
    if not sources or any(not c.execute("SELECT 1 FROM sources WHERE id=? AND team_id=? AND availability='present'", (s, team)).fetchone()
                          for s in sources):
        return None
    deferred = c.execute("SELECT 1 FROM deliveries d JOIN scheduled_jobs j ON j.id=d.job_id AND j.team_id=d.team_id WHERE d.team_id=? AND d.inquiry_id=? "
                         "AND j.kind='reminder' AND d.state<>'sent' AND d.processing_state IN ('active','paused')", (team, inquiry['id'])).fetchone() or c.execute(
        "SELECT 1 FROM scheduled_jobs WHERE team_id=? AND task_id=? AND kind='reminder' AND offsets_json IS NOT NULL AND dispatched_at IS NULL "
        "AND state IN ('queued','retry_pending') AND scheduled_at<=? AND expires_at>?", (team, task['id'], utc(now), utc(now))).fetchone()
    return {'inquiry': dict(inquiry), 'task': dict(task), 'owner': owner, 'seq': seq, 'sources': sources, 'deferred': deferred is not None,
            'due': utc(_dt(anchor) + ctx['interval'])}


# ------------------------------------------------------------------------------------------------ the text

def render(title, due_at, display_zone):
    """Pure function of the sealed structured facts: the byte-exact text the proof must reproduce. No progress, no private content."""
    from .task_reminders import SHARE_NOTICE
    from .time_display import DisplayClock
    return '\n'.join(['📌 **進度追問**', '',
                      '工作：' + safe_title(title, TITLE_LIMIT, ellipsis=True),
                      '期限：' + DisplayClock.pinned(display_zone).format(due_at), '',
                      '先前的進度詢問尚未收到回覆。請直接回覆這則訊息，說明這項任務的進度。', '',
                      '確認後，' + SHARE_NOTICE + '。'])


# ------------------------------------------------------------------------------------------------ TOOL09: the one operation

def request_task_followup(store, c, team, inquiry_id, *, ctx=None):
    """TOOL09, scheduler-only, inside the caller's WRITE transaction: queue the follow-up of one inquiry when (and only when) the judge
    says it is due. -> {'status': queued | already_queued | not_due | deferred | ineligible, 'inquiry_id'[, 'followup_id']}. Idempotent."""
    from .time_display import zone_in
    from .workflow_delivery import _binding
    now = store.now()
    ctx = ctx or context(c, team, now)
    if ctx is None:
        return {'status': 'ineligible', 'inquiry_id': inquiry_id}
    pending = c.execute("SELECT id FROM task_followups WHERE inquiry_id=? AND team_id=? AND state='pending'", (inquiry_id, team)).fetchone()
    if pending is not None:
        return {'status': 'already_queued', 'inquiry_id': inquiry_id, 'followup_id': pending['id']}
    got = assess(store, c, team, inquiry_id, ctx, now)
    if got is None:
        return {'status': 'ineligible', 'inquiry_id': inquiry_id}
    if got['deferred']:
        return {'status': 'deferred', 'inquiry_id': inquiry_id}
    if got['due'] > utc(now):
        return {'status': 'not_due', 'inquiry_id': inquiry_id}
    task, owner, seq = got['task'], got['owner'], got['seq']
    round_ = c.execute('SELECT COALESCE(MAX(round),0)+1 FROM task_followups WHERE inquiry_id=? AND seq=?', (inquiry_id, seq)).fetchone()[0]
    fid, jid, rid, did = ids(team, inquiry_id, seq, round_)
    expires = utc(_dt(now) + ctx['interval'])
    zone = zone_in(c, store, team, now)
    text = render(task['title'], utc(task['due_at']), zone)
    store.insert(c, 'scheduled_jobs', id=jid, team_id=team, kind=JOB_KIND, task_id=task['id'], inquiry_id=inquiry_id,
                 settings_version=ctx['version'], task_version=task['version'], scheduled_at=got['due'], state='queued',
                 dedupe_key='followup:' + fid, owner_user_id=owner, dispatched_at=now)
    store.resource(c, rid, team, 'artifact', visibility='owner_only', owner=owner, sources=got['sources'])
    store.insert(c, 'artifacts', id=rid, team_id=team, purpose=PURPOSE, task_id=task['id'], content=text, content_digest=digest(text),
                 destination_kind='dm', destination_id=owner, expires_at=expires)
    store.insert(c, 'deliveries', id=did, team_id=team, artifact_id=rid, job_id=jid, inquiry_id=inquiry_id, state='queued', available_at=now,
                 provider_nonce=identity(did, 'nonce').replace('-', '')[:24], dedupe_key='followup:' + fid, created_at=now,
                 transport_kind='dm', requester_user_id=owner)
    store.insert(c, 'task_followups', id=fid, team_id=team, inquiry_id=inquiry_id, task_id=task['id'], owner_user_id=owner, seq=seq,
                 round=round_, job_id=jid, delivery_id=did, due_at=got['due'], expires_at=expires, created_at=now, state='pending')
    fixed = {'kind': PROOF_KIND, 'followup_id': fid, 'job_id': jid, 'inquiry_id': inquiry_id, 'task_id': task['id'],
             'task_version': task['version'], 'owner': owner, 'seq': seq, 'round': round_, 'due_at': got['due'], 'expires_at': expires,
             'display_zone': zone, 'text_format': TEXT_FORMAT}
    delivery = c.execute('SELECT * FROM deliveries WHERE id=?', (did,)).fetchone()
    store.insert(c, 'operation_requests', id=identity(did, 'authority'), team_id=team, idempotency_key='workflow-delivery:' + did,
                 tool_name='workflow_delivery_v1', actor_kind='scheduler', actor_id=None, job_id=jid,
                 request_digest=digest({'binding': _binding(store, c, delivery), 'authority': fixed}), state='completed',
                 result_json=canonical(fixed), result_resource_id=rid, created_at=now, completed_at=now)
    return {'status': 'queued', 'inquiry_id': inquiry_id, 'followup_id': fid}


# ------------------------------------------------------------------------------------------------ verify (claim / content / begin)

def verify(store, c, delivery, a, fixed, sources):
    """``delivery_authority`` for proof kind ``task_followup`` -> 'project' (a source-bearing, owner-only DM). Raises StorageError unless
    every fact still holds (the outbox then stops the delivery)."""
    team = a['team_id']
    if (set(fixed) != FIELDS or fixed['kind'] != PROOF_KIND or type(fixed['text_format']) is not int or fixed['text_format'] != TEXT_FORMAT
            or not (fixed['display_zone'] is None or isinstance(fixed['display_zone'], str)) or type(fixed['seq']) is not int or type(fixed['round']) is not int or type(fixed['task_version']) is not int
            or any(not isinstance(fixed[k], str) or not fixed[k] for k in ('followup_id', 'job_id', 'inquiry_id', 'task_id', 'owner', 'due_at', 'expires_at'))):
        raise StorageError('INVALID_EVIDENCE')
    owner, fid, inquiry_id = fixed['owner'], fixed['followup_id'], fixed['inquiry_id']
    expect = ids(team, inquiry_id, fixed['seq'], fixed['round'])
    if (fid != expect[0] or fixed['job_id'] != expect[1] or a['id'] != expect[2] or delivery['id'] != expect[3]
            or a['purpose'] != PURPOSE or a['destination_kind'] != 'dm' or a['destination_id'] != owner or a['task_id'] != fixed['task_id']
            or a['meeting_id'] or a['pending_action_id'] or a['confirmation_event_id'] or not sources or a['expires_at'] != fixed['expires_at']):
        raise StorageError('INVALID_EVIDENCE')
    if (delivery['job_id'] != fixed['job_id'] or delivery['transport_kind'] != 'dm' or str(delivery['requester_user_id']) != owner
            or delivery['dedupe_key'] != 'followup:' + fid or delivery['inquiry_id'] != inquiry_id):
        raise StorageError('INVALID_EVIDENCE')
    row = c.execute('SELECT * FROM task_followups WHERE id=? AND team_id=?', (fid, team)).fetchone()
    if (row is None or row['job_id'] != fixed['job_id'] or row['delivery_id'] != delivery['id'] or row['inquiry_id'] != inquiry_id
            or row['task_id'] != fixed['task_id'] or row['owner_user_id'] != owner or row['seq'] != fixed['seq'] or row['round'] != fixed['round']
            or row['due_at'] != fixed['due_at'] or row['expires_at'] != fixed['expires_at']):
        raise StorageError('INVALID_EVIDENCE')
    if row['state'] != 'pending':
        raise StorageError('STALE_JOB')
    job = c.execute('SELECT * FROM scheduled_jobs WHERE id=? AND team_id=?', (fixed['job_id'], team)).fetchone()
    if (job is None or job['kind'] != JOB_KIND or job['task_id'] != fixed['task_id'] or job['inquiry_id'] != inquiry_id
            or str(job['owner_user_id']) != owner or job['task_version'] != fixed['task_version'] or job['dedupe_key'] != 'followup:' + fid):
        raise StorageError('INVALID_EVIDENCE')
    if job['state'] not in LIVE:
        raise StorageError('STALE_JOB')
    r = c.execute('SELECT visibility,private_owner_user_id FROM resources WHERE id=? AND team_id=?', (a['id'], team)).fetchone()
    if not r or r['visibility'] != 'owner_only' or r['private_owner_user_id'] != owner:
        raise StorageError('INVALID_EVIDENCE')
    now = store.now()
    if utc(now) >= fixed['expires_at']:
        raise StorageError('STALE_JOB')
    ctx = context(c, team, now)
    if ctx is None:
        raise StorageError('STALE_JOB')                        # not launched, settings unconfirmed / follow-ups turned off
    # the settings version the job was bound to must itself be a human-confirmed one, and never newer than the current one; a LATER
    # version (any change, e.g. offsets) keeps the follow-up only if the live eligibility below still holds and the display zone is unchanged
    if (job['settings_version'] > ctx['version'] or not c.execute(
            "SELECT 1 FROM team_settings s JOIN confirmation_events e ON e.id=s.confirmation_event_id AND e.team_id=s.team_id "
            "WHERE s.team_id=? AND s.version=? AND e.action_kind='team_settings'", (team, job['settings_version'])).fetchone()):
        raise StorageError('INVALID_EVIDENCE')
    from .time_display import zone_in
    if zone_in(c, store, team, now) != fixed['display_zone']:
        raise StorageError('STALE_JOB')                        # the zone the text was sealed in is no longer the confirmed one
    got = assess(store, c, team, inquiry_id, ctx, now)
    if (got is None or got['deferred'] or got['due'] > utc(now) or got['seq'] != fixed['seq'] or got['owner'] != owner
            or got['task']['id'] != fixed['task_id'] or got['task']['version'] != fixed['task_version']):
        raise StorageError('STALE_JOB')                        # answered, reassigned, closed, a reminder collided, interval raised ...
    if sorted(sources) != got['sources']:
        raise StorageError('INVALID_EVIDENCE')
    if a['content'] != render(got['task']['title'], utc(got['task']['due_at']), fixed['display_zone']):
        raise StorageError('INVALID_EVIDENCE')
    return 'project'


# ------------------------------------------------------------------------------------------------ the receipt

def _end(c, f, reason, when):
    """End one pending ledger row: stop its delivery (also while leased: begin/content re-verify and refuse) and its job."""
    c.execute("UPDATE task_followups SET state='ended',ended_at=?,end_reason=? WHERE id=? AND state='pending'", (when, reason, f['id']))
    c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE id=? AND state<>'sent' AND processing_state<>'stopped'",
              (f['delivery_id'],))
    c.execute("UPDATE scheduled_jobs SET state='stale',last_error_code=?,lease_token=NULL,lease_until=NULL WHERE id=? AND state IN ('queued','running','retry_pending')",
              (reason.upper(), f['job_id']))


def note_followup_acked(c, delivery, now):
    """Called by ``finish_delivery`` for a delivery Discord accepted (a real provider message id). Every real receipt is kept (its own
    row becomes ``acked`` once, whatever the retries or a late/duplicate receipt), but ``followup_count`` advances at most ONCE per logical
    ``(inquiry, seq)``: only while no other round of that slot was ACKed and the count is exactly ``seq - 1`` (so a late receipt of an ended
    round never counts a slot twice or skips one, whichever order the receipts arrive in). A pending sibling round of the same slot is
    closed in the same transaction (its stopped delivery is refused at content/begin even when already leased). The ONLY writer of
    ``followup_count``; ``inquiries.sent_at`` is never touched. -> True when this call advanced the count."""
    row = c.execute('SELECT id,inquiry_id,seq FROM task_followups WHERE delivery_id=? AND team_id=?', (delivery['id'], delivery['team_id'])).fetchone()
    if row is None or delivery['transport_kind'] != 'dm':
        return False
    if not c.execute("UPDATE task_followups SET state='acked',acked_at=? WHERE id=? AND acked_at IS NULL", (now, row['id'])).rowcount:
        return False
    team = delivery['team_id']
    counted = False
    if not c.execute("SELECT 1 FROM task_followups WHERE inquiry_id=? AND team_id=? AND seq=? AND state='acked' AND id<>?",
                     (row['inquiry_id'], team, row['seq'], row['id'])).fetchone():
        counted = bool(c.execute('UPDATE inquiries SET followup_count=followup_count+1,version=version+1 WHERE id=? AND team_id=? AND followup_count=?',
                                 (row['inquiry_id'], team, row['seq'] - 1)).rowcount)
    for sibling in c.execute("SELECT * FROM task_followups WHERE inquiry_id=? AND team_id=? AND seq=? AND state='pending' AND id<>?",
                             (row['inquiry_id'], team, row['seq'], row['id'])).fetchall():
        _end(c, sibling, 'closed', now)
    return counted


# ------------------------------------------------------------------------------------------------ the worker pass

def _rows(c, sql, params):
    """Every matching row, fetched in bounded batches (a filter, never a LIMIT, decides what is relevant)."""
    cursor = c.execute(sql, params)
    while True:
        batch = cursor.fetchmany(PAGE)
        if not batch:
            return
        yield from batch


def _candidates(c, team, ctx, now):
    """Cheap structural pre-selection (necessary conditions only, all in SQL); ``assess`` decides. Inquiries that are not yet due by their
    latest receipt, that already have a pending follow-up, or whose slot is exhausted never leave SQL."""
    cut = utc(_dt(now) - ctx['interval'])
    for r in _rows(c, "SELECT i.id FROM inquiries i JOIN tasks t ON t.id=i.task_id AND t.team_id=i.team_id WHERE i.team_id=? AND i.state='awaiting_reply' "
                      "AND i.sent_at IS NOT NULL AND i.sent_at>=? AND i.sent_at<=? AND i.followup_count<? AND t.owner_user_id=i.owner_id "
                      "AND t.activation_state='active' AND t.status IN ('in_progress','blocked') AND t.version=i.task_version "
                      "AND NOT EXISTS (SELECT 1 FROM task_followups f WHERE f.inquiry_id=i.id AND f.state='pending') "
                      "AND COALESCE((SELECT MAX(d.sent_at) FROM deliveries d WHERE d.inquiry_id=i.id AND d.state='sent'),i.sent_at)<=? "
                      "AND COALESCE((SELECT MAX(f.ended_at) FROM task_followups f WHERE f.inquiry_id=i.id),'')<=? "
                      "AND (SELECT COUNT(*) FROM task_followups f WHERE f.inquiry_id=i.id AND f.seq=i.followup_count+1 AND f.state='ended' "
                      "AND f.end_reason IN ('expired','stale'))<? ORDER BY i.sent_at,i.id",
                   (team, ctx['launch'], cut, ctx['max'], cut, cut, MAX_ROUNDS)):
        yield r[0]


def settle_pending(store, now):
    """End every pending follow-up that can no longer be sent (delivery stopped, expired, inquiry answered/closed/capped), stopping its
    delivery and job. Selected by an SQL filter, so a legitimately in-flight one never fills a window. -> number ended."""
    with store.connection() as c:
        todo = [r[0] for r in c.execute(
            "SELECT f.id FROM task_followups f JOIN deliveries d ON d.id=f.delivery_id AND d.team_id=f.team_id "
            "JOIN inquiries i ON i.id=f.inquiry_id AND i.team_id=f.team_id WHERE f.state='pending' AND d.state<>'sent' AND "
            "(d.processing_state='stopped' OR f.expires_at<=? OR i.state<>'awaiting_reply' OR i.followup_count>=f.seq) "
            "ORDER BY f.created_at,f.id LIMIT ?", (now, PAGE))]
    ended = 0
    for fid in todo:
        with store.connection(write=True) as c:
            f = c.execute("SELECT * FROM task_followups WHERE id=? AND state='pending'", (fid,)).fetchone()
            if f is None:
                continue
            i = c.execute('SELECT state,followup_count FROM inquiries WHERE id=? AND team_id=?', (f['inquiry_id'], f['team_id'])).fetchone()
            when = store.now()
            if i is None or i['state'] != 'awaiting_reply' or i['followup_count'] >= f['seq']:
                reason = 'closed'
            elif (c.execute("SELECT 1 FROM deliveries x JOIN scheduled_jobs y ON y.id=x.job_id AND y.team_id=x.team_id WHERE x.team_id=? AND x.inquiry_id=? "
                            "AND y.kind='reminder' AND x.created_at>=?", (f['team_id'], f['inquiry_id'], f['created_at'])).fetchone()
                  or _moved_on(c, store, f, when)):
                reason = 'superseded'                  # a reminder collided, or the settings / display zone moved on: not a delivery failure
            else:
                reason = 'expired' if utc(when) >= f['expires_at'] else 'stale'
            _end(c, f, reason, when)
            ended += 1
    return ended


def _moved_on(c, store, f, now):
    """True when the settings version changed since the job was bound, or the confirmed display zone is no longer the sealed one."""
    from .time_display import zone_in
    job = c.execute('SELECT settings_version FROM scheduled_jobs WHERE id=? AND team_id=?', (f['job_id'], f['team_id'])).fetchone()
    current = current_settings(c, f['team_id'], now)
    if job is not None and current is not None and job['settings_version'] != current['version']:
        return True
    proof = c.execute("SELECT result_json FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name='workflow_delivery_v1'",
                      (f['team_id'], 'workflow-delivery:' + f['delivery_id'])).fetchone()
    try:
        return proof is not None and zone_in(c, store, f['team_id'], now) != json.loads(proof['result_json']).get('display_zone')
    except ValueError:
        return False


class FollowupsMixin:
    def launch_followups(self):
        """One-time, idempotent cutover (the worker's ``scheduler-launch`` command with ``followups: true`` only). -> {'launched_at','created'}."""
        with self.connection(write=True) as c:
            row = c.execute('SELECT launched_at FROM followup_launch WHERE id=1').fetchone()
            if row:
                return {'launched_at': row[0], 'created': False}
            now = self.now()
            c.execute('INSERT INTO followup_launch(id,launched_at) VALUES (1,?)', (now,))
            return {'launched_at': now, 'created': True}

    def run_followups(self):
        """The worker's follow-up pass (every scheduler tick, after the reminders were dispatched). Idempotent; any number of passes or
        workers can run it. -> counts, never text."""
        summary = {'launched': False, 'queued': 0, 'ended': 0, 'errors': 0}
        with self.connection() as c:
            if not c.execute('SELECT 1 FROM followup_launch WHERE id=1').fetchone():
                return summary
        summary['launched'] = True
        try:
            summary['ended'] = settle_pending(self, self.now())
        except Exception:
            summary['errors'] += 1
        now = self.now()
        work = []
        with self.connection() as c:                     # READ phase: discovery and judgement take no write lock
            for team in [r[0] for r in c.execute("SELECT id FROM teams WHERE state='active' ORDER BY id")]:
                if len(work) >= MAX_QUEUE_PER_TICK:
                    break
                try:
                    ctx = context(c, team, now)
                    for inquiry_id in (_candidates(c, team, ctx, now) if ctx is not None else ()):
                        if len(work) >= MAX_QUEUE_PER_TICK:   # the cap counts only VALID work
                            break
                        try:
                            got = assess(self, c, team, inquiry_id, ctx, now)
                            if got is not None and not got['deferred'] and got['due'] <= utc(now):
                                work.append((team, inquiry_id))
                        except Exception:
                            summary['errors'] += 1
                except Exception:
                    summary['errors'] += 1
        for team, inquiry_id in work:                    # WRITE phase: one short transaction per follow-up that really must be sent
            try:
                with self.connection(write=True) as c:
                    ctx = context(c, team, self.now())
                    if ctx is not None and request_task_followup(self, c, team, inquiry_id, ctx=ctx)['status'] == 'queued':
                        summary['queued'] += 1
            except Exception:
                summary['errors'] += 1
        return summary
