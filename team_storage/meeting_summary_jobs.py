"""P28 TOOL03: the durable job ledger behind the post-meeting summary (storage side; no model, no Discord, no wording).

* ``enqueue`` is the hook of the LIVE end path (``meetings.summarizing``): it runs inside the transaction that ends a NEW meeting,
  inside a SAVEPOINT (a job-table fault can never block ending a meeting; the reply then says nothing was queued). Nothing ever
  scans older meetings, so a restart / launch / migration can not flood history.
* ``claim`` leases ONE due job (queued / backed-off / expired lease). An attempt is counted when it is claimed, so a crashed
  worker burns an attempt; after ``MAX_ATTEMPTS`` an expired job is finished as ``failed`` (``LEASE_EXPIRED``) - never claimed again.
* ``release`` / ``stop`` / ``finish_in_transaction`` are token-checked: only the current lease holder can change a running job, and
  a finished job is immutable (migration 006 trigger). THIS LEDGER IS THE ONLY AUTHORITY on a summary's progress: the ``meetings``
  row is never touched after the end (its state stays ``ended`` and its version is pinned by the analysis snapshot; schema.sql's
  ``meetings_version_bump`` trigger would also refuse any state change without a version bump).
* Private leader notices (an owner-access pause, a final failure) are DM artifacts (purpose ``leader_report``, NO ``meeting_id``:
  the one-summary-per-meeting unique index belongs to the public post) for the CURRENT leader of the job's epoch only, carrying the
  source so the outbox checks the leader's live audience. The proof ties them to the job and the meeting and pins the source's
  ``history_version`` (an edit or delete anywhere in the source stops an unsent notice). ``verify_notice`` re-derives every fact at
  claim / content / begin; the text is a pure function of verified ids (no meeting text, no model text, no free-form code).
"""
import json
import uuid

from .authority import current_leader, leader_epoch
from .common import StorageError, canonical, digest, identity
from .safe_text import safe_title

MAX_ATTEMPTS = 3
LEASE_SECONDS = 900                 # > the whole worker budget (meeting_ai.meeting_summary.RUN_BUDGET); no heartbeat needed
BACKOFF_SECONDS = (60, 300)         # delay before attempt 2 and attempt 3
LIVE = ('queued', 'retry_pending')
TERMINAL = ('completed', 'failed', 'stopped')
NOTICE_KIND = 'meeting_notice'
NOTICE_FORMAT = 1
NOTICES = ('risk', 'failure')
_FIELDS = {'kind', 'notice', 'job_id', 'meeting_id', 'leader', 'leader_epoch', 'tasks', 'code', 'text_format', 'source_version'}


def job_id(team, meeting_id):
    return identity(team, 'meeting-summary', meeting_id)


def safe_code(code):
    """A stored / shown failure code is a fixed-shape identifier (UPPER_SNAKE ASCII, <= 40): anything else (an exception class name,
    provider or user text that slipped into an error) becomes the neutral ``ERROR``. A shape check of an identifier, not wording."""
    text = str(code or '')
    return text if 3 <= len(text) <= 40 and text.isascii() and text.replace('_', '').isalnum() and text == text.upper() and text[0].isalpha() else 'ERROR'


def enqueue(store, c, scope, meeting):
    """Hook for ``meetings.summarizing``: queue the job of the meeting this transaction has just ended. -> True when queued."""
    c.execute('SAVEPOINT meeting_summary_enqueue')
    try:
        epoch = leader_epoch(c, scope.team_id)
        if (scope.actor_kind != 'user' or not isinstance(epoch, int) or epoch < 1 or not meeting['ended_at']
                or current_leader(c, scope.team_id) != str(scope.actor_id)):
            raise StorageError('INVALID_ARGUMENT')
        now = store.now()
        store.insert(c, 'meeting_summary_jobs', id=job_id(scope.team_id, meeting['id']), team_id=scope.team_id,
                     meeting_id=meeting['id'], source_id=meeting['source_id'], leader_user_id=str(scope.actor_id),
                     leader_epoch=epoch, state='queued', attempts=0, available_at=now, created_at=now, updated_at=now)
    except Exception:
        c.execute('ROLLBACK TO SAVEPOINT meeting_summary_enqueue')
        c.execute('RELEASE SAVEPOINT meeting_summary_enqueue')
        return False
    c.execute('RELEASE SAVEPOINT meeting_summary_enqueue')
    return True


