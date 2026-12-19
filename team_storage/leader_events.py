"""P25: event DMs to the CURRENT leader (``leader_report_events``: blocked, overdue, no_response, progress_updated, contact_failed,
task_completed) on the existing durable outbox. Nothing here reads language or calls a model.

Facts the backend uses are structure only: exact ids, versions, roles, statuses, timestamps, delivery receipts (``provider_message_id``
of a message this bot really sent), Discord rejection CODES the worker recorded, and the confirmed settings row.

* One DM per UNDERLYING change (``event_key``: progress_updates.id, the TOOL06 task_changes.id, ``task+owner+due`` for overdue, the
  inquiry id, ...). The selected flags only decide which reasons the one DM names; several matching flags never mean several DMs.
  TOOL07 ``blocked`` = blocked + progress_updated, TOOL07 ``completed`` = progress_updated + task_completed, a TOOL06 completion =
  task_completed only. Timer events (overdue, no_response, contact_failed) are not actions and are never skipped as self-reports;
  an action by (or on a task of) the current leader is.
* Only the CURRENT revision of a task is reported: a progress report must be the one that produced the task's present version
  (``task_version + 1 == tasks.version``) and a TOOL06 completion likewise (``new_version == tasks.version``), at discovery AND
  before every send, so a report/completion that a newer one superseded before the poll (blocked A -> in_progress B -> blocked C,
  complete -> reopen -> complete) is never announced and a queued one that gets superseded is stopped. Overdue is deliberately not
  version-keyed (progress must not repeat or cancel it).
* Discovery is fully filtered in SQL (current revision, exact time cutoffs, not yet in the ledger) and read in bounded batches, never
  by a LIMIT over unfiltered rows; judging happens in a read transaction, a write transaction is opened only for a report that
  really must be sent.
* A ``contact_failed`` notice is never claimed when ANY of its attempts ended unknown/unresolved (it may have been delivered), when
  the delivery is paused/stopped, or when the inquiry already has an ACKed DM. A real ACK later starts an INDEPENDENT no_response
  clock from its own ``sent_at``; an earlier (even unsent or stopped) contact_failed row never suppresses it.
* Only effective, human-confirmed settings in mode ``event``/``both`` count, and nothing older than ``since`` = the latest of the
  one-time launch, the effective time of the current settings version and the start of the current leadership epoch is ever
  reported (no flood after a deploy, a settings change or a handover). An event is valid for ``VALIDITY`` after it happened.
* ``assess`` is the single judge: the detector uses it to decide, ``verify`` re-runs it at claim, content and begin (the outbox's
  ``_eligible``), so a changed leader/epoch, settings version, owner, status, due, evidence, threshold, receipt or expiry stops the
  delivery (fail closed, whole-version binding as for reminders). The report is a source-bearing, owner-only DM to the leader; the
  Discord side still live-checks the leader's and the bot's access to every source.
* ``delivery_windows`` are deliberately not consulted for these proof-verified reports (``OutboxMixin._eligible``).
"""
import json
from datetime import timedelta

from .authority import progress_visible
from .common import StorageError, canonical, digest, identity, utc
from .safe_text import safe_title
from .scheduler import _dt, current_settings
from .settings_presentation import EVENTS as LABELS
from .task_status import OPEN
from .workflow_delivery import PROGRESS_STATUS
# time_display (-> task_resolution -> private_chat) is imported lazily below: the store imports this module while loading

KIND = 'leader_event'                 # the proof kind in workflow_delivery_v1
PURPOSE = 'leader_report'
JOB_KIND = 'leader_report'
TEXT_FORMAT = 1
REASONS = ('blocked', 'overdue', 'no_response', 'progress_updated', 'contact_failed', 'task_completed')
VALIDITY = timedelta(hours=24)        # an event is reported only while it is younger than this; the artifact expires with it
# Discord rejections that are DEFINITE for a DM to this owner (recorded by the worker as DISCORD_REJECTED_<code>).
# 429 / other statuses / unknown outcomes are never in this set.
DEFINITE = {'DISCORD_REJECTED_50007': '50007'}
COMPLETE_ROLES = {'tool_update:complete:leader': 'leader', 'tool_update:complete:owner': 'owner'}   # task_ops.COMPLETE_REASON + role
SHAPES = {'progress': {'type', 'id'}, 'completion': {'type', 'id'}, 'no_response': {'type', 'id'},
          'overdue': {'type', 'task_id', 'owner', 'due_at'}, 'contact_failed': {'type', 'id', 'inquiry_id'}}
