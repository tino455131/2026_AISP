"""P21: the progress-inquiry cycle of ONE task (an ``inquiries`` row) tied to its combined reminder deliveries.

Nothing here reads language. The backend decides only from structure: task rows and versions, the job's owner/versions, delivery
receipts (``provider_message_id`` of a message this bot really sent), roles and membership. Which message a member means is the
model's structured choice (the ``acknowledge_inquiry`` / ``task_progress_report`` tools); this module only verifies exact ids.

* One open inquiry per task (``one_active_inquiry``). ``ensure_open_inquiry`` is the ONE reusable transaction helper the P23 reminder
  handler calls (inside the dispatch transaction) before it inserts the delivery. Every offset of one occurrence reuses the same
  open row, so the first ``sent_at`` (= the start of ``no_response``), ``reply_received_at`` and ``followup_count`` survive; a NEW
  cycle (no open row: the earlier one was closed by confirmed progress / completion / an owner or due change) gets a fresh row.
* The delivery binding is structural: ``deliveries.job_id`` -> the job's task/owner/task_version/settings_version/offsets and
  ``deliveries.inquiry_id`` -> this inquiry. ``reminder_reply`` re-verifies that chain for a Discord Reply.
* ``no_response`` clock: ``inquiries.sent_at`` while ``state='awaiting_reply'``. Only a delivery this bot sent (a provider message
  id), as a DM task_notice, to the inquiry's OWNER sets it (``note_inquiry_sent``, first time only: never reset).
* P24: a follow-up DM (``followups.py``) is a further ``task_notice`` of the SAME inquiry: ``sent_at`` never moves, and ``followup_count``
  is written only by ``followups.note_followup_acked`` (the real receipt, once).
* A recorded reply (``record_reply``) moves ``awaiting_reply`` -> ``reply_received`` (stops no_response). It is NOT progress: no
  ``progress_updates`` row, no task change; only a human-confirmed progress update closes the cycle (``tasks.py``).
"""
import sqlite3
import uuid

from .common import StorageError, identity
from .membership import require_member
from .scheduler import KIND, plannable_reason

DONE = ('completed', 'cancelled')


def ensure_open_inquiry(c, job, *, task=None, settings=None):
    """Select-or-create the open inquiry for the job's task+owner INSIDE the caller's write transaction.

    -> {'inquiry': row dict, 'created': bool, 'binding': {...}}. The binding is what the delivery row (``job_id`` + ``inquiry_id``)
    stands for; P23 inserts its delivery with ``inquiry_id=result['inquiry']['id']``. ``task``/``settings`` (the dispatcher's
    ``Fire``) are optional extra facts; they are only compared with the live rows, never trusted over them.
    Raises ``STALE_JOB`` when the job no longer matches reality (the scheduler marks the job stale), ``INVALID_ARGUMENT`` for a
    job that is not a planned reminder."""
    job = dict(job)
    if job.get('kind') != KIND or not job.get('task_id') or not job.get('owner_user_id') or job.get('task_version') is None:
        raise StorageError('INVALID_ARGUMENT')
    team, tid, owner = job['team_id'], job['task_id'], str(job['owner_user_id'])
    row = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (tid, team)).fetchone()
    if (row is None or row['version'] != job['task_version'] or str(row['owner_user_id']) != owner
            or (task is not None and (task['id'] != tid or task['version'] != row['version']))
            or (settings is not None and settings['version'] != job['settings_version'])
            or plannable_reason(c, row) is not None):
        raise StorageError('STALE_JOB')
    created = False
    current = c.execute("SELECT * FROM inquiries WHERE team_id=? AND task_id=? AND state<>'closed'", (team, tid)).fetchone()
    if current is not None and current['owner_id'] != owner:
        c.execute("UPDATE inquiries SET state='closed',version=version+1 WHERE id=?", (current['id'],))   # another owner's cycle ends
        current = None
    if current is None:
        try:
            c.execute('INSERT INTO inquiries(id,team_id,task_id,owner_id,task_version,state) VALUES (?,?,?,?,?,?)',
                      (uuid.uuid4().hex, team, tid, owner, row['version'], 'awaiting_reply'))
            created = True
        except sqlite3.IntegrityError:        # a concurrent writer won the one-open-inquiry index: reuse its row
            pass
        current = c.execute("SELECT * FROM inquiries WHERE team_id=? AND task_id=? AND state<>'closed'", (team, tid)).fetchone()
        if current is None or current['owner_id'] != owner:
            raise StorageError('STALE_JOB')
    elif current['task_version'] != row['version']:
        c.execute('UPDATE inquiries SET task_version=?,version=version+1 WHERE id=?', (row['version'], current['id']))
        current = c.execute('SELECT * FROM inquiries WHERE id=?', (current['id'],)).fetchone()
    binding = {'inquiry_id': current['id'], 'job_id': job['id'], 'task_id': tid, 'owner_id': owner, 'task_version': row['version'],
               'settings_version': job['settings_version'], 'offsets_json': job['offsets_json']}
    return {'inquiry': dict(current), 'created': created, 'binding': binding}


