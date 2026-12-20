"""Trusted, version-pinned snapshot of ONE P27-ended text meeting plus the actor's authorized task catalog (read-only).

Sources of truth (nothing else is read, nothing is written, no message body is copied):

* ``team_storage.meetings.meeting_inputs`` -- the only input contract: a FRESH live grant for exactly the one source, an ended
  meeting of that source, intact boundary messages, human non-deleted non-empty rows strictly between them, bots excluded.
  A truncated result is refused whole (a partial meeting is never analysed).
* ``meeting_ai.task_services.task_catalog`` (P52) -- the tasks this actor may act on whose every source lies inside the scope
  (exactly this one source), as keyed refs with title/status/owner/due; the version pins stay backend-side.
* ``team_storage.time_display.clock_for`` (P51) -- the team zone for display; raw instants are kept next to the display text.

Order of checks: scope shape -> grant type and ``grant.require(scope.source_ids)`` -> only THEN the first database read, so an
unauthorized caller cannot learn whether a meeting exists.

The snapshot id is a digest over team, actor, source, meeting id/version, source history version, every line (message id, author,
text, edit state), the person/mention mapping, the bot policy, the task catalog and the zone. Any change between build and use
(including a different actor/team/bot policy) makes ``require_current`` fail closed.
"""
from __future__ import annotations

from team_storage import meetings
from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError
from team_storage.time_display import clock_for
from team_storage.tool_operations import ExecutionScope
from .contract import MeetingAnalysisError, TrustedSnapshot, assemble_snapshot


def _meta(store, scope, meeting_id):
    source = scope.source_ids[0]
    with store.connection() as c:
        row = c.execute('SELECT version,start_message_id,end_message_id FROM meetings WHERE id=? AND team_id=? AND source_id=?',
                        (meeting_id, scope.team_id, source)).fetchone()
        src = c.execute('SELECT history_version FROM sources WHERE id=? AND team_id=?', (source, scope.team_id)).fetchone()
    if row is None or src is None:
        raise StorageError('NOT_FOUND')
    return row['version'], str(row['start_message_id']), str(row['end_message_id']), src[0]


def build_snapshot(store, scope, grant, meeting_id, *, bot_user_ids=(), limit=meetings.INPUT_LIMIT, operations=False):
    """Sync (call through ``asyncio.to_thread``). Raises ``StorageError`` (ACL / not found / not ended / evidence) from the
    storage contract unchanged, or ``MeetingAnalysisError`` for ``MEETING_TRUNCATED`` / ``STALE_SNAPSHOT``.

    ``operations=True`` (opt-in; off = byte-for-byte the earlier snapshot) also reads the DB-verified task operations made from THIS
    meeting's own messages (``team_storage.meeting_operations``: public evidence only) into the snapshot, and the snapshot id covers them."""
    if (not isinstance(scope, ExecutionScope) or scope.actor_kind != 'user' or len(scope.source_ids) != 1
            or type(meeting_id) is not str or not meeting_id or type(grant) is not SourceAccessResult
            or isinstance(bot_user_ids, (str, bytes))):
        raise StorageError('INVALID_ARGUMENT')
    grant.require(scope.source_ids)                  # BEFORE any read: no existence oracle for an unauthorized caller
    bots = tuple(str(b) for b in bot_user_ids)
    before = _meta(store, scope, meeting_id)
    got = meetings.meeting_inputs(store, scope, grant, meeting_id, bot_user_ids=bots, limit=limit)
    if got['truncated']:
        raise MeetingAnalysisError('MEETING_TRUNCATED')
    from meeting_ai.task_services import task_catalog       # lazy: keeps the pure contract importable without the task stack
    block, pins = task_catalog(store, scope)
    if before != _meta(store, scope, meeting_id):
        raise MeetingAnalysisError('STALE_SNAPSHOT', 'meeting changed while reading')
    clock = clock_for(store, scope)
    facts = None
    if operations is True:
        from team_storage import meeting_operations      # lazy: only the opt-in path touches the extra tables
        rows = meeting_operations.read(store, scope, [m['message_id'] for m in got['messages']])
        facts = [{**r, 'due': clock.format(r['due_at'], missing='') if r['due_at'] else None} for r in rows]
        if before != _meta(store, scope, meeting_id):
            raise MeetingAnalysisError('STALE_SNAPSHOT', 'meeting changed while reading')
    messages = [{'message_id': m['message_id'], 'author_id': m['author_id'], 'content': m['content'],
                 'created_at': m['created_at'], 'edited_at': m['edited_at'], 'time': clock.format(m['created_at'])}
                for m in got['messages']]
    tasks = []
    for item in block.get('items') or ():
        pin = pins.get(item['ref'])
        if pin is None:
            raise MeetingAnalysisError('SNAPSHOT_INVALID', 'catalog ref without pin')
        tasks.append({'ref': item['ref'], 'title': item['title'], 'status': item.get('status'), 'owner': item.get('owner'),
                      'due': item.get('due'), 'pin': pin})
    return assemble_snapshot(
        meeting_id=meeting_id, source_id=scope.source_ids[0], team_id=scope.team_id, actor_id=scope.actor_id,
        meeting_version=before[0], history_version=before[3], timezone=clock.zone or 'UTC', timezone_known=clock.known,
        messages=messages, tasks=tasks, tasks_complete=block.get('complete') is True, bot_user_ids=bots, operations=facts)


def require_current(store, scope, grant, snapshot, *, bot_user_ids=(), limit=meetings.INPUT_LIMIT):
    """Rebuild from live storage under a FRESH grant and require the SAME snapshot (id, team, actor, source) (sync).
    Fails closed when stale, revoked or bound to another actor/team."""
    if not isinstance(snapshot, TrustedSnapshot):
        raise MeetingAnalysisError('SNAPSHOT_INVALID')
    if (not isinstance(scope, ExecutionScope) or snapshot.team_id != scope.team_id or snapshot.actor_id != scope.actor_id
            or (scope.source_ids and snapshot.source_id not in scope.source_ids)):
        raise MeetingAnalysisError('STALE_SNAPSHOT', 'bound to another actor/team/source')
    fresh = build_snapshot(store, scope, grant, snapshot.meeting_id, bot_user_ids=bot_user_ids, limit=limit,
                           operations=snapshot.with_operations)
    if (fresh.snapshot_id != snapshot.snapshot_id or fresh.team_id != snapshot.team_id or fresh.actor_id != snapshot.actor_id
            or fresh.source_id != snapshot.source_id):
        raise MeetingAnalysisError('STALE_SNAPSHOT')
    return fresh