FIELDS = {'kind', 'job_id', 'event_id', 'event', 'task_id', 'owner', 'leader', 'leader_epoch', 'settings_version', 'reasons',
          'occurred_at', 'expires_at', 'display_zone', 'text_format'}
TITLE_LIMIT = 80
TEXT_LIMIT = 600
BLOCKER_LIMIT = 300
PAGE = 200                            # rows fetched per batch while discovering candidates
MAX_QUEUE_PER_TICK = 200              # valid reports written per pass; the rest follow on the next poll (never skipped)


# ------------------------------------------------------------------------------------------------ identity

def shape_ok(ev):
    return isinstance(ev, dict) and SHAPES.get(ev.get('type')) == set(ev) and all(isinstance(v, str) and v for v in ev.values())


def event_key(ev):
    """The dedupe identity of the underlying change, from exact ids only (never from a version: progress after an overdue event
    cannot make a second overdue report)."""
    if not shape_ok(ev):
        raise StorageError('INVALID_EVIDENCE')
    kind = ev['type']
    if kind == 'overdue':
        return 'overdue:' + ev['task_id'] + ':' + ev['owner'] + ':' + ev['due_at']
    if kind == 'contact_failed':
        return 'contact_failed:' + ev['inquiry_id']
    return kind + ':' + ev['id']


# ------------------------------------------------------------------------------------------------ the judge

def context(c, team, now):
    """What may be reported for ``team`` right now, or None: launched, active team with a logged leadership epoch of the current
    leader, an effective HUMAN-CONFIRMED settings row in mode event/both selecting at least one known event."""
    launch = c.execute('SELECT launched_at FROM leader_event_launch WHERE id=1').fetchone()
    row = c.execute("SELECT leader_user_id,version FROM teams WHERE id=? AND state='active'", (team,)).fetchone()
    if launch is None or row is None or not row['leader_user_id']:
        return None
    leader, epoch = str(row['leader_user_id']), row['version']
    log = c.execute('SELECT leader_user_id,started_at FROM leader_epochs WHERE team_id=? AND version=?', (team, epoch)).fetchone()
    if log is None or str(log['leader_user_id']) != leader:
        return None
    settings = current_settings(c, team, now)
    if settings is None or settings['leader_report_mode'] not in ('event', 'both'):
        return None
    if not c.execute("SELECT 1 FROM confirmation_events WHERE id=? AND team_id=? AND action_kind='team_settings'",
                     (settings['confirmation_event_id'], team)).fetchone():
        return None
    try:
        chosen = json.loads(settings['leader_report_events'])
    except (TypeError, ValueError):
        return None
    if not isinstance(chosen, list):
        return None
    selected = frozenset(e for e in chosen if isinstance(e, str) and e in REASONS)
    if not selected or not c.execute("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND membership_state='active'",
                                     (team, leader)).fetchone():
        return None
    since = max(utc(launch[0]), utc(settings['effective_at']), utc(log['started_at']))
    return {'leader': leader, 'epoch': epoch, 'version': settings['version'], 'selected': selected, 'since': since,
            'settings': dict(settings)}


def _progress(c, team, ev, ctx, now):
    pu = c.execute('SELECT * FROM progress_updates WHERE id=? AND team_id=?', (ev['id'], team)).fetchone()
    task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (pu['task_id'], team)).fetchone() if pu else None
    if (task is None or str(task['owner_user_id']) != str(pu['owner_id']) or task['status'] != pu['status']
            or pu['task_version'] + 1 != task['version']):
        return None                                # reassigned, or the task moved on: only the CURRENT revision (this report's own) is reported
    if str(pu['owner_id']) == ctx['leader'] or not progress_visible(c, team, pu, task, ctx['leader']):
        return None                                # the leader's own report, or a report this leader may not read
    applicable = {'progress_updated'}
    if pu['status'] == 'blocked':
        applicable.add('blocked')
    if pu['status'] == 'completed':
        applicable.add('task_completed')
    detail = {'type': 'progress', 'id': pu['id'], 'status': pu['status'], 'text': pu['shared_text'], 'blockers': pu['blockers'],
              'eta': utc(pu['estimated_completion_at']) if pu['estimated_completion_at'] else None}
    return task, applicable, pu['confirmed_at'], detail, [pu['id'], task['id']]


