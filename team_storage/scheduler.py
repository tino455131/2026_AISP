"""P22: persistent planner/dispatcher for task reminder jobs (kind ``reminder``: one DM per task per offset).

Nothing here sends anything, calls Discord or reads language. The backend decides only from structure: task rows, versions, the
owner/due identity, the current team settings, confirmed progress rows and the clock. Everything is stored in UTC.

* Launch: ``launch_scheduler`` is the one-time, transactional cutover (called by the stage that first enables a live handler).
  Until it ran the planner plans nothing. Tasks that exist at that instant are frozen into ``scheduler_prelaunch_tasks``
  (an anti-join by task id) and stay excluded forever, even when later activated, edited or reopened.
* Plan: per (task, owner, due) *occurrence* and the team's ``remind_before_minutes`` offsets (``[]`` disables). A NEW occurrence
  that already missed offsets (and is still before due) gets ONE immediate combined job for them; future offsets keep their own
  job. Settings/progress/title changes only rebind the same plan (same dedupe key, never a duplicate); a new owner or a new due
  is a new occurrence. A consumed slot (dispatched, skipped for recent progress, or expired) is never planned again.
* Expiry: an offset job lives until the next planned offset time or the due time, whichever is earlier; an offset-0 job lives
  ``AT_DUE_GRACE`` past due (first worker tick only). An expired job is cancelled, never caught up later. After downtime only the
  job whose window still contains "now" fires: the latest one.
* Fire-time skip: confirmed formal progress (``progress_updates``) within the previous ``PROGRESS_QUIET`` skips THIS occurrence
  only; later offsets are untouched.
* Delivery windows are deliberately NOT consulted here (the outbox, not this module, owns that and the next stage scopes it).

Handlers are tiny transactional callables ``handler(store, c, fire)`` run inside the dispatch transaction (a failure rolls back
only the handler's own writes and the job is retried with a lease backoff). A job that has a ``deliveries`` row stays ``queued`` for
the outbox to run/complete; otherwise the dispatcher completes it.
"""
import json
from dataclasses import dataclass
from datetime import datetime, timedelta

from .common import StorageError, canonical, digest, identity, utc

KIND = 'reminder'
AT_DUE_GRACE = timedelta(seconds=60)
PROGRESS_QUIET = timedelta(hours=3)
MAX_OFFSET_MINUTES = 5 * 525600
LIVE = ('queued', 'retry_pending')
CLOSED = ('completed', 'cancelled')
REGISTRY = {}                 # production handlers; empty until the delivery stage registers its own


def register_handler(kind, handler):
    if kind != KIND or not callable(handler):
        raise StorageError('INVALID_ARGUMENT')
    REGISTRY[kind] = handler


@dataclass(frozen=True)
class Verdict:
    decision: str             # fire | wait | expired | skip_progress | stale
    reason: str | None = None
    task: dict | None = None
    settings: dict | None = None
    offsets: tuple = ()


@dataclass(frozen=True)
class Fire:
    """What a handler may rely on: facts the dispatcher re-verified inside the same transaction."""
    job: dict
    task: dict
    settings: dict
    offsets: tuple            # the offset minutes this job covers (several for the immediate combined job)
    now: str
    expires_at: str


def _dt(value):
    return datetime.fromisoformat(utc(value).replace('Z', '+00:00'))


def _minutes(value):
    return timedelta(minutes=value)


def offsets_of(settings):
    """The valid offset minutes of a team_settings row, ascending; any malformed value disables planning."""
    try:
        raw = json.loads(settings['remind_before_minutes'])
    except (TypeError, ValueError, KeyError):
        return ()
    if not isinstance(raw, list) or any(type(x) is not int or x < 0 or x > MAX_OFFSET_MINUTES for x in raw):
        return ()
    return tuple(sorted(set(raw)))


def current_settings(c, team, now):
    return c.execute('SELECT * FROM team_settings WHERE team_id=? AND effective_at<=? ORDER BY version DESC LIMIT 1',
                     (team, utc(now))).fetchone()


def is_launched(c):
    return c.execute('SELECT 1 FROM scheduler_launch WHERE id=1').fetchone() is not None