def has_due(store):
    """Cheap read-only probe (an idle tick must cost one indexed query)."""
    with store.connection() as c:
        now = store.now()
        return c.execute("SELECT 1 FROM meeting_summary_jobs WHERE (state IN ('queued','retry_pending') AND available_at<=?) "
                         "OR (state='running' AND lease_until<=?) LIMIT 1", (now, now)).fetchone() is not None


def claim(store):
    """-> None | {'phase': 'run'|'exhausted', 'job': dict}. 'exhausted': the lease of the LAST attempt expired; the job is now failed."""
    with store.connection(write=True) as c:
        now = store.now()
        row = c.execute("SELECT * FROM meeting_summary_jobs WHERE (state IN ('queued','retry_pending') AND available_at<=?) "
                        "OR (state='running' AND lease_until<=?) ORDER BY available_at,id LIMIT 1", (now, now)).fetchone()
        if row is None:
            return None
        if row['attempts'] >= MAX_ATTEMPTS:
            c.execute("UPDATE meeting_summary_jobs SET state='failed',last_error_code='LEASE_EXPIRED',lease_token=NULL,lease_until=NULL,"
                      "updated_at=? WHERE id=? AND state=? AND attempts=?", (now, row['id'], row['state'], row['attempts']))
            return {'phase': 'exhausted', 'job': dict(c.execute('SELECT * FROM meeting_summary_jobs WHERE id=?', (row['id'],)).fetchone())}
        token = uuid.uuid4().hex
        changed = c.execute("UPDATE meeting_summary_jobs SET state='running',attempts=attempts+1,lease_token=?,lease_until=?,updated_at=? "
                            "WHERE id=? AND state=? AND attempts=?",
                            (token, store.later(LEASE_SECONDS), now, row['id'], row['state'], row['attempts'])).rowcount
        if changed != 1:
            return None
        return {'phase': 'run', 'job': dict(c.execute('SELECT * FROM meeting_summary_jobs WHERE id=?', (row['id'],)).fetchone())}


def _held(c, store, jid, token):
    row = c.execute('SELECT * FROM meeting_summary_jobs WHERE id=?', (jid,)).fetchone()
    if (row is None or row['state'] != 'running' or not token or row['lease_token'] != token or not row['lease_until']
            or row['lease_until'] <= store.now()):
        raise StorageError('STALE_JOB')
    return row


def hold_in_transaction(c, store, jid, token):
    """The caller's commit transaction proves it still holds the lease (state, token, not expired)."""
    return _held(c, store, jid, token)


def release(store, jid, token, code):
    """The attempt failed: back off (-> 'retry_pending') or, after the last attempt, finish as 'failed'. -> the new state, or None
    when the lease is no longer ours (somebody else owns the job now)."""
    with store.connection(write=True) as c:
        try:
            row = _held(c, store, jid, token)
        except StorageError:
            return None
        now = store.now()
        if row['attempts'] >= MAX_ATTEMPTS:
            state, available = 'failed', row['available_at']
        else:
            state, available = 'retry_pending', store.later(BACKOFF_SECONDS[min(row['attempts'], len(BACKOFF_SECONDS)) - 1])
        c.execute('UPDATE meeting_summary_jobs SET state=?,available_at=?,last_error_code=?,lease_token=NULL,lease_until=NULL,updated_at=? '
                  'WHERE id=?', (state, available, safe_code(code), now, jid))
        return state


def fail(store, jid, token, code):
    """A PERMANENT failure (retrying can not help, e.g. the candidate is gone or the meeting is too long): finish as 'failed' now."""
    with store.connection(write=True) as c:
        try:
            row = _held(c, store, jid, token)
        except StorageError:
            return None
        c.execute("UPDATE meeting_summary_jobs SET state='failed',last_error_code=?,lease_token=NULL,lease_until=NULL,updated_at=? WHERE id=?",
                  (safe_code(code), store.now(), jid))
        return 'failed'


def stop(store, jid, token, code):
    """Finish WITHOUT a result and without a notice (e.g. the leader changed: nothing may be said on that authority)."""
    with store.connection(write=True) as c:
        try:
            row = _held(c, store, jid, token)
        except StorageError:
            return None
        c.execute("UPDATE meeting_summary_jobs SET state='stopped',last_error_code=?,lease_token=NULL,lease_until=NULL,updated_at=? WHERE id=?",
                  (safe_code(code), store.now(), jid))
        return 'stopped'