def _completion(c, team, ev, ctx, now):
    change = c.execute('SELECT * FROM task_changes WHERE id=? AND team_id=?', (ev['id'], team)).fetchone()
    role = COMPLETE_ROLES.get(change['reason']) if change else None
    task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (change['task_id'], team)).fetchone() if role else None
    if task is None or task['status'] != 'completed' or change['new_version'] != task['version']:
        return None                                # reopened and completed again since: only the current completion is reported
    actor, owner = str(change['actor_id']), str(task['owner_user_id'])
    if role == 'leader' or actor == ctx['leader'] or owner == ctx['leader'] or actor != owner:
        return None                                # leader-triggered or own completion is not news; a former owner's is not the assignee's
    return task, {'task_completed'}, change['changed_at'], {'type': 'completion', 'id': change['id']}, [change['id'], task['id']]


def _overdue(c, team, ev, ctx, now):
    task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (ev['task_id'], team)).fetchone()
    if (task is None or str(task['owner_user_id']) != ev['owner'] or utc(task['due_at']) != ev['due_at']
            or task['status'] not in OPEN):
        return None
    return task, {'overdue'}, ev['due_at'], {'type': 'overdue'}, [task['id']]


def _no_response(c, team, ev, ctx, now):
    minutes = ctx['settings']['no_response_report_after_minutes']
    inquiry = c.execute('SELECT * FROM inquiries WHERE id=? AND team_id=?', (ev['id'], team)).fetchone()
    if type(minutes) is not int or minutes <= 0 or inquiry is None or inquiry['state'] != 'awaiting_reply' or not inquiry['sent_at']:
        return None                                # a reply (or a closed cycle) ends it; no threshold chosen = no report
    task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (inquiry['task_id'], team)).fetchone()
    if task is None or task['status'] not in OPEN or str(task['owner_user_id']) != str(inquiry['owner_id']):
        return None
    ack = c.execute("SELECT d.provider_message_id,d.sent_at FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id "
                    "WHERE d.team_id=? AND d.inquiry_id=? AND d.state='sent' AND d.transport_kind='dm' AND d.provider_message_id IS NOT NULL "
                    "AND a.purpose='task_notice' AND a.destination_kind='dm' AND a.destination_id=? ORDER BY d.sent_at,d.id LIMIT 1",
                    (team, inquiry['id'], str(inquiry['owner_id']))).fetchone()
    if ack is None or not str(ack['provider_message_id']).isdecimal() or utc(ack['sent_at']) != utc(inquiry['sent_at']):
        return None                                # the clock only ever starts from a Discord-accepted DM to the owner
    occurred = utc(_dt(inquiry['sent_at']) + timedelta(minutes=minutes))
    detail = {'type': 'no_response', 'sent_at': utc(inquiry['sent_at']), 'minutes': minutes, 'message_id': str(ack['provider_message_id'])}
    return task, {'no_response'}, occurred, detail, [task['id']]


