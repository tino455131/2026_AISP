"""P30: the receipt ledger and the interval planner behind the daily summaries (storage only: no model, no Discord, no wording).

Everything is decided from structure: ids, canonical UTC instants, confirmed settings versions and the clock. See docs/daily-summary.md.

* ``record_receipt`` runs inside the ingestion transaction (``sqlite_api``): one immutable row per human, non-empty guild message,
  stamped inside the write lock and never below an already CLOSED window end, so a closed window can never gain a message. A receipt that
  cannot be written leaves a ``source_receipt_gaps`` marker in the same transaction (``mark_gap``); the planner repairs it first.
* ``plan_daily_summaries`` (the worker's ``schedule`` tick) writes contiguous, non-overlapping ``[window_start, window_end)`` rows per
  source on the grid of the confirmed ``daily_summary_time``, cut exactly at each settings ``effective_at``. Only CLOSED windows
  (``end <= now``) are written; a window is judged ``no_activity`` only after the ledger AND the message archive were really read.
  An idle tick is one read-only look per team (no write lock, no table scan): ``source_activity.scanned_through_at`` says what is done.
* Nothing is planned before ``launch_daily_summary`` (the P31 activation); a planned window with activity gets a ``scheduled_jobs`` row
  (kind ``daily_summary``) for the P31 worker. Nothing here sends or queues a message.
"""
import sqlite3
from bisect import bisect_right
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .common import StorageError, identity, utc
from .settings import minute

PLAN_RETRY_CODES = ('PLAN_SOURCE_UNAVAILABLE', 'PLAN_READ_FAILED', 'PLAN_LEDGER_INCOMPLETE')   # planner-owned; P31 uses its own codes
MAX_NEW_WINDOWS_PER_SOURCE = 400        # a very long outage catches up over several ticks (contiguity is kept)
MAX_REPAIRS_PER_PASS = 500
LOOKBACK = timedelta(days=3)
_RETRY_MARKS = ','.join('?' for _ in PLAN_RETRY_CODES)


