"""Natural-language leader task flows: backend state only, no language interpretation (P50).

The model owns ALL natural-language interpretation (intent, fields, follow-ups, time). This module owns only
schema, identity/resource resolution, source provenance, authorization, versions, freshness, idempotency, the human
confirmation control and the actual write. It contains no phrase matching.

A flow is rooted at ONE original leader message (canonical root = task_proposals.command_key
of that message) and stored as append-only, HMAC-sealed ``operation_requests`` revisions
(``task-nl-flow:<root>:<version>``); the UNIQUE(team_id, idempotency_key) constraint is the
version CAS. No schema change, no sliding TTL: ``expires_at`` is fixed at root creation and
only ends eligibility (nothing here deletes history or evidence).

Field values are never stored as text: every field is a receipt = (captured SourceRef of the
message that FIRST supplied that value, its event, scope and span). The value is re-derived
from that evidence and re-verified against the sealed P15 record of THAT event (field slot)
inside the write transaction. The root is verified by the authenticated record seal plus the
CURRENT content digest of the original message. Model candidates / views are never authority.

A draft from the retired relation-pattern parser (a root that is not ``SEMANTIC``) is never reinterpreted,
listed, answered, edited or written: every path that would act on it fails closed. Only the idempotent replay
of an already completed task still discloses its result.
"""
import asyncio
import hmac
import json
import re
import sqlite3
from dataclasses import replace
from datetime import timedelta

from .common import StorageError, canonical, digest, identity, settle
from .evidence import ProjectSnapshot, validate_current_ref, validate_snapshot
from .private_chat import private_digest
from .task_status import DUPLICATE_STATUSES
from .time_display import DisplayClock
from .task_resolution import FieldUnresolved, _load as _ledger_load, event_instant, parse_instant, verify_field_for_write
from . import focus_policy as fp, task_focus as tf
from .tool_operations import ExecutionScope
from . import task_assignment as ta, task_proposals as tp, task_origin as origin
from . import pending_clarification as pc

FLOW_TOOL, FLOW_PREFIX = 'task_nl_flow_v1', 'task-nl-flow:'
QUESTION_TOOL, QUESTION_PREFIX = 'task_nl_question_v1', 'task-nl-question:'
DIRECTIVE_TOOL, DIRECTIVE_PREFIX = 'task_nl_directive_v1', 'task-nl-directive:'
FIELDS = ('owner', 'deadline')
FLOW_TTL_SECONDS = 24 * 3600
LIVE = ('open', 'paused')
IMMUTABLE = ('root', 'actor_id', 'guild_id', 'channel_id', 'source_id', 'scope_source_ids', 'root_ref', 'intent',
             'title_span', 'new_task', 'proposal', 'expires_at')

# Semantic (free-form) roots: the root keeps grounded spans of the ORIGINAL message, every value is verified through
# the sealed P15 ledger, and the formal write needs the leader's explicit Discord Reply that contains only the
# confirmation control token to the CURRENT ACKed preview, except the narrowly defined, writer-checked ``auto`` flows
# (same event, clear single directive; a normalized local deadline of that event counts).
SEMANTIC = 'semantic'
HINT_SLOT = 4                      # P15 slot for a deadline "local time hint" (separate pinned input per event)
SEM_SLOTS = {'owner': 6, 'deadline': 5}   # P15 slot per field of a semantic receipt; one pinned input per (event, field)
CONFIRM_TOKEN = '✅'
HINT_FORMAT = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}')


def is_semantic(record):
    """A live flow: it needs the confirmation Reply (or the writer-checked ``auto`` exception)."""
    return record.get('semantic') is not None


def _semantic_root(record):
    """False for a draft sealed by the retired relation-pattern parser: it is never acted on (fail closed)."""
    return (record.get('intent') or {}).get('kind') == SEMANTIC and isinstance(record.get('semantic'), dict)


def confirm_text(raw, bot_user_id):
    """The ONE fixed control token: the whole message is exactly the check mark (optional variation selector,
    optional leading bot mention, surrounding whitespace). ``✅！`` / ``✅。`` / ``好 ✅`` are NOT confirmations.
    It is an authorization control, not a sentence format."""
    if not isinstance(raw, str):
        return False
    bot = str(bot_user_id)
    if not (bot.isascii() and bot.isdecimal()):
        return False
    return re.fullmatch(r'\s*(?:<@!?' + bot + r'>\s*)?' + CONFIRM_TOKEN + '️?\\s*', raw) is not None


# ---------------------------------------------------------------- sealed rows

def _seal(store, row_id, team, key, tool, actor, created_at, record):
    return private_digest(store, canonical({'id': row_id, 'team_id': team, 'idempotency_key': key, 'tool_name': tool,
                                            'actor_id': actor, 'created_at': created_at, 'result': record}))


def _put(store, c, team, actor, key, tool, record, *, resource_id=None, resource_kind=None):
    row_id, now = identity(team, key), store.now()
    try:
        store.insert(c, 'operation_requests', id=row_id, team_id=team, idempotency_key=key, tool_name=tool, actor_kind='user',
                     actor_id=actor, request_digest=_seal(store, row_id, team, key, tool, actor, now, record), state='completed',
                     result_json=canonical(record), result_resource_id=resource_id, resource_kind=resource_kind,
                     created_at=now, completed_at=now)
    except sqlite3.IntegrityError:
        raise StorageError('VERSION_CONFLICT') from None


def _get(store, c, team, key, tool):
    row = c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=?', (team, key)).fetchone()
    if row is None:
        return None
    try:
        record = json.loads(row['result_json'])
        ok = (row['tool_name'] == tool and row['id'] == identity(team, key) and row['actor_kind'] == 'user'
              and hmac.compare_digest(str(row['request_digest']),
                                      _seal(store, row['id'], team, key, tool, row['actor_id'], row['created_at'], record)))
    except (ValueError, TypeError):
        ok = False
    if not ok or not isinstance(record, dict):
        raise StorageError('INVALID_EVIDENCE')
    return record


def _flow_key(root, version):
    return '%s%s:%06d' % (FLOW_PREFIX, root, version)


def _records(store, c, team, root):
    keys = [r[0] for r in c.execute('SELECT idempotency_key FROM operation_requests WHERE team_id=? AND tool_name=? '
                                    'AND idempotency_key LIKE ? ORDER BY idempotency_key', (team, FLOW_TOOL, FLOW_PREFIX + root + ':%'))]
    records = []
    for index, key in enumerate(keys, 1):
        if key != _flow_key(root, index):
            raise StorageError('INVALID_EVIDENCE')   # gap / foreign key shape
        record = _get(store, c, team, key, FLOW_TOOL)
        if (record.get('v') != 1 or record.get('root') != root or record.get('version') != index
                or (records and any(record.get(k) != records[0].get(k) for k in IMMUTABLE))):
            raise StorageError('INVALID_EVIDENCE')
        records.append(record)
    return records


def _status(store, record):
    if record['state'] in LIVE and parse_instant(store.now()) >= parse_instant(record['expires_at']):
        return 'expired'
    return record['state']


def missing(record):
    return [f for f in FIELDS if record['fields'][f] is None]


def _clarify(record):
    """The sealed pending-clarification descriptor of a flow revision (None for every record written before P56). A present
    but malformed descriptor fails closed."""
    d = (record.get('semantic') or {}).get('clarify')
    if d is None:
        return None
    if not pc.valid(d):
        raise StorageError('INVALID_EVIDENCE')
    return d


def _epoch(c, team):
    """The TRUSTED leadership epoch (``teams.version``; moves only when the formal leader really changes), else None."""
    row = c.execute("SELECT version FROM teams WHERE id=? AND state='active'", (team,)).fetchone()
    return None if row is None else row[0]


def _epoch_stale(c, team, record):
    """True when a clarification was opened under another leadership epoch (incl. A->B->A). Records without one: False."""
    d = _clarify(record)
    return d is not None and pc.stale(d, _epoch(c, team))


def summary(store, record):
    out = {'state': _status(store, record), 'root': record['root'], 'version': record['version'], 'missing': missing(record),
           'question_version': record['question_version'], 'task_id': record.get('task_id'), 'reason': record.get('reason')}
    if is_semantic(record):
        out['semantic'] = True
        out['review'] = bool((record.get('semantic') or {}).get('review'))
        out['auto'] = bool((record.get('semantic') or {}).get('auto')) and not out['review']
        out['auto_reply_ok'] = bool((record.get('semantic') or {}).get('auto_reply_ok'))
        d = _clarify(record)
        if d is not None:
            out['clarify'] = pc.public(d)
            out['clarify_auto'] = (record['semantic'].get('clarify_auto') is True)
    return out


def _defaultable(record):
    """May a message WITHOUT an explicit reply be matched to this flow? Only while it waits for a field (or for the answer of
    its clarification) and is not a tentative review; a ready/review preview is reachable only by explicit Reply."""
    if not _semantic_root(record) or (record.get('semantic') or {}).get('review'):
        return False
    d = (record.get('semantic') or {}).get('clarify')
    return bool(missing(record)) or pc.pending(d)


AUTO_REPLY_WINDOW = timedelta(minutes=10)


def _within_reply_window(opened_event_key, now_event_key):
    """Event time (Discord snowflake) of the answer is at most AUTO_REPLY_WINDOW after the opening event. Fails closed."""
    try:
        return timedelta(0) <= event_instant(now_event_key) - event_instant(opened_event_key) <= AUTO_REPLY_WINDOW
    except (StorageError, TypeError, ValueError):
        return False


def auto_commit_ok(head, scope, confirm, records=()):
    """A semantic flow normally needs the leader's confirmation Reply. The ONLY exceptions (checked HERE, at the writer):
    the flow was opened as ``auto`` (clear single directive; a deadline sealed from the model's normalized local value of
    its own event is allowed, every field is re-verified through its sealed P15 slot here) and either
    (a) THIS very root event completes it, still the untouched 'open' revision; or
    (b) THIS event is the leader's one 'answer' revision that only FILLED previously missing fields (no correction of a
        sealed field, no backend-computed 上午／下午 hint) on top of that untouched auto 'open' revision.
    Any later event, correction, review flow, period-only hint or old draft keeps the confirmation rule."""
    sem = head.get('semantic') or {}
    if sem.get('clarify') is not None:
        return _clarify_auto_ok(head, scope, confirm, records)   # a clarification root is never ``auto`` any other way
    if confirm or not sem.get('auto') or sem.get('review') or head['event_key'] != scope.event_key:
        return False
    if head.get('op') == 'open':
        return scope.event_key == 'message:' + str(head['root_ref']['message_id'])
    if head.get('op') != 'answer' or len(records) < 2:
        return False
    prev = records[-2]
    psem = prev.get('semantic') or {}
    if prev.get('op') != 'open' or not psem.get('auto') or psem.get('review') or prev['version'] + 1 != head['version']:
        return False
    if sem.get('auto_reply_ok') is not True or not _within_reply_window(prev['event_key'], scope.event_key):
        return False        # no verified Reply to the ACKed question, or too late: preview + the check mark instead
    for field in FIELDS:
        old, new = prev['fields'][field], head['fields'][field]
        if old is not None and old != new:
            return False                                   # a correction of a sealed field needs the check mark
        # A hint is acceptable only when it is the model's normalized local deadline of THIS very event (``norm``); the
        # backend-computed 上午／下午 completion (hint without ``norm``) keeps the check mark.
        if old is None and new is not None and ((new.get('hint') and not new.get('norm')) or new.get('kind') != 'semantic'
                                                 or new.get('event_key') != scope.event_key):
            return False
    return True