def finish_in_transaction(c, store, jid, token, result, delivery_id):
    """Inside the commit transaction: the job completes together with every write its receipt describes."""
    _held(c, store, jid, token)
    c.execute("UPDATE meeting_summary_jobs SET state='completed',result_json=?,delivery_id=?,last_error_code=NULL,lease_token=NULL,"
              "lease_until=NULL,updated_at=? WHERE id=?", (canonical(result), delivery_id, store.now(), jid))


def get(store, jid):
    with store.connection() as c:
        row = c.execute('SELECT * FROM meeting_summary_jobs WHERE id=?', (jid,)).fetchone()
        return dict(row) if row else None


# ------------------------------------------------------------------------------------------------ private leader notices

def render_notice(notice, *, tasks=(), code=None):
    """Pure function of verified facts. ``tasks``: [(title, owner_user_id)] of the paused tasks."""
    if notice == 'risk':
        lines = ['⚠️ **會議整理：有任務暫停中**（這則只傳給你）', '']
        for title, owner in tasks:
            lines.append('・「%s」的主責 <@%s> 目前無法確認有這個來源的存取權，任務已暫停轉達與提醒。' % (safe_title(title, 80, ellipsis=True), owner))
        lines.extend(['', '請調整指派，或先處理主責的來源權限；在你決定前不會提醒或轉達。'])
        return '\n'.join(lines)
    if notice == 'failure':
        return ('⚠️ **會議整理未完成**（這則只傳給你）\n\n這場會議的摘要沒有完成（代碼：%s），所以沒有建立任何任務或提案，也沒有發布摘要。'
                '需要時請在原頻道直接說明要建立的工作。' % safe_code(code))
    raise StorageError('INVALID_ARGUMENT')


def _paused_tasks(c, team, ids, source):
    out = []
    for tid in ids:
        t = c.execute('SELECT id,title,owner_user_id,activation_state FROM tasks WHERE id=? AND team_id=?', (tid, team)).fetchone()
        if (t is None or t['activation_state'] != 'awaiting_leader_decision'
                or [r[0] for r in c.execute('SELECT source_id FROM resource_sources WHERE resource_id=? AND team_id=?', (tid, team))] != [source]):
            raise StorageError('STALE_JOB')
        out.append((t['title'], t['owner_user_id']))
    return out


def queue_notice(store, c, job, notice, *, tasks=(), code=None):
    """Inside the caller's write transaction: queue ONE private DM for the job's leader (deduped per job and notice kind). The
    leader must still be the current leader of the job's epoch. -> {'artifact_id','delivery_id'} (an existing one on replay)."""
    from .workflow_delivery import _binding, delivery_authority
    if notice not in NOTICES:
        raise StorageError('INVALID_ARGUMENT')
    team, leader = job['team_id'], job['leader_user_id']
    if current_leader(c, team) != leader or leader_epoch(c, team) != job['leader_epoch']:
        raise StorageError('ROLE_REQUIRED')
    key = 'meeting-notice:%s:%s' % (job['id'], notice)
    rid = identity(team, 'workflow-artifact', key)
    did = identity(rid, 'delivery')
    if c.execute('SELECT 1 FROM deliveries WHERE id=?', (did,)).fetchone():
        return {'artifact_id': rid, 'delivery_id': did}
    task_ids = sorted({str(t) for t in tasks})
    paused = _paused_tasks(c, team, task_ids, job['source_id']) if notice == 'risk' else []
    if notice == 'risk' and not paused:
        raise StorageError('INVALID_ARGUMENT')
    code = safe_code(code) if code else None
    text = render_notice(notice, tasks=paused, code=code)
    now = store.now()
    version = c.execute("SELECT history_version FROM sources WHERE id=? AND team_id=? AND availability='present'",
                        (job['source_id'], team)).fetchone()
    if version is None:
        raise StorageError('INVALID_EVIDENCE')
    store.resource(c, rid, team, 'artifact', visibility='owner_only', owner=leader, sources=[job['source_id']])
    # purpose 'leader_report' (a transfer of leadership retires an unsent one, ``authority._retire_authority``); NO meeting_id: the
    # unique index ``one_meeting_summary`` belongs to the public post. The proof below ties the notice to the job and the meeting.
    store.insert(c, 'artifacts', id=rid, team_id=team, purpose='leader_report', content=text, content_digest=digest(text),
                 destination_kind='dm', destination_id=leader, expires_at=store.later(86400))
    store.insert(c, 'deliveries', id=did, team_id=team, artifact_id=rid, state='queued', available_at=now,
                 provider_nonce=identity(did, 'nonce').replace('-', '')[:24], dedupe_key='workflow:' + key, created_at=now,
                 transport_kind='dm', requester_user_id=leader)
    fixed = {'kind': NOTICE_KIND, 'notice': notice, 'job_id': job['id'], 'meeting_id': job['meeting_id'], 'leader': leader,
             'leader_epoch': job['leader_epoch'], 'tasks': task_ids, 'code': code, 'text_format': NOTICE_FORMAT,
             'source_version': version['history_version']}
    delivery = c.execute('SELECT * FROM deliveries WHERE id=?', (did,)).fetchone()
    store.insert(c, 'operation_requests', id=identity(did, 'authority'), team_id=team, idempotency_key='workflow-delivery:' + did,
                 tool_name='workflow_delivery_v1', actor_kind='user', actor_id=leader,
                 request_digest=digest({'binding': _binding(store, c, delivery), 'authority': fixed}), state='completed',
                 result_json=canonical(fixed), result_resource_id=rid, created_at=now, completed_at=now)
    delivery_authority(store, c, delivery)
    return {'artifact_id': rid, 'delivery_id': did}