def _contact_failed(c, team, ev, ctx, now):
    minutes = ctx['settings']['contact_failed_after_minutes']
    d = c.execute('SELECT * FROM deliveries WHERE id=? AND team_id=?', (ev['id'], team)).fetchone()
    a = c.execute('SELECT * FROM artifacts WHERE id=? AND team_id=?', (d['artifact_id'], team)).fetchone() if d else None
    if (type(minutes) is not int or minutes <= 0 or a is None or d['state'] != 'delivery_failed' or d['inquiry_id'] != ev['inquiry_id']
            or d['processing_state'] != 'active' or d['transport_kind'] != 'dm' or a['purpose'] != 'task_notice'
            or a['destination_kind'] != 'dm' or not a['task_id'] or a['invalidated_at'] or a['redacted_at'] or a['deleted_at']):
        return None                                # only a live official task notice that definitely failed; never paused/stopped, unknown or a private query
    job = c.execute('SELECT state FROM scheduled_jobs WHERE id=? AND team_id=?', (d['job_id'], team)).fetchone() if d['job_id'] else None
    if (job is None or job['state'] not in ('queued', 'running', 'retry_pending')
            or c.execute("SELECT 1 FROM delivery_attempts WHERE delivery_id=? AND team_id=? AND outcome IN ('delivery_unknown','started')",
                         (d['id'], team)).fetchone()
            or c.execute('SELECT 1 FROM leader_events WHERE team_id=? AND event_key=?', (team, 'no_response:' + d['inquiry_id'])).fetchone()):
        return None                                # ANY unknown/unresolved attempt may have delivered: never claim "contact failed" for this notice
    task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (a['task_id'], team)).fetchone()
    inquiry = c.execute('SELECT * FROM inquiries WHERE id=? AND team_id=?', (d['inquiry_id'], team)).fetchone()
    owner = str(task['owner_user_id']) if task else None
    if (task is None or task['status'] not in OPEN or str(a['destination_id']) != owner or str(d['requester_user_id']) != owner
            or inquiry is None or inquiry['state'] != 'awaiting_reply' or str(inquiry['owner_id']) != owner):
        return None
    run = []                                       # the trailing run of DEFINITE rejections: an unknown/other/started attempt breaks it
    for attempt in reversed(c.execute('SELECT outcome,error_code,finished_at FROM delivery_attempts WHERE delivery_id=? AND team_id=? '
                                      'ORDER BY attempt_no', (d['id'], team)).fetchall()):
        if attempt['outcome'] == 'delivery_failed' and attempt['error_code'] in DEFINITE and attempt['finished_at']:
            run.append(attempt)
        else:
            break
    if not run:
        return None
    run.reverse()
    start = _dt(run[0]['finished_at'])
    confirming = next((x for x in run if _dt(x['finished_at']) >= start + timedelta(minutes=minutes)), None)
    if confirming is None:
        return None                                # not (yet) sustained for the confirmed threshold
    if c.execute("SELECT 1 FROM deliveries x JOIN artifacts y ON y.id=x.artifact_id AND y.team_id=x.team_id WHERE x.team_id=? AND x.inquiry_id=? "
                 "AND x.state='sent' AND y.purpose='task_notice' AND y.destination_kind='dm' AND y.destination_id=?",
                 (team, d['inquiry_id'], owner)).fetchone():
        return None                                # this inquiry already has an ACKed DM: the owner was reachable (that is no_response's case)
    detail = {'type': 'contact_failed', 'id': d['id'], 'since': utc(start), 'code': DEFINITE[run[0]['error_code']], 'minutes': minutes}
    return task, {'contact_failed'}, confirming['finished_at'], detail, [task['id']]


PROBES = {'progress': _progress, 'completion': _completion, 'overdue': _overdue, 'no_response': _no_response, 'contact_failed': _contact_failed}


def assess(store, c, team, ev, ctx, now):
    """The single judge. -> {'key','task','owner','reasons','occurred_at','expires_at','sources','facts'} or None (nothing may be sent)."""
    if not shape_ok(ev):
        return None
    got = PROBES[ev['type']](c, team, ev, ctx, now)
    if got is None:
        return None
    task, applicable, occurred, detail, resources = got
    owner = str(task['owner_user_id'])
    if task['activation_state'] != 'active' or task['status'] == 'cancelled' or not c.execute(
            "SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND membership_state='active'", (team, owner)).fetchone():
        return None
    reasons = [r for r in REASONS if r in applicable and r in ctx['selected']]
    occurred = utc(occurred)
    moment, expires = _dt(now), _dt(occurred) + VALIDITY
    if not reasons or occurred < ctx['since'] or moment < _dt(occurred) or moment >= expires:
        return None                                # nothing selected, older than the launch/settings/epoch, not yet true, or expired
    sources = sorted({s for rid in resources for s in store.source_ids(c, rid, team)})
    channels = []
    for source in sources:
        row = c.execute("SELECT channel_id FROM sources WHERE id=? AND team_id=? AND availability='present'", (source, team)).fetchone()
        if row is None:
            return None
        if str(row[0]).isdecimal():
            channels.append(str(row[0]))
    if not sources:
        return None
    facts = {'reasons': reasons, 'title': task['title'], 'owner': owner, 'channels': sorted(set(channels)), 'due_at': utc(task['due_at']),
             'occurred_at': occurred, 'detail': detail}
    return {'key': event_key(ev), 'task': dict(task), 'owner': owner, 'reasons': reasons, 'occurred_at': occurred,
            'expires_at': utc(expires), 'sources': sources, 'facts': facts}


