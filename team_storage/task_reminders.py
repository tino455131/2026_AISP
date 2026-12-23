"""P23: the live task reminder + progress inquiry DM (planner job kind ``reminder``) on the existing durable outbox.

Nothing here reads language. One planner job -> ONE ``task_notice`` artifact (owner-only, source-bearing) + ONE delivery bound to the
job and to the task's open inquiry (P21 ``ensure_open_inquiry``), created in the dispatcher's own transaction, plus a
backend-stored ``workflow_delivery_v1`` binding record of kind ``task_reminder``: the fixed facts and a SHA-256 digest of the
artifact/delivery binding. It is an integrity check by recomputation, NOT a cryptographic signature. ``verify`` re-derives
EVERYTHING from the database at claim, content and begin (so a deleted/altered record, another recipient, other sources, a changed task/version/settings, an expired or
progress-suppressed job or other text all fail closed and the outbox stops the delivery). The Discord side still live-checks the
owner's and the bot's access to the task's sources before any send (``authorizeDelivery``): it is never a public fallback.

The text is a fixed Traditional Chinese template over structured values only (title as inert quoted text, due time through
``time_display`` in a zone sealed in the proof). Only a Discord-accepted message (``finish_delivery``) starts the no-response clock.
"""
from .common import StorageError, canonical, digest, identity
from .inquiries import ensure_open_inquiry
from .membership import require_member
from .safe_text import safe_title
from .scheduler import KIND, job_verdict
from .time_display import DisplayClock, zone_in

PROOF_KIND = 'task_reminder'
PURPOSE = 'task_notice'
TEXT_FORMAT = 2        # the proof marker of the approved reminder template; a proof without it keeps the original text
SHARE_NOTICE = '本次提交的任務進度將分享給有來源權限的組長'
FIELDS = {'kind', 'job_id', 'task_id', 'task_version', 'settings_version', 'owner', 'due_at', 'offsets', 'expires_at',
          'display_zone', 'answered'}
TITLE_LIMIT = 80


def inert(title):
    """The title as plain quoted text: one line, no backticks, bounded, inside a code span (mentions/markdown stay literal)."""
    text = ' '.join(str(title).split()).replace('`', "'")
    if len(text) > TITLE_LIMIT:
        text = text[:TITLE_LIMIT - 1] + '…'
    return '`' + text + '`'


def render(title, due_at, display_zone, answered):
    """Pure function of structured facts: the byte-exact text the proof must reproduce."""
    lines = ['【任務提醒】' + inert(title),
             '截止時間：' + DisplayClock.pinned(display_zone).format(due_at),
             '目前進度如何？請直接用 Discord「回覆」這則訊息，說明這項任務的進度；先回覆「收到」也可以，我會再向你確認細節。']
    if answered:
        lines.append('你先前已回覆過這項任務；若有新進度，可以再回覆這則訊息。')
    lines.append('只有你確認過的進度才會被分享；確認後，' + SHARE_NOTICE + '。未確認前不會分享任何內容。')
    return '\n'.join(lines)


def render_v2(title, due_at, display_zone):
    """Text format 2 (the approved template; only reminders created from now on carry ``text_format: 2`` in their proof).
    Pure function of structured facts; the title is escaped inert text (no code span), the due time is in the sealed zone."""
    return '\n'.join(['📌 **任務提醒**', '',
                      '工作：' + safe_title(title, TITLE_LIMIT, ellipsis=True),
                      '期限：' + DisplayClock.pinned(display_zone).format(due_at), '',
                      '目前進度如何？請直接回覆這則訊息，說明這項任務的進度。', '',
                      '確認後，' + SHARE_NOTICE + '。'])


def render_for(fixed, title):
    """The exact text a proof requires: a proof WITHOUT ``text_format`` is a reminder issued before this template and keeps its exact
    original text; ``text_format`` 2 is bound to the new template. Any other marker is refused."""
    if 'text_format' not in fixed:
        return render(title, fixed['due_at'], fixed['display_zone'], fixed['answered'])
    if fixed['text_format'] != TEXT_FORMAT or type(fixed['text_format']) is not int:
        raise StorageError('INVALID_EVIDENCE')
    return render_v2(title, fixed['due_at'], fixed['display_zone'])