def _dt(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def _names(c, *names):
    marks = ','.join('?' for _ in names)
    return {r[0] for r in c.execute(f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({marks})", names)}


def _columns(c, table):
    return {r[1] for r in c.execute(f'PRAGMA table_info({table})')}


def record_receipt(c, *, guild_id, message_id, origin, now, floor=None, stable=False):
    """Inside the caller's write transaction on the legacy connection ``c``: record the FIRST receipt of a stored message.

    -> True when this call wrote it. A no-op (False) for a database without the ledger or the legacy columns, for a message that is
    empty, deleted or unparsable (bot / webhook / attachment-only events never reach the store with text), for one older than ``floor``
    (a repair never imports history) and for one that already has its receipt (stable: a re-delivery, an edit or a backfill never moves
    it). The stamp is ``now`` lifted to the latest receipt and to the latest window that was CLOSED by a successful read (a retry
    window is not closed: its repaired receipt still lands inside it). Raises ``sqlite3.Error`` on a database fault (the caller marks a gap)."""
    if origin not in ('live', 'backfill'):
        raise StorageError('INVALID_ARGUMENT')
    have = _names(c, 'source_message_receipts', 'messages', 'daily_summary_windows')
    if not {'source_message_receipts', 'messages'} <= have:
        return False
    columns = _columns(c, 'messages')
    author = 'user_id' if 'user_id' in columns else 'author_id'
    if not {'message_id', 'guild_id', 'channel_id', 'content', 'created_at', 'deleted_at', author} <= columns:
        return False
    if c.execute('SELECT 1 FROM source_message_receipts WHERE guild_id=? AND message_id=?', (guild_id, message_id)).fetchone():
        return False
    if not stable and 'source_receipt_gaps' in _names(c, 'source_receipt_gaps') and c.execute(
            'SELECT 1 FROM source_receipt_gaps WHERE guild_id=? AND message_id=?', (guild_id, message_id)).fetchone():
        return False                        # an open marker owns this message's receipt time: a duplicate ingestion must not take it
    row = c.execute(f"SELECT channel_id,{author},created_at FROM messages WHERE message_id=? AND guild_id=? AND content<>'' "
                    "AND deleted_at IS NULL", (message_id, guild_id)).fetchone()
    if row is None or not isinstance(row[2], str):
        return False
    try:
        created = utc(row[2])
    except StorageError:
        return False                       # an unparsable / naive timestamp can never be placed on the grid
    if floor is not None and created < floor:
        return False
    stamp = utc(now)
    if not stable:                          # live ingestion keeps receipt times monotonic; a repair keeps its marker's own ``noted_at``
        top = c.execute('SELECT MAX(first_received_at) FROM source_message_receipts WHERE guild_id=?', (guild_id,)).fetchone()[0]
        if top and top > stamp:
            stamp = top
    if 'daily_summary_windows' in have:
        # the closed floor is THIS source's: another channel's closed window must never shift this message into the next interval
        closed = c.execute("SELECT w.window_end FROM daily_summary_windows w JOIN sources s ON s.id=w.source_id AND s.team_id=w.team_id "
                           "WHERE w.team_id=? AND s.channel_id=? AND NOT (w.state='retry_pending' AND w.read_complete=0) "
                           "ORDER BY w.window_end DESC LIMIT 1", (identity('guild', str(guild_id)), str(row[0]))).fetchone()
        if closed and utc(closed[0]) > stamp:
            stamp = utc(closed[0])
    return c.execute('INSERT OR IGNORE INTO source_message_receipts(guild_id,channel_id,message_id,author_id,created_at,first_received_at,origin) '
                     'VALUES (?,?,?,?,?,?,?)', (guild_id, row[0], message_id, row[1], created, stamp, origin)).rowcount == 1


def mark_gap(c, *, guild_id, message_id, channel_id, origin, noted_at):
    """The transactional retry marker of a receipt that could not be written (same transaction as the message)."""
    c.execute('INSERT OR IGNORE INTO source_receipt_gaps(guild_id,message_id,channel_id,origin,noted_at) VALUES (?,?,?,?,?)',
              (guild_id, message_id, channel_id, origin, utc(noted_at)))


def _instants(zone, minutes, lo, hi):
    """The local daily instants (UTC datetimes) in ``(lo, hi]``. A nonexistent local time (spring forward) moves forward by the gap
    and an ambiguous one takes its first occurrence (``fold=0``); instants stay strictly increasing even across a skipped date."""
    tz = ZoneInfo(zone)
    day, last = lo.astimezone(tz).date() - timedelta(days=1), hi.astimezone(tz).date() + timedelta(days=1)
    out, previous = [], None
    while day <= last:
        instant = datetime.combine(day, time(*divmod(minutes, 60)), tzinfo=tz).astimezone(timezone.utc)
        if previous is None or instant > previous:
            out.append(instant)
            previous = instant
        day += timedelta(days=1)
    return [i for i in out if lo < i <= hi]


def _previous_boundary(version, reference):
    found = _instants(version['timezone'], minute(version['daily_summary_time']), _dt(reference) - LOOKBACK, _dt(reference))
    if not found:
        raise StorageError('PLAN_SETTINGS_INVALID')
    return utc(found[-1])


def window_base(c):
    """The ONE eligibility clause of a window (``FROM ... WHERE ...`` with the 7 parameters guild, channel, floor, floor, start, floor, end):
    used by the planner's count AND by the P31 worker's frozen read, so they can never disagree. Raises ``sqlite3.OperationalError`` when the
    ledger or the archive is unavailable."""
    have = _names(c, 'messages', 'source_message_receipts', 'deleted_messages')
    if not {'messages', 'source_message_receipts'} <= have:
        raise sqlite3.OperationalError('message archive or receipt ledger unavailable')
    invalid = ' AND m.invalidated_at IS NULL' if 'invalidated_at' in _columns(c, 'messages') else ''
    tomb = (' AND NOT EXISTS (SELECT 1 FROM deleted_messages d WHERE d.guild_id=r.guild_id AND d.message_id=r.message_id)'
            if 'deleted_messages' in have else '')
    return ("FROM source_message_receipts r JOIN messages m ON m.guild_id=r.guild_id AND m.message_id=r.message_id AND m.channel_id=r.channel_id "
            "WHERE r.guild_id=? AND r.channel_id=? AND r.created_at>=? AND max(r.first_received_at,?)>=? AND max(r.first_received_at,?)<? "
            "AND m.content<>'' AND m.deleted_at IS NULL" + invalid + tomb)


def _count_activity(c, guild_id, channel_id, floor, start, end):
    """Complete read of one source's interval from the receipt ledger joined to the message archive -> ``(count, latest)``; ``latest`` is
    ``(message_id, created_at)`` of the newest counted message. Counted: human (ledger), non-empty, not deleted / invalidated /
    tombstoned in the archive, created at/after the floor, first received (clamped up to the floor for a pre-launch receipt) in
    ``[start, end)``. A missing ledger or archive RAISES (``sqlite3.OperationalError``): an unreadable source is never "empty"."""
    base = window_base(c)
    args = (guild_id, int(channel_id), floor, floor, start, floor, end)
    found = c.execute('SELECT COUNT(*) ' + base, args).fetchone()[0]
    if not found:
        return 0, None
    newest = c.execute('SELECT r.message_id,r.created_at ' + base + ' ORDER BY max(r.first_received_at,?) DESC, r.message_id DESC LIMIT 1',
                       args + (floor,)).fetchone()
    return found, (str(newest[0]), newest[1])


def _versions(c, team, now):
    versions = []
    for r in c.execute('SELECT * FROM team_settings WHERE team_id=?', (team,)):
        row = dict(r)
        row['eff'] = utc(row['effective_at'])
        if row['eff'] <= now:               # a future effective time is never planned
            versions.append(row)
    versions.sort(key=lambda v: (v['eff'], v['version']))
    return versions


class DailySummaryMixin:
    def launch_daily_summary(self):
        """One-time, idempotent cutover (the worker's launch command only, at the P31 activation). -> {'launched_at','created'}."""
        with self.connection(write=True) as c:
            row = c.execute('SELECT launched_at FROM daily_summary_launch WHERE id=1').fetchone()
            if row:
                return {'launched_at': row[0], 'created': False}
            now = self.now()
            c.execute('INSERT INTO daily_summary_launch(id,launched_at) VALUES (1,?)', (now,))
            return {'launched_at': now, 'created': True}

    def plan_daily_summaries(self):
        """The worker's planning pass: idempotent, safe from any number of workers (the write lock and the unique window key serialise).
        A team with nothing due costs one short READ-ONLY look (``idle``): no write lock, no scan. -> counts and fixed codes only."""
        summary = {'launched': False, 'teams': 0, 'idle': 0, 'created': 0, 'pending': 0, 'no_activity': 0, 'retry_pending': 0,
                   'recovered': 0, 'errors': 0, 'error_codes': []}
        with self.connection() as c:
            if not c.execute('SELECT 1 FROM daily_summary_launch WHERE id=1').fetchone():
                return summary
            summary['launched'] = True
            teams = [r[0] for r in c.execute("SELECT id FROM teams WHERE state='active' ORDER BY id")]
        for team in teams:
            try:
                with self.connection() as c:
                    due = self._needs_plan(c, team, self.now())
            except Exception:               # cannot tell: take the write path, which reports a fixed code
                due = True
            if not due:
                summary['idle'] += 1
                continue
            counts = {'created': 0, 'pending': 0, 'no_activity': 0, 'retry_pending': 0, 'recovered': 0, 'errors': 0, 'codes': set()}
            try:
                with self.connection(write=True) as c:
                    planned = self._plan_team(c, team, self.now(), counts)
            except Exception as exc:        # one team can never starve another; the whole team transaction is rolled back
                summary['errors'] += 1
                summary['error_codes'].append(str(getattr(exc, 'error_code', 'PLAN_FAILED')))
                continue
            summary['teams'] += 1 if planned else 0
            for key in ('created', 'pending', 'no_activity', 'retry_pending', 'recovered', 'errors'):
                summary[key] += counts[key]
            summary['error_codes'].extend(sorted(counts['codes']))
        summary['error_codes'] = sorted(set(summary['error_codes']))
        return summary

    def _needs_plan(self, c, team, now):
        """Read-only: is anything due for this team? True for a first plan, an open receipt gap, a planner retry window, or any live source
        whose ``scanned_through_at`` is behind the newest cut. All lookups are keyed (PK / index) - nothing scans messages or windows."""
        versions = _versions(c, team, now)
        if not versions:
            return False
        anchor = c.execute('SELECT floor_at FROM daily_summary_anchors WHERE team_id=?', (team,)).fetchone()
        if anchor is None:
            return True
        guild = int(c.execute('SELECT guild_id FROM teams WHERE id=?', (team,)).fetchone()[0])
        if c.execute('SELECT 1 FROM source_receipt_gaps WHERE guild_id=? LIMIT 1', (guild,)).fetchone():
            return True
        if c.execute(f"SELECT 1 FROM daily_summary_windows WHERE team_id=? AND state='retry_pending' AND last_error_code IN ({_RETRY_MARKS}) LIMIT 1",
                     (team, *PLAN_RETRY_CODES)).fetchone():
            return True
        newest = self._cuts(versions, utc(anchor[0]), now)[-1]
        return c.execute("SELECT 1 FROM sources s LEFT JOIN source_activity a ON a.team_id=s.team_id AND a.source_id=s.id "
                         "WHERE s.team_id=? AND s.availability IN ('present','unknown') AND (a.scanned_through_at IS NULL OR a.scanned_through_at<?) LIMIT 1",
                         (team, newest)).fetchone() is not None

    def _plan_team(self, c, team, now, counts):
        versions = _versions(c, team, now)
        if not versions:
            return False                    # a team without confirmed settings is skipped
        guild = int(c.execute('SELECT guild_id FROM teams WHERE id=?', (team,)).fetchone()[0])
        try:
            floor = self._anchor(c, team, guild, versions, now)
            cuts = self._cuts(versions, floor, now)
        except StorageError:
            raise
        except (ValueError, KeyError, TypeError) as exc:       # unknown zone / malformed time in a confirmed settings row
            raise StorageError('PLAN_SETTINGS_INVALID') from exc
        open_gaps = self._repair_gaps(c, guild, floor)          # repaired BEFORE any window is read; an open gap of a CHANNEL means "cannot read it yet"
        for source in [dict(r) for r in c.execute("SELECT * FROM sources WHERE team_id=? AND availability IN ('present','unknown') ORDER BY id", (team,))]:
            mine = {'created': 0, 'pending': 0, 'no_activity': 0, 'retry_pending': 0, 'recovered': 0}
            c.execute('SAVEPOINT plan_source')
            try:
                self._plan_source(c, team, guild, source, versions, cuts, floor, mine, str(source['channel_id']) not in open_gaps)
            except Exception as exc:        # one source never blocks another; its own writes are rolled back, the others stay
                c.execute('ROLLBACK TO plan_source')
                counts['errors'] += 1
                counts['codes'].add(str(getattr(exc, 'error_code', 'PLAN_SOURCE_FAILED')))
            else:
                for key, value in mine.items():
                    counts[key] += value
            c.execute('RELEASE plan_source')
        return True

    @staticmethod
    def _repair_gaps(c, guild, floor):
        """Write the receipts that the ingestion path could not (marker -> receipt, stamped from the marker's own ``noted_at``) and drop the
        marker; an ineligible one (deleted, emptied, older than the floor) just loses its marker. Channel by channel: a persistent fault in one
        channel stops THAT channel's pass (bounded work) and can never starve another channel's repair. -> the set of channel ids (text)
        that still have an open marker; every other channel is readable."""
        for (channel,) in c.execute('SELECT DISTINCT channel_id FROM source_receipt_gaps WHERE guild_id=? ORDER BY channel_id', (guild,)).fetchall():
            for row in c.execute('SELECT message_id,origin,noted_at FROM source_receipt_gaps WHERE guild_id=? AND channel_id=? ORDER BY noted_at,message_id LIMIT ?',
                                 (guild, channel, MAX_REPAIRS_PER_PASS)).fetchall():
                c.execute('SAVEPOINT repair_gap')
                try:
                    record_receipt(c, guild_id=guild, message_id=row['message_id'], origin=row['origin'], now=row['noted_at'], floor=floor, stable=True)
                    c.execute('DELETE FROM source_receipt_gaps WHERE guild_id=? AND message_id=?', (guild, row['message_id']))
                except sqlite3.Error:
                    c.execute('ROLLBACK TO repair_gap')
                    c.execute('RELEASE repair_gap')
                    break
                c.execute('RELEASE repair_gap')
        return {str(r[0]) for r in c.execute('SELECT DISTINCT channel_id FROM source_receipt_gaps WHERE guild_id=?', (guild,))}

    def _anchor(self, c, team, guild, versions, now):
        row = c.execute('SELECT floor_at FROM daily_summary_anchors WHERE team_id=?', (team,)).fetchone()
        if row:
            return utc(row[0])
        launch = utc(c.execute('SELECT launched_at FROM daily_summary_launch WHERE id=1').fetchone()[0])
        reference = max(launch, versions[0]['eff'])
        version = [v for v in versions if v['eff'] <= reference][-1]
        floor = max(_previous_boundary(version, reference), version['eff'])
        seeded = self._seed(c, guild, floor)
        self.insert(c, 'daily_summary_anchors', team_id=team, floor_at=floor, reference_at=reference, settings_version=version['version'],
                    seeded_messages=seeded, created_at=now)
        return floor

    @staticmethod
    def _seed(c, guild, floor):
        """Once per team: the stored, eligible messages of the OPEN first interval that have no receipt yet (written before the ledger
        existed) get a ``seed`` receipt stamped with their own ``created_at`` (>= floor; no earlier receipt is known and no window exists yet,
        so a first plan delayed over several cuts still places each message in the interval it was created in). A message with an open
        gap marker is skipped (its actual receipt time is preserved). Anything created before the floor is never imported."""
        if 'messages' not in _names(c, 'messages'):
            return 0
        columns = _columns(c, 'messages')
        author = 'user_id' if 'user_id' in columns else 'author_id'
        if not {'message_id', 'guild_id', 'channel_id', 'content', 'created_at', 'deleted_at', author} <= columns:
            return 0
        prefix = (_dt(floor) - timedelta(days=1)).strftime('%Y-%m-%d')      # coarse text prefilter only; the exact test is below
        seeded = 0
        rows = c.execute(f"SELECT message_id,channel_id,{author},created_at FROM messages WHERE guild_id=? AND content<>'' AND deleted_at IS NULL "
                         "AND substr(created_at,1,10)>=? AND NOT EXISTS (SELECT 1 FROM source_receipt_gaps g WHERE g.guild_id=messages.guild_id "
                         "AND g.message_id=messages.message_id)", (guild, prefix)).fetchall()      # a marked gap keeps its own stable stamp (repair)
        for message_id, channel_id, user_id, created in rows:
            try:
                created = utc(created)
            except StorageError:
                continue
            if created >= floor:
                seeded += c.execute('INSERT OR IGNORE INTO source_message_receipts(guild_id,channel_id,message_id,author_id,created_at,'
                                    "first_received_at,origin) VALUES (?,?,?,?,?,?,'seed')", (guild, channel_id, message_id, user_id, created, created)).rowcount
        return seeded

    @staticmethod
    def _cuts(versions, floor, now):
        """Ascending boundaries ``floor = cuts[0] < ... <= now``: the confirmed daily instants of each settings version while it is in
        force, plus one cut exactly at each later version's effective time (the split)."""
        cuts = {floor}
        for i, version in enumerate(versions):
            end = versions[i + 1]['eff'] if i + 1 < len(versions) else None
            low = max(version['eff'], floor)
            if i > 0 and version['eff'] > floor:
                cuts.add(version['eff'])
            for instant in _instants(version['timezone'], minute(version['daily_summary_time']), _dt(low), _dt(now)):
                stamp = utc(instant)
                if end is None or stamp < end:
                    cuts.add(stamp)
        return sorted(c for c in cuts if floor <= c <= now)

    @staticmethod
    def _first_index(c, guild, source, cuts, floor):
        """Where a source with no window yet starts: the interval of ``min(source.created_at, its first eligible receipt)`` (a source row
        registered AFTER its first message must not lose that message), never before the floor."""
        reference = utc(source['created_at'])
        early = c.execute('SELECT first_received_at FROM source_message_receipts WHERE guild_id=? AND channel_id=? AND first_received_at>=? '
                          'AND first_received_at<? AND created_at>=? ORDER BY first_received_at LIMIT 1',
                          (guild, int(source['channel_id']), floor, reference, floor)).fetchone()
        if early:
            reference = early[0]
        return max(bisect_right(cuts, reference) - 1, 0)

    def _plan_source(self, c, team, guild, source, versions, cuts, floor, counts, ledger_ok):
        last = c.execute("SELECT window_end FROM daily_summary_windows WHERE team_id=? AND source_id=? AND state<>'superseded' "
                         "ORDER BY window_start DESC LIMIT 1", (team, source['id'])).fetchone()
        if last is not None:
            last = utc(last[0])
            if last not in cuts:
                raise StorageError('PLAN_GRID_MISMATCH')
            first = cuts.index(last)
        else:
            first = self._first_index(c, guild, source, cuts, floor)
        starts = [v['eff'] for v in versions]
        # the same interval is retried after a planner-owned failure (never skipped, never recorded as "no activity")
        for row in [dict(r) for r in c.execute(
                f"SELECT * FROM daily_summary_windows WHERE team_id=? AND source_id=? AND state='retry_pending' AND read_complete=0 "
                f"AND artifact_id IS NULL AND last_error_code IN ({_RETRY_MARKS}) ORDER BY window_start", (team, source['id'], *PLAN_RETRY_CODES))]:
            state, code, latest = self._read(c, guild, source, floor, row['window_start'], row['window_end'], ledger_ok)
            if state != 'retry_pending' or code != row['last_error_code']:
                c.execute("UPDATE daily_summary_windows SET state=?,read_complete=?,last_error_code=? WHERE id=? AND state='retry_pending' AND artifact_id IS NULL",
                          (state, 1 if state == 'no_activity' else 0, code, row['id']))
                self._job(c, team, row, source, state)
                if state != 'retry_pending':
                    self._activity(c, team, source['id'], row['window_end'], latest)
                counts['recovered'] += 1
                counts[state] += 1
        stop = min(len(cuts) - 1, first + MAX_NEW_WINDOWS_PER_SOURCE)
        for k in range(first, stop):
            start, end = cuts[k], cuts[k + 1]
            state, code, latest = self._read(c, guild, source, floor, start, end, ledger_ok)
            row = {'id': identity(team, 'daily-summary-window', source['id'], start, end), 'window_start': start, 'window_end': end,
                   'settings_version': versions[bisect_right(starts, start) - 1]['version']}
            self.insert(c, 'daily_summary_windows', id=row['id'], team_id=team, source_id=source['id'], settings_version=row['settings_version'],
                        window_start=start, window_end=end, state=state, read_complete=1 if state == 'no_activity' else 0, last_error_code=code)
            self._job(c, team, row, source, state)
            if state != 'retry_pending':
                self._activity(c, team, source['id'], end, latest)
            counts['created'] += 1
            counts[state] += 1
        # the source is "scanned through" the newest cut only when it is readable and nothing of it waits for a retry
        if (ledger_ok and source['availability'] == 'present' and not c.execute(
                f"SELECT 1 FROM daily_summary_windows WHERE team_id=? AND source_id=? AND state='retry_pending' AND last_error_code IN ({_RETRY_MARKS}) LIMIT 1",
                (team, source['id'], *PLAN_RETRY_CODES)).fetchone()):
            self._activity(c, team, source['id'], cuts[stop] if stop > first else cuts[-1], None)

    def _read(self, c, guild, source, floor, start, end, ledger_ok):
        if not ledger_ok:
            return 'retry_pending', 'PLAN_LEDGER_INCOMPLETE', None
        return self._judge(c, guild, source, floor, start, end)

    @staticmethod
    def _judge(c, guild, source, floor, start, end):
        """-> (state, code, latest): 'pending' (activity, waits for the P31 reader), 'no_activity' (ledger and archive were really read and
        hold nothing) or 'retry_pending' with a planner code that says why the read was not possible."""
        if source['availability'] != 'present':
            return 'retry_pending', 'PLAN_SOURCE_UNAVAILABLE', None
        try:
            found, latest = _count_activity(c, guild, source['channel_id'], floor, start, end)
        except sqlite3.Error:
            return 'retry_pending', 'PLAN_READ_FAILED', None
        return ('pending' if found else 'no_activity'), None, latest

    @staticmethod
    def _activity(c, team, source_id, through, latest):
        """Maintain ``source_activity`` (monotonic): ``scanned_through_at`` after a successful complete read, and the newest member message
        (id, Discord time) seen by one. The receipt ledger stays authoritative; this is the cheap per-source summary of it."""
        c.execute("INSERT INTO source_activity(team_id,source_id,last_member_message_id,last_member_message_at,scanned_through_at) VALUES (?,?,?,?,?) "
                  "ON CONFLICT(team_id,source_id) DO UPDATE SET "
                  "scanned_through_at=CASE WHEN source_activity.scanned_through_at IS NULL OR excluded.scanned_through_at>source_activity.scanned_through_at "
                  "THEN excluded.scanned_through_at ELSE source_activity.scanned_through_at END,"
                  "last_member_message_id=CASE WHEN excluded.last_member_message_at IS NOT NULL AND (source_activity.last_member_message_at IS NULL "
                  "OR excluded.last_member_message_at>=source_activity.last_member_message_at) THEN excluded.last_member_message_id "
                  "ELSE source_activity.last_member_message_id END,"
                  "last_member_message_at=CASE WHEN excluded.last_member_message_at IS NOT NULL AND (source_activity.last_member_message_at IS NULL "
                  "OR excluded.last_member_message_at>=source_activity.last_member_message_at) THEN excluded.last_member_message_at "
                  "ELSE source_activity.last_member_message_at END",
                  (team, source_id, latest[0] if latest else None, latest[1] if latest else None, through))

    def _job(self, c, team, window, source, state):
        if state == 'pending':
            c.execute("INSERT OR IGNORE INTO scheduled_jobs(id,team_id,kind,source_id,settings_version,scheduled_at,state,dedupe_key) "
                      "VALUES (?,?,'daily_summary',?,?,?,'queued',?)",
                      (window['id'], team, source['id'], window['settings_version'], window['window_end'], 'daily:' + window['id']))
