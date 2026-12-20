"""P0-B: ONE message -> several tasks / proposals, through the existing task and proposal machinery (no schema change).

Identity. One origin message already has ONE root (``task_proposals.command_key``). A message that is split into several jobs gets
one CHILD root per job: ``<root>:b<start>-<end>``, where ``start``/``end`` are the character offsets of that job's verbatim title
fragment inside the stored original (a unique, distinct source anchor the trusted ingress validated; never an interpreted title, never a
model id, never an index). ``task_proposals.commit_proposal(slot=)`` / ``task_origin.commit_assignment(slot=)`` derive the child
``candidate_key`` / ``directive:<root>:<slot>`` / task id from it, so every entry (channel, meeting, approval) reaches the SAME rows.

Frozen manifest. The first group commit of an origin message seals ONE ``operation_requests`` row (``task_batch_manifest_v1``) holding
the origin's slot set and the digest of the original. It is the trusted idempotency anchor:

* a later group of the same message must carry exactly that slot set and digest, else ``VERSION_CONFLICT`` (a model that splits the
  message differently later never duplicates, replaces or adds children; an edited original already fails on the evidence check);
* a child can only be written for a slot of the manifest (``require_slot``), so a forged / unfrozen slot never persists;
* single and batch never mix: an origin that already has a single task / proposal can not be frozen (``freeze``), and once frozen the
  single writers refuse the plain root (``assert_unbatched``; ``task_origin`` reports ``conflict``).

Nothing in this module reads a title or any message text.
"""
import hmac
import json
import re

from .common import StorageError, canonical, identity
from .private_chat import private_digest

MANIFEST_TOOL = 'task_batch_manifest_v1'
MANIFEST_PREFIX = 'task-batch-manifest:'
SLOT = re.compile(r'b([0-9]{1,6})-([0-9]{1,6})')
MAX_ITEMS = 8
MAX_POSITION = 200000
# per-item refusals that must roll the WHOLE group back (the evidence / authority itself is no longer valid)
ABORT = frozenset({'INVALID_EVIDENCE', 'HISTORY_CHANGED', 'STALE_JOB', 'ROLE_REQUIRED', 'PERMISSION_UNVERIFIED'})


def slot_of(start, end):
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= MAX_POSITION:
        raise StorageError('INVALID_ARGUMENT')
    return 'b%d-%d' % (start, end)


def span_of(slot):
    m = SLOT.fullmatch(slot) if isinstance(slot, str) else None
    if m is None or not int(m.group(1)) < int(m.group(2)) <= MAX_POSITION:
        raise StorageError('INVALID_EVIDENCE')
    return int(m.group(1)), int(m.group(2))


def check_slots(slots):
    """-> the sorted slot list, or INVALID_ARGUMENT: 1..MAX_ITEMS distinct, NON-OVERLAPPING anchors (distinct source support)."""
    slots = sorted(set(slots), key=lambda s: span_of(s))
    if not 1 <= len(slots) <= MAX_ITEMS:
        raise StorageError('INVALID_ARGUMENT')
    spans = [span_of(s) for s in slots]
    if any(a[1] > b[0] for a, b in zip(spans, spans[1:])):
        raise StorageError('INVALID_ARGUMENT')
    return slots


def split_root(root):
    """-> (base root, slot | None); anything that is neither a plain root nor ``<root>:<valid slot>`` is INVALID_EVIDENCE."""
    if not isinstance(root, str) or not root:
        raise StorageError('INVALID_EVIDENCE')
    base, sep, slot = root.partition(':')
    if not sep:
        return base, None
    span_of(slot)
    if not base:
        raise StorageError('INVALID_EVIDENCE')
    return base, slot


def child_root(base, slot):
    span_of(slot)
    return base + ':' + slot


# ---------------------------------------------------------------- manifest

def _seal(store, row_id, team, key, actor, created_at, record):
    return private_digest(store, canonical({'id': row_id, 'team_id': team, 'idempotency_key': key, 'tool_name': MANIFEST_TOOL,
                                             'actor_id': actor, 'created_at': created_at, 'result': record}))


def read_manifest(store, c, team, base):
    """The verified manifest of an origin root, or None. A row that fails its seal / identity is INVALID_EVIDENCE (fail closed)."""
    key = MANIFEST_PREFIX + base
    row = c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=?', (team, key)).fetchone()
    if row is None:
        return None
    try:
        record = json.loads(row['result_json'])
        expected = _seal(store, row['id'], team, key, row['actor_id'], row['created_at'], record)
        ok = (row['tool_name'] == MANIFEST_TOOL and hmac.compare_digest(str(row['request_digest']), expected)
              and row['id'] == identity(team, key) and record['base'] == base and record['actor_id'] == row['actor_id']
              and check_slots(record['slots']) == record['slots'] and isinstance(record['content_digest'], str))
    except (ValueError, TypeError, KeyError, StorageError):
        ok = False
    if not ok:
        raise StorageError('INVALID_EVIDENCE')
    return record


