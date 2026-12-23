"""P31 storage side of the daily summary worker (no model, no Discord, no wording): leases, the frozen window read, the one atomic seal,
the same-delivery recovery of an unsent invalid summary, the delivery-proof check and the ``published`` mark.

* Ledger. The P30 window row (``daily_summary_windows``) is the logical unit, its ``scheduled_jobs`` row (same id, kind ``daily_summary``) is
  the lease / backoff / attempt ledger. A job is claimed for one window at a time; for every SOURCE only its OLDEST unfinished window is
  eligible (a retrying source keeps its order, other sources go on). A crashed worker burns an attempt (the lease expires). A transient
  failure is retried on the SAME window with a bounded backoff (at most ``BACKOFF_SECONDS[-1]``) for the whole freshness period
  (``MAX_AGE`` after the window's end); only then, or on a permanent failure, the window stays ``retry_pending`` with a fixed code and a
  ``stale`` job. A window whose job is terminal never holds back the next window of its source. Everything is scoped to ONE guild.
* One window = one artifact + one delivery. ``queue_in_transaction`` writes them (key ``daily-summary:<window id>``) together with the
  window's ``ready`` mark in the lease holder's transaction. A SENT delivery is never regenerated. An UNSENT delivery that became invalid
  (edit / delete of a window message, expiry) is re-sealed by ``reseal_in_transaction`` onto the SAME delivery row (same id, nonce, dedupe
  key) with a fresh artifact, and only when no attempt could have reached Discord (a started / unknown attempt fails closed).
* Evidence. The delivery proof carries the per-window manifest digest (every eligible message id + its content digest, read from the frozen
  ledger window), so an edit / delete INSIDE the window stops an unsent post at claim / content / begin, while an unrelated message
  elsewhere in the channel never does (the source ``history_version`` is not part of this proof).
"""
import json
import uuid
from datetime import timedelta

from .common import StorageError, canonical, digest, identity, utc
from .daily_summary import PLAN_RETRY_CODES, _columns, _dt, _names as _tables, window_base
from .evidence import ProjectSnapshot, _message_digest, _read, validate_current_ref
from .meeting_summary_jobs import safe_code
from .tool_operations import _validate_scope, scheduler_scope

LEASE_SECONDS = 900
BACKOFF_SECONDS = (60, 300, 900, 1800, 3600)
MAX_AGE = timedelta(days=3)           # a window never posted this long after its end is abandoned (a stale digest is not news)
PAGE = 100
MAX_MESSAGES = 3000
TTL_SECONDS = 86400
FORMAT = 2                     # 2: the proof manifest also carries the digest of the window's public facts; 1 (sealed earlier) stays valid
LEGACY_FORMATS = (1, 2)
FACT_READ_LIMIT = 40           # task facts read per window (bounded; the renderer shows fewer and says so)
KEY_PREFIX = 'daily-summary:'
JOB_FIELDS = ['kind', 'source_id', 'settings_version', 'scheduled_at']
AMBIGUOUS = ('started', 'sent', 'delivery_unknown')       # an attempt outcome that may have reached Discord
_PLAN_MARKS = ','.join('?' for _ in PLAN_RETRY_CODES)

_CANDIDATES = f"""SELECT w.*, j.attempts AS job_attempts FROM daily_summary_windows w
    JOIN scheduled_jobs j ON j.id=w.id AND j.team_id=w.team_id AND j.kind='daily_summary' AND j.source_id=w.source_id
    WHERE w.state IN ('pending','processing','retry_pending','ready') AND j.state IN ('queued','running','retry_pending')
      AND (j.lease_until IS NULL OR j.lease_until<=?)
      AND NOT (w.state='retry_pending' AND w.last_error_code IN ({_PLAN_MARKS}))
      AND (w.state<>'ready' OR EXISTS (SELECT 1 FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id
          WHERE d.id=w.delivery_id AND d.team_id=w.team_id AND (d.state='sent' OR d.processing_state='stopped'
              OR (d.processing_state='paused' AND (w.window_end<=? OR (a.expires_at IS NOT NULL AND a.expires_at<=?))))))
      AND NOT EXISTS (SELECT 1 FROM daily_summary_windows o WHERE o.team_id=w.team_id AND o.source_id=w.source_id
          AND o.window_end<=w.window_start AND o.state NOT IN ('superseded','no_activity','published')
          AND COALESCE((SELECT oj.state FROM scheduled_jobs oj WHERE oj.id=o.id AND oj.team_id=o.team_id),'queued') NOT IN ('stale','cancelled','completed'))
      AND w.team_id IN (SELECT id FROM teams WHERE guild_id=?)
    ORDER BY w.window_end, w.id LIMIT 20"""