def handler(store, c, fire):
    """Dispatcher handler (inside the dispatch transaction). Raises STALE_JOB when nothing may be sent."""
    from .workflow_delivery import _binding
    job, task = fire.job, fire.task
    found = ensure_open_inquiry(c, job, task=task, settings=fire.settings)
    team, tid, owner = job['team_id'], task['id'], str(job['owner_user_id'])
    sources = store.source_ids(c, tid, team)
    if not sources:
        raise StorageError('STALE_JOB')
    rid = identity(team, 'task-reminder-artifact', job['id'])
    did = identity(rid, 'delivery')
    if c.execute('SELECT 1 FROM deliveries WHERE id=?', (did,)).fetchone():
        return                                                 # one logical message per job, whatever happens
    zone = zone_in(c, store, team, store.now())
    answered = found['inquiry']['state'] == 'reply_received'
    text = render_v2(task['title'], job['due_at'], zone)
    now = store.now()
    store.resource(c, rid, team, 'artifact', visibility='owner_only', owner=owner, sources=sources)
    store.insert(c, 'artifacts', id=rid, team_id=team, purpose=PURPOSE, task_id=tid, content=text, content_digest=digest(text),
                 destination_kind='dm', destination_id=owner, expires_at=job['expires_at'])
    store.insert(c, 'deliveries', id=did, team_id=team, artifact_id=rid, job_id=job['id'], inquiry_id=found['inquiry']['id'],
                 state='queued', available_at=now, provider_nonce=identity(did, 'nonce').replace('-', '')[:24],
                 dedupe_key='reminder:' + job['id'], created_at=now, transport_kind='dm', requester_user_id=owner)
    fixed = {'kind': PROOF_KIND, 'job_id': job['id'], 'task_id': tid, 'task_version': job['task_version'],
             'settings_version': job['settings_version'], 'owner': owner, 'due_at': job['due_at'],
             'offsets': list(fire.offsets), 'expires_at': job['expires_at'], 'display_zone': zone, 'answered': answered,
             'text_format': TEXT_FORMAT}
    delivery = c.execute('SELECT * FROM deliveries WHERE id=?', (did,)).fetchone()
    store.insert(c, 'operation_requests', id=identity(did, 'authority'), team_id=team, idempotency_key='workflow-delivery:' + did,
                 tool_name='workflow_delivery_v1', actor_kind='scheduler', actor_id=None, job_id=job['id'],
                 request_digest=digest({'binding': _binding(store, c, delivery), 'authority': fixed}), state='completed',
                 result_json=canonical(fixed), result_resource_id=rid, created_at=now, completed_at=now)


HANDLERS = {KIND: handler}       # passed explicitly by the worker's ``schedule`` operation; never auto-registered


def schedule_tick(store, request):
    """The worker's poll (cli ``schedule``). Plans only what changed, UNLESS ``full`` or the caller's ``generation`` (the settings
    fingerprint it last got back) differs from now: then everything is planned once (a settings change can add jobs for tasks that
    have no live job to look "changed"). The generation is read BEFORE planning, so a change racing the pass is simply planned again."""
    try:
        generation = store.settings_generation()
        full = bool(request.get('full')) or request.get('generation') != generation
        plan = store.replan_scheduled_jobs(changed_only=not full)
        jobs = store.dispatch_scheduled_jobs(HANDLERS) if plan['launched'] else []
        result = {'launched': plan['launched'], 'planned': plan['created'], 'dispatched': len(jobs), 'generation': generation}
        failure = None
    except Exception as exc:                  # P25: a failing reminder pass must not starve the leader event pass (and vice versa)
        result, failure = None, exc
    events = _event_pass(store)
    daily = _daily_pass(store)
    followups = _followup_pass(store)      # after the reminders of THIS tick were dispatched; a due undispatched reminder defers it anyway
    if failure is not None:
        raise failure
    if events is not None:
        result['leader_events'] = events
    if daily is not None:
        result['daily_summary'] = daily
    if followups is not None:
        result['followups'] = followups
    return result


def _followup_pass(store):
    """P24 / TOOL09: queue the follow-ups that are due, in the same worker tick (the ONE scheduler-only ``request_task_followup``).
    Isolated like the event pass: -> counts, an ``{'error': code}`` on failure, or None until the follow-ups were launched (the
    result stays exactly as it was)."""
    try:
        summary = store.run_followups()
    except Exception as exc:
        return {'error': getattr(exc, 'error_code', type(exc).__name__)}
    return summary if summary['launched'] else None