# ------------------------------------------------------------------------------------------------ the text

def _evidence(detail, clock, due_at):
    kind = detail['type']
    if kind == 'progress':
        return '依據：主責已確認分享的進度回報 ' + detail['id'][:8]
    if kind == 'completion':
        return '依據：任務變更紀錄 ' + detail['id'][:8]
    if kind == 'overdue':
        return '依據：任務期限 ' + clock.format(due_at)
    if kind == 'no_response':
        return '依據：Discord 已接受的私訊（訊息 ID ' + detail['message_id'] + '）'
    return '依據：送達紀錄 ' + detail['id'][:8] + '（Discord 錯誤碼 ' + detail['code'] + '）'


def render(facts, zone):
    """Pure function of the sealed structured facts and the pinned display zone: the byte-exact text the proof must reproduce."""
    from .time_display import DisplayClock
    clock = DisplayClock.pinned(zone)
    detail = facts['detail']
    lines = ['📣 **組長通知：' + '、'.join(LABELS[r] for r in facts['reasons']) + '**', '',
             '工作：' + safe_title(facts['title'], TITLE_LIMIT, ellipsis=True), '主責：<@' + facts['owner'] + '>']
    if facts['channels']:
        lines.append('頻道：' + ' '.join('<#' + x + '>' for x in facts['channels']))
    lines.extend(['期限：' + clock.format(facts['due_at']), '發生時間：' + clock.format(facts['occurred_at'])])
    kind = detail['type']
    if kind == 'progress':
        lines.append('進度狀態：' + PROGRESS_STATUS.get(detail['status'], '未知'))
        if detail['text']:
            lines.append('主責確認分享的內容：' + safe_title(detail['text'], TEXT_LIMIT, ellipsis=True))
        if detail['blockers']:
            lines.append('阻礙：' + safe_title(detail['blockers'], BLOCKER_LIMIT, ellipsis=True))
        if detail['eta']:
            lines.append('預估完成：' + clock.format(detail['eta']))
    elif kind == 'completion':
        lines.append('主責已將這項工作標示為完成。')
    elif kind == 'overdue':
        lines.append('已超過期限，工作仍未完成。')
    elif kind == 'no_response':
        lines.append('進度詢問已於 ' + clock.format(detail['sent_at']) + ' 送達主責，超過 ' + str(detail['minutes']) + ' 分鐘仍未收到回覆。')
    else:
        lines.append('Discord 明確拒絕送達進度詢問私訊，自 ' + clock.format(detail['since']) + ' 起持續超過 ' + str(detail['minutes'])
                     + ' 分鐘；這不代表主責未回覆或已讀。')
    lines.append(_evidence(detail, clock, facts['due_at']))
    if not clock.known:
        lines.append(clock.notice)
    return '\n'.join(lines)


# ------------------------------------------------------------------------------------------------ queue