def window_id_key(window_id):
    return KEY_PREFIX + window_id


# ------------------------------------------------------------------------------------------------ the frozen window read
def read_window(c, guild_id, channel_id, source_id, floor, start, end, *, limit=MAX_MESSAGES):
    """The EXACT window as the ledger holds it now: every eligible message of this one source, in ``(created_at, id)`` order, read in
    pages of ``PAGE`` (keyset, never a LIMIT cut). -> [{'message_id','author_id','created_at','content','digest'}]. More than ``limit``
    raises ``WINDOW_TOO_LARGE`` (a fixed failure, never a silent truncation); an unreadable ledger / archive raises sqlite3.Error."""
    base = window_base(c)
    columns = _columns(c, 'messages')
    author = 'user_id' if 'user_id' in columns else 'author_id'
    args = (guild_id, int(channel_id), floor, floor, start, floor, end)
    out, after = [], ('', 0)
    while True:
        page = c.execute(f'SELECT m.message_id AS message_id,m.{author} AS user_id,m.content AS content,m.created_at AS raw_created,'
                         f'm.edited_at AS edited_at,r.created_at AS canon_at {base} AND (r.created_at>? OR (r.created_at=? AND r.message_id>?)) '
                         'ORDER BY r.created_at,r.message_id LIMIT ?', (*args, after[0], after[0], after[1], PAGE)).fetchall()
        for row in page:
            out.append({'message_id': str(row['message_id']), 'author_id': str(row['user_id']), 'created_at': row['canon_at'], 'content': row['content'],
                        'digest': _message_digest(source_id, {'message_id': row['message_id'], 'user_id': row['user_id'], 'content': row['content'],
                                                              'created_at': row['raw_created'], 'edited_at': row['edited_at']})})
        if len(out) > limit:
            raise StorageError('WINDOW_TOO_LARGE')
        if len(page) < PAGE:
            return out
        after = (page[-1]['canon_at'], page[-1]['message_id'])


_REPLIED = """SELECT DISTINCT d.reply_to_message_id AS mid FROM deliveries d
JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id
JOIN resources r ON r.id=a.id AND r.team_id=a.team_id
JOIN messages m ON m.guild_id=:guild AND m.channel_id=CAST(:channel AS INTEGER) AND m.message_id=CAST(d.reply_to_message_id AS INTEGER)
WHERE m.edited_at IS NULL AND d.team_id=:team AND d.state='sent' AND d.sent_at IS NOT NULL AND d.provider_message_id IS NOT NULL AND d.transport_kind='reply'
  AND d.reply_to_message_id IN (SELECT value FROM json_each(:mids))
  AND a.purpose='query_answer' AND a.destination_kind='channel' AND a.destination_id=:channel
  AND a.redacted_at IS NULL AND a.superseded_at IS NULL AND a.deleted_at IS NULL AND a.invalidated_at IS NULL
  AND r.visibility='source_readers' AND r.private_owner_user_id IS NULL
  AND EXISTS (SELECT 1 FROM resource_sources rs WHERE rs.resource_id=a.id AND rs.team_id=a.team_id AND rs.source_id=:source)
  AND NOT EXISTS (SELECT 1 FROM resource_sources rs WHERE rs.resource_id=a.id AND rs.team_id=a.team_id AND rs.source_id<>:source)"""


