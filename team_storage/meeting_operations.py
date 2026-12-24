"""Verified task operations that were made FROM one meeting's own messages (read-only facts for the TOOL03 model input).

Typical flow this exists for: a member types a wrong name, the leader then explicitly @'s the right teammate (or Replies with it),
the task is saved DURING the meeting. The summary must know the resolved owner and the saved assignment and must not ask again.

Only PUBLIC evidence is read, never matched by wording or title, and only the real shapes the writers produce:

* ``assigned``: the task's public ``assignment_source_ref_id`` is a ``source_refs`` row of THIS source whose message is one of the
  meeting's own. (``assignment_event_key`` is ``directive:<root>``, not a message, so it never links anything.) The cited lines are that
  message plus the task's ``resource_evidence`` messages of this source. A task linked ONLY by a later change is never "assigned".
* ``changed``: an applied ``task_changes`` row whose public ``command_event_key`` is ``tool-update:message:<id>`` of a meeting message
  (the direct TOOL06 command, reason ``tool_update:<action>[:<role>]``), or whose own resource evidence (the proposer's message of an
  approved P53/P63 proposal, reason ``change_approved:<action>``) is a meeting message. Unknown reasons are skipped.
* every fact is bound to the task's state AT THAT EVENT, never the current row: every assignment records its own ``task_changes`` row
  0 -> 1 (empty before-image, the new task as after-image), so an ``assigned`` fact takes THAT ``after_json`` (an older record without it:
  the earliest change's ``before_json``; a never-changed task: the row itself); a ``changed`` fact takes its own ``after_json``. Only the
  whitelisted ``owner_user_id`` / ``due_at`` / ``status`` / ``title`` are read out of those records, so a later owner, status or rename
  never leaks into an older fact.
* the task's resource must be ``source_readers`` visible (no private owner) and live in EXACTLY this one source; so must the change's
  resource; a private ``assignment_evidence_id`` / ``command_evidence_id`` (a DM command) is never exposed.

The caller (snapshot builder) already holds the fresh live grant for exactly this source and the actor-scoped task catalog; this module
only reports what the rows say. Sync: call through ``asyncio.to_thread``.
"""
from __future__ import annotations

import json

CHANGE_ACTIONS = ('reassign', 'change_deadline', 'cancel', 'reopen', 'complete')
STATUSES = ('not_started', 'in_progress', 'blocked', 'completed', 'cancelled')
REASON_PREFIXES = ('tool_update', 'change_approved')
EVENT_PREFIX = 'tool-update:message:'
LIMIT = 30
_PUBLIC = """r.visibility='source_readers' AND r.private_owner_user_id IS NULL
  AND EXISTS (SELECT 1 FROM resource_sources rs WHERE rs.resource_id=t.id AND rs.team_id=t.team_id AND rs.source_id=:source)
  AND NOT EXISTS (SELECT 1 FROM resource_sources rs WHERE rs.resource_id=t.id AND rs.team_id=t.team_id AND rs.source_id<>:source)"""
_ASSIGNED = """SELECT t.id, t.title, t.owner_user_id, t.due_at, t.status, t.assignment_source_ref_id AS ref_id
FROM tasks t JOIN resources r ON r.id=t.id AND r.team_id=t.team_id
WHERE t.team_id=:team AND t.assignment_evidence_id IS NULL AND """ + _PUBLIC + """
  AND t.assignment_source_ref_id IN (SELECT id FROM source_refs WHERE team_id=:team AND source_id=:source
                                     AND message_id IN (SELECT value FROM json_each(:mids)))
ORDER BY t.assigned_at, t.id LIMIT :limit"""
_FIRST_STATE = """SELECT task_id, old_version, before_json, after_json FROM task_changes WHERE team_id=:team
AND task_id IN (SELECT value FROM json_each(:rids)) ORDER BY task_id, old_version, changed_at"""
_EVIDENCE = """SELECT re.resource_id AS rid, sr.message_id AS mid, sr.id AS sid FROM resource_evidence re
JOIN source_refs sr ON sr.id=re.source_ref_id AND sr.team_id=re.team_id
WHERE re.team_id=:team AND re.source_id=:source AND re.resource_id IN (SELECT value FROM json_each(:rids))
  AND sr.message_id IN (SELECT value FROM json_each(:mids))"""