def assert_unbatched(store, c, team, base):
    """The single writers: a plain root of a FROZEN batch origin is never written (no mixed single / batch)."""
    if read_manifest(store, c, team, base) is not None:
        raise StorageError('VERSION_CONFLICT')


def require_slot(store, c, team, base, slot):
    record = read_manifest(store, c, team, base)
    span_of(slot)
    if record is None or slot not in record['slots']:
        raise StorageError('INVALID_EVIDENCE')
    return record


def freeze(store, c, team, actor, base, slots, content_digest):
    """Seal (or re-verify) the origin's manifest inside the caller's write transaction. -> (record, created).
    The same slot set + digest + actor replays; ANY other shape is VERSION_CONFLICT; an origin that already has a single task /
    proposal is VERSION_CONFLICT too (no mixed single / batch)."""
    slots = check_slots(slots)
    actor = str(actor)
    existing = read_manifest(store, c, team, base)
    if existing is not None:
        if existing['actor_id'] != actor or existing['slots'] != slots or existing['content_digest'] != content_digest:
            raise StorageError('VERSION_CONFLICT')
        return existing, False
    if (c.execute('SELECT 1 FROM task_proposals WHERE team_id=? AND candidate_key=?', (team, base)).fetchone()
            or c.execute('SELECT 1 FROM tasks WHERE id=? AND team_id=?', (identity(team, 'assignment', 'directive:' + base), team)).fetchone()):
        raise StorageError('VERSION_CONFLICT')
    record = {'v': 1, 'base': base, 'slots': slots, 'content_digest': content_digest, 'actor_id': actor}
    key = MANIFEST_PREFIX + base
    row_id, now = identity(team, key), store.now()
    store.insert(c, 'operation_requests', id=row_id, team_id=team, idempotency_key=key, tool_name=MANIFEST_TOOL, actor_kind='user',
                 actor_id=actor, request_digest=_seal(store, row_id, team, key, actor, now, record), state='completed',
                 result_json=canonical(record), created_at=now, completed_at=now)
    return record, True


# ---------------------------------------------------------------- the batch receipt (a Reply target that is NOT one proposal)

RECEIPT_TOOL = 'task_batch_receipt_v1'
RECEIPT_PREFIX = 'task-batch-receipt:'


def _receipt_seal(store, row_id, team, key, actor, created_at, record):
    return private_digest(store, canonical({'id': row_id, 'team_id': team, 'idempotency_key': key, 'tool_name': RECEIPT_TOOL,
                                             'actor_id': actor, 'created_at': created_at, 'result': record}))


def bind_receipt(store, scope, *, channel_id, delivery_id, base):
    """Call after ``prepare_reply`` returned ``delivery_id`` for the reply that carries a batch receipt. Seals one row binding that
    delivery to the origin's frozen manifest, so a later Discord Reply to it is recognised STRUCTURALLY (never by text) as a Reply to
    a message about several independent objects. Idempotent; refuses anything but the actor's own channel reply of THIS origin."""
    team, actor, key = scope.team_id, str(scope.actor_id), RECEIPT_PREFIX + delivery_id
    with store.connection(write=True) as c:
        d = c.execute('SELECT * FROM deliveries WHERE id=? AND team_id=?', (delivery_id, team)).fetchone()
        if not d or d['requester_user_id'] != actor or d['transport_kind'] != 'reply':
            raise StorageError('INVALID_EVIDENCE')
        a = c.execute('SELECT * FROM artifacts WHERE id=? AND team_id=?', (d['artifact_id'], team)).fetchone()
        if (not a or a['purpose'] != 'query_answer' or a['destination_kind'] != 'channel' or a['destination_id'] != str(channel_id)
                or a['redacted_at'] or a['deleted_at'] or a['invalidated_at'] or read_manifest(store, c, team, base) is None):
            raise StorageError('INVALID_EVIDENCE')
        record = {'v': 1, 'delivery_id': delivery_id, 'base': base, 'channel_id': str(channel_id), 'requester_id': actor}
        row = c.execute('SELECT result_json FROM operation_requests WHERE team_id=? AND idempotency_key=?', (team, key)).fetchone()
        if row is not None:
            if json.loads(row[0]) != record:
                raise StorageError('VERSION_CONFLICT')
            return record
        row_id, now = identity(team, key), store.now()
        store.insert(c, 'operation_requests', id=row_id, team_id=team, idempotency_key=key, tool_name=RECEIPT_TOOL, actor_kind='user',
                     actor_id=actor, request_digest=_receipt_seal(store, row_id, team, key, actor, now, record), state='completed',
                     result_json=canonical(record), created_at=now, completed_at=now)
        return record