def read_facts(c, team_id, guild_id, channel_id, source_id, rows):
    """The window's public, bounded, deterministic facts read on the CALLER's connection (so the seal transaction proves them together with
    the frozen messages). No wording is read, nothing is written, nothing private is returned.

    -> ``{'replied': [message ids], 'operations': [fact, ...], 'more': bool}``
    * ``replied``: human window messages the bot answered PUBLICLY: a SENT (provider-acknowledged) ``query_answer`` reply delivery to
      exactly that message (which was never edited: an answer to an edited question is stale), into this channel, whose artifact is live (not redacted / superseded / deleted / invalidated), whose bot post
      still exists in Discord and whose resource lives in exactly this source and is source-readable. A DM answer, another source's
      answer, a deleted or invalidated one never counts. It is a POSITIVE flag only: its absence means "unknown", never "unanswered",
      and its presence never means "resolved".
    * ``operations``: ``team_storage.meeting_operations.read_in`` (the same verified public single-source event facts the meeting
      summary uses: owner / due / status AT the event, never a later DM change), kept only when EVERY original message the fact stands
      on is still exactly as captured (the ``source_refs`` digest equals the current window row; an edited or deleted original drops the
      fact) and it has at least one such captured original."""
    from . import meeting_operations
    ids = [r['message_id'] for r in rows]
    if not ids:
        return {'replied': [], 'operations': [], 'more': False}
    params = {'team': team_id, 'channel': str(channel_id), 'source': source_id, 'mids': json.dumps(sorted(ids)), 'guild': int(guild_id)}
    sql = _REPLIED
    if 'deleted_messages' in _tables(c, 'deleted_messages'):          # the bot's own post was deleted in Discord: never counted
        sql += ' AND NOT EXISTS (SELECT 1 FROM deleted_messages x WHERE x.guild_id=:guild AND CAST(x.message_id AS TEXT)=d.provider_message_id)'
    replied = {str(r['mid']) for r in c.execute(sql, params).fetchall()}
    found = meeting_operations.read_in(c, team_id, source_id, ids, limit=FACT_READ_LIMIT, refs=True)
    current = {r['message_id']: r['digest'] for r in rows}
    wanted = sorted({ref for f in found for ref in f['ref_ids']})
    captured = {}
    if wanted:
        for row in c.execute('SELECT id,message_id,content_digest FROM source_refs WHERE team_id=? AND source_id=? AND id IN (SELECT value FROM json_each(?))',
                             (team_id, source_id, json.dumps(wanted))).fetchall():
            captured[row['id']] = (str(row['message_id']), row['content_digest'])
    order = {m: n for n, m in enumerate(ids)}
    facts = []
    for f in found:
        if (not f['ref_ids'] or any(ref not in captured or current.get(captured[ref][0]) != captured[ref][1] for ref in f['ref_ids'])
                or any(m not in current for m in f['message_ids'])):
            continue
        facts.append({k: f[k] for k in ('kind', 'action', 'task_id', 'message_ids', 'owner_user_id', 'due_at', 'status', 'title')})
    facts.sort(key=lambda f: (min(order[m] for m in f['message_ids']), f['kind'] != 'assigned', f['task_id'], f['action'] or ''))
    return {'replied': sorted(replied), 'operations': facts, 'more': len(found) >= FACT_READ_LIMIT}


def facts_digest(facts):
    """The minimal proof of the window's facts: one digest over exactly what the model marker and the formal section are built from."""
    return digest({'replied': list(facts['replied']), 'more': bool(facts['more']),
                   'operations': [[f['kind'], f['action'], f['task_id'], f['message_ids'], f['owner_user_id'], f['due_at'], f['status'], f['title']]
                                  for f in facts['operations']]})


def manifest_of(rows, facts=None):
    base = {'digest': digest([[r['message_id'], r['digest']] for r in rows]), 'count': len(rows)}
    return base if facts is None else {**base, 'facts': facts_digest(facts)}


# ------------------------------------------------------------------------------------------------ lease ledger
def _live_delivery(c, window):
    return c.execute('SELECT * FROM deliveries WHERE id=? AND team_id=?', (window['delivery_id'], window['team_id'])).fetchone() if window['delivery_id'] else None


def _abandon(c, window, code):
    c.execute("UPDATE scheduled_jobs SET state='stale',last_error_code=?,lease_token=NULL,lease_until=NULL WHERE id=? AND team_id=?",
              (code, window['id'], window['team_id']))
    c.execute("UPDATE daily_summary_windows SET state='retry_pending',last_error_code=? WHERE id=? AND state<>'published'", (code, window['id']))