def queue_event(store, c, team, ev, ctx):
    """Inside the caller's write transaction: assess and, if something must be reported, write the artifact, job, ledger row,
    delivery and proof. -> True when queued."""
    from .time_display import zone_in
    from .workflow_delivery import _binding
    key = event_key(ev)
    if c.execute('SELECT 1 FROM leader_events WHERE team_id=? AND event_key=?', (team, key)).fetchone():
        return False
    now = store.now()
    got = assess(store, c, team, ev, ctx, now)
    if got is None:
        return False
    task, leader = got['task'], ctx['leader']
    eid = identity(team, 'leader-event', key)
    rid, job = identity(eid, 'artifact'), identity(eid, 'job')
    did = identity(rid, 'delivery')
    zone = zone_in(c, store, team, now)
    text = render(got['facts'], zone)
    store.resource(c, rid, team, 'artifact', visibility='owner_only', owner=leader, sources=got['sources'])
    store.insert(c, 'artifacts', id=rid, team_id=team, purpose=PURPOSE, task_id=task['id'], content=text, content_digest=digest(text),
                 destination_kind='dm', destination_id=leader, expires_at=got['expires_at'])
    store.insert(c, 'scheduled_jobs', id=job, team_id=team, kind=JOB_KIND, task_id=task['id'], settings_version=ctx['version'],
                 task_version=task['version'], scheduled_at=now, state='queued', dedupe_key='leader-event:' + eid)
    store.insert(c, 'leader_events', id=eid, team_id=team, event_key=key, task_id=task['id'], job_id=job, leader_user_id=leader,
                 leader_epoch=ctx['epoch'], reasons_json=canonical(got['reasons']), occurred_at=got['occurred_at'], created_at=now)
    store.insert(c, 'deliveries', id=did, team_id=team, artifact_id=rid, job_id=job, state='queued', available_at=now,
                 provider_nonce=identity(did, 'nonce').replace('-', '')[:24], dedupe_key='leader-event:' + eid, created_at=now,
                 transport_kind='dm', requester_user_id=leader)
    fixed = {'kind': KIND, 'job_id': job, 'event_id': eid, 'event': ev, 'task_id': task['id'], 'owner': got['owner'], 'leader': leader,
             'leader_epoch': ctx['epoch'], 'settings_version': ctx['version'], 'reasons': got['reasons'],
             'occurred_at': got['occurred_at'], 'expires_at': got['expires_at'], 'display_zone': zone, 'text_format': TEXT_FORMAT}
    delivery = c.execute('SELECT * FROM deliveries WHERE id=?', (did,)).fetchone()
    store.insert(c, 'operation_requests', id=identity(did, 'authority'), team_id=team, idempotency_key='workflow-delivery:' + did,
                 tool_name='workflow_delivery_v1', actor_kind='scheduler', actor_id=None, job_id=job,
                 request_digest=digest({'binding': _binding(store, c, delivery), 'authority': fixed}), state='completed',
                 result_json=canonical(fixed), result_resource_id=rid, created_at=now, completed_at=now)
    return True


# ------------------------------------------------------------------------------------------------ verify (claim / content / begin)

def verify(store, c, delivery, a, fixed, sources):
    """``delivery_authority`` for proof kind ``leader_event`` -> 'project' (a source-bearing, owner-only DM to the leader). Raises
    StorageError unless every fact still holds (the outbox then stops the delivery)."""
    team = a['team_id']
    if (set(fixed) != FIELDS or fixed['kind'] != KIND or type(fixed['text_format']) is not int or fixed['text_format'] != TEXT_FORMAT
            or type(fixed['leader_epoch']) is not int or type(fixed['settings_version']) is not int
            or not isinstance(fixed['reasons'], list) or not fixed['reasons'] or any(r not in REASONS for r in fixed['reasons'])):
        raise StorageError('INVALID_EVIDENCE')
    leader, key = str(fixed['leader']), event_key(fixed['event'])
    if (a['purpose'] != PURPOSE or a['destination_kind'] != 'dm' or a['destination_id'] != leader or a['task_id'] != fixed['task_id']
            or a['meeting_id'] or a['pending_action_id'] or a['confirmation_event_id'] or not sources
            or a['expires_at'] != fixed['expires_at'] or fixed['event_id'] != identity(team, 'leader-event', key)):
        raise StorageError('INVALID_EVIDENCE')
    job_id = fixed['job_id']
    if (delivery['job_id'] != job_id or delivery['transport_kind'] != 'dm' or str(delivery['requester_user_id']) != leader
            or delivery['dedupe_key'] != 'leader-event:' + fixed['event_id'] or delivery['inquiry_id']):
        raise StorageError('INVALID_EVIDENCE')
    row = c.execute('SELECT * FROM leader_events WHERE job_id=? AND team_id=?', (job_id, team)).fetchone()
    if (row is None or row['id'] != fixed['event_id'] or row['event_key'] != key or row['task_id'] != fixed['task_id']
            or row['leader_user_id'] != leader or row['leader_epoch'] != fixed['leader_epoch']
            or row['reasons_json'] != canonical(fixed['reasons']) or row['occurred_at'] != fixed['occurred_at']):
        raise StorageError('INVALID_EVIDENCE')
    job = c.execute('SELECT * FROM scheduled_jobs WHERE id=? AND team_id=?', (job_id, team)).fetchone()
    if (job is None or job['kind'] != JOB_KIND or job['task_id'] != fixed['task_id'] or job['settings_version'] != fixed['settings_version']
            or job['dedupe_key'] != 'leader-event:' + fixed['event_id']):
        raise StorageError('INVALID_EVIDENCE')
    r = c.execute('SELECT visibility,private_owner_user_id FROM resources WHERE id=? AND team_id=?', (a['id'], team)).fetchone()
    if not r or r['visibility'] != 'owner_only' or r['private_owner_user_id'] != leader:
        raise StorageError('INVALID_EVIDENCE')
    now = store.now()
    ctx = context(c, team, now)
    if (ctx is None or ctx['leader'] != leader or ctx['epoch'] != fixed['leader_epoch'] or ctx['version'] != fixed['settings_version']):
        raise StorageError('STALE_JOB')                        # handover, a new settings version, or nothing selected any more
    got = assess(store, c, team, fixed['event'], ctx, now)
    if (got is None or got['key'] != key or got['reasons'] != fixed['reasons'] or got['occurred_at'] != fixed['occurred_at']
            or got['expires_at'] != fixed['expires_at'] or got['owner'] != fixed['owner'] or got['task']['id'] != fixed['task_id']):
        raise StorageError('STALE_JOB')                        # reassigned, status/due changed, reply/ACK arrived, expired, unreadable ...
    if sorted(sources) != got['sources']:
        raise StorageError('INVALID_EVIDENCE')
    if a['content'] != render(got['facts'], fixed['display_zone']):
        raise StorageError('INVALID_EVIDENCE')
    return 'project'