def note_inquiry_sent(c, delivery, now):
    """Called by ``finish_delivery`` for a delivery that Discord accepted (the bot's own provider message id). Starts the
    no_response clock once, only for a DM task_notice addressed to the inquiry's owner. -> True when the clock was started."""
    inquiry = c.execute('SELECT * FROM inquiries WHERE id=? AND team_id=?', (delivery['inquiry_id'], delivery['team_id'])).fetchone()
    artifact = c.execute('SELECT purpose,destination_kind,destination_id FROM artifacts WHERE id=? AND team_id=?',
                         (delivery['artifact_id'], delivery['team_id'])).fetchone()
    if (inquiry is None or artifact is None or inquiry['state'] == 'closed' or delivery['transport_kind'] != 'dm'
            or artifact['purpose'] != 'task_notice' or artifact['destination_kind'] != 'dm'
            or str(artifact['destination_id']) != str(inquiry['owner_id'])):
        return False
    return bool(c.execute('UPDATE inquiries SET sent_at=?,version=version+1 WHERE id=? AND sent_at IS NULL', (now, inquiry['id'])).rowcount)


def reminder_reply(store, request):
    """A Discord Reply to a reminder this bot sent to this member -> {'inquiry_id','task_id','delivery_id'} or None.

    ``inquiry_reply_message_id`` is an unverified candidate sent by the Node DM layer for a Reply to any non-settings message of this
    bot; it is NEVER a settings reply. Depends only on facts that never change after the send (the exact provider message id of a
    sent DM task_notice, its job and inquiry chain, the recipient), not on whether the inquiry is still open: the tools decide later
    whether it is still current. Anything else (unknown id, another member's, a preview, an ordinary answer) -> None."""
    reply = request.get('inquiry_reply_message_id')
    if not reply:
        return None
    team, actor = identity('guild', request['guild_id']), str(request['member_id'])
    with store.connection() as c:
        rows = c.execute(
            "SELECT d.id AS delivery_id,d.inquiry_id,i.task_id FROM deliveries d "
            "JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id "
            "JOIN inquiries i ON i.id=d.inquiry_id AND i.team_id=d.team_id "
            "JOIN scheduled_jobs j ON j.id=d.job_id AND j.team_id=d.team_id "
            "WHERE d.team_id=? AND d.provider_message_id=? AND d.state='sent' AND d.transport_kind='dm' "
            "AND a.purpose='task_notice' AND a.destination_kind='dm' AND a.destination_id=? "
            "AND i.owner_id=? AND j.task_id=i.task_id AND j.owner_user_id=i.owner_id "
            "AND (j.kind='reminder' OR (j.kind='followup' AND j.inquiry_id=i.id))",   # P24: a Reply to a follow-up DM binds to the SAME inquiry
            (team, str(reply), actor, actor)).fetchall()
    return dict(rows[0]) if len(rows) == 1 else None