_REFS = """SELECT id, message_id AS mid FROM source_refs WHERE team_id=:team AND source_id=:source
AND id IN (SELECT value FROM json_each(:refs)) AND message_id IN (SELECT value FROM json_each(:mids))"""
_CHANGED = """SELECT ch.id AS cid, ch.reason, ch.command_event_key AS event_key, ch.after_json, t.id, t.title
FROM task_changes ch JOIN tasks t ON t.id=ch.task_id AND t.team_id=ch.team_id JOIN resources r ON r.id=t.id AND r.team_id=t.team_id
JOIN resources rc ON rc.id=ch.id AND rc.team_id=ch.team_id
WHERE ch.team_id=:team AND ch.command_evidence_id IS NULL AND rc.visibility='source_readers' AND rc.private_owner_user_id IS NULL
  AND EXISTS (SELECT 1 FROM resource_sources rs WHERE rs.resource_id=ch.id AND rs.team_id=ch.team_id AND rs.source_id=:source)
  AND NOT EXISTS (SELECT 1 FROM resource_sources rs WHERE rs.resource_id=ch.id AND rs.team_id=ch.team_id AND rs.source_id<>:source)
  AND """ + _PUBLIC + """
  AND (ch.command_event_key IN (SELECT value FROM json_each(:keys))
       OR EXISTS (SELECT 1 FROM resource_evidence re JOIN source_refs sr ON sr.id=re.source_ref_id AND sr.team_id=re.team_id
                  WHERE re.resource_id=ch.id AND re.team_id=ch.team_id AND re.source_id=:source
                    AND sr.message_id IN (SELECT value FROM json_each(:mids))))
ORDER BY ch.changed_at, ch.id LIMIT :limit"""


def _event_message(key):
    """``tool-update:message:<id>`` -> id (the fixed public event-key shape of the direct TOOL06 command), else None."""
    key = str(key or '')
    tail = key[len(EVENT_PREFIX):] if key.startswith(EVENT_PREFIX) else ''
    return tail if tail.isascii() and tail.isdecimal() else None


def _action(reason):
    """The change action out of a BACKEND-authored reason code (``tool_update:<action>[:<role>]`` / ``change_approved:<action>``), else
    None (unsupported: the change is skipped). Not user text."""
    parts = str(reason or '').split(':')
    return parts[1] if len(parts) >= 2 and parts[0] in REASON_PREFIXES and parts[1] in CHANGE_ACTIONS else None


def _state(blob):
    """The whitelisted event-time state out of a stored before/after record: ``{'owner_user_id','due_at','status'}`` (each None when
    absent or malformed). Nothing else of the record is ever read."""
    try:
        data = json.loads(blob)
    except (TypeError, ValueError):
        data = None
    data = data if isinstance(data, dict) else {}
    owner, due, status, title = str(data.get('owner_user_id') or ''), data.get('due_at'), data.get('status'), data.get('title')
    return {'owner_user_id': owner if owner.isascii() and owner.isdecimal() else None,
            'due_at': due if isinstance(due, str) and 0 < len(due) <= 40 else None,
            'status': status if status in STATUSES else None,
            'title': title if isinstance(title, str) else ''}