# ------------------------------------------------------------------------------------------------ detect

def _candidates(c, team, ctx, now):
    """Cheap structural pre-selection of underlying changes inside the reporting window; ``assess`` decides. Already-reported
    changes (the ledger) are skipped."""
    selected, moment = ctx['selected'], _dt(now)
    floor, upper, leader = max(ctx['since'], utc(moment - VALIDITY)), utc(moment), ctx['leader']
    reported = ("NOT EXISTS (SELECT 1 FROM leader_events e WHERE e.team_id=%s.team_id AND e.event_key=%s)")
    statuses = set()                                     # the progress statuses some selected event could name
    if 'progress_updated' in selected:
        statuses = {'in_progress', 'blocked', 'completed'}
    else:
        statuses = {s for e, s in (('blocked', 'blocked'), ('task_completed', 'completed')) if e in selected}
    if statuses:                                         # the CURRENT revision of each task's report, newer than the cutoff, not yet reported
        for r in _rows(c, "SELECT pu.id FROM progress_updates pu JOIN tasks t ON t.id=pu.task_id AND t.team_id=pu.team_id "
                          "WHERE pu.team_id=? AND pu.confirmed_at>=? AND pu.confirmed_at<=? AND pu.owner_id<>? AND pu.status IN (" + ','.join('?' * len(statuses))
                          + ") AND pu.task_version+1=t.version AND t.status=pu.status AND t.owner_user_id=pu.owner_id AND "
                          + reported % ('pu', "'progress:'||pu.id") + " ORDER BY pu.confirmed_at,pu.id", (team, floor, upper, leader, *sorted(statuses))):
            yield {'type': 'progress', 'id': r[0]}
    if 'task_completed' in selected:
        for r in _rows(c, "SELECT tc.id FROM task_changes tc JOIN tasks t ON t.id=tc.task_id AND t.team_id=tc.team_id "
                          "WHERE tc.team_id=? AND tc.changed_at>=? AND tc.changed_at<=? AND tc.reason=? AND tc.new_version=t.version AND t.status='completed' "
                          "AND tc.actor_id=t.owner_user_id AND tc.actor_id<>? AND " + reported % ('tc', "'completion:'||tc.id") + " ORDER BY tc.changed_at,tc.id",
                       (team, floor, upper, 'tool_update:complete:owner', leader)):
            yield {'type': 'completion', 'id': r[0]}
    if 'overdue' in selected:                            # due inside the window; the ledger key is built from the normalized due below
        for r in _rows(c, "SELECT id,owner_user_id,due_at FROM tasks WHERE team_id=? AND status IN ('in_progress','blocked') AND activation_state='active' "
                          "AND due_at>=? AND due_at<=? ORDER BY due_at,id", (team, floor, upper)):
            ev = {'type': 'overdue', 'task_id': r['id'], 'owner': str(r['owner_user_id']), 'due_at': utc(r['due_at'])}
            if not c.execute('SELECT 1 FROM leader_events WHERE team_id=? AND event_key=?', (team, event_key(ev))).fetchone():
                yield ev
    minutes = ctx['settings']['no_response_report_after_minutes']
    if 'no_response' in selected and type(minutes) is int and minutes > 0:
        lag = timedelta(minutes=minutes)
        for r in _rows(c, "SELECT i.id FROM inquiries i JOIN tasks t ON t.id=i.task_id AND t.team_id=i.team_id WHERE i.team_id=? AND i.state='awaiting_reply' "
                          "AND i.sent_at IS NOT NULL AND i.sent_at>=? AND i.sent_at<=? AND t.status IN ('in_progress','blocked') AND "
                          + reported % ('i', "'no_response:'||i.id") + " ORDER BY i.sent_at,i.id", (team, utc(_dt(floor) - lag), utc(moment - lag))):
            yield {'type': 'no_response', 'id': r[0]}
    if 'contact_failed' in selected:                     # a live, never-unknown notice whose latest attempt is inside the window
        for r in _rows(c, "SELECT d.id,d.inquiry_id FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id "
                          "JOIN inquiries i ON i.id=d.inquiry_id AND i.team_id=d.team_id WHERE d.team_id=? AND d.state='delivery_failed' AND d.processing_state='active' "
                          "AND a.purpose='task_notice' AND i.state='awaiting_reply' AND d.last_error IN (" + ','.join('?' * len(DEFINITE)) + ") "
                          "AND EXISTS (SELECT 1 FROM delivery_attempts y WHERE y.delivery_id=d.id AND y.finished_at>=?) "
                          "AND NOT EXISTS (SELECT 1 FROM delivery_attempts u WHERE u.delivery_id=d.id AND u.outcome IN ('delivery_unknown','started')) "
                          "AND NOT EXISTS (SELECT 1 FROM deliveries s WHERE s.team_id=d.team_id AND s.inquiry_id=d.inquiry_id AND s.state='sent') AND "
                          + reported % ('d', "'contact_failed:'||d.inquiry_id") + " ORDER BY d.created_at,d.id", (team, *DEFINITE, floor)):
            yield {'type': 'contact_failed', 'id': r['id'], 'inquiry_id': r['inquiry_id']}