def _clarify_auto_ok(head, scope, confirm, records):
    """The ONLY no-check-mark writes of a clarification, all decided HERE (the handler's claim ``clarify_auto`` is just a flag that
    storage seals only when this very predicate holds for the revision it is writing; the writer re-runs it):

    THIS event is the leader's ``choose`` (choice ``new``) or ``answer`` revision, taken as an explicit Reply to the CURRENT
    ACKed question (storage-verified ``via``) within AUTO_REPLY_WINDOW of the revision that issued that question, directly on top
    of it, with the clarification complete (no missing field, no unanswered choice, not closed). Nothing sealed before may change:
    every field already filled keeps the SAME receipt, a field filled now comes from THIS event with the model's normalized value
    (never a backend-completed 上午／下午), a new title is a receipt of THIS event, the choice evidence of a ``choose`` is THIS
    event. Everything else (a correction, a later or plain message, an old question, a proposal turn, a question-like or
    non-directive decision - those never set the flag) keeps the preview + check mark. Fields are re-verified by ``_evaluate``."""
    d, sem = head['semantic'].get('clarify'), head['semantic']
    if (confirm or not pc.valid(d) or pc.blocks_write(d) or head.get('op') not in ('choose', 'answer') or missing(head)
            or head['event_key'] != scope.event_key or sem.get('review') or len(records) < 2 or sem.get('clarify_auto') is not True):
        return False
    prev = records[-2]
    pd = (prev.get('semantic') or {}).get('clarify')
    if (prev['version'] + 1 != head['version'] or prev.get('state') != 'open' or not pc.valid(pd)
            or not _within_reply_window(prev['event_key'], scope.event_key)):
        return False
    if head['op'] == 'choose':
        c = head.get('choice_receipt')
        if (not pc.pending(pd) or d['kind'] != 'new_or_update' or d['choice'] != 'new' or prev.get('op') not in ('open', 'answer')
                or not isinstance(c, dict) or c.get('event_key') != scope.event_key or c.get('kind') != 'semantic'):
            return False
    elif d != pd or prev.get('op') not in ('open', 'choose', 'answer') or head.get('choice_receipt') != prev.get('choice_receipt'):
        return False
    for field in FIELDS:
        old, new = prev['fields'][field], head['fields'][field]
        if old is not None and old != new:
            return False                                   # a correction of a sealed field needs the check mark
        if old is None and new is not None and ((new.get('hint') and not new.get('norm')) or new.get('kind') != 'semantic'
                                                 or new.get('event_key') != scope.event_key):
            return False
    t = head.get('title_receipt')
    return t is None or t == prev.get('title_receipt') or (isinstance(t, dict) and t.get('kind') == 'semantic'
                                                            and t.get('event_key') == scope.event_key and head['op'] == 'choose')


def flow_dependencies(store, scope, root):
    """Union of the verified P15 dependency metadata of a flow's sealed fields (own `_field` verifier: versions current,
    refs valid; an edited/stale source raises exactly as it does at the write). DB only, no per-ref network. Sources must
    lie inside the bound scope. Used to bring OLD pinned dependencies (e.g. drafts opened in an earlier execution) into
    this execution's tracker, after which the fresh ACL grant and ``_evaluate`` run unchanged."""
    team = scope.team_id
    with store.connection() as c:
        record = dict(_live_head(store, c, scope, root)[-1])
        sources, evidence = {}, set()
        for field in FIELDS:
            receipt = record['fields'][field]
            if receipt is None:
                continue        # supplied by THIS execution's own answer (pinned and captured here), nothing old to bring in
            _, deps, _, _ = _field(c, store, team, record, field, receipt)
            for s, v in deps.source_versions:
                if sources.setdefault(s, v) != v:
                    raise StorageError('HISTORY_CHANGED')
            evidence |= set(deps.evidence_ids)
        if not set(sources) <= set(scope.source_ids) or len(sources) > 16 or len(evidence) > 64:
            raise StorageError('INVALID_EVIDENCE')           # out of scope / unbounded: fail closed
        snapshot = ProjectSnapshot(team, tuple(sources.items()), tuple(evidence))
        validate_snapshot(c, team, snapshot)
        return snapshot


def _revise(store, c, records, scope, op, expected_version, **changes):
    """Append exactly one revision. A retry of the same event+op replays; anything else is CAS."""
    for old in records:
        if old['event_key'] == scope.event_key and old['op'] == op:
            if any(old.get(k) != v for k, v in changes.items()):
                raise StorageError('VERSION_CONFLICT')
            return old, True
    head = records[-1]
    if head['version'] != expected_version:
        raise StorageError('VERSION_CONFLICT')
    record = {**head, **changes, 'version': head['version'] + 1, 'op': op, 'event_key': scope.event_key, 'at': store.now()}
    _put(store, c, scope.team_id, head['actor_id'], _flow_key(head['root'], record['version']), FLOW_TOOL, record)
    return record, False


# ---------------------------------------------------------------- evidence-derived values

def _ref(c, team, actor, evidence_id, message_id=None):
    row = c.execute('SELECT * FROM source_refs WHERE id=? AND team_id=? AND author_id=?', (evidence_id, team, actor)).fetchone()
    if not row or not row['message_id'] or (message_id is not None and str(row['message_id']) != str(message_id)):
        raise StorageError('INVALID_EVIDENCE')
    return row


def _slice(row, span):
    start, end = span
    text = row['evidence_excerpt']
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(text):
        raise StorageError('INVALID_EVIDENCE')
    return text[start:end]


def _current(c, team, actor, row):
    validate_current_ref(c, team, row['id'], actor)    # edited/deleted -> refuse
    ta._full_current_text(c, team, row)                 # never a truncated excerpt


def _root(c, team, record):
    """The CURRENT original message of a semantic root. The record seal was verified on load (``_get``); the sealed
    audit must pin the exact current text digest and title span. The human confirmation of the ACKed preview is the
    authority for the interpretation: no sentence rule is re-run. A root sealed by the retired relation-pattern
    parser can no longer be verified (no wording rule exists any more): it fails closed."""
    if not _semantic_root(record):
        raise StorageError('INVALID_EVIDENCE')
    row = _ref(c, team, record['actor_id'], record['root_ref']['evidence_id'], record['root_ref']['message_id'])
    _current(c, team, record['actor_id'], row)
    audit = record['intent'].get('audit') or {}
    if audit.get('text_digest') != row['content_digest'] or audit.get('title') != list(record['title_span']):
        raise StorageError('INVALID_EVIDENCE')
    _slice(row, record['title_span'])
    if bool(record.get('new_task')) != bool(record['intent'].get('new_task_audit')):
        raise StorageError('INVALID_EVIDENCE')       # the sealed "another task" decision (model flag) must match the record
    return row


def _slot_of(field, receipt):
    if receipt.get('kind') != 'semantic' or field not in SEM_SLOTS:
        raise StorageError('INVALID_EVIDENCE')       # a receipt of the retired parser is never re-derived
    return SEM_SLOTS[field]


def _field(c, store, team, record, field, receipt):
    """(value, dependencies, source_id, evidence_id) from the sealed P15 record of the receipt's OWN event."""
    actor = record['actor_id']
    row = _ref(c, team, actor, receipt['evidence_id'], receipt['message_id'])
    _current(c, team, actor, row)
    text = _slice(row, receipt['span'])
    event_scope = ExecutionScope(record['guild_id'], team, 'user', actor, receipt['event_key'], tuple(receipt['source_ids']))
    slot, deadline_text = _slot_of(field, receipt), text if field == 'deadline' else ''
    hint = receipt.get('hint')
    if hint is not None:
        # A local-time hint is only ever an INPUT to the same sealed P15 resolver (zone + settings version + event
        # time pinned in its own ledger slot); it is never a value. The human confirms the displayed result.
        if field != 'deadline' or not isinstance(hint, str) or not HINT_FORMAT.fullmatch(hint):
            raise StorageError('INVALID_EVIDENCE')
        slot, deadline_text = HINT_SLOT, hint
    try:
        value, deps = verify_field_for_write(c, store, event_scope, slot, origin={'kind': 'channel', 'channel_id': record['channel_id']},
                                             owner_reference=text if field == 'owner' else '',
                                             deadline_text=deadline_text, field=field)
    except FieldUnresolved as exc:
        exc.field = field          # WHICH field went semantically stale (past deadline / departed owner)
        raise
    return value, deps, row['source_id'], row['id']


def _clear_dead(c, store, team, record, keep):
    """Re-verify every OTHER filled field inside the tx; clear ONLY FieldUnresolved ones (semantic
    staleness). Authorization/settings/source/integrity errors propagate (no write)."""
    fields = dict(record['fields'])
    for field in FIELDS:
        if field == keep or fields[field] is None:
            continue
        try:
            _field(c, store, team, {**record, 'fields': fields}, field, fields[field])
        except FieldUnresolved:
            fields[field] = None
    return fields


def _title_key(title):
    return re.sub(r'\s+', '', title or '').lower()       # duplicate safety on the stored title; no wording rule


def _visible_same_title(store, c, scope, title):
    """Count OPEN formal tasks (in_progress/blocked, whatever their due date; completed and cancelled ones never count, they
    stay for history/reference/explicit reopen) with the same normalized title whose whole lineage is inside
    this scope. Out-of-scope tasks are ignored entirely (no hint, count or metadata)."""
    target, count = _title_key(title), 0
    marks = ','.join('?' for _ in DUPLICATE_STATUSES)
    for row in c.execute(f'SELECT id,title FROM tasks WHERE team_id=? AND status IN ({marks})', (scope.team_id, *DUPLICATE_STATUSES)):
        if _title_key(row['title']) == target:
            sources = set(store.source_ids(c, row['id'], scope.team_id))
            if sources and sources <= set(scope.source_ids):
                count += 1
    return count


def _flow_scope_ok(record, scope, channel_id=None):
    return (record['actor_id'] == scope.actor_id and record['guild_id'] == scope.guild_id
            and set(record['scope_source_ids']) <= set(scope.source_ids) and record['source_id'] in scope.source_ids
            and (channel_id is None or record['channel_id'] == str(channel_id)))


def _is_leader(c, team, actor):
    row = c.execute("SELECT leader_user_id FROM teams WHERE id=? AND state='active'", (team,)).fetchone()
    member = c.execute("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND membership_state='active'",
                       (team, actor)).fetchone()
    return bool(row and member and row[0] == actor)


# ---------------------------------------------------------------- open (root event)
#
# P50: every root is opened by ``open_semantic_flow`` (the model's frame, structurally verified); the retired
# relation-pattern root / follow-up wording parsers no longer exist.

def _select_proposal(store, c, scope, channel_id, selection):
    """Re-derive a proposal target from TRUSTED ingress metadata only: {'via': 'reply', 'reply_to':
    <replied message id>} or {'via': 'unique'} (the actor's unique ACKed current preview). Never an ID
    from a model. Returns the tf focus dict or a refusal state string."""
    if selection is None:
        return None
    if not isinstance(selection, dict) or selection.get('via') not in ('reply', 'unique'):
        raise StorageError('INVALID_ARGUMENT')
    if selection['via'] == 'reply':
        focus = tf.reply_focus_in(store, c, scope, channel_id=channel_id, reply_to_message_id=selection.get('reply_to'))
        return focus if focus['state'] == 'proposal' else focus['state']
    found, broken = tf.preview_candidates(store, c, scope, channel_id=channel_id, max_age_seconds=PREVIEW_ELIGIBLE_SECONDS)
    if broken:
        raise StorageError('INVALID_EVIDENCE')      # write path: fail closed
    return found[0] if len(found) == 1 else ('ambiguous' if found else 'none')


def preview_proposal(store, scope, *, channel_id, selection):
    """Read-only: proposal ID to observe (fresh ACL lineage) before the open transaction."""
    with store.connection() as c:
        focus = _select_proposal(store, c, scope, channel_id, selection)
        return focus['proposal_id'] if isinstance(focus, dict) else None


def proposal_title_matches(store, scope, *, channel_id, reply_to_message_id, title):
    """Read-only: does an EXPLICIT ``title`` name the proposal that this Reply verifiably selects? Structural identity of
    the normalized titles (``_title_key``); no wording rule. False when the Reply selects no valid proposal."""
    with store.connection() as c:
        focus = tf.reply_focus_in(store, c, scope, channel_id=channel_id, reply_to_message_id=reply_to_message_id)
        if focus['state'] != 'proposal' or not isinstance(title, str) or not title.strip():
            return False
        p = c.execute('SELECT title FROM task_proposals WHERE id=? AND team_id=?', (focus['proposal_id'], scope.team_id)).fetchone()
        return bool(p and p['title'] and _title_key(title) == _title_key(p['title']))


def _span_pair(raw, bot, span):
    """[start, end] of a non-empty exact source span that does not touch the bot mention (which may sit anywhere
    in the message; the model's grounded span decides where the body is), else StorageError."""
    if span is None:
        return None
    start, end = span
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(raw) or not raw[start:end].strip():
        raise StorageError('INVALID_ARGUMENT')
    for mention in re.finditer(r'<@!?' + re.escape(str(bot)) + '>', raw):
        if start < mention.end() and mention.start() < end:
            raise StorageError('INVALID_ARGUMENT')
    return [start, end]