MAX_CANDIDATES = 6


def open_candidates(store, scope, *, inquiry_id=None, limit=MAX_CANDIDATES):
    """Metadata only (no Discord): this actor's open, delivered inquiries on tasks they still own, open and current. The caller
    live-checks the sources of each row before anything is said or recorded. ``inquiry_id`` (a verified Reply binding) filters in
    SQL BEFORE the limit. Returns at most ``limit + 1`` rows: more than ``limit`` means "overflow" and the caller must fail closed."""
    with store.connection() as c:
        require_member(c, scope.team_id, scope.actor_id)
        rows = c.execute(
            "SELECT i.id AS inquiry_id,i.state,i.task_id,t.version AS task_version,t.status "
            "FROM inquiries i JOIN tasks t ON t.id=i.task_id AND t.team_id=i.team_id "
            "WHERE i.team_id=? AND i.owner_id=? AND i.state<>'closed' AND i.sent_at IS NOT NULL AND t.owner_user_id=? "
            "AND t.activation_state='active' AND t.status NOT IN ('completed','cancelled') AND i.task_version=t.version "
            + ("AND i.id=? " if inquiry_id is not None else "") + "ORDER BY i.sent_at,i.id LIMIT ?",
            (scope.team_id, scope.actor_id, scope.actor_id, *((inquiry_id,) if inquiry_id is not None else ()), limit + 1)).fetchall()
        return [{**dict(r), 'sources': tuple(store.source_ids(c, r['task_id'], scope.team_id))} for r in rows]


def record_reply(store, scope, *, inquiry_id=None, task_id=None, expected_task_version=None, optional=False):
    """Record that the OWNER answered this inquiry (stops no_response). Exactly one of ``inquiry_id`` / ``task_id``. Idempotent;
    first reply time and event key are kept. -> {'inquiry_id','task_id','first'} or None (only when ``optional`` and nothing applies).
    Raises ROLE_REQUIRED (not the live owner) / VERSION_CONFLICT (closed, stale or the task moved)."""
    if (inquiry_id is None) == (task_id is None):
        raise StorageError('INVALID_ARGUMENT')
    with store.connection(write=True) as c:
        require_member(c, scope.team_id, scope.actor_id)
        where, key = ('i.id=?', inquiry_id) if inquiry_id is not None else ("i.task_id=? AND i.state<>'closed'", task_id)
        row = c.execute('SELECT i.*,t.owner_user_id AS task_owner,t.status AS task_status,t.activation_state,t.version AS current_version '
                        'FROM inquiries i JOIN tasks t ON t.id=i.task_id AND t.team_id=i.team_id WHERE ' + where + ' AND i.team_id=?',
                        (key, scope.team_id)).fetchone()
        if row is None or not row['sent_at']:
            if optional:
                return None
            raise StorageError('VERSION_CONFLICT')
        if row['owner_id'] != scope.actor_id or str(row['task_owner']) != scope.actor_id:
            raise StorageError('ROLE_REQUIRED')
        if (row['state'] == 'closed' or row['task_status'] in DONE or row['activation_state'] != 'active'
                or row['task_version'] != row['current_version']
                or (expected_task_version is not None and expected_task_version != row['current_version'])):
            if optional:
                return None
            raise StorageError('VERSION_CONFLICT')
        first = row['state'] == 'awaiting_reply'
        if first:
            c.execute("UPDATE inquiries SET state='reply_received',reply_received_at=COALESCE(reply_received_at,?),"
                      "reply_event_key=COALESCE(reply_event_key,?),version=version+1 WHERE id=? AND state='awaiting_reply'",
                      (store.now(), scope.event_key, row['id']))
        return {'inquiry_id': row['id'], 'task_id': row['task_id'], 'first': first}