def _rows(c, sql, params):
    """Every matching row, fetched in bounded batches (no result-set cap: a filter, never a LIMIT, decides what is relevant)."""
    cursor = c.execute(sql, params)
    while True:
        batch = cursor.fetchmany(PAGE)
        if not batch:
            return
        yield from batch


class LeaderEventsMixin:
    def launch_leader_events(self):
        """One-time, idempotent cutover (the worker's launch command only). -> {'launched_at','created'}."""
        with self.connection(write=True) as c:
            row = c.execute('SELECT launched_at FROM leader_event_launch WHERE id=1').fetchone()
            if row:
                return {'launched_at': row[0], 'created': False}
            now = self.now()
            c.execute('INSERT INTO leader_event_launch(id,launched_at) VALUES (1,?)', (now,))
            return {'launched_at': now, 'created': True}

    def run_leader_events(self):
        """The worker's event pass (every scheduler tick): detect and queue what happened. Idempotent; any number of passes or
        workers can run it (the ledger's unique event key makes a second DM impossible). -> counts, never text."""
        summary = {'launched': False, 'queued': 0, 'errors': 0}
        now = self.now()
        work = []
        with self.connection() as c:                     # READ phase: discovery and judgement take no write lock
            if not c.execute('SELECT 1 FROM leader_event_launch WHERE id=1').fetchone():
                return summary
            summary['launched'] = True
            for team in [r[0] for r in c.execute("SELECT id FROM teams WHERE state='active' ORDER BY id")]:
                try:
                    ctx = context(c, team, now)
                    for ev in (_candidates(c, team, ctx, now) if ctx is not None else ()):
                        if len(work) >= MAX_QUEUE_PER_TICK:      # the cap counts only VALID work: reported/inapplicable rows never fill it
                            break
                        try:
                            if assess(self, c, team, ev, ctx, now) is not None:
                                work.append((team, ev))
                        except Exception:
                            summary['errors'] += 1
                except Exception:
                    summary['errors'] += 1
        for team, ev in work:                            # WRITE phase: one short transaction per report that really must be sent
            try:
                with self.connection(write=True) as c:
                    ctx = context(c, team, self.now())
                    if ctx is not None and queue_event(self, c, team, ev, ctx):
                        summary['queued'] += 1
            except Exception:
                summary['errors'] += 1
        return summary