def open_semantic_flow(store, invocation, *, evidence_id, bot_user_id, channel_id, title, owner=None, deadline=None, hint=None,
                       review=False, deferred=False, candidate_meta=None, auto=False, pending_deadline=None, new_task=False,
                       proposal_selection=None, clarify=None, epoch=None):
    """Root event of a FREE-FORM leader request. ``clarify`` (P56): None, or the kind of the pending clarification
    descriptor sealed into this root (``new_or_update`` | ``missing_fields``, see pending_clarification). It pins the trusted
    leadership epoch; the root can then never be ``auto``/``review``/proposal-bound and writes nothing until the choice (if
    any) is made. A ``new_or_update`` root skips the same-title early exit: the clarification IS the question. ``auto``: a clear single leader directive whose owner AND deadline
    both resolve through the sealed P15 ledger (the model's normalized local deadline of this event); only then may THIS
    SAME event complete the flow without a confirmation Reply (same writer checks as every other assignment). Never
    combined with ``review``. ``new_task``: the model's decision that this is "another task of the same title"; it only
    lifts the same-title duplicate block (the idempotent root key and the write-time checks still apply) and is sealed.
    ``proposal_selection``: TRUSTED ingress metadata ({'via': 'reply', 'reply_to': id}) of a Reply to a proposal preview;
    the proposal is re-derived here (never an ID from the model) and sealed as the target; with it the title span may be
    absent (the proposal's own title is used and any grounded owner/deadline span anchors the audit). A title span that IS
    given must be the same normalized title as the proposal's, else nothing is written and the state is 'proposal_mismatch'
    (never a retarget to the proposal, never a fallback to a standalone task).
    ``title``/``owner``/``deadline`` are (start, end) spans of the
    full current original message (grounded by the caller; re-checked here against the sealed evidence).
    Values are never stored as text: each field is a receipt verified through the sealed P15 ledger of THIS
    event. ``hint`` (if given) must already be pinned in slot HINT_SLOT. Nothing is written as a task."""
    scope, snap = tp._snapshot(invocation)
    team, actor = scope.team_id, scope.actor_id
    if clarify is not None and (auto or review or proposal_selection is not None or clarify not in ('new_or_update', 'missing_fields')
                                or type(epoch) is not int):
        raise StorageError('INVALID_ARGUMENT')
    with store.connection(write=True) as c:
        store.leader(c, team, actor)
        descriptor = None
        if clarify is not None:
            # ``epoch`` is the leadership epoch the MODEL was shown (read before its call, context.team_identity.version): it must
            # still be the current one, so a leader change between that read and now (even A->B->A) can never open a question.
            if _epoch(c, team) != epoch:
                raise StorageError('VERSION_CONFLICT')
            descriptor = pc.new('task', clarify, epoch)
        ref = tp.command_evidence(c, scope, snap, evidence_id)
        if scope.event_key != 'message:' + str(ref['message_id']):
            raise StorageError('INVALID_EVIDENCE')
        ta._full_current_text(c, team, ref)
        src = c.execute('SELECT channel_id FROM sources WHERE id=? AND team_id=?', (ref['source_id'], team)).fetchone()
        if not src or src[0] != str(channel_id):
            raise StorageError('INVALID_EVIDENCE')
        raw = ref['evidence_excerpt']
        title_pair = _span_pair(raw, bot_user_id, title)
        spans = {'owner': _span_pair(raw, bot_user_id, owner), 'deadline': _span_pair(raw, bot_user_id, deadline)}
        bound, bound_title = None, None
        if proposal_selection is not None:
            focus = _select_proposal(store, c, scope, channel_id, proposal_selection)
            if not isinstance(focus, dict):
                return {'state': 'proposal_unavailable', 'reason': focus}   # never fall back to a standalone task
            psources = tp.require_proposal_scope(store, c, scope, snap, focus['proposal_id'])
            p = c.execute('SELECT title,state,version FROM task_proposals WHERE id=? AND team_id=?',
                          (focus['proposal_id'], team)).fetchone()
            if not p or p['state'] not in tp.OPEN_STATES or p['version'] != focus['version'] or not p['title']:
                return {'state': 'proposal_unavailable', 'reason': 'stale'}
            if title_pair is not None and _title_key(raw[title_pair[0]:title_pair[1]]) != _title_key(p['title']):
                return {'state': 'proposal_mismatch'}       # an explicit title naming ANOTHER work never retargets this proposal
            bound_title = p['title']
            bound = {'proposal_id': focus['proposal_id'], 'version': focus['version'], 'source_ids': list(psources)}
            if title_pair is None:
                title_pair = spans['owner'] or spans['deadline']       # audit anchor only; the proposal's title is shown/stored
        if title_pair is None:
            return {'state': 'needs_title'}
        if hint is not None and (spans['deadline'] is None or not HINT_FORMAT.fullmatch(hint)):
            raise StorageError('INVALID_ARGUMENT')
        if auto and (review or spans['owner'] is None):
            raise StorageError('INVALID_ARGUMENT')       # owner must be grounded; a missing deadline may be answered later
        pending_pair = _span_pair(raw, bot_user_id, pending_deadline) if (pending_deadline is not None and spans['deadline'] is None) else None
        root = origin.origin_root(team, ref['source_id'], ref['message_id'])
        if _get(store, c, team, DIRECTIVE_PREFIX + root, DIRECTIVE_TOOL) is not None:
            return {**summary(store, _records(store, c, team, root)[-1]), 'state': 'completed'}
        records = _records(store, c, team, root)
        if records:
            if records[0]['event_key'] != scope.event_key:
                raise StorageError('VERSION_CONFLICT')
            return summary(store, records[-1])
        new_audit = {'by': 'model'} if new_task else None
        made = origin.find_task(store, c, scope, root)       # the origin's own task outranks the same-title rule (decided below)
        if (made is None and new_audit is None and clarify != 'new_or_update'
                and _visible_same_title(store, c, scope, bound_title or raw[title_pair[0]:title_pair[1]])):
            return {'state': 'existing_task'}
        base = {'evidence_id': ref['id'], 'message_id': str(ref['message_id']), 'event_key': scope.event_key,
                'source_ids': list(scope.source_ids), 'kind': 'semantic'}
        meta = candidate_meta or {}
        record = {'v': 1, 'root': root, 'version': 1, 'op': 'open', 'event_key': scope.event_key, 'at': store.now(),
                  'actor_id': actor, 'guild_id': scope.guild_id, 'channel_id': str(channel_id), 'source_id': ref['source_id'],
                  'scope_source_ids': list(scope.source_ids),
                  'root_ref': {'evidence_id': ref['id'], 'message_id': str(ref['message_id']), 'content_digest': ref['content_digest']},
                  'intent': {'kind': SEMANTIC, 'audit': {'v': 1, 'title': title_pair, 'text_digest': ref['content_digest']},
                             'model_id': str(meta.get('model_id', ''))[:80], 'parser_version': str(meta.get('parser_version', ''))[:80],
                             **({'new_task_audit': new_audit} if new_audit is not None else {})},
                  'title_span': title_pair, 'new_task': new_audit is not None, 'proposal': bound,
                  'semantic': {'review': bool(review), 'deferred': bool(deferred), **({'auto': True} if auto else {}),
                               **({'pending_deadline': pending_pair} if pending_pair else {}),
                               **({'clarify': descriptor} if descriptor is not None else {})},
                  'fields': {'owner': None, 'deadline': None}, 'state': 'open', 'reason': None, 'question_version': 1,
                  'expires_at': store.later(FLOW_TTL_SECONDS), 'task_id': None}
        resolved = {}
        if spans['owner'] is not None:
            receipt = {**base, 'span': spans['owner']}
            try:
                resolved['owner'] = _field(c, store, team, record, 'owner', receipt)[0]
                record['fields']['owner'] = receipt
            except FieldUnresolved:
                pass
        if spans['deadline'] is not None:
            # The model's normalized local deadline is PRIMARY when supplied (its own sealed slot, this event's reference
            # time and the confirmed zone); the wording is then never re-parsed and never a fallback.
            receipt = {**base, 'span': spans['deadline'], **({'hint': hint, 'norm': True} if hint else {})}
            try:
                resolved['deadline'] = _field(c, store, team, record, 'deadline', receipt)[0]
                record['fields']['deadline'] = receipt
            except FieldUnresolved:
                pass
        # The persisted task of this ORIGIN message (made by another trusted entry, e.g. a meeting summary of the same
        # instruction) outranks the same-title rule. It is the SAME assignment only when this event's verified owner AND due
        # instant equal it (``origin_exists``, a factual replay, also when it is closed); anything else - different values, or
        # fields that are not both verified yet - is an explicit ``origin_conflict`` (nothing is created or claimed).
        if made is not None:
            same = (set(resolved) == set(FIELDS) and origin.same_assignment(made, owner=resolved['owner'], due=resolved['deadline']))
            return {'state': 'origin_exists' if same else 'origin_conflict', 'task': made}
        _put(store, c, team, actor, _flow_key(root, 1), FLOW_TOOL, record)
        return summary(store, record)


async def open_semantic_with_checks(store, invocation, *, evidence_id, bot_user_id, channel_id, title, owner, deadline, hint,
                                    review, deferred, candidate_meta, resolve, snapshot, authorize, auto=False,
                                    pending_deadline=None, new_task=False, proposal_selection=None, observe=None, clarify=None,
                                    epoch=None):
    """Pin P15 per supplied field for THIS root event (the model's normalized-local ``hint`` is the deadline's ONLY input:
    the wording is never parsed), observe a selected proposal's lineage, then the requester's fresh live ACL LAST, then
    the open transaction. ``owner``/``deadline`` are Span objects (with .text/.start/.end) or None; ``title`` is a Span
    or None (only with ``proposal_selection``)."""
    pinned_hint = None
    if owner is not None:
        _require_resolution(await resolve(owner.text, '', SEM_SLOTS['owner']))
    if deadline is not None and hint and HINT_FORMAT.fullmatch(hint):
        # A value that does not resolve (bad day, past, DST gap/fold, zone) is simply not recorded: the deadline stays
        # missing and is asked. There is no wording parse and no fallback.
        view = _require_resolution(await resolve('', hint, HINT_SLOT))
        if getattr(view, 'due_at', None) is not None:
            pinned_hint = hint
        else:
            deadline = None
    else:
        deadline = None            # no usable normalized value from the model: never read from the wording, asked instead
    if proposal_selection is not None:
        pid = await asyncio.to_thread(preview_proposal, store, invocation.execution, channel_id=channel_id,
                                      selection=proposal_selection)
        if pid is not None:
            if observe is None:
                raise StorageError('PERMISSION_UNVERIFIED')
            await observe((pid,))
    await _require_grant(authorize, tuple(sorted(set(snapshot().source_ids) | set(invocation.execution.source_ids))))
    invocation = replace(invocation, provenance=snapshot())
    pair = lambda s: None if s is None else (s.start, s.end)   # noqa: E731
    return await asyncio.to_thread(open_semantic_flow, store, invocation, evidence_id=evidence_id, bot_user_id=bot_user_id,
                                   channel_id=channel_id, title=pair(title), owner=pair(owner), deadline=pair(deadline),
                                   hint=pinned_hint, review=review, deferred=deferred, candidate_meta=candidate_meta, auto=auto,
                                   pending_deadline=None if pending_deadline is None else tuple(pending_deadline),
                                   new_task=bool(new_task), proposal_selection=proposal_selection, clarify=clarify, epoch=epoch)


# ---------------------------------------------------------------- question + ACK focus

def _title_text(c, team, record):
    """Bound proposal -> its sealed title; otherwise the root title span sliced from the original evidence."""
    if record.get('proposal'):
        p = c.execute('SELECT title FROM task_proposals WHERE id=? AND team_id=?', (record['proposal']['proposal_id'], team)).fetchone()
        if not p or not p['title']:
            raise StorageError('INVALID_EVIDENCE')
        return p['title']
    if record.get('title_receipt') is not None:
        row = _title_row(c, team, record)       # P56: the leader's explicit NEW title (separate receipt; the root stays immutable)
        return _slice(row, record['title_receipt']['span'])
    return _slice(_ref(c, team, record['actor_id'], record['root_ref']['evidence_id']), record['title_span'])


def _receipt_row(c, team, record, r):
    """The CURRENT message of a P56 receipt (new title / the choice itself): authored by the flow's actor, its event is that very
    message, its scope lies inside the flow's scope. An edited/deleted/foreign contributor fails closed."""
    if not isinstance(r, dict) or r.get('kind') != 'semantic' or record.get('proposal'):
        raise StorageError('INVALID_EVIDENCE')
    row = _ref(c, team, record['actor_id'], r['evidence_id'], r['message_id'])
    sources = r.get('source_ids')
    if (r.get('event_key') != 'message:' + str(row['message_id']) or not isinstance(sources, list) or not sources
            or not set(sources) <= set(record['scope_source_ids']) or row['source_id'] not in record['scope_source_ids']):
        raise StorageError('INVALID_EVIDENCE')
    _current(c, team, record['actor_id'], row)
    return row