def _ambiguous(c, delivery_id):
    return c.execute(f"SELECT 1 FROM delivery_attempts WHERE delivery_id=? AND outcome IN ({','.join('?' for _ in AMBIGUOUS)})",
                     (delivery_id, *AMBIGUOUS)).fetchone() is not None


def is_window_job(c, job):
    """True only for the job of a planner WINDOW (a ``daily_summary`` job row with a matching ``daily_summary_windows`` row). Every exemption of
    the daily path is gated on this, never on the job kind alone: a daily job without a window keeps the former behaviour and guards."""
    return job['kind'] == 'daily_summary' and c.execute(
        'SELECT 1 FROM daily_summary_windows WHERE id=? AND team_id=? AND source_id=? AND settings_version=?',
        (job['id'], job['team_id'], job['source_id'], job['settings_version'])).fetchone() is not None


def _params(store, guild_id):
    """The candidate query's parameters, in order: now (lease / backoff), the planner codes, the freshness cut-off (a window ending at or before
    it is too old), now (artifact expiry), the guild."""
    now = store.now()
    return (now, *PLAN_RETRY_CODES, utc(_dt(now) - MAX_AGE), now, str(guild_id))


def has_due(store, guild_id):
    """Cheap read-only probe (an idle tick is one query), scoped to ONE guild: is any window of it claimable right now? (The SQL already
    drops the ``ready`` windows whose live delivery belongs to the outbox, before its LIMIT; a delivery the outbox HOLDS (paused, e.g. the bot
    lost access) is dropped only while its window is fresh and its artifact unexpired.)"""
    with store.connection() as c:
        return c.execute(_CANDIDATES, _params(store, guild_id)).fetchone() is not None


def claim(store, guild_id):
    """-> None | {'phase': 'generate'|'recover', 'job': dict, 'window': dict, 'token': str}. Leases ONE window of this guild (oldest per
    source). A window of another guild is never touched."""
    with store.connection(write=True) as c:
        now = store.now()
        for w in [dict(r) for r in c.execute(_CANDIDATES, _params(store, guild_id)).fetchall()]:
            delivery = _live_delivery(c, w)
            if delivery is not None and delivery['state'] == 'sent':
                c.execute("UPDATE daily_summary_windows SET state='published' WHERE id=? AND state IN ('ready','processing','retry_pending')", (w['id'],))
                continue                                    # healed: the ACK is the end of this window
            if w['state'] == 'ready' and delivery is not None and delivery['processing_state'] == 'paused':
                # held by the outbox (e.g. the bot lost access) and now too old or expired: it is never reactivated or sent. It is stopped
                # (stale) and the window retired, so the next window of the source is no longer blocked behind a post that can never go out
                c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale',lease_token=NULL,lease_until=NULL WHERE id=? AND team_id=? AND state<>'sent'",
                          (delivery['id'], w['team_id']))
                c.execute("UPDATE artifacts SET invalidated_at=COALESCE(invalidated_at,?),invalidation_reason=COALESCE(invalidation_reason,'expired_while_held') "
                          "WHERE id=? AND team_id=?", (now, delivery['artifact_id'], w['team_id']))
                _abandon(c, w, 'EXPIRED' if now > utc(_dt(w['window_end']) + MAX_AGE) else 'DELIVERY_STOPPED')
                continue
            if w['state'] == 'ready' and (delivery is None or delivery['processing_state'] != 'stopped'):
                continue                                    # a live delivery belongs to the outbox
            if now > utc(_dt(w['window_end']) + MAX_AGE):
                _abandon(c, w, 'EXPIRED')
                continue
            phase = 'generate'
            if delivery is not None:
                if delivery['hold_reason'] != 'stale':
                    _abandon(c, w, 'DELIVERY_STOPPED')          # stopped for any other reason (e.g. cancelled): never resurrected
                    continue
                if (delivery['processing_state'] != 'stopped' or delivery['state'] not in ('queued', 'delivery_failed')
                        or _ambiguous(c, delivery['id'])):
                    _abandon(c, w, 'AMBIGUOUS_SEND')          # it may have reached Discord: fail closed, never a second key or message
                    continue
                phase = 'recover'
            token = uuid.uuid4().hex
            changed = c.execute("UPDATE scheduled_jobs SET state='running',attempts=attempts+1,lease_token=?,lease_until=? WHERE id=? AND attempts=? "
                                "AND state IN ('queued','running','retry_pending') AND (lease_until IS NULL OR lease_until<=?)",
                                (token, store.later(LEASE_SECONDS), w['id'], w['job_attempts'], now)).rowcount
            if changed != 1:
                continue
            c.execute("UPDATE daily_summary_windows SET state='processing' WHERE id=? AND state IN ('pending','retry_pending','ready','processing')", (w['id'],))
            job = dict(c.execute('SELECT * FROM scheduled_jobs WHERE id=?', (w['id'],)).fetchone())
            return {'phase': phase, 'job': job, 'window': dict(c.execute('SELECT * FROM daily_summary_windows WHERE id=?', (w['id'],)).fetchone()), 'token': token}
    return None