def read_in(c, team_id, source_id, message_ids, *, limit=LIMIT, refs=False):
    """The reader on the CALLER's connection ``c`` (one transaction with whatever else the caller proves). -> the rows described at
    ``read``. ``refs=True`` adds ``ref_ids`` to every row: the ``source_refs`` ids (assignment link + resource evidence) the fact stands
    on, so a caller that holds the CURRENT message digests can prove each original is still intact. The default output is unchanged."""
    ids = sorted({str(m) for m in message_ids})
    if not ids:
        return []
    base = {'team': team_id, 'source': source_id, 'mids': json.dumps(ids),
            'keys': json.dumps([EVENT_PREFIX + m for m in ids]), 'limit': int(limit)}
    mine = set(ids)
    out = []
    tasks = c.execute(_ASSIGNED, base).fetchall()
    changes = c.execute(_CHANGED, base).fetchall()
    evidence, evidence_refs = {}, {}
    owners = [t['id'] for t in tasks] + [ch['cid'] for ch in changes]
    if owners:
        for row in c.execute(_EVIDENCE, {**base, 'rids': json.dumps(owners)}).fetchall():
            evidence.setdefault(row['rid'], set()).add(str(row['mid']))
            evidence_refs.setdefault(row['rid'], set()).add(row['sid'])
    linked = {}
    refs_of = {t['ref_id'] for t in tasks if t['ref_id']}
    if refs_of:
        message_of = {row['id']: str(row['mid']) for row in c.execute(_REFS, {**base, 'refs': json.dumps(sorted(refs_of))}).fetchall()}
        for t in tasks:                                  # several tasks may share ONE source ref: every one of them is linked
            if t['ref_id'] in message_of:
                linked[t['id']] = message_of[t['ref_id']]
    first = {}
    if tasks:
        for row in c.execute(_FIRST_STATE, {**base, 'rids': json.dumps([t['id'] for t in tasks])}).fetchall():
            if row['task_id'] not in first:
                # every assignment records its own change row 0 -> 1 with an EMPTY before-image and the new task as the after-image:
                # that after-image is the state AT the assignment. Without such a row the earliest later change's before-image is.
                first[row['task_id']] = row['after_json'] if row['old_version'] == 0 else row['before_json']
    for t in tasks:
        lines = set(evidence.get(t['id'], ())) | ({linked[t['id']]} if t['id'] in linked else set())
        if t['id'] not in linked or not lines:
            continue                                     # only the real assignment link makes a task "assigned"
        # the state AT the assignment (owner / due / status / title as recorded then), or the row itself while it was never changed
        was = _state(first[t['id']] if t['id'] in first else
                     json.dumps({'owner_user_id': t['owner_user_id'], 'due_at': t['due_at'], 'status': t['status'], 'title': t['title']}))
        row = {'kind': 'assigned', 'action': None, 'message_ids': sorted(lines), 'task_id': t['id'], **was}
        if refs:
            row['ref_ids'] = sorted(({t['ref_id']} if t['ref_id'] else set()) | evidence_refs.get(t['id'], set()))
        out.append(row)
    for ch in changes:
        action, made = _action(ch['reason']), _event_message(ch['event_key'])
        lines = set(evidence.get(ch['cid'], ())) | ({made} if made in mine else set())
        if action is None or not lines:
            continue                                     # an unsupported reason, or no public link to this meeting's messages
        row = {'kind': 'changed', 'action': action, 'message_ids': sorted(lines), 'task_id': ch['id'], **_state(ch['after_json'])}
        if refs:
            row['ref_ids'] = sorted(evidence_refs.get(ch['cid'], set()))
        out.append(row)
    return out[:limit]


def read(store, scope, message_ids, *, limit=LIMIT):
    """-> list of ``{'kind': 'assigned'|'changed', 'action', 'message_ids', 'task_id', 'title', 'owner_user_id', 'due_at', 'status'}`` with
    the owner / due / status AT THE EVENT. ``message_ids`` are the meeting's own (already authorized, intact) message ids; ``scope`` has
    exactly one source."""
    if len(scope.source_ids) != 1:
        return []
    with store.connection() as c:
        return read_in(c, scope.team_id, scope.source_ids[0], message_ids, limit=limit)