def plannable_reason(c, task):
    """None when a task may carry reminder jobs, else a stable reason code (structure only)."""
    if task['status'] in CLOSED:
        return 'TASK_CLOSED'
    if task['activation_state'] != 'active':
        return 'TASK_INACTIVE'
    if c.execute('SELECT 1 FROM scheduler_prelaunch_tasks WHERE task_id=?', (task['id'],)).fetchone():
        return 'PRELAUNCH'
    if not c.execute("SELECT 1 FROM teams WHERE id=? AND state='active'", (task['team_id'],)).fetchone():
        return 'TEAM_INACTIVE'
    if not c.execute("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND membership_state='active'",
                     (task['team_id'], task['owner_user_id'])).fetchone():
        return 'OWNER_REVOKED'
    return None


def recent_progress(c, task, owner, now):
    """True when the owner confirmed formal progress (a real progress_updates row) in the previous PROGRESS_QUIET."""
    for (confirmed,) in c.execute('SELECT confirmed_at FROM progress_updates WHERE team_id=? AND task_id=? AND owner_id=?',
                                  (task['team_id'], task['id'], owner)):
        if now - PROGRESS_QUIET < _dt(confirmed) <= now:
            return True
    return False


def job_verdict(store, c, job, *, now=None):
    """The single eligibility/expiry helper (P22 dispatcher and the delivery stage use the same one).

    ``stale``  - the plan no longer matches reality (settings/task version, owner, due, offsets, closed, inactive, revoked, prelaunch).
    ``wait``   - not yet due.  ``expired`` - past its window (never caught up).  ``skip_progress`` - confirmed progress within
    the quiet window (only for a job that has not fired yet).  ``fire`` - eligible now."""
    now = _dt(now if now is not None else store.now())
    if not is_launched(c):
        return Verdict('stale', 'NOT_LAUNCHED')
    if not job['offsets_json'] or not job['expires_at'] or not job['owner_user_id'] or not job['due_at']:
        return Verdict('stale', 'NOT_PLANNED')
    try:
        offsets = tuple(json.loads(job['offsets_json']))
    except ValueError:
        return Verdict('stale', 'NOT_PLANNED')
    settings = current_settings(c, job['team_id'], now)
    if settings is None or settings['version'] != job['settings_version']:
        return Verdict('stale', 'SETTINGS_CHANGED')
    if not offsets or not set(offsets) <= set(offsets_of(settings)):
        return Verdict('stale', 'OFFSET_REMOVED')
    task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (job['task_id'], job['team_id'])).fetchone()
    if task is None:
        return Verdict('stale', 'TASK_MISSING')
    if task['version'] != job['task_version'] or task['owner_user_id'] != job['owner_user_id'] or utc(task['due_at']) != job['due_at']:
        return Verdict('stale', 'TASK_CHANGED')
    reason = plannable_reason(c, task)
    if reason:
        return Verdict('stale', reason)
    fired = job['dispatched_at'] is not None
    known = {'task': dict(task), 'settings': dict(settings), 'offsets': offsets}
    if not fired and now < _dt(job['scheduled_at']):
        return Verdict('wait', **known)
    if now >= _dt(job['expires_at']):
        return Verdict('expired', **known)
    if not fired and recent_progress(c, task, job['owner_user_id'], now):
        return Verdict('skip_progress', **known)
    return Verdict('fire', **known)


def _key(team, task, owner, due, tag, offsets):
    return identity('scheduler-job', team, task, owner, due, tag, list(offsets))


def _slot_expiry(due, offsets, offset):
    if offset == 0:
        return due + AT_DUE_GRACE
    later = [due - _minutes(x) for x in offsets if x < offset]
    return min(later) if later else due


def _catchup_expiry(due, offsets, now):
    ahead = [due - _minutes(x) for x in offsets if due - _minutes(x) > now] + ([due] if due > now else [])
    return min(ahead)


def _consume(c, job, outcome, now):
    for offset in json.loads(job['offsets_json']):
        c.execute('INSERT OR IGNORE INTO scheduler_slots(team_id,task_id,owner_user_id,due_at,offset_minutes,outcome,job_id,consumed_at) '
                  'VALUES (?,?,?,?,?,?,?,?)', (job['team_id'], job['task_id'], job['owner_user_id'], job['due_at'], offset, outcome, job['id'], now))