def _held(c, store, wid, token):
    row = c.execute("SELECT * FROM scheduled_jobs WHERE id=? AND kind='daily_summary'", (wid,)).fetchone()
    if (row is None or row['state'] != 'running' or not token or row['lease_token'] != token or not row['lease_until']
            or row['lease_until'] <= store.now()):
        raise StorageError('STALE_JOB')
    return row


def hold_in_transaction(c, store, wid, token):
    return _held(c, store, wid, token)


def release(store, wid, token, code):
    """The attempt failed (transient): back off on the SAME interval. -> the new job state, or None when the lease is no longer ours."""
    with store.connection(write=True) as c:
        try:
            job = _held(c, store, wid, token)
        except StorageError:
            return None
        code = safe_code(code)
        # a transient failure is retried for the whole freshness period (``claim`` abandons the window at MAX_AGE) with a bounded backoff
        delay = BACKOFF_SECONDS[min(max(job['attempts'], 1), len(BACKOFF_SECONDS)) - 1]
        c.execute("UPDATE scheduled_jobs SET state='retry_pending',last_error_code=?,lease_token=NULL,lease_until=? WHERE id=?",
                  (code, store.later(delay), wid))
        c.execute("UPDATE daily_summary_windows SET state=CASE WHEN delivery_id IS NULL THEN 'retry_pending' ELSE 'ready' END,last_error_code=? "
                  "WHERE id=? AND state='processing'", (code, wid))
        return 'retry_pending'


def fail(store, wid, token, code):
    """A PERMANENT failure (retrying cannot help): stop this window with a fixed code. -> 'stale' or None."""
    with store.connection(write=True) as c:
        try:
            _held(c, store, wid, token)
        except StorageError:
            return None
        window = dict(c.execute('SELECT * FROM daily_summary_windows WHERE id=?', (wid,)).fetchone())
        _abandon(c, window, safe_code(code))
        return 'stale'


def stop(store, wid, token, code):
    """The window no longer applies (team / source gone): finish without a result and without a message."""
    return fail(store, wid, token, code)


def finish_empty_in_transaction(c, store, wid, token):
    """A COMPLETE read of the frozen window now finds no eligible message (all deleted since the planner saw activity): that is the honest
    ``no_activity`` of a real read, with no post. A RECOVERED window (an unsent summary exists) invalidates that artifact and keeps its
    delivery stopped in the same transaction, so nothing stale can ever be sent; it fails closed if the delivery may have reached Discord."""
    _held(c, store, wid, token)
    window = c.execute('SELECT * FROM daily_summary_windows WHERE id=?', (wid,)).fetchone()
    if window['delivery_id']:
        delivery = _live_delivery(c, window)
        if delivery is None or delivery['state'] not in ('queued', 'delivery_failed') or _ambiguous(c, delivery['id']):
            raise StorageError('AMBIGUOUS_SEND')
        now = store.now()
        c.execute("UPDATE artifacts SET superseded_at=COALESCE(superseded_at,?),invalidated_at=COALESCE(invalidated_at,?),"
                  "invalidation_reason=COALESCE(invalidation_reason,'emptied') WHERE id=? AND team_id=?", (now, now, delivery['artifact_id'], window['team_id']))
        c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale',lease_token=NULL,lease_until=NULL WHERE id=? AND team_id=? AND state<>'sent'",
                  (delivery['id'], window['team_id']))
    c.execute("UPDATE daily_summary_windows SET state='no_activity',read_complete=1,last_error_code=NULL WHERE id=? AND state='processing'", (wid,))
    c.execute("UPDATE scheduled_jobs SET state='completed',lease_token=NULL,lease_until=NULL,last_error_code=NULL WHERE id=?", (wid,))