def _title_row(c, team, record):
    row = _receipt_row(c, team, record, record['title_receipt'])
    _slice(row, record['title_receipt']['span'])
    return row


def _contributors(c, team, record):
    """[(current message row, receipt)] of every P56 contributor besides the root and the P15 field receipts: the explicit new
    title and the CHOICE evidence (present whenever a choice was made, even without a title). Each must still be current."""
    out = []
    if record.get('title_receipt') is not None:
        out.append((_title_row(c, team, record), record['title_receipt']))
    d = _clarify(record)
    if d is not None and d['choice'] is not None:
        out.append((_receipt_row(c, team, record, record.get('choice_receipt')), record['choice_receipt']))
    return out


def _owner_display(c, store, team, record):
    receipt = record['fields']['owner']
    if receipt is None:
        return None
    try:
        return '<@' + _field(c, store, team, record, 'owner', receipt)[0] + '>'
    except FieldUnresolved:
        return None


def _deadline_display(c, store, team, record, *, legacy=False):
    """P51: the deadline as '2026/12/19 17:00' in the zone PINNED by its ledger record (never the current team zone, so a
    sealed preview reproduces after a settings change). ``legacy`` = the pre-P51 text, accepted only when binding a delivery
    that was prepared before the upgrade."""
    receipt = record['fields']['deadline']
    if receipt is None:
        return None
    try:
        _field(c, store, team, record, 'deadline', receipt)       # still current + future, else "待補"
    except FieldUnresolved:
        return None
    scope = ExecutionScope(record['guild_id'], team, 'user', record['actor_id'], receipt['event_key'], tuple(receipt['source_ids']))
    entry = _ledger_load(c, store, scope, HINT_SLOT if receipt.get('hint') else _slot_of('deadline', receipt))
    if entry is None or not entry.record.get('outcome'):
        raise StorageError('INVALID_EVIDENCE')
    deadline = entry.record['outcome']['deadline']
    if legacy:
        return '%s（%s）' % (deadline['local_due_at'].replace('T', ' '), entry.record['settings']['timezone'])
    shown = DisplayClock.pinned(entry.record['settings']['timezone']).format(deadline['due_at'], missing=None)
    if shown is None:
        raise StorageError('INVALID_EVIDENCE')
    return shown


def render_semantic(title, owner, deadline, missing_fields, *, review=False, deferred=False, clarify=None):
    """Fixed template over one sealed semantic revision. Shows the interpreted values (owner as a mention, the
    deadline in the confirmed project zone) so the leader can verify them; confirmation is the control token.
    ``clarify``: an UNANSWERED new-or-update clarification asks its one fixed question (no check mark is offered)."""
    if clarify is not None and pc.pending(clarify) and clarify['kind'] == 'new_or_update':
        return '\n'.join(['這可能是一項新的任務，也可能是要調整既有任務，我不確定；目前沒有建立或變更任何任務。', '工作：' + title,
                          '主責：' + (owner or '待補'), '期限：' + (deadline or '待補'),
                          '請回覆這則訊息告訴我：要「另外新增」這一項（可一併寫出新的工作名稱），還是要「調整既有任務」。'])
    head = ('我不確定這是不是要指派的任務，目前沒有建立任何任務。若是，草稿如下：' if review
            else '任務草稿（尚未建立正式任務）：')
    lines = [head, '工作：' + title, '主責：' + (owner or '待補'), '期限：' + (deadline or '待補')]
    if missing_fields:
        names = {'owner': '主責', 'deadline': '期限'}
        lines.append('還缺：' + '、'.join(names[f] for f in missing_fields) + '。請回覆這則訊息補上，已有的欄位會保留。'
                     + ('（期限等你之後告知。）' if deferred and 'deadline' in missing_fields else '')
                     + ('主責無法唯一確認（沒有符合的成員或有多位符合）時，請直接 @ 那位成員，不要只寫名字。' if 'owner' in missing_fields else '')
                     + ('期限請寫出明確的日期與時間（含上午／下午）。' if 'deadline' in missing_fields and not deferred else ''))
    else:
        lines.append('確認請回覆這則訊息並只傳 ✅；要修改請直接回覆。未確認前不會建立任務。')
    return '\n'.join(lines)


def render_for(c, store, team, record, *, legacy=False):
    """The exact text of the ACKed question/preview for this revision. A retired (non-semantic) draft has none."""
    if not _semantic_root(record):
        raise StorageError('INVALID_EVIDENCE')
    flags = record['semantic']
    return render_semantic(_title_text(c, team, record), _owner_display(c, store, team, record),
                           _deadline_display(c, store, team, record, legacy=legacy), missing(record),
                           review=bool(flags.get('review')), deferred=bool(flags.get('deferred')), clarify=_clarify(record))


def question_text(store, team, root, version):
    with store.connection() as c:
        records = _records(store, c, team, root)
        if not records or len(records) < version:
            raise StorageError('INVALID_EVIDENCE')
        record = records[-1]
        if (record['question_version'] != version or _status(store, record) not in LIVE
                or not _semantic_root(record)):
            raise StorageError('VERSION_CONFLICT')
        return render_for(c, store, team, record)


def bind_question(store, scope, *, channel_id, delivery_id, root, version):
    """After prepare_reply returned ``delivery_id``, before dispatch. ACK = delivery later 'sent'."""
    team, actor = scope.team_id, scope.actor_id
    key = QUESTION_PREFIX + delivery_id
    with store.connection(write=True) as c:
        records = _records(store, c, team, root)
        if not records:
            raise StorageError('INVALID_EVIDENCE')
        head = records[-1]
        if (not _flow_scope_ok(head, scope, channel_id) or head['question_version'] != version
                or _status(store, head) not in LIVE or not _semantic_root(head) or _epoch_stale(c, team, head)):
            raise StorageError('VERSION_CONFLICT')
        d = c.execute('SELECT * FROM deliveries WHERE id=? AND team_id=?', (delivery_id, team)).fetchone()
        if not d or d['requester_user_id'] != actor or d['transport_kind'] != 'reply':
            raise StorageError('INVALID_EVIDENCE')
        a = c.execute('SELECT * FROM artifacts WHERE id=? AND team_id=?', (d['artifact_id'], team)).fetchone()
        if (not a or a['purpose'] != 'query_answer' or a['destination_kind'] != 'channel' or a['destination_id'] != str(channel_id)
                or a['redacted_at'] or a['deleted_at'] or a['invalidated_at']):
            raise StorageError('INVALID_EVIDENCE')
        sources = set(store.source_ids(c, a['id'], team))
        if head['source_id'] not in sources or not sources <= set(scope.source_ids):
            raise StorageError('INVALID_EVIDENCE')
        if a['content'] != render_for(c, store, team, head) and a['content'] != render_for(c, store, team, head, legacy=True):
            raise StorageError('INVALID_EVIDENCE')       # (legacy = a pre-P51 delivery still in flight across the upgrade)
        record = {'v': 1, 'root': root, 'version': version, 'delivery_id': delivery_id, 'artifact_id': a['id'],
                  'content_digest': a['content_digest'], 'channel_id': str(channel_id), 'requester_id': actor,
                  'event_key': scope.event_key, 'source_ids': sorted(sources)}
        existing = _get(store, c, team, key, QUESTION_TOOL)
        if existing is not None:
            if existing != record:
                raise StorageError('VERSION_CONFLICT')
            return record
        _put(store, c, team, actor, key, QUESTION_TOOL, record)
        return record


def _question_delivery(store, c, scope, channel_id, d):
    """Full validity of ONE question delivery (same proof for explicit reply and default focus):
    ACK, unique provider ID, seal, scope/channel/requester BEFORE artifact/flow reads, artifact
    alive + digest + source binding, flow CAS on the current question version."""
    team = scope.team_id
    if not d or d['state'] != 'sent' or not d['sent_at'] or not d['provider_message_id']:
        return 'none', None
    if c.execute('SELECT count(*) FROM deliveries WHERE team_id=? AND provider_message_id=?',
                 (team, d['provider_message_id'])).fetchone()[0] != 1:
        return 'ambiguous', None
    q = _get(store, c, team, QUESTION_PREFIX + d['id'], QUESTION_TOOL)
    if q is None:
        return 'none', None
    if q['delivery_id'] != d['id'] or d['requester_user_id'] != q['requester_id']:
        raise StorageError('INVALID_EVIDENCE')
    if q['channel_id'] != str(channel_id) or not set(q['source_ids']) <= set(scope.source_ids):
        return 'restricted', None
    if q['requester_id'] != scope.actor_id:
        return 'not_allowed', None
    a = c.execute('SELECT * FROM artifacts WHERE id=? AND team_id=?', (d['artifact_id'], team)).fetchone()
    if (not a or q['artifact_id'] != a['id'] or q['content_digest'] != a['content_digest'] or a['destination_id'] != q['channel_id']
            or a['redacted_at'] or a['deleted_at'] or a['invalidated_at']
            or set(store.source_ids(c, a['id'], team)) != set(q['source_ids'])):
        return 'stale', None        # deleted/redacted/rebound question is never a target
    records = _records(store, c, team, q['root'])
    if not records:
        raise StorageError('INVALID_EVIDENCE')
    head = records[-1]
    if head['actor_id'] != scope.actor_id:
        return 'not_allowed', None
    if not _flow_scope_ok(head, scope, channel_id):
        return 'restricted', None
    if (_status(store, head) not in LIVE or head['question_version'] != q['version']
            or not _semantic_root(head)):
        return 'stale', None        # includes a retired relation-pattern draft: never a target, never edited
    if _epoch_stale(c, team, head):
        return 'stale', None        # P56: opened under another leadership epoch: never a target (list, Reply, default, guard)
    return 'flow', records


def _question_for_reply(store, c, scope, channel_id, reply_to_message_id):
    """('none'|'ambiguous'|'restricted'|'stale'|'not_allowed'|'flow', records)."""
    reply = str(reply_to_message_id or '')
    if not reply.isascii() or not reply.isdecimal():
        return 'none', None
    matches = c.execute('SELECT * FROM deliveries WHERE team_id=? AND provider_message_id=?', (scope.team_id, reply)).fetchall()
    if len(matches) > 1:
        return 'ambiguous', None
    return _question_delivery(store, c, scope, channel_id, matches[0] if matches else None)


def _routed_deliveries(c, scope, channel_id, prefix, sent_after=None):
    """Deliveries this actor requested whose artifact really went to ``channel_id`` (and were ACKed
    after ``sent_after``) and that have a bound row under ``prefix``+delivery id."""
    sql = """SELECT d.* FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id
             WHERE d.team_id=? AND d.requester_user_id=? AND a.destination_kind='channel' AND a.destination_id=?
               AND d.state='sent' AND d.sent_at IS NOT NULL
               AND EXISTS (SELECT 1 FROM operation_requests o WHERE o.team_id=d.team_id AND o.idempotency_key=?||d.id)"""
    args = [scope.team_id, scope.actor_id, str(channel_id), prefix]
    if sent_after is not None:
        sql += ' AND d.sent_at>=?'
        args.append(sent_after)
    return c.execute(sql + ' ORDER BY d.id', args).fetchall()


def _valid_flow_targets(store, c, scope, channel_id, states):
    """Heads (one per root) whose CURRENT question is a fully valid ACKed delivery."""
    found = {}
    # Discovery by the REAL routing of the outbox (delivery requester + artifact destination + ACK
    # time), never by the bound row's own JSON: a tampered row in THIS channel is still found and
    # then fails its seal (=> callers fail closed). A flow never outlives FLOW_TTL_SECONDS from its
    # root, which precedes its questions, so older ACKs cannot be eligible. Each candidate is then
    # FULLY verified by _question_delivery (seal, ACK, scope, CAS). Trust boundary: this detects
    # partial corruption of bound rows; it does not claim to survive arbitrary DB row deletion.
    for d in _routed_deliveries(c, scope, channel_id, QUESTION_PREFIX, store.later(-FLOW_TTL_SECONDS)):
        # Dead/stale questions return a state and are skipped; integrity failures RAISE (callers
        # fail closed for writes: skipping a tampered flow could make another one look unique).
        state, records = _question_delivery(store, c, scope, channel_id, d)
        if state == 'flow' and records[-1]['state'] in states:
            found[records[-1]['root']] = (records[-1], d['id'])
    return list(found.values())