class SchedulerMixin:
    def launch_scheduler(self):
        """One-time, idempotent, transactional cutover. -> {'launched_at','created'[, 'prelaunch_tasks']}."""
        with self.connection(write=True) as c:
            row = c.execute('SELECT launched_at FROM scheduler_launch WHERE id=1').fetchone()
            if row:
                return {'launched_at': row[0], 'created': False}
            now = self.now()
            c.execute('INSERT INTO scheduler_launch(id,launched_at) VALUES (1,?)', (now,))
            frozen = c.execute('INSERT INTO scheduler_prelaunch_tasks(task_id,team_id) SELECT id,team_id FROM tasks').rowcount
            return {'launched_at': now, 'created': True, 'prelaunch_tasks': frozen}

    def settings_generation(self):
        """A cheap fingerprint of the settings versions in effect now (per team). A poller that sees it move must run a FULL
        replan: a settings change can create jobs for tasks that have no live job to look dirty (e.g. offsets ``[]`` -> ``[60]``)."""
        with self.connection() as c:
            return digest([[r[0], r[1]] for r in c.execute(
                'SELECT team_id,MAX(version) FROM team_settings WHERE effective_at<=? GROUP BY team_id ORDER BY team_id', (self.now(),))])

    def replan_scheduled_jobs(self, task_id=None, *, limit=500, changed_only=False):
        """Reconcile the persisted jobs with the current tasks/settings. Idempotent; safe to run from any number of workers.
        ``changed_only`` (the worker's every-tick poll) visits only tasks that can have something to do: a task whose occurrence
        was never planned, or one with a live, still-valid undispatched job bound to an old task/settings version or stale. A full
        pass (``False``) is the periodic safety net."""
        summary = {'launched': False, 'tasks': 0, 'created': 0, 'rebound': 0, 'staled': 0}
        with self.connection() as c:
            if not is_launched(c):
                return summary
        summary['launched'] = True
        now_iso = self.now()
        cutoff = utc(_dt(now_iso) - AT_DUE_GRACE)
        dirty = ('' if not changed_only else
                 " AND (NOT EXISTS (SELECT 1 FROM scheduler_occurrences o WHERE o.team_id=tasks.team_id AND o.task_id=tasks.id "
                 "AND o.owner_user_id=tasks.owner_user_id AND o.due_at=tasks.due_at) OR EXISTS (SELECT 1 FROM scheduled_jobs j "
                 "WHERE j.team_id=tasks.team_id AND j.task_id=tasks.id AND j.offsets_json IS NOT NULL AND j.dispatched_at IS NULL "
                 "AND j.expires_at>? AND (j.state='stale' OR j.task_version<>tasks.version OR j.settings_version IS NOT (SELECT "
                 "s.version FROM team_settings s WHERE s.team_id=tasks.team_id AND s.effective_at<=? ORDER BY s.version DESC LIMIT 1))))")
        after = ''
        while True:                                    # keyset paging: every page is processed, so no task can be starved
            if task_id is not None:
                ids = [task_id] if not after else []
            else:
                with self.connection() as c:
                    ids = [r[0] for r in c.execute(
                        "SELECT id FROM tasks WHERE id>? AND ((status NOT IN ('completed','cancelled') AND activation_state='active' AND due_at>? "
                        "AND id NOT IN (SELECT task_id FROM scheduler_prelaunch_tasks)" + dirty + ") OR id IN (SELECT task_id FROM scheduled_jobs "
                        "WHERE offsets_json IS NOT NULL AND dispatched_at IS NULL AND state IN ('queued','retry_pending')"
                        + (" AND 0" if changed_only else "") + ")) ORDER BY id LIMIT ?",
                        (after, cutoff, *((now_iso, now_iso) if changed_only else ()), max(1, limit)))]
            if not ids:
                return summary
            for tid in ids:
                with self.connection(write=True) as c:
                    task = c.execute('SELECT * FROM tasks WHERE id=?', (tid,)).fetchone()
                    if task is not None:
                        for key, value in self._replan_task(c, task, _dt(self.now())).items():
                            summary[key] += value
                        summary['tasks'] += 1
            after = ids[-1]

    def _replan_task(self, c, task, now):
        counts = {'created': 0, 'rebound': 0, 'staled': 0}
        team, tid, owner = task['team_id'], task['id'], task['owner_user_id']
        due = utc(task['due_at'])
        due_dt = _dt(due)
        live = {r['dedupe_key']: r for r in c.execute(
            "SELECT * FROM scheduled_jobs WHERE team_id=? AND task_id=? AND offsets_json IS NOT NULL AND dispatched_at IS NULL "
            "AND state IN ('queued','retry_pending','stale','cancelled')", (team, tid))}
        entries = []                                   # (tag, offsets, scheduled_at, expires_at)
        settings, offsets = None, ()
        plannable = plannable_reason(c, task) is None
        if plannable:
            settings = current_settings(c, team, now)
            offsets = offsets_of(settings) if settings else ()
            seen = c.execute('SELECT 1 FROM scheduler_occurrences WHERE team_id=? AND task_id=? AND owner_user_id=? AND due_at=?',
                             (team, tid, owner, due)).fetchone()
            fresh = seen is None and now < due_dt
            if fresh:
                c.execute('INSERT INTO scheduler_occurrences(team_id,task_id,owner_user_id,due_at,planned_at) VALUES (?,?,?,?,?)',
                          (team, tid, owner, due, utc(now)))
            if seen is not None or fresh:
                consumed = {r[0] for r in c.execute('SELECT offset_minutes FROM scheduler_slots WHERE team_id=? AND task_id=? '
                                                    'AND owner_user_id=? AND due_at=?', (team, tid, owner, due))}
                missed = tuple(sorted((o for o in offsets if fresh and o > 0 and due_dt - _minutes(o) <= now and o not in consumed),
                                      reverse=True))
                if missed:
                    entries.append(('catchup', missed, utc(now), utc(_catchup_expiry(due_dt, offsets, now))))
                for o in offsets:
                    when = due_dt - _minutes(o)
                    if o in consumed or o in missed:
                        continue
                    if when > now or 'scheduler:' + _key(team, tid, owner, due, 'slot', (o,)) in live:
                        entries.append(('slot', (o,), utc(when), utc(_slot_expiry(due_dt, offsets, o))))
                for row in live.values():              # an earlier immediate combined job stays as it was planned
                    offs = tuple(json.loads(row['offsets_json']))
                    if (row['dedupe_key'] == 'scheduler:' + _key(team, tid, owner, due, 'catchup', offs)
                            and set(offs) <= set(offsets) and not set(offs) & consumed and not fresh):
                        # never longer than planned, and capped at a closer offset the settings added since
                        cap = utc(_catchup_expiry(due_dt, offsets, _dt(row['scheduled_at'])))
                        entries.append(('catchup', offs, row['scheduled_at'], min(row['expires_at'], cap)))
        wanted = set()
        for tag, offs, scheduled_at, expires_at in entries:
            key = 'scheduler:' + _key(team, tid, owner, due, tag, offs)
            wanted.add(key)
            row = live.get(key)
            if row is not None and _dt(row['expires_at']) <= now:
                # A pending job that already expired is never extended, rebound or resurrected (a later offset added to the
                # settings cannot revive it): it is consumed as expired right here, whatever version it was bound to.
                _consume(c, row, 'expired', utc(now))
                c.execute("UPDATE scheduled_jobs SET state='cancelled',last_error_code='EXPIRED',lease_token=NULL,lease_until=NULL WHERE id=?", (row['id'],))
                continue
            if row is None:
                if c.execute('SELECT 1 FROM scheduled_jobs WHERE team_id=? AND dedupe_key=?', (team, key)).fetchone():
                    continue                           # already handled (dispatched/completed): never planned twice
                self.insert(c, 'scheduled_jobs', id=key[len('scheduler:'):], team_id=team, kind=KIND, task_id=tid,
                            settings_version=settings['version'], task_version=task['version'], scheduled_at=scheduled_at,
                            state='queued', dedupe_key=key, owner_user_id=owner, due_at=due, offsets_json=canonical(list(offs)),
                            expires_at=expires_at)
                counts['created'] += 1
            else:
                changed = c.execute(
                    "UPDATE scheduled_jobs SET state=CASE WHEN state IN ('stale','cancelled') THEN 'queued' ELSE state END,"
                    "settings_version=?,task_version=?,scheduled_at=?,expires_at=? WHERE id=? AND (state IN ('stale','cancelled') OR "
                    "settings_version<>? OR task_version<>? OR scheduled_at<>? OR expires_at<>?)",
                    (settings['version'], task['version'], scheduled_at, expires_at, row['id'],
                     settings['version'], task['version'], scheduled_at, expires_at)).rowcount
                counts['rebound'] += changed
        for key, row in live.items():
            if key not in wanted and row['state'] in LIVE:
                c.execute("UPDATE scheduled_jobs SET state='stale' WHERE id=? AND state IN ('queued','retry_pending')", (row['id'],))
                counts['staled'] += 1
        if plannable and settings is not None:
            # A job already handed to the outbox (consumed slot, not yet finished) keeps its delivery alive across a progress /
            # title / unrelated settings change: same owner, same due, offsets still configured. Anything else keeps its old
            # versions, so the outbox's own version check stops it.
            for row in c.execute("SELECT * FROM scheduled_jobs WHERE team_id=? AND task_id=? AND offsets_json IS NOT NULL AND dispatched_at IS NOT NULL "
                                 "AND owner_user_id=? AND due_at=? AND state IN ('queued','running','retry_pending')", (team, tid, owner, due)).fetchall():
                if set(json.loads(row['offsets_json'])) <= set(offsets):
                    counts['rebound'] += c.execute('UPDATE scheduled_jobs SET settings_version=?,task_version=? WHERE id=? AND (settings_version<>? OR task_version<>?)',
                                                   (settings['version'], task['version'], row['id'], settings['version'], task['version'])).rowcount
        return counts

    def dispatch_scheduled_jobs(self, handlers=None, *, limit=20):
        """Run due jobs through ``handlers`` ({'reminder': callable}); default = the production REGISTRY (empty before the delivery
        stage, in which case nothing is touched). -> one result dict per processed job."""
        handlers = REGISTRY if handlers is None else handlers
        results = []
        for _ in range(limit):
            result = self._dispatch_one(handlers)
            if result is None:
                break
            results.append(result)
        return results

    def run_scheduler(self, handlers=None):
        """replan then dispatch: the call a maintenance tick / worker makes."""
        return {'plan': self.replan_scheduled_jobs(), 'jobs': self.dispatch_scheduled_jobs(handlers)}

    def _dispatch_one(self, handlers):
        handler = handlers.get(KIND)
        if handler is None:
            return None
        with self.connection(write=True) as c:
            if not is_launched(c):
                return None
            now = self.now()
            job = c.execute("SELECT * FROM scheduled_jobs WHERE offsets_json IS NOT NULL AND dispatched_at IS NULL AND kind=? "
                            "AND state IN ('queued','retry_pending') AND scheduled_at<=? AND (lease_until IS NULL OR lease_until<=?) "
                            "ORDER BY scheduled_at,id LIMIT 1", (KIND, now, now)).fetchone()
            if job is None:
                return None
            verdict = job_verdict(self, c, job, now=now)
            outcome = {'job_id': job['id'], 'outcome': verdict.decision, 'reason': verdict.reason}
            if verdict.decision == 'stale':
                c.execute("UPDATE scheduled_jobs SET state='stale',last_error_code=? WHERE id=?", (verdict.reason, job['id']))
            elif verdict.decision in ('expired', 'skip_progress'):
                code, slot = (('EXPIRED', 'expired') if verdict.decision == 'expired' else ('SKIPPED_RECENT_PROGRESS', 'skipped_progress'))
                _consume(c, job, slot, now)
                c.execute("UPDATE scheduled_jobs SET state='cancelled',last_error_code=?,lease_token=NULL,lease_until=NULL WHERE id=?", (code, job['id']))
            elif verdict.decision == 'fire':
                c.execute('SAVEPOINT job_handler')
                try:
                    handler(self, c, Fire(dict(job), verdict.task, verdict.settings, verdict.offsets, now, job['expires_at']))
                except Exception as exc:
                    c.execute('ROLLBACK TO job_handler')
                    c.execute('RELEASE job_handler')
                    code = exc.error_code if isinstance(exc, StorageError) else 'HANDLER_FAILED'
                    attempts = job['attempts'] + 1
                    if code == 'STALE_JOB':
                        c.execute("UPDATE scheduled_jobs SET state='stale',attempts=?,last_error_code=? WHERE id=?", (attempts, code, job['id']))
                    else:
                        c.execute("UPDATE scheduled_jobs SET state='retry_pending',attempts=?,last_error_code=?,lease_until=? WHERE id=?",
                                  (attempts, str(code), self.later(min(300, 5 * 2 ** min(attempts, 6))), job['id']))
                    outcome.update(outcome='retry' if code != 'STALE_JOB' else 'stale', reason=str(code))
                    return outcome
                c.execute('RELEASE job_handler')
                queued = c.execute('SELECT 1 FROM deliveries WHERE job_id=? AND team_id=?', (job['id'], job['team_id'])).fetchone()
                _consume(c, job, 'dispatched', now)
                c.execute("UPDATE scheduled_jobs SET state=?,dispatched_at=?,attempts=attempts+1,lease_token=NULL,lease_until=NULL WHERE id=?",
                          ('queued' if queued else 'completed', now, job['id']))
                outcome['delivery_queued'] = bool(queued)
            else:
                return None                            # 'wait' cannot happen for scheduled_at<=now; never loop on it
            return outcome