# ------------------------------------------------------------------------------------------------ the seal
def window_facts(window, floor):
    return {'id': window['id'], 'start': window['window_start'], 'end': window['window_end'], 'floor': floor,
            'settings_version': window['settings_version']}


def _extra(job, window, floor, manifest, revision):
    return {'source_id': job['source_id'], 'job_fields': JOB_FIELDS, 'job_digest': digest({k: job[k] for k in JOB_FIELDS}),
            'window': window_facts(window, floor), 'manifest': manifest, 'format': FORMAT, 'revision': revision}


def _finish_seal(c, store, wid, token, artifact_id, delivery_id):
    c.execute("UPDATE daily_summary_windows SET state='ready',read_complete=1,artifact_id=?,delivery_id=?,last_error_code=NULL WHERE id=? AND state='processing'",
              (artifact_id, delivery_id, wid))
    c.execute("UPDATE scheduled_jobs SET state='queued',lease_token=NULL,lease_until=NULL,last_error_code=NULL WHERE id=? AND lease_token=?", (wid, token))


def queue_in_transaction(store, c, scope, window, floor, content, snapshot, manifest):
    """First seal of a window: ONE artifact + ONE logical delivery (+ its signed proof), the window ``ready`` and the job released, all in
    the lease holder's transaction (the caller read the window and captured the evidence in THIS transaction)."""
    job = _held(c, store, window['id'], scope.job_lease_token)
    _validate_scope(c, store, scope, write=True)
    if set(scope.source_ids) | set(snapshot.source_ids) != {window['source_id']}:
        raise StorageError('INVALID_EVIDENCE')
    source = c.execute('SELECT channel_id FROM sources WHERE id=? AND team_id=? AND availability=?', (window['source_id'], window['team_id'], 'present')).fetchone()
    if source is None:
        raise StorageError('INVALID_EVIDENCE')
    queued = store._queue_workflow(c, scope=scope, snapshot=snapshot, key=window_id_key(window['id']), kind='service', content=content,
                                   destination=('channel', source[0]), sources=[window['source_id']], extra=_extra(job, window, floor, manifest, 1),
                                   ttl_seconds=TTL_SECONDS)
    _finish_seal(c, store, window['id'], scope.job_lease_token, queued['artifact_id'], queued['delivery_id'])
    return queued