PREVIEW_ELIGIBLE_SECONDS = 24 * 3600   # default focus on a preview: 24h after its real ACK (sent_at)


BARRIER_TOOL, BARRIER_PREFIX = 'task_focus_barrier_v1', 'task-focus-barrier:'
PREVIEW_FIELD = {'owner': 'owner', 'due_at': 'deadline'}


def _event_number(event_key):
    return int(str(event_key).split(':', 1)[1])


def _barrier(store, c, scope, channel_id):
    """Event key of the LATEST sealed pause row of this actor in this channel, or None (the channel's 'paused' state, written
    by focus_policy transitions: an explicit control or a verified genuine switch). A target whose newest event is not
    newer than it is no longer a DEFAULT target; an explicit Reply, a newer revision/new focus or a verified resume ends
    the effect."""
    best, team, actor = None, scope.team_id, scope.actor_id
    for (key,) in c.execute('SELECT idempotency_key FROM operation_requests WHERE team_id=? AND tool_name=? AND idempotency_key LIKE ?',
                            (team, BARRIER_TOOL, '%s%s:%s:%%' % (BARRIER_PREFIX, channel_id, actor))).fetchall():
        record = _get(store, c, team, key, BARRIER_TOOL)
        if record.get('actor_id') != actor or record.get('channel_id') != str(channel_id):
            raise StorageError('INVALID_EVIDENCE')
        try:
            if best is None or _event_number(record['event_key']) > _event_number(best):
                best = record['event_key']
        except (KeyError, IndexError, ValueError):
            raise StorageError('INVALID_EVIDENCE') from None
    return best


def _hidden(barrier, event_key):
    """True when a pause barrier hides a target whose newest event is ``event_key`` from DEFAULT addressing."""
    return not fp.after(event_key, barrier)


def _universe(store, c, scope, channel_id):
    """(entries, payload, corrupt): EVERY live target this actor can address in this channel (the leader's ACKed
    directive/semantic drafts and the actor's own ACKed proposal previews), each with the reason it is NOT
    default-eligible. Read-only; usable inside a write transaction. Corrupt rows are reported, never skipped."""
    team, actor = scope.team_id, scope.actor_id
    entries, payload, corrupt = [], {}, False
    try:
        barrier = _barrier(store, c, scope, channel_id)
    except StorageError:
        return [], {}, True
    if _is_leader(c, team, actor):
        try:
            heads = _valid_flow_targets(store, c, scope, channel_id, ('open', 'paused'))
        except StorageError:
            heads, corrupt = [], True
        for head, _ in heads:
            reason = ('paused' if head['state'] == 'paused' else 'review' if not _defaultable(head)
                      else 'barrier' if _hidden(barrier, head['event_key']) else None)
            try:
                title = _title_text(c, team, head)
            except StorageError:
                title = None
            try:
                _contributors(c, team, head)           # P56: a new-title / choice message edited or deleted => not a target
            except StorageError:
                reason = reason or 'edited'
            try:
                _current(c, team, head['actor_id'], _ref(c, team, head['actor_id'], head['root_ref']['evidence_id'],
                                                         head['root_ref']['message_id']))
            except StorageError:
                reason = reason or 'edited'
            key = ('flow', head['root'], head['version'])
            entries.append(fp.Entry(key, title, tuple(missing(head)), reason))
            payload[key] = head
    previews, broken = tf.preview_candidates(store, c, scope, channel_id=channel_id)
    corrupt = corrupt or broken
    cutoff = parse_instant(store.later(-PREVIEW_ELIGIBLE_SECONDS))
    for p in previews:
        reason = ('age' if parse_instant(p['sent_at']) < cutoff else 'barrier' if _hidden(barrier, p.get('event_key')) else None)
        try:
            title = tf._revision(store, c, team, p['proposal_id'], p['version'])['after']['title']
        except StorageError:
            title = None
        key = ('proposal', p['proposal_id'], p['version'])
        entries.append(fp.Entry(key, title, tuple(PREVIEW_FIELD.get(m, m) for m in p['missing_fields']), reason))
        payload[key] = p
    return entries, payload, corrupt


def _decide(store, c, scope, channel_id, evidence, field, ref, reply=None):
    entries, payload, corrupt = _universe(store, c, scope, channel_id)
    if corrupt:
        return {'state': 'blocked'}
    d = fp.decide(entries, evidence, field=field, ref=ref, reply=reply)
    if d.kind == 'target' and d.reason == 'reply':
        return {'state': 'reply_ok', 'key': d.entry.key}          # an explicit Reply selects ONLY its own target
    if d.kind == 'target':
        key = d.entry.key
        if key[0] == 'flow':
            return {**summary(store, payload[key]), 'state': 'flow', 'flow_state': 'open', 'via': 'unique', 'key': key, 'by': d.reason}
        return {**payload[key], 'via': 'unique', 'key': key, 'by': d.reason}
    if d.kind == 'stale':
        return {'state': 'suppressed' if d.reason in ('barrier', 'paused') else 'stale', 'reason': d.reason}
    if d.kind in ('ambiguous', 'conflict', 'unbound'):
        return {'state': d.kind}
    return {'state': 'none'}


def decide_default(store, scope, *, channel_id, evidence='', field='any', ref=None, reply=None):
    """The shared focus decision (see focus_policy): one target, or why none. ``reply`` = (kind, id) of the target an
    explicit Reply verifiably selected: the answer is then 'reply_ok' for exactly that target, or 'conflict'."""
    with store.connection() as c:
        return _decide(store, c, scope, channel_id, evidence, field, ref, reply)


def default_guard(store, scope, *, channel_id, evidence='', field='any', reply=False):
    """Writer-side recheck: ``guard(c, kind, id)`` re-runs the SAME decision inside the write transaction and refuses
    (VERSION_CONFLICT) unless it still selects exactly that target (``reply``: the explicit Reply's own target, refused on
    a conflicting title reference)."""
    def guard(c, kind, ident):
        d = _decide(store, c, scope, channel_id, evidence, field, None, (kind, ident) if reply else None)
        if reply:
            ok = d.get('state') == 'reply_ok'
        else:
            ok = d.get('state') in ('flow', 'proposal') and tuple(d['key'][:2]) == (kind, ident)
        if not ok:
            raise StorageError('VERSION_CONFLICT')
    return guard


def has_live_focus(store, scope, *, channel_id):
    """Read-only: is there any default-eligible target (so a pause/switch has something to act on)?"""
    with store.connection() as c:
        entries, _, corrupt = _universe(store, c, scope, channel_id)
        return corrupt or any(e.reason is None for e in entries)


def apply_event(store, scope, *, channel_id, kind):
    """Channel adapter of focus_policy.transition: persist the PAUSED state (ONE sealed barrier row for this
    actor+channel; no draft/proposal is mutated) when the event kind pauses. Read/new/continue/other never write.
    Implicit short answers stop reaching older targets until a newer focus, an explicit Reply or a verified resume."""
    if not fp.transition(False, kind) or kind == 'reply':
        return 0
    with store.connection(write=True) as c:
        entries, _, corrupt = _universe(store, c, scope, channel_id)
        live = [e for e in entries if e.reason is None]
        if not live and not corrupt:
            return 0
        key = '%s%s:%s:%s' % (BARRIER_PREFIX, channel_id, scope.actor_id, scope.event_key)
        if _get(store, c, scope.team_id, key, BARRIER_TOOL) is None:
            _put(store, c, scope.team_id, scope.actor_id, key, BARRIER_TOOL,
                 {'v': 1, 'actor_id': scope.actor_id, 'channel_id': str(channel_id), 'event_key': scope.event_key})
        return max(len(live), 1)


def select_task_focus(store, scope, *, channel_id, reply_to_message_id=None, field='any', evidence='', ref=None):
    """ONE selector over directive flows AND proposal previews.

    Explicit reply: the replied-to question/preview only (no fallback to anything else).
    Default: focus_policy.decide over every live target (see ``_universe``); an integrity problem in the default scan
    => 'blocked' (writes fail closed; QA unaffected). 'suppressed' = a pause barrier hides the only matching target."""
    with store.connection() as c:
        if reply_to_message_id:
            found = None
            if _is_leader(c, scope.team_id, scope.actor_id):
                state, records = _question_for_reply(store, c, scope, channel_id, reply_to_message_id)
                if state == 'flow':
                    found = {**summary(store, records[-1]), 'state': 'flow', 'flow_state': records[-1]['state'], 'via': 'reply'}
                    key = ('flow', records[-1]['root'])
                elif state != 'none':
                    return {'state': state}
            if found is None:
                focus = tf.reply_focus_in(store, c, scope, channel_id=channel_id, reply_to_message_id=reply_to_message_id)
                if focus['state'] != 'proposal':
                    return {'state': focus['state']}
                found, key = {**focus, 'via': 'reply'}, ('proposal', focus['proposal_id'])
            # A Reply selects ONLY its own target: a title reference to ANOTHER live draft/preview is a conflict.
            if evidence and _decide(store, c, scope, channel_id, evidence, field, None, key).get('state') != 'reply_ok':
                return {'state': 'conflict'}
            return found
        return _decide(store, c, scope, channel_id, evidence, field, ref)


def has_paused_flow(store, scope, *, channel_id):
    """Read-only: does this leader have a valid ACKed PAUSED flow in this channel (a legacy paused revision, or an open
    flow hidden by a pause barrier)? (corrupt => True, so a field-like message is answered with fixed text instead of
    ordinary QA)."""
    with store.connection() as c:
        if not _is_leader(c, scope.team_id, scope.actor_id):
            return False
        try:
            if _valid_flow_targets(store, c, scope, channel_id, ('paused',)):
                return True
            barrier = _barrier(store, c, scope, channel_id)
            return any(_hidden(barrier, t[0]['event_key'])
                       for t in _valid_flow_targets(store, c, scope, channel_id, ('open',)))
        except StorageError:
            return True


def event_replay(store, scope, *, channel_id):
    """Same-event retry (crash/restart/redelivery) for THIS actor in this channel/scope:
    {'state': 'completed', 'task'} | {'state': 'question', ...} | {'state': 'cancelled'} | None.
    Only a head revision written by this very event is re-asked (never an older question)."""
    team, actor = scope.team_id, scope.actor_id
    with store.connection() as c:
        # 1) Completed task written by THIS event (independent of flow eligibility/TTL). Unsealed
        #    JSON only DISCOVERS the candidate; the sealed row, flow chain and scope are verified.
        for (key,) in c.execute("""SELECT idempotency_key FROM operation_requests WHERE team_id=? AND tool_name=? AND actor_id=?
                AND json_extract(result_json,'$.event_key')=?""", (team, DIRECTIVE_TOOL, actor, scope.event_key)):
            root = key[len(DIRECTIVE_PREFIX):]
            done = _get(store, c, team, key, DIRECTIVE_TOOL)
            records = _records(store, c, team, root)
            if done.get('event_key') != scope.event_key or not records or not _flow_scope_ok(records[-1], scope, channel_id):
                continue
            return {'state': 'completed', 'task': _replay(store, c, scope, root)}
        # 2) A flow revision written by THIS event, in THIS channel (other channels' rows are never read).
        roots = {key[len(FLOW_PREFIX):].rsplit(':', 1)[0] for (key,) in c.execute(
            """SELECT idempotency_key FROM operation_requests WHERE team_id=? AND tool_name=? AND actor_id=?
               AND json_extract(result_json,'$.event_key')=? AND json_extract(result_json,'$.channel_id')=?""",
            (team, FLOW_TOOL, actor, scope.event_key, str(channel_id)))}
        for root in sorted(roots):
            records = _records(store, c, team, root)          # full sealed chain of the RELEVANT root
            head = records[-1]
            if not _flow_scope_ok(head, scope, channel_id):
                continue
            if not _is_leader(c, team, actor) and any(r['event_key'] == scope.event_key for r in records):
                return {'state': 'refused'}   # this event already acted as leader: never re-run it as a member
            if head['event_key'] != scope.event_key or not _semantic_root(head):
                continue                                      # a retired draft is never re-offered
            if head['op'] == 'cancel':
                return {'state': 'cancelled'}
            hd = _clarify(head)
            if head['op'] == 'choose' and hd is not None and pc.effect(hd) == pc.CLOSE:
                return {'state': 'clarified_existing'}        # P56: this very event closed the clarification (nothing written)
            if (head['op'] in ('open', 'answer', 'resume', 'refresh', 'choose') and _status(store, head) == 'open'
                    and _is_leader(c, team, actor) and not _epoch_stale(c, team, head)):   # never re-offer to a non-leader
                out = {**summary(store, head), 'state': 'question'}
                # ``auto_commit``: the backend's own, authoritative mark that the shared writer would commit THIS head right now
                # without a confirmation: the untouched ``open`` revision of this very event, complete, and exactly what
                # ``auto_commit_ok`` accepts. Never an answer / correction / resume / refresh revision, never a review draft.
                out['auto_commit'] = bool(((head['op'] == 'open' and out.get('auto') is True)
                                           or (head['op'] in ('choose', 'answer') and hd is not None and not pc.blocks_write(hd)))
                                          and not out['missing'] and auto_commit_ok(head, scope, False, records))
                return out
    return None