def verify_notice(store, c, delivery, a, fixed, sources):
    """``delivery_authority`` for proof kind ``meeting_notice`` -> 'project' (a source-bearing, owner-only DM to the leader of the
    job's epoch). Raises StorageError unless every fact still holds."""
    team = a['team_id']
    if (set(fixed) != _FIELDS or fixed['kind'] != NOTICE_KIND or fixed['notice'] not in NOTICES or fixed['text_format'] != NOTICE_FORMAT
            or type(fixed['leader_epoch']) is not int or type(fixed['source_version']) is not int or not isinstance(fixed['tasks'], list)
            or any(not isinstance(t, str) for t in fixed['tasks']) or fixed['tasks'] != sorted(set(fixed['tasks']))
            or (fixed['code'] is not None and fixed['code'] != safe_code(fixed['code']))):
        raise StorageError('INVALID_EVIDENCE')
    job = c.execute('SELECT * FROM meeting_summary_jobs WHERE id=? AND team_id=?', (fixed['job_id'], team)).fetchone()
    key = 'meeting-notice:%s:%s' % (fixed['job_id'], fixed['notice'])
    leader = str(fixed['leader'])
    if (job is None or job['meeting_id'] != fixed['meeting_id'] or job['leader_user_id'] != leader
            or job['leader_epoch'] != fixed['leader_epoch']
            or a['purpose'] != 'leader_report' or a['destination_kind'] != 'dm' or a['destination_id'] != leader
            or a['meeting_id'] or a['task_id'] or a['pending_action_id'] or a['confirmation_event_id']
            or sorted(sources) != [job['source_id']] or delivery['transport_kind'] != 'dm' or str(delivery['requester_user_id']) != leader
            or delivery['dedupe_key'] != 'workflow:' + key or delivery['job_id'] or delivery['inquiry_id']):
        raise StorageError('INVALID_EVIDENCE')
    r = c.execute('SELECT visibility,private_owner_user_id FROM resources WHERE id=? AND team_id=?', (a['id'], team)).fetchone()
    if not r or r['visibility'] != 'owner_only' or r['private_owner_user_id'] != leader:
        raise StorageError('INVALID_EVIDENCE')
    if current_leader(c, team) != leader or leader_epoch(c, team) != fixed['leader_epoch']:
        raise StorageError('STALE_JOB')                       # a handover: the new leader is never told on the old leader's authority
    version = c.execute("SELECT history_version FROM sources WHERE id=? AND team_id=? AND availability='present'",
                        (job['source_id'], team)).fetchone()
    if version is None or version['history_version'] != fixed['source_version']:
        raise StorageError('STALE_JOB')                       # any edit / delete in the source since the notice was queued
    paused = _paused_tasks(c, team, fixed['tasks'], job['source_id']) if fixed['notice'] == 'risk' else []
    if fixed['notice'] == 'risk' and not paused:
        raise StorageError('INVALID_EVIDENCE')
    if a['content'] != render_notice(fixed['notice'], tasks=paused, code=fixed['code']):
        raise StorageError('INVALID_EVIDENCE')
    return 'project'


def result_view(job):
    """The sealed result of a completed job as a dict (None otherwise)."""
    if job and job.get('result_json'):
        return json.loads(job['result_json'])
    return None