def reseal_in_transaction(store, c, scope, window, floor, content, snapshot, manifest):
    """Recovery of an UNSENT, invalid summary on its SAME delivery row (same id, provider nonce and dedupe key): a fresh artifact, the proof
    re-signed, the old artifact superseded. Only if no attempt could have reached Discord; otherwise ``AMBIGUOUS_SEND`` (fail closed)."""
    from .workflow_delivery import _binding, delivery_authority
    job = _held(c, store, window['id'], scope.job_lease_token)
    _validate_scope(c, store, scope, write=True)
    team, now = window['team_id'], store.now()
    delivery = _live_delivery(c, window)
    if delivery is None or delivery['state'] == 'sent':
        raise StorageError('STALE_JOB')
    if delivery['hold_reason'] != 'stale':
        raise StorageError('STALE_JOB')
    if (delivery['processing_state'] != 'stopped' or delivery['state'] not in ('queued', 'delivery_failed')
            or (delivery['lease_until'] and delivery['lease_until'] > now) or _ambiguous(c, delivery['id'])):
        raise StorageError('AMBIGUOUS_SEND')
    if set(scope.source_ids) | set(snapshot.source_ids) != {window['source_id']}:
        raise StorageError('INVALID_EVIDENCE')
    source = c.execute('SELECT channel_id FROM sources WHERE id=? AND team_id=? AND availability=?', (window['source_id'], team, 'present')).fetchone()
    if source is None:
        raise StorageError('INVALID_EVIDENCE')
    proof_id = identity(delivery['id'], 'authority')
    proof = c.execute('SELECT * FROM operation_requests WHERE id=? AND team_id=?', (proof_id, team)).fetchone()
    old = json.loads(proof['result_json']) if proof else {}
    revision = int(old.get('revision', 1)) + 1
    rid = identity(team, 'workflow-artifact', window_id_key(window['id']), 'rev', revision)
    store.resource(c, rid, team, 'artifact', visibility='source_readers', sources=[window['source_id']], provenance=snapshot)
    store.insert(c, 'artifacts', id=rid, team_id=team, purpose='summary', content=content, content_digest=digest(content), destination_kind='channel',
                 destination_id=source[0], expires_at=store.later(TTL_SECONDS))
    c.execute("UPDATE artifacts SET superseded_at=COALESCE(superseded_at,?),invalidated_at=COALESCE(invalidated_at,?),"
              "invalidation_reason=COALESCE(invalidation_reason,'recovered') WHERE id=? AND team_id=?", (now, now, delivery['artifact_id'], team))
    c.execute("UPDATE deliveries SET artifact_id=?,processing_state='active',hold_reason=NULL,available_at=?,lease_token=NULL,lease_until=NULL,last_error=NULL "
              "WHERE id=? AND team_id=?", (rid, now, delivery['id'], team))
    fixed = {'kind': 'service', **_extra(job, window, floor, manifest, revision)}
    renewed = c.execute('SELECT * FROM deliveries WHERE id=?', (delivery['id'],)).fetchone()
    request = digest({'binding': _binding(store, c, renewed), 'authority': fixed})
    if proof:
        c.execute('UPDATE operation_requests SET request_digest=?,result_json=?,result_resource_id=?,completed_at=? WHERE id=? AND team_id=?',
                  (request, canonical(fixed), rid, now, proof_id, team))
    else:
        raise StorageError('INVALID_EVIDENCE')
    c.execute("UPDATE daily_summary_windows SET artifact_id=? WHERE id=? AND state='processing'", (rid, window['id']))
    delivery_authority(store, c, renewed)
    _finish_seal(c, store, window['id'], scope.job_lease_token, rid, delivery['id'])
    return {'artifact_id': rid, 'delivery_id': delivery['id']}


def capture_evidence(c, store, team, guild_id, channel_id, source_id, rows, cited):
    """Inside the seal transaction: ``source_refs`` for the cited messages of the (already verified) frozen window, built exactly like the
    trusted capture path (same digest, so ``validate_current_ref`` re-proves each one later). -> (ProjectSnapshot, [evidence ids])."""
    by_id = {r['message_id']: r for r in rows}
    ids, version = [], None
    for mid in sorted(set(cited)):
        row = by_id[mid]
        current = _read(c, guild_id, channel_id, message_id=int(mid))
        version = current.history_version
        if len(current.messages) != 1 or _message_digest(source_id, current.messages[0]) != row['digest']:
            raise StorageError('HISTORY_CHANGED')
        message = current.messages[0]
        excerpt = message['content'][:2000]
        if not excerpt.strip():
            raise StorageError('INVALID_EVIDENCE')
        eid = identity(team, 'message-evidence', source_id, mid, row['digest'], 0, 2000)
        c.execute('INSERT OR IGNORE INTO source_refs(id,team_id,source_id,message_id,author_id,captured_at,content_digest,evidence_excerpt,edited_at_capture) '
                  'VALUES (?,?,?,?,?,?,?,?,?)', (eid, team, source_id, mid, str(message['user_id']), store.now(), row['digest'], excerpt, message['edited_at']))
        ids.append(eid)
    if version is None:
        version = c.execute('SELECT history_version FROM sources WHERE id=? AND team_id=?', (source_id, team)).fetchone()[0]
    return ProjectSnapshot(team, ((source_id, version),), tuple(ids), tuple(ids)), ids


def service_scope(store, wid, token):
    return scheduler_scope(store, job_id=wid, lease_token=token)