def resume_unique(store, invocation, *, evidence_id, bot_user_id, channel_id):
    """Resume WITHOUT a reply, decided by the model's frame (followup=resume; the caller is the only gate on wording):
    resume only if exactly ONE paused flow of this leader in this channel still has a valid ACKed current question;
    >1 => 'ambiguous'. The captured current message, leader role, expiry/source/CAS all still apply."""
    scope, snap = tp._snapshot(invocation)
    with store.connection(write=True) as c:
        ref = tp.command_evidence(c, scope, snap, evidence_id)
        if scope.event_key != 'message:' + str(ref['message_id']):
            raise StorageError('INVALID_EVIDENCE')
        ta._full_current_text(c, scope.team_id, ref)
        if not _is_leader(c, scope.team_id, scope.actor_id):
            return {'state': 'none'}
        # Candidates: PAUSED flows plus open flows hidden by this actor's explicit pause barrier (resuming ONE
        # flow revises only that flow; its new event is newer than the barrier, i.e. a new focus).
        barrier = _barrier(store, c, scope, channel_id)
        paused = (_valid_flow_targets(store, c, scope, channel_id, ('paused',))
                  + [t for t in _valid_flow_targets(store, c, scope, channel_id, ('open',))
                     if _hidden(barrier, t[0]['event_key'])])
        if len(paused) != 1:
            return {'state': 'ambiguous' if paused else 'none'}
        head = paused[0][0]
        records = _records(store, c, scope.team_id, head['root'])
        record, _ = _revise(store, c, records, scope, 'resume', head['version'], state='open', reason=None)
        return {**summary(store, record), 'state': 'flow', 'flow_state': 'open', 'via': 'resume'}


# ---------------------------------------------------------------- transitions

def _live_head(store, c, scope, root):
    store.leader(c, scope.team_id, scope.actor_id)
    records = _records(store, c, scope.team_id, root)
    if not records or not _flow_scope_ok(records[-1], scope) or not _semantic_root(records[-1]):
        raise StorageError('INVALID_EVIDENCE')      # a retired relation-pattern draft is never read, answered or edited
    if _epoch_stale(c, scope.team_id, records[-1]):
        raise StorageError('VERSION_CONFLICT')      # P56: a clarification of another leadership epoch (incl. A->B->A) is dead
    return records


def pause_flow(store, scope, root, expected_version, *, reason='topic_switch'):
    """Topic switch: ordinary short answers no longer reach this flow; explicit reply resumes."""
    with store.connection(write=True) as c:
        records = _live_head(store, c, scope, root)
        if _status(store, records[-1]) != 'open':
            return summary(store, records[-1])
        return summary(store, _revise(store, c, records, scope, 'pause', expected_version, state='paused', reason=reason)[0])


def resume_flow(store, scope, root, expected_version, *, channel_id, reply_to_message_id):
    """Only through an explicit reply to THIS flow's current, ACKed question."""
    with store.connection(write=True) as c:
        records = _live_head(store, c, scope, root)
        state, focused = _question_for_reply(store, c, scope, channel_id, reply_to_message_id)
        if state != 'flow' or focused[-1]['root'] != root:
            raise StorageError('VERSION_CONFLICT')
        if records[-1]['state'] == 'open':
            return summary(store, records[-1])
        return summary(store, _revise(store, c, records, scope, 'resume', expected_version, state='open', reason=None)[0])


def _via_reply(store, c, scope, record, reply_to_message_id):
    if not reply_to_message_id:
        return False
    state, focused = _question_for_reply(store, c, scope, record['channel_id'], reply_to_message_id)
    if state != 'flow' or focused[-1]['root'] != record['root']:
        raise StorageError('VERSION_CONFLICT')
    return True


# ---------------------------------------------------------------- semantic follow-ups (no sentence classification)

def _current_event_ref(c, scope, snap, evidence_id):
    """The captured, current, actor-authored message of THIS event (full text, not a truncated excerpt)."""
    ref = tp.command_evidence(c, scope, snap, evidence_id)
    if scope.event_key != 'message:' + str(ref['message_id']):
        raise StorageError('INVALID_EVIDENCE')
    ta._full_current_text(c, scope.team_id, ref)
    return ref


def semantic_pending(store, scope, *, channel_id, reply_to_message_id=None, limit=3):
    """Read-only list of semantic flows the CURRENT message may relate to: the explicitly replied-to ACKed
    preview/question, else this leader's defaultable open flows waiting for a field. Order is deterministic so
    the routing prompt and the later handler agree; the write path re-checks versions (CAS) anyway."""
    with store.connection() as c:
        if not _is_leader(c, scope.team_id, scope.actor_id):
            return []
        try:
            if reply_to_message_id:
                state, records = _question_for_reply(store, c, scope, channel_id, reply_to_message_id)
                heads = [records[-1]] if state == 'flow' else []
                via = 'reply'
            else:
                barrier = _barrier(store, c, scope, channel_id)
                heads = [h for h, _ in _valid_flow_targets(store, c, scope, channel_id, ('open',))
                         if _defaultable(h) and not _hidden(barrier, h['event_key'])]
                via = 'unique'
        except StorageError:
            return []
        heads.sort(key=lambda h: h['root'])
        out = []
        for head in heads:
            try:       # never expose a draft whose original message was edited/deleted since
                row = _ref(c, scope.team_id, head['actor_id'], head['root_ref']['evidence_id'], head['root_ref']['message_id'])
                _current(c, scope.team_id, head['actor_id'], row)
                title = _title_text(c, scope.team_id, head)
                _contributors(c, scope.team_id, head)
                # P56: the CURRENT sealed values (verified through their own receipts) the model/actor may rely on
                owner, deadline = _owner_display(c, store, scope.team_id, head), _deadline_display(c, store, scope.team_id, head)
            except StorageError:
                continue
            out.append({**summary(store, head), 'semantic': is_semantic(head), 'via': via, 'title': title,
                        'owner': owner, 'deadline': deadline})
            if len(out) >= limit:
                break
        return out


def root_intact(store, scope, root):
    """False when the original message of this flow was edited/deleted since the preview (read-only)."""
    with store.connection() as c:
        records = _records(store, c, scope.team_id, root)
        if not records:
            return False
        head = records[-1]
        try:
            row = _ref(c, scope.team_id, head['actor_id'], head['root_ref']['evidence_id'], head['root_ref']['message_id'])
            _current(c, scope.team_id, head['actor_id'], row)
            _contributors(c, scope.team_id, head)        # every P56 contributor (new title, choice) must still be current
        except StorageError:
            return False
        return True


def _semantic_head(store, c, scope, root, reply_to_message_id, guard=None):
    records = _live_head(store, c, scope, root)
    head = records[-1]
    via = _via_reply(store, c, scope, head, reply_to_message_id) if reply_to_message_id else False
    if guard is not None:
        guard(c, 'flow', root)         # the shared focus decision is re-run inside THIS transaction (Reply or implicit)
    if _status(store, head) not in (('open', 'paused') if via else ('open',)):
        raise StorageError('VERSION_CONFLICT')
    _contributors(c, scope.team_id, head)      # P56: every contributor message (new title, the choice) must still be current
    return records, head, via


def _check_answers(answers):
    if (len({a['field'] for a in answers}) != len(answers)
            or any(a['field'] not in FIELDS or (a.get('hint') is not None and (a['field'] != 'deadline'
                   or not HINT_FORMAT.fullmatch(a['hint']))) for a in answers)):
        raise StorageError('INVALID_ARGUMENT')


def _apply_answers(c, store, scope, ref, head, answers, bot_user_id):
    """Fields of ``head`` with this event's (already pinned) answers merged in; unanswered fields keep their sealed receipts.
    ``FieldUnresolved`` => the caller writes nothing."""
    fields = dict(head['fields'])
    for answer in answers:
        pair = _span_pair(ref['evidence_excerpt'], bot_user_id, tuple(answer['span']))
        receipt = {'evidence_id': ref['id'], 'message_id': str(ref['message_id']), 'event_key': scope.event_key,
                   'source_ids': list(scope.source_ids), 'span': pair, 'kind': 'semantic',
                   **({'hint': answer['hint'], **({'norm': True} if answer.get('norm') else {})} if answer.get('hint') else {})}
        _field(c, store, scope.team_id, head, answer['field'], receipt)
        fields[answer['field']] = receipt
    return _clear_dead(c, store, scope.team_id, {**head, 'fields': fields}, None)


def _seal_clarify_auto(records, head, scope, op, via, flags, changes):
    """Seal ``clarify_auto`` ONLY when the writer would accept exactly the revision about to be written (explicit Reply to the
    current ACKed question, window, complete, no correction ...): evaluate ``_clarify_auto_ok`` on the candidate revision. The
    handler's request alone never counts, so no clarification is ever left half-committed or without a deliverable question."""
    if not via or head.get('state') != 'open':
        return flags
    candidate = {**head, **changes, 'semantic': {**flags, 'clarify_auto': True}, 'version': head['version'] + 1, 'op': op,
                 'event_key': scope.event_key}
    if _clarify_auto_ok(candidate, scope, False, list(records) + [candidate]):
        return {**flags, 'clarify_auto': True}
    return flags


def record_semantic_answer(store, invocation, root, expected_version, *, evidence_id, answers, bot_user_id, reply_to_message_id=None,
                           guard=None, auto=False):
    """Supplied/corrected fields of a semantic flow in ONE sealed revision (new version + new question version;
    the preview is re-rendered and the formal write still needs the confirmation Reply). ``answers`` is a list of
    {'field', 'span': (start, end), 'hint'} whose P15 records are already pinned for THIS event. Fields that are
    not answered keep their sealed receipts. P56: on a clarification this is also the PARTIAL change of an unanswered choice (the
    descriptor is untouched, the same question is re-rendered); ``auto`` = the handler's clear ``assign_task`` request, sealed
    as ``clarify_auto`` only when ``_clarify_auto_ok`` holds for this very revision."""
    scope, snap = tp._snapshot(invocation)
    if not answers:
        raise StorageError('INVALID_ARGUMENT')
    _check_answers(answers)
    with store.connection(write=True) as c:
        records, head, via = _semantic_head(store, c, scope, root, reply_to_message_id, guard)
        ref = _current_event_ref(c, scope, snap, evidence_id)
        fields = _apply_answers(c, store, scope, ref, head, answers, bot_user_id)
        flags = {k: v for k, v in head['semantic'].items() if k not in ('auto_reply_ok', 'clarify_auto')}
        # Slot completion without the check mark additionally needs an explicit Reply to the CURRENT ACKed question (``via``,
        # verified HERE in storage) within AUTO_REPLY_WINDOW of the flow's opening event. Sealed by this code only.
        if via and head.get('op') == 'open' and _within_reply_window(head['event_key'], scope.event_key):
            flags['auto_reply_ok'] = True
        changes = {'fields': fields, 'state': 'open', 'reason': None, 'question_version': head['version'] + 1}
        if auto and _clarify(head) is not None:
            flags = _seal_clarify_auto(records, head, scope, 'answer', via, flags, changes)
        record, _ = _revise(store, c, records, scope, 'answer', expected_version, semantic=flags, **changes)
        return summary(store, record)


async def _pin_answers(resolve, answers):
    """P15-pin this event's answers: (usable, unresolved field names). A permission/transient refusal raises (never 'missing')."""
    usable, unresolved = [], []
    for answer in answers:
        field, text, hint, use_hint = answer['field'], answer['text'], answer.get('hint'), None
        if field == 'owner':
            view = _require_resolution(await resolve(text, '', SEM_SLOTS['owner']))
            ok = getattr(view, 'owner_user_id', None) is not None
        else:
            if hint and HINT_FORMAT.fullmatch(hint):
                # A supplied normalized local value is primary: no wording parse, no fallback when it does not resolve.
                view = _require_resolution(await resolve('', hint, HINT_SLOT))
                ok = getattr(view, 'due_at', None) is not None
                use_hint = hint if ok else None
            else:
                ok = False             # no normalized value from the model: the wording is never parsed, the field is asked
        (usable if ok else unresolved).append({**answer, 'hint': use_hint} if ok else field)
    return usable, unresolved