def has_receipt(c, team, delivery_id):
    return c.execute('SELECT 1 FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name=?',
                     (team, RECEIPT_PREFIX + delivery_id, RECEIPT_TOOL)).fetchone() is not None


def unbound_receipt(store, c, scope, channel_id, d):
    """True when the delivery ``d`` is a trusted channel ``query_answer`` reply, inside this scope, to an origin message whose batch
    manifest exists, but carries NO sealed receipt (its binding failed): such a reply may be the batch receipt, so a Reply to it must not
    pass as an ordinary one. Structure only (the delivery's own ``reply_to_message_id``, its artifact's destination and sources, the
    manifest of that message's root); nothing is read from content. A doubt about the manifest itself counts as True."""
    from . import task_proposals as tp
    team = scope.team_id
    if d['transport_kind'] != 'reply' or not d['reply_to_message_id'] or not d['artifact_id']:
        return False
    a = c.execute('SELECT * FROM artifacts WHERE id=? AND team_id=?', (d['artifact_id'], team)).fetchone()
    if (a is None or a['purpose'] != 'query_answer' or a['destination_kind'] != 'channel' or a['destination_id'] != str(channel_id)
            or a['redacted_at'] or a['deleted_at'] or a['invalidated_at']):
        return False
    sources = set(store.source_ids(c, a['id'], team))
    if not sources or not sources <= set(scope.source_ids):
        return False
    for source in sources:
        try:
            if read_manifest(store, c, team, tp.command_key(team, source, str(d['reply_to_message_id']))) is not None:
                return True
        except StorageError:
            return True
    return False


def receipt_state(store, c, scope, channel_id, d):
    """The verdict for a Reply to the delivery ``d`` that carries a batch receipt (independent of who replies): ``batch_receipt`` when the
    seal, the channel delivery (ACKed, same channel, alive artifact) and the origin's manifest all verify; ``restricted`` for another
    channel; ``unverified`` for every other doubt. Nothing about the children is disclosed."""
    team, key = scope.team_id, RECEIPT_PREFIX + d['id']
    row = c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name=?', (team, key, RECEIPT_TOOL)).fetchone()
    try:
        record = json.loads(row['result_json'])
        ok = (hmac.compare_digest(str(row['request_digest']), _receipt_seal(store, row['id'], team, key, row['actor_id'], row['created_at'], record))
              and row['id'] == identity(team, key) and record['delivery_id'] == d['id'] and d['requester_user_id'] == record['requester_id'])
        if ok and record['channel_id'] != str(channel_id):
            return {'state': 'restricted'}
        a = c.execute('SELECT * FROM artifacts WHERE id=? AND team_id=?', (d['artifact_id'], team)).fetchone()
        ok = (ok and d['state'] == 'sent' and d['sent_at'] and d['provider_message_id'] and a is not None
              and a['destination_id'] == record['channel_id'] and not (a['redacted_at'] or a['deleted_at'] or a['invalidated_at'])
              and read_manifest(store, c, team, record['base']) is not None)
    except (ValueError, TypeError, KeyError, StorageError):
        ok = False
    return {'state': 'batch_receipt'} if ok else {'state': 'unverified'}


# ---------------------------------------------------------------- children (read)

def children(store, c, scope, base, slots):
    """-> ``{slot: row}`` of what the origin's children ARE now (a task, else a proposal), only rows entirely inside the scope. A slot
    without a visible row is absent (never an inaccessible detail)."""
    from . import task_origin as origin
    out = {}
    for slot in slots:
        root = child_root(base, slot)
        task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (origin.assignment_task_id(scope.team_id, root), scope.team_id)).fetchone()
        if task is not None:
            if set(store.source_ids(c, task['id'], scope.team_id)) <= set(scope.source_ids):
                out[slot] = {'kind': 'task', 'id': task['id'], 'title': task['title'], 'owner': task['owner_user_id'], 'due': task['due_at'],
                             'state': task['status'], 'paused': task['activation_state'] != 'active'}
            continue
        prop = c.execute('SELECT * FROM task_proposals WHERE team_id=? AND candidate_key=?', (scope.team_id, root)).fetchone()
        if prop is not None and set(store.source_ids(c, prop['id'], scope.team_id)) <= set(scope.source_ids):
            out[slot] = {'kind': 'proposal', 'id': prop['id'], 'title': prop['title'], 'owner': prop['proposed_owner_user_id'],
                         'due': prop['proposed_due_at'], 'state': prop['state'], 'missing': json.loads(prop['missing_fields'] or '[]')}
    return out