# ------------------------------------------------------------------------------------------------ delivery authority + ACK
def verify_window(store, c, delivery, a, fixed, source, job):
    """``delivery_authority`` for a P31 daily proof (called from the ``service`` branch, only when the proof carries ``window``). Re-derives
    every fact: window / job / anchor binding, the exact per-window manifest (an edit or delete of ANY window message fails it), the cited
    evidence and the artifact's shape. Raises ``StorageError`` (the outbox then stops the delivery)."""
    team, win = a['team_id'], fixed.get('window')
    if (set(fixed) != {'kind', 'source_id', 'job_fields', 'job_digest', 'window', 'manifest', 'format', 'revision'} or fixed['format'] not in LEGACY_FORMATS
            or not isinstance(win, dict) or set(win) != {'id', 'start', 'end', 'floor', 'settings_version'} or job is None or job['id'] != win['id']
            or a['purpose'] != 'summary' or a['meeting_id'] or a['task_id'] or a['pending_action_id'] or a['confirmation_event_id']):
        raise StorageError('INVALID_EVIDENCE')
    window = c.execute('SELECT * FROM daily_summary_windows WHERE id=? AND team_id=?', (win['id'], team)).fetchone()
    anchor = c.execute('SELECT floor_at FROM daily_summary_anchors WHERE team_id=?', (team,)).fetchone()
    if (window is None or anchor is None or window['source_id'] != source['id'] or window['window_start'] != win['start']
            or window['window_end'] != win['end'] or window['settings_version'] != win['settings_version'] or utc(anchor[0]) != win['floor']
            or window['state'] not in ('processing', 'ready') or window['delivery_id'] not in (None, delivery['id'])
            or job['settings_version'] != win['settings_version']):
        raise StorageError('STALE_JOB')
    guild = c.execute('SELECT guild_id FROM teams WHERE id=?', (team,)).fetchone()[0]
    try:
        rows = read_window(c, int(guild), source['channel_id'], source['id'], win['floor'], win['start'], win['end'])
    except StorageError:
        raise
    except Exception as exc:
        raise StorageError('STALE_JOB') from exc
    if not manifest_matches(c, fixed, rows, team, int(guild), source['channel_id'], source['id']):
        raise StorageError('HISTORY_CHANGED')
    for ref in c.execute('SELECT r.id,r.author_id FROM resource_evidence e JOIN source_refs r ON r.id=e.source_ref_id AND r.team_id=e.team_id '
                         'WHERE e.resource_id=? AND e.team_id=?', (a['id'], team)).fetchall():
        validate_current_ref(c, team, ref['id'], ref['author_id'])


def manifest_matches(c, fixed, rows, team, guild_id, channel_id, source_id):
    """The sealed manifest against NOW. A format-1 proof (sealed before the facts existed) carries the message manifest only and is judged by
    it alone; a format-2 proof also carries the digest of the window's public facts (replied flags, event-time task facts), re-read on the
    same connection: a later change of ANY of them (an answer deleted, a task edited out of the public record, a new reply) stops the unsent
    post, which is then re-sealed with fresh facts."""
    sealed = fixed['manifest']
    if fixed['format'] == 1:
        return sealed == manifest_of(rows)
    return sealed == manifest_of(rows, read_facts(c, team, guild_id, channel_id, source_id, rows))


def mark_published(c, delivery_id, team):
    """Called inside ``finish_delivery`` when Discord ACKed: the window is published (and never regenerated)."""
    c.execute("UPDATE daily_summary_windows SET state='published' WHERE delivery_id=? AND team_id=? AND state IN ('ready','processing')", (delivery_id, team))


def eligible(c, row, job):
    """Outbox gate for a delivery whose job is a daily summary: the job must be live and the window must still own this delivery. The
    settings version of an EARLIER interval is deliberately not compared with the current one (the window pins it), and
    ``delivery_windows`` are not consulted."""
    if job['state'] not in ('queued', 'running', 'retry_pending'):
        return False
    window = c.execute('SELECT state,delivery_id FROM daily_summary_windows WHERE id=? AND team_id=?', (job['id'], row['team_id'])).fetchone()
    return window is not None and window['delivery_id'] == row['id'] and window['state'] in ('ready', 'processing')