def _storage_answers(usable):
    return [{'field': a['field'], 'span': a['span'], 'hint': a['hint'], 'norm': bool(a.get('norm') and a['hint'])} for a in usable]


async def answer_semantic_with_checks(store, invocation, root, expected_version, *, evidence_id, answers, resolve, snapshot,
                                      authorize, bot_user_id, reply_to_message_id=None, guard=None, auto=False, strict=False):
    """Pin P15 for THIS event's answers (a supplied hint is the deadline's primary input, else its span), live ACL last, then ONE revision.
    ``answers``: [{'field', 'span': (s, e), 'text', 'hint'}]. An answer that cannot be resolved is dropped (the
    old value stays; reported in ``unresolved``); if none can, nothing is written. ``strict`` (clarifications): ANY unresolved
    answer means nothing is written at all (never a silent partial reuse of the old value); ``auto``: see record_semantic_answer."""
    usable, unresolved = await _pin_answers(resolve, answers)
    if not usable or (strict and unresolved):
        return {'state': 'needs_clarification', 'field': unresolved[0] if unresolved else None, 'unresolved': unresolved}
    await _require_grant(authorize, tuple(sorted(set(snapshot().source_ids) | set(invocation.execution.source_ids))))
    invocation = replace(invocation, provenance=snapshot())
    try:
        out = await asyncio.to_thread(record_semantic_answer, store, invocation, root, expected_version, evidence_id=evidence_id,
                                      answers=_storage_answers(usable), bot_user_id=bot_user_id,
                                      reply_to_message_id=reply_to_message_id, guard=guard, auto=bool(auto))
    except FieldUnresolved as exc:
        return {'state': 'needs_clarification', 'field': getattr(exc, 'field', None), 'unresolved': unresolved}
    return {**out, 'unresolved': unresolved}


def cancel_semantic(store, invocation, root, expected_version, *, evidence_id, reply_to_message_id=None, guard=None):
    """The leader withdrew the interpretation (decided semantically by the model's native-call frame, authorized here:
    leader + own flow + explicit Reply or unique default focus). No task is written."""
    scope, snap = tp._snapshot(invocation)
    with store.connection(write=True) as c:
        records = _live_head(store, c, scope, root)
        head = records[-1]
        if _status(store, head) not in LIVE:
            return summary(store, head)
        if reply_to_message_id:
            _via_reply(store, c, scope, head, reply_to_message_id)
        if guard is not None:
            guard(c, 'flow', root)
        _current_event_ref(c, scope, snap, evidence_id)
        return summary(store, _revise(store, c, records, scope, 'cancel', expected_version, state='cancelled',
                                      reason='leader_cancelled')[0])


def choose_semantic(store, invocation, root, expected_version, *, choice, evidence_id, bot_user_id, title=None, answers=None,
                    auto=False, reply_to_message_id=None, guard=None):
    """P56: the leader's answer to an UNANSWERED clarification, decided by the model's frame and verified here: the sealed
    descriptor must still be pending (and of the current leadership epoch), ``choice`` must be one of its choices, the focus
    ``guard``/Reply must still select exactly this root. ONE sealed ``choose`` revision, which ALWAYS seals the evidence of
    the choice itself (``choice_receipt``: this event's current message, re-validated on every later read, preview, capture and
    write; editing/deleting it kills the flow even when no title was given):

    * ``existing``: the clarification (only) is closed (``cancelled``); nothing is created, changed or retargeted;
    * ``new``: the pending item continues, and this is the explicit "another task" decision the writer honours against the
      same-title rule (the immutable root flag is untouched). ``title`` = (start, end) of an explicit NEW title, a verbatim span
      of THIS event's message: a separate sealed ``title_receipt``; None keeps the root's own title. ``answers`` (already pinned
      owner / deadline of THIS event) are merged in the SAME revision (atomic: all or nothing); everything else keeps its sealed
      receipts. ``auto``: see ``_seal_clarify_auto``.
    A same-event retry replays the sealed revision."""
    scope, snap = tp._snapshot(invocation)
    answers = list(answers or ())
    _check_answers(answers)
    with store.connection(write=True) as c:
        for old in _live_head(store, c, scope, root):
            if old['event_key'] == scope.event_key and old['op'] == 'choose':
                od = _clarify(old)
                if od is None or od['choice'] != choice:
                    raise StorageError('VERSION_CONFLICT')
                return summary(store, _records(store, c, scope.team_id, root)[-1])
        records, head, via = _semantic_head(store, c, scope, root, reply_to_message_id, guard)
        d = _clarify(head)
        if d is None or not pc.pending(d):
            raise StorageError('VERSION_CONFLICT')          # nothing to answer (already answered, or not a clarification)
        try:
            chosen = pc.choose(d, choice)
        except ValueError:
            raise StorageError('INVALID_ARGUMENT') from None
        ref = _current_event_ref(c, scope, snap, evidence_id)
        flags = {k: v for k, v in head['semantic'].items() if k not in ('auto_reply_ok', 'clarify_auto')}
        flags['clarify'] = chosen
        changes = {'choice_receipt': {'evidence_id': ref['id'], 'message_id': str(ref['message_id']), 'event_key': scope.event_key,
                                      'source_ids': list(scope.source_ids), 'kind': 'semantic'},
                   'question_version': head['version'] + 1}
        if pc.effect(chosen) == pc.CLOSE:
            if title is not None or answers:
                raise StorageError('INVALID_ARGUMENT')      # closing never carries a value
            record, _ = _revise(store, c, records, scope, 'choose', expected_version, state='cancelled', reason='clarify_existing',
                                semantic=flags, **changes)
            return summary(store, record)
        changes.update(state='open', reason=None)
        if title is not None:
            if head.get('proposal'):
                raise StorageError('INVALID_ARGUMENT')      # a proposal-bound title is the proposal's own
            pair = _span_pair(ref['evidence_excerpt'], bot_user_id, tuple(title))
            changes['title_receipt'] = {'evidence_id': ref['id'], 'message_id': str(ref['message_id']), 'event_key': scope.event_key,
                                        'source_ids': list(scope.source_ids), 'span': pair, 'kind': 'semantic'}
        if answers:
            changes['fields'] = _apply_answers(c, store, scope, ref, head, answers, bot_user_id)   # FieldUnresolved => nothing written
        if auto:
            flags = _seal_clarify_auto(records, head, scope, 'choose', via, flags, changes)
        record, _ = _revise(store, c, records, scope, 'choose', expected_version, semantic=flags, **changes)
        return summary(store, record)


async def choose_with_checks(store, invocation, root, expected_version, *, choice, evidence_id, bot_user_id, title, auto, snapshot,
                             authorize, answers=(), resolve=None, reply_to_message_id=None, guard=None):
    """Pin P15 for any owner / deadline given WITH the choice (all-or-nothing: ONE unusable value means nothing is written, the
    previous question stays valid), requester's fresh live ACL LAST, then ONE ``choose`` revision. ``title`` is a Span or None."""
    usable = []
    if answers:
        usable, unresolved = await _pin_answers(resolve, answers)
        if unresolved or not usable:
            return {'state': 'needs_clarification', 'field': unresolved[0] if unresolved else None, 'unresolved': unresolved}
    await _require_grant(authorize, tuple(sorted(set(snapshot().source_ids) | set(invocation.execution.source_ids))))
    invocation = replace(invocation, provenance=snapshot())
    try:
        return await asyncio.to_thread(choose_semantic, store, invocation, root, expected_version, choice=choice,
                                       evidence_id=evidence_id, bot_user_id=bot_user_id,
                                       title=None if title is None else (title.start, title.end), answers=_storage_answers(usable),
                                       auto=bool(auto), reply_to_message_id=reply_to_message_id, guard=guard)
    except FieldUnresolved as exc:
        return {'state': 'needs_clarification', 'field': getattr(exc, 'field', None), 'unresolved': []}


def refresh_semantic(store, invocation, root, expected_version, *, reply_to_message_id=None):
    """A filled field went semantically stale (e.g. the deadline passed before the confirmation): clear ONLY
    that field in a sealed revision and bump the question version so the preview is re-asked."""
    scope, _ = tp._snapshot(invocation)
    with store.connection(write=True) as c:
        records, head, _ = _semantic_head(store, c, scope, root, reply_to_message_id)
        fields = _clear_dead(c, store, scope.team_id, head, None)
        if fields == head['fields']:
            return summary(store, head)
        record, _ = _revise(store, c, records, scope, 'refresh', expected_version, fields=fields, state='open', reason=None,
                            question_version=head['version'] + 1)
        return summary(store, record)


def _confirm_receipt(c, scope, snap, evidence_id, bot_user_id):
    ref = _current_event_ref(c, scope, snap, evidence_id)
    if not confirm_text(ref['evidence_excerpt'], bot_user_id):
        raise StorageError('INVALID_ARGUMENT')
    return ({'evidence_id': ref['id'], 'message_id': str(ref['message_id']), 'event_key': scope.event_key,
             'source_ids': list(scope.source_ids), 'kind': 'confirm'}, ref)


# ---------------------------------------------------------------- formal task write

def _evaluate(c, store, scope, snap, record, *, require_captured):
    team = scope.team_id
    root_row = _root(c, team, record)
    values, deps_sources, deps_evidence, refs = {}, set(), set(), {root_row['id']: root_row['source_id']}
    for field in FIELDS:
        receipt = record['fields'][field]
        if receipt is None:
            raise StorageError('INVALID_ARGUMENT')
        value, deps, source, eid = _field(c, store, team, record, field, receipt)
        values[field] = value
        deps_sources |= set(deps.source_ids)
        deps_evidence |= set(deps.evidence_ids)
        refs[eid] = source
    for crow, _ in _contributors(c, team, record):
        refs[crow['id']] = crow['source_id']   # the new-title / CHOICE messages are contributors too: current + (below) captured
    if require_captured:
        # Every message the write relies on was re-captured (fresh ACL, current) in THIS execution.
        if not set(refs) <= set(snap.captured_ids):
            raise StorageError('INVALID_EVIDENCE')
        if not deps_sources <= set(snap.source_ids) or not deps_evidence <= set(snap.evidence_ids):
            raise StorageError('INVALID_EVIDENCE')
    return root_row, values, refs, deps_sources


def find_replay(store, invocation, root):
    """Completed task for this root, disclosed only to the CURRENT leader who owns the flow, in scope."""
    scope, _ = tp._snapshot(invocation)
    with store.connection() as c:
        return _replay(store, c, scope, root)


def _replay(store, c, scope, root):
    done = _get(store, c, scope.team_id, DIRECTIVE_PREFIX + root, DIRECTIVE_TOOL)
    if done is None:
        return None
    store.leader(c, scope.team_id, scope.actor_id)
    if done.get('actor_id') != scope.actor_id:
        raise StorageError('ROLE_REQUIRED')
    task = c.execute('SELECT * FROM tasks WHERE id=? AND team_id=?', (done['task_id'], scope.team_id)).fetchone()
    if not task or not set(store.source_ids(c, task['id'], scope.team_id)) <= set(scope.source_ids):
        raise StorageError('INVALID_EVIDENCE')
    return dict(task)