def recorded(store, scope, base):
    """DB only: ``(manifest, children)`` of the origin ``base`` for a reader inside ``scope`` (None when it was never split)."""
    with store.connection() as c:
        record = read_manifest(store, c, scope.team_id, base)
        if record is None:
            return None, {}
        return record, children(store, c, scope, base, record['slots'])


# ---------------------------------------------------------------- the group commit (channel; the meeting reuses the same parts)

def commit_group(store, scope, snap, *, evidence_id, items):
    """ONE write transaction for the validated items of ONE origin message: freeze the manifest (all ``items`` slots), then each item in
    its own SAVEPOINT so a per-item refusal degrades only that item (reported, never silently dropped). ``items``: dicts of
    ``slot, title, owner, due, binding, direct, access`` already VERIFIED by the trusted ingress (the sealed P15 binding derived
    owner / due; ``direct`` = a leader's explicit, complete, present-owner instruction). -> ``{slot: outcome}``."""
    from . import task_origin as origin, task_proposals as tp
    from .membership import require_member
    if not items or len({i['slot'] for i in items}) != len(items):
        raise StorageError('INVALID_ARGUMENT')
    team, actor = scope.team_id, str(scope.actor_id)
    out = {}
    with store.connection(write=True) as c:
        require_member(c, team, actor)
        ref = tp.command_evidence(c, scope, snap, evidence_id)
        base = tp.command_key(team, ref['source_id'], ref['message_id'])
        freeze(store, c, team, actor, base, [i['slot'] for i in items], ref['content_digest'])
        for n, it in enumerate(sorted(items, key=lambda i: span_of(i['slot']))):
            c.execute('SAVEPOINT bg%d' % n)
            try:
                out[it['slot']] = write_child(store, c, scope, snap, evidence_id, base, it)
                c.execute('RELEASE SAVEPOINT bg%d' % n)
            except StorageError as exc:
                c.execute('ROLLBACK TO SAVEPOINT bg%d' % n)
                c.execute('RELEASE SAVEPOINT bg%d' % n)
                if exc.error_code in ABORT:
                    raise
                out[it['slot']] = {'state': 'unprocessed', 'code': exc.error_code}
    return out


def write_child(store, c, scope, snap, evidence_id, base, it, *, meeting_id=None, proposal_scope=None):
    """ONE child inside the caller's transaction (the frozen manifest already holds ``it['slot']``). Direct = the shared assignment
    writer, else the shared proposal writer. An origin child that already exists as the OTHER kind is reported, never doubled."""
    from . import task_origin as origin, task_proposals as tp
    from .common import digest
    team, slot = scope.team_id, it['slot']
    root = child_root(base, slot)
    task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (origin.assignment_task_id(team, root), team)).fetchone()
    prior = c.execute('SELECT * FROM task_proposals WHERE team_id=? AND candidate_key=?', (team, root)).fetchone()
    if it['direct']:
        if prior is not None:
            return {'state': 'existing_proposal', 'proposal_id': prior['id']}
        if it.get('binding') is None or not it.get('owner') or not it.get('due'):
            raise StorageError('INVALID_ARGUMENT')          # an immediate task needs the sealed P15 binding of BOTH its owner and deadline
        tp._guard_fields(store, c, scope, snap, it['binding'], it['owner'], it['due'])
        facts = origin.AssignmentFacts(
            title=it['title'], owner=it['owner'], due=it['due'], sources=tuple(sorted(set(snap.source_ids) | set(scope.source_ids))),
            owner_source_access=it.get('access', 'unknown'),
            fingerprint=digest({'v': 1, 'origin': root, 'title': it['title'], 'owner': it['owner'], 'due': it['due']}))
        got = origin.commit_assignment(store, c, scope, snap, evidence_id=evidence_id, facts=facts, meeting_id=meeting_id, slot=slot)
        if got.state == 'conflict':
            return {'state': 'conflict'}
        return {'state': 'created' if got.state == 'applied' else 'existing_task', 'task_id': got.task['id']}
    if task is not None:
        return {'state': 'existing_task', 'task_id': task['id']}
    try:
        got = tp.commit_proposal(store, c, proposal_scope or scope, snap, evidence_id=evidence_id, title=it['title'],
                                 owner_user_id=it.get('owner'), due_at=it.get('due'), resolution=it.get('binding'),
                                 meeting_id=meeting_id, slot=slot)
    except StorageError as exc:
        if exc.error_code == 'VERSION_CONFLICT':
            return {'state': 'conflict'}              # the same child already exists with another meaning: never edited, never doubled
        raise
    return {'state': 'existing_proposal' if got.get('replayed') else 'proposal', 'proposal_id': got['proposal_id'],
            'missing': got['missing_fields']}