def _daily_pass(store):
    """P30: plan the closed daily summary intervals in the same worker tick. Isolated like the event pass (it can neither fail nor delay
    the reminders): -> counts, an ``{'error': code}`` on failure, or None until the planner is launched (the result stays as it was)."""
    try:
        summary = store.plan_daily_summaries()
    except Exception as exc:
        return {'error': getattr(exc, 'error_code', type(exc).__name__)}
    return summary if summary['launched'] else None


def _event_pass(store):
    """P25: detect and queue leader event reports in the same worker tick (<= one poll interval). Isolated: -> counts, an
    ``{'error': code}`` on failure, or None when the event reports were never launched (the result stays as it was)."""
    try:
        summary = store.run_leader_events()
    except Exception as exc:
        return {'error': getattr(exc, 'error_code', type(exc).__name__)}
    return summary if summary['launched'] else None


def verify(store, c, delivery, a, fixed, sources):
    """``delivery_authority`` for proof kind ``task_reminder`` -> 'project' (a source-bearing, owner-only DM). Raises StorageError
    unless every fact still holds (the outbox then stops the delivery)."""
    team = a['team_id']
    if (set(fixed) not in (FIELDS, FIELDS | {'text_format'}) or a['purpose'] != PURPOSE or a['destination_kind'] != 'dm' or a['meeting_id'] or a['pending_action_id']
            or a['confirmation_event_id'] or a['task_id'] != fixed['task_id'] or a['destination_id'] != fixed['owner']
            or a['expires_at'] != fixed['expires_at'] or not sources):
        raise StorageError('INVALID_EVIDENCE')
    owner, job_id = fixed['owner'], fixed['job_id']
    if (delivery['job_id'] != job_id or delivery['transport_kind'] != 'dm' or str(delivery['requester_user_id']) != owner
            or delivery['dedupe_key'] != 'reminder:' + job_id or not delivery['inquiry_id']):
        raise StorageError('INVALID_EVIDENCE')
    job = c.execute('SELECT * FROM scheduled_jobs WHERE id=? AND team_id=?', (job_id, team)).fetchone()
    if (job is None or job['kind'] != KIND or job['task_id'] != fixed['task_id'] or job['owner_user_id'] != owner
            or job['due_at'] != fixed['due_at'] or job['task_version'] != fixed['task_version']
            or job['settings_version'] != fixed['settings_version'] or job['expires_at'] != fixed['expires_at']
            or job['offsets_json'] != canonical(fixed['offsets'])):
        raise StorageError('INVALID_EVIDENCE')
    verdict = job_verdict(store, c, job)
    if verdict.decision != 'fire':
        raise StorageError('STALE_JOB')                        # stale, expired, closed, revoked, suppressed: never sent
    task = verdict.task
    if task['version'] != fixed['task_version'] or str(task['owner_user_id']) != owner:
        raise StorageError('STALE_JOB')
    r = c.execute('SELECT visibility,private_owner_user_id FROM resources WHERE id=? AND team_id=?', (a['id'], team)).fetchone()
    if not r or r['visibility'] != 'owner_only' or r['private_owner_user_id'] != owner:
        raise StorageError('INVALID_EVIDENCE')
    if sorted(sources) != sorted(store.source_ids(c, task['id'], team)) or any(
            not c.execute("SELECT 1 FROM sources WHERE id=? AND team_id=? AND availability='present'", (s, team)).fetchone() for s in sources):
        raise StorageError('INVALID_EVIDENCE')
    inquiry = c.execute('SELECT * FROM inquiries WHERE id=? AND team_id=?', (delivery['inquiry_id'], team)).fetchone()
    if inquiry is None or inquiry['task_id'] != task['id'] or inquiry['owner_id'] != owner or inquiry['state'] == 'closed':
        raise StorageError('STALE_JOB')
    if not c.execute("SELECT 1 FROM team_settings s JOIN confirmation_events e ON e.id=s.confirmation_event_id AND e.team_id=s.team_id "
                     "WHERE s.team_id=? AND s.version=? AND e.action_kind='team_settings'", (team, fixed['settings_version'])).fetchone():
        raise StorageError('INVALID_EVIDENCE')                 # settings must be a human-confirmed version
    require_member(c, team, owner)
    if a['content'] != render_for(fixed, task['title']):
        raise StorageError('INVALID_EVIDENCE')
    return 'project'