def assign_from_directive(store, invocation, root, expected_version, *, bot_user_id, owner_access, presence,
                          evidence_id=None, reply_to_message_id=None, confirm=False, guard=None):
    """ONE transaction: every recheck -> task insert -> flow 'completed' revision -> directive ledger row.
    Returns {'state': 'completed'|'existing_task', ...}. An idempotent replay of a completed root returns its task.

    ``confirm``: the leader's explicit Reply (control token only) to the CURRENT ACKed preview of a SEMANTIC
    flow. A semantic flow is written only with it, EXCEPT a same-event ``auto`` flow (see ``auto_commit_ok``, re-checked
    here in the transaction); a confirmation can never write anything else."""
    scope, snap = tp._snapshot(invocation)
    team, actor = scope.team_id, scope.actor_id
    with store.connection(write=True) as c:
        store.leader(c, team, actor)
        old = _replay(store, c, scope, root)
        if old is not None:
            return {'state': 'completed', 'task': old, 'replayed': True}
        records = _live_head(store, c, scope, root)
        head = records[-1]
        d = _clarify(head)
        if d is not None and pc.blocks_write(d):
            raise StorageError('INVALID_ARGUMENT')       # an unanswered / closed clarification never writes (no check mark either)
        via = _via_reply(store, c, scope, head, reply_to_message_id) if evidence_id is not None else False
        # A paused flow is reachable ONLY through an explicit reply to its current, ACKed question.
        if _status(store, head) not in (('open', 'paused') if via else ('open',)) or head['version'] != expected_version:
            raise StorageError('VERSION_CONFLICT')
        validate_snapshot(c, team, snap)
        record = dict(head)
        confirmation = None
        auto = auto_commit_ok(head, scope, confirm, records)
        if is_semantic(head) != bool(confirm) and not auto:
            raise StorageError('INVALID_ARGUMENT')     # semantic <=> confirmation (except a same-event auto flow)
        if confirm:
            if not via or evidence_id is None:
                raise StorageError('INVALID_ARGUMENT')  # only an explicit Reply to the current ACKed preview
            confirmation, cref = _confirm_receipt(c, scope, snap, evidence_id, bot_user_id)
            record['confirmation'] = confirmation
        elif evidence_id is not None:
            raise StorageError('INVALID_ARGUMENT')     # a field answer is recorded by answer_semantic_with_checks, never inferred here
        if missing(record):
            raise StorageError('INVALID_ARGUMENT')
        root_row, values, refs, deps_sources = _evaluate(c, store, scope, snap, record, require_captured=True)
        if confirmation is not None:
            if cref['id'] not in set(snap.captured_ids):
                raise StorageError('INVALID_EVIDENCE')
            refs[cref['id']] = cref['source_id']
        bound, psources = record.get('proposal'), set()
        if bound:
            # Current CAS on the SAME proposal version; a stale/changed proposal never degrades into
            # an unrelated standalone task. Lineage must be observed (fresh ACL) by this execution.
            p = c.execute('SELECT state,version FROM task_proposals WHERE id=? AND team_id=?', (bound['proposal_id'], team)).fetchone()
            if not p or p['state'] not in tp.OPEN_STATES or p['version'] != bound['version']:
                raise StorageError('VERSION_CONFLICT')
            psources = set(tp.require_proposal_scope(store, c, scope, snap, bound['proposal_id']))
            if not set(bound['source_ids']) <= psources:
                raise StorageError('INVALID_EVIDENCE')
        title = _title_text(c, team, record)
        owner, due = values['owner'], values['deadline']
        # The task of this ORIGIN message (made by another trusted entry) outranks the same-title rule: the shared task service
        # below decides replay / conflict from exact identifiers; only a message with NO task of its own meets the title rule.
        made = origin.find_task(store, c, scope, root)
        # P56: a sealed ``new`` choice (its evidence was just re-validated by ``_evaluate``) IS the leader's explicit "another task"
        # decision made through a verified action: it lifts ONLY this same-title block for THIS flow (the immutable root flag
        # is untouched); every other flow, replay and origin rule keeps the full duplicate protection.
        explicit_new = d is not None and d['choice'] == 'new' and isinstance(record.get('choice_receipt'), dict)
        if made is None and not record['new_task'] and not explicit_new and _visible_same_title(store, c, scope, title):
            return {'state': 'existing_task'}
        if not isinstance(presence, ta.MemberPresence) or not {owner, actor} <= set(presence.present):
            raise StorageError('PERMISSION_UNVERIFIED')    # fresh REST human check, never stale DB alone
        if not isinstance(owner_access, ta.OwnerAccess):
            raise StorageError('TOOL_NOT_AVAILABLE')
        sources = tuple(sorted(set(snap.source_ids) | set(refs.values()) | deps_sources | psources))
        if not set(sources) <= set(scope.source_ids):
            raise StorageError('INVALID_EVIDENCE')
        access = owner_access.decision if (owner_access.owner_user_id == owner and set(sources) <= set(owner_access.source_ids)) else 'unknown'
        fingerprint = digest({'v': 1, 'root': root, 'root_digest': record['root_ref']['content_digest'], 'title': title,
                              'owner': owner, 'due': due, 'fields': record['fields'],
                              'proposal': [bound['proposal_id'], bound['version']] if bound else None,
                              **({'confirmation': confirmation['evidence_id']} if confirmation else {}),
                              **({'choice': record['choice_receipt']['evidence_id']} if explicit_new else {})})
        # THE shared task service: apply OR replay OR refuse this verified assignment inside this transaction. The root, the
        # complete evidence set (root + every field/confirmation message) and the sources are re-derived from the current,
        # captured, actor-authored evidence there; nothing about the origin is taken from loose parameters.
        outcome = origin.commit_assignment(
            store, c, scope, snap, evidence_id=root_row['id'], supporting=tuple(e for e in refs if e != root_row['id']),
            facts=origin.AssignmentFacts(title=title, owner=owner, due=due, fingerprint=fingerprint, sources=sources,
                                         owner_source_access=access, proposal_id=bound['proposal_id'] if bound else None))
        if outcome.state in ('conflict', 'ambiguous'):
            # another entry already made a DIFFERENT (or an indistinguishable) assignment from this very message: nothing is
            # written or claimed as new; the caller must ask
            return {'state': 'origin_conflict', 'task': outcome.task}
        task = outcome.task
        task_id = task['id']
        if outcome.state == 'applied' and bound:
            c.execute('''INSERT OR IGNORE INTO resource_evidence(resource_id,team_id,source_id,source_ref_id)
                SELECT ?,team_id,source_id,source_ref_id FROM resource_evidence WHERE resource_id=? AND team_id=?''',
                      (task_id, bound['proposal_id'], team))
            tp.promote_in_transaction(store, c, team, actor, bound['proposal_id'], bound['version'], task_id=task_id,
                                      command={'key': root, 'ref_id': root_row['id'], 'digest': fingerprint})
        _revise(store, c, records, scope, 'complete', expected_version, fields=record['fields'], state='completed',
                reason=None, task_id=task_id, **({'confirmation': confirmation} if confirmation else {}))
        _put(store, c, team, actor, DIRECTIVE_PREFIX + root, DIRECTIVE_TOOL,
             {'v': 1, 'root': root, 'actor_id': actor, 'task_id': task_id, 'fingerprint': fingerprint, 'event_key': scope.event_key},
             resource_id=task_id, resource_kind='task')
        # ``origin_replay``: this flow was closed onto a task another entry had already made (its receipt must not say "created")
        return {'state': 'completed', 'task': task, 'replayed': outcome.state == 'replay',
                **({'origin_replay': True} if outcome.state == 'replay' else {})}


def preview_owner(store, invocation, root, *, bot_user_id, evidence_id=None, reply_to_message_id=None, confirm=False):
    """Read-only sealed evaluation (no capture requirement) -> (owner_id, message refs to re-capture)."""
    scope, snap = tp._snapshot(invocation)
    with store.connection() as c:
        records = _live_head(store, c, scope, root)
        record = dict(records[-1])
        d = _clarify(record)
        if d is not None and pc.blocks_write(d):
            raise StorageError('INVALID_ARGUMENT')
        if is_semantic(record) != bool(confirm) and not auto_commit_ok(record, scope, confirm, records):
            raise StorageError('INVALID_ARGUMENT')
        if confirm:
            if evidence_id is None or not _via_reply(store, c, scope, record, reply_to_message_id):
                raise StorageError('INVALID_ARGUMENT')
            _confirm_receipt(c, scope, snap, evidence_id, bot_user_id)
        elif evidence_id is not None:
            raise StorageError('INVALID_ARGUMENT')
        _, values, _, _ = _evaluate(c, store, scope, snap, record, require_captured=False)
        messages = {(record['source_id'], record['root_ref']['message_id'])}
        for field in FIELDS:
            r = record['fields'][field]
            if r['event_key'] != scope.event_key:
                row = _ref(c, scope.team_id, scope.actor_id, r['evidence_id'])
                messages.add((row['source_id'], r['message_id']))
        for crow, r in _contributors(c, scope.team_id, record):     # new title / choice messages: re-captured like the fields
            if r['event_key'] != scope.event_key:
                messages.add((crow['source_id'], r['message_id']))
        bound = record.get('proposal')
        return values['owner'], sorted(messages), bound['proposal_id'] if bound else None


# ---------------------------------------------------------------- async wrappers (network OUTSIDE tx)

def _require_resolution(view):
    """A view without a sealed resolution is a permission/transient/stale/settings refusal: it may
    NEVER become a 'missing field'. Only a sealed record with an unresolved part may."""
    if getattr(view, 'resolution_id', None) is None:
        raise StorageError('PERMISSION_UNVERIFIED', str(getattr(view, 'reason_code', None) or 'RESOLUTION_UNAVAILABLE'))
    return view


async def _require_grant(authorize, required):
    from .access_policy import SourceAccessResult
    if authorize is None:
        raise StorageError('PERMISSION_UNVERIFIED')       # no checker => fail closed, never a default grant
    grant = await authorize(required)
    if type(grant) is not SourceAccessResult:
        raise StorageError('PERMISSION_UNVERIFIED')
    grant.require(required)


async def assign_with_checks(store, invocation, root, expected_version, *, bot_user_id, resolve, revalidate, recapture,
                             owner_checker, fetch_member, authorize, snapshot, evidence_id=None, reply_to_message_id=None,
                             observe=None, confirm=False, include=None, guard=None):
    """Write a SEMANTIC flow: with the leader's explicit check-mark Reply (``confirm``) or, for a writer-checked ``auto``
    flow, without evidence (``auto_commit_ok``). No evidence is ever interpreted here as a field answer.
    ``resolve``/``revalidate``/``guard`` are accepted for call compatibility only (field answers are pinned by
    ``answer_semantic_with_checks``; an explicit Reply is bound by ``_via_reply``).
    ``include(ProjectSnapshot)``: trusted inclusion of the flow's own verified dependencies (see flow_dependencies) so a
    draft whose P15 pins were taken in an older execution is re-validated, in bounded DB-only form, under this execution's
    fresh ACL grant. ``_evaluate`` is unchanged: every dep must still be in this execution's snapshot.
    ``recapture(source_id, message_id)``: fresh-ACL observe+capture of an earlier message into this
    execution. ``authorize(source_ids)``: requester's live ACL. Owner ACL is checked FOR THE OWNER."""
    actor = invocation.execution.actor_id
    old = await asyncio.to_thread(find_replay, store, invocation, root)
    if old is not None:
        return {'state': 'completed', 'task': old, 'replayed': True}
    if evidence_id is not None and not confirm:
        raise StorageError('INVALID_ARGUMENT')       # only the explicit check-mark Reply carries evidence into the writer
    if include is not None:
        try:
            include(await asyncio.to_thread(flow_dependencies, store, invocation.execution, root))
        except FieldUnresolved as exc:
            return {'state': 'needs_clarification', 'field': getattr(exc, 'field', None)}
    invocation = replace(invocation, provenance=snapshot())
    try:
        owner, messages, proposal_id = await asyncio.to_thread(
            preview_owner, store, invocation, root, bot_user_id=bot_user_id, evidence_id=evidence_id,
            reply_to_message_id=reply_to_message_id, confirm=confirm)
    except FieldUnresolved as exc:
        return {'state': 'needs_clarification', 'field': getattr(exc, 'field', None)}
    except StorageError as exc:
        if exc.error_code == 'INVALID_ARGUMENT':
            return {'state': 'needs_clarification'}
        raise
    for source_id, message_id in messages:
        await recapture(source_id, message_id)
    if proposal_id is not None:
        if observe is None:
            raise StorageError('PERMISSION_UNVERIFIED')
        await observe((proposal_id,))
    sources = tuple(sorted(set(snapshot().source_ids)))
    # The owner's ACL and the owner/actor membership are independent fresh reads (the final requester grant below still
    # comes after every one of them): run them concurrently, judged in the old order (ACL never raises, presence may).
    access, presence = await settle(ta.check_owner_access(owner_checker, owner, sources),
                                    ta.check_presence(fetch_member, sorted({owner, actor})))
    for outcome in (access, presence):
        if isinstance(outcome, Exception):
            raise outcome
    await _require_grant(authorize, tuple(sorted(set(snapshot().source_ids) | set(invocation.execution.source_ids))))
    invocation = replace(invocation, provenance=snapshot())
    return await asyncio.to_thread(assign_from_directive, store, invocation, root, expected_version, bot_user_id=bot_user_id,
                                   owner_access=access, presence=presence, evidence_id=evidence_id,
                                   reply_to_message_id=reply_to_message_id, confirm=confirm, guard=guard)
