"""Trusted task-field resolution ledger (P15 production adapter, DB side).

One ``operation_requests`` row per (team, actor, event, slot), tool ``task_resolution_v1``.
It stores metadata, HMAC digests and IDs only: never names, aliases or command text.
A record is a pinned VIEW for later replay. It is NOT task write authority: a future
task write must recheck every current condition inside its own transaction.
No function here performs network I/O; callers do Discord checks between transactions.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import hmac
import json
import re
from zoneinfo import available_timezones

from .common import StorageError, canonical, digest, identity, utc
from .evidence import ProjectSnapshot, validate_snapshot
from .private_chat import private_digest
from .tool_operations import ExecutionScope, _validate_scope

TOOL_NAME = 'task_resolution_v1'
KEY_PREFIX = 'task-resolution:'
RECORD_VERSION = 1
FIRST_PIN_MAX_AGE = timedelta(hours=24)
MAX_SKEW = timedelta(seconds=60)
RECORD_TTL = timedelta(hours=48)
DISCORD_EPOCH_MS = 1420070400000
DB_ONLY_REASONS = frozenset({'TIMEZONE_REQUIRED', 'SETTINGS_TRANSITION_PENDING', 'SETTINGS_CHANGED_SINCE_EVENT',
                             'SETTINGS_PROOF_INVALID', 'SETTINGS_SOURCE_OUT_OF_SCOPE'})
PROOF_KEYS = frozenset({'version', 'timezone', 'effective_at', 'confirmation_event_id', 'pending_action_id',
                        'lineage_source_ids'})
RECORD_KEYS = frozenset({'v', 'event_key', 'slot', 'actor_id', 'origin', 'scope_source_ids', 'input_digest',
                         'reference_at', 'expires_at', 'team_version', 'leader_user_id', 'actor_role',
                         'settings', 'dependencies', 'outcome'})
DEPENDENCY_KEYS = frozenset({'source_versions', 'evidence_ids'})


@lru_cache(maxsize=1)
def _zone_names():
    # Same exact-key rule as meeting_ai.task_resolution; host aliases are never accepted.
    return frozenset(available_timezones()) - {'localtime', 'posixrules', 'Factory'}


def parse_instant(value):
    if not isinstance(value, str):
        raise StorageError('INVALID_EVIDENCE')
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise StorageError('INVALID_EVIDENCE') from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise StorageError('INVALID_EVIDENCE')
    return parsed.astimezone(timezone.utc)


def event_instant(event_key):
    """Discord snowflake creation time of the trusted event key; no caller-supplied clock."""
    match = re.fullmatch(r'(?:message|interaction):([1-9][0-9]{0,19})', event_key or '')
    if not match:
        raise StorageError('INVALID_ARGUMENT')
    try:
        ms = (int(match[1]) >> 22) + DISCORD_EPOCH_MS
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        raise StorageError('INVALID_ARGUMENT') from None


def snowflake_at(instant, sequence=0):
    """Synthetic snowflake for fixtures/tests only."""
    ms = int(instant.astimezone(timezone.utc).timestamp() * 1000)
    return str(((ms - DISCORD_EPOCH_MS) << 22) | (sequence & 0x3FFFFF))


@dataclass(frozen=True)
class SettingsProof:
    """Projection of the current natively confirmed settings; NOT write authority."""
    version: int
    timezone: str
    effective_at: str
    confirmation_event_id: str
    pending_action_id: str
    lineage_source_ids: tuple[str, ...]

    def fingerprint(self):
        # Stable across cleanup_expired: payload presence/redaction is not part of it.
        return {'version': self.version, 'timezone': self.timezone, 'effective_at': self.effective_at,
                'confirmation_event_id': self.confirmation_event_id, 'pending_action_id': self.pending_action_id,
                'lineage_source_ids': list(self.lineage_source_ids)}


def read_settings_proof(c, store, team_id, reference_at, *, now, allow_future=False):
    """Return SettingsProof or a DB-only reason code. Expired/redacted applied payloads are accepted.

    ``allow_future`` (P40 read-only settings query ONLY; every other caller keeps the legacy fail-closed default): a version that
    is already effective is still proven while a LATER-effective version is merely scheduled. Every proof check below still runs."""
    rows = c.execute('SELECT * FROM team_settings WHERE team_id=? ORDER BY version DESC', (team_id,)).fetchall()
    current, newer, effective = None, False, None
    for row in rows:
        try:
            effective = parse_instant(row['effective_at'])
        except StorageError:
            return 'SETTINGS_PROOF_INVALID'
        if effective <= now:
            current = row
            break
        newer = True
    if current is None:
        return 'SETTINGS_TRANSITION_PENDING' if newer else 'TIMEZONE_REQUIRED'
    if newer and not allow_future:
        return 'SETTINGS_TRANSITION_PENDING'
    if effective > reference_at:
        return 'SETTINGS_CHANGED_SINCE_EVENT'
    try:
        ce = c.execute('SELECT * FROM confirmation_events WHERE id=? AND team_id=?',
                       (current['confirmation_event_id'], team_id)).fetchone()
        if (not ce or ce['action_kind'] != 'team_settings' or not isinstance(ce['event_key'], str)
                or not ce['event_key'].startswith('interaction:') or ce['confirmer_user_id'] != current['confirmed_by']):
            return 'SETTINGS_PROOF_INVALID'
        p = c.execute('SELECT * FROM pending_actions WHERE id=? AND team_id=?', (ce['pending_action_id'], team_id)).fetchone()
        # 'superseded' is accepted ONLY here, for an already-APPLIED version (the chain above already proves it was applied from this
        # very confirmation): before P49 a leader change wrongly superseded the confirmed pending of applied settings, which must
        # not erase their proof. Every other check below still applies; no other pending state is ever accepted.
        if (not p or p['kind'] != 'team_settings' or p['state'] not in ('confirmed', 'superseded') or p['payload_digest'] != ce['payload_digest']
                or p['version'] != ce['pending_version'] or p['required_confirmer'] != ce['confirmer_user_id']):
            return 'SETTINGS_PROOF_INVALID'
        # Defense in depth (R2): metadata the native apply path always produces. Never "now"-based,
        # so a valid applied version never expires here because its draft/preview expired.
        confirmed_at = parse_instant(ce['confirmed_at'])
        if (type(p['base_version']) is not int or p['base_version'] + 1 != current['version']
                or not confirmed_at < parse_instant(p['expires_at']) or not confirmed_at <= effective):
            return 'SETTINGS_PROOF_INVALID'
        native = c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=?',
                           (team_id, 'human-confirmation:' + ce['event_key'])).fetchone()
        if (not native or native['tool_name'] != 'human_confirmation_v1' or native['state'] != 'completed'
                or native['actor_kind'] != 'user' or native['actor_id'] != ce['confirmer_user_id'] or not native['result_json']
                or native['result_resource_id'] != p['id']):
            return 'SETTINGS_PROOF_INVALID'
        result = json.loads(native['result_json'])
        if (not isinstance(result, dict) or result.get('confirmation_event_id') != ce['id']
                or result.get('pending_id') != p['id'] or result.get('state') != 'confirmed'):
            return 'SETTINGS_PROOF_INVALID'
        if p['immutable_payload'] is not None and p['redacted_at'] is None:
            payload = json.loads(p['immutable_payload'])
            if digest(payload) != ce['payload_digest'] or payload['data']['timezone'] != current['timezone']:
                return 'SETTINGS_PROOF_INVALID'
        elif not (p['immutable_payload'] is None and p['redacted_at'] is not None):
            return 'SETTINGS_PROOF_INVALID'
        if not isinstance(current['timezone'], str) or current['timezone'] not in _zone_names():
            return 'SETTINGS_PROOF_INVALID'
        lineage = tuple(store.source_ids(c, p['id'], team_id))
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return 'SETTINGS_PROOF_INVALID'
    return SettingsProof(current['version'], current['timezone'], current['effective_at'], ce['id'], p['id'], lineage)


def ledger_key(scope, slot):
    return KEY_PREFIX + identity(scope.team_id, 'task-resolution-v1', scope.actor_kind, scope.actor_id, scope.event_key, slot)


def input_digest(store, owner_reference, deadline_text):
    """Keyed digest so short aliases cannot be brute-forced from the ledger alone."""
    if not isinstance(owner_reference, str) or not isinstance(deadline_text, str):
        raise StorageError('INVALID_ARGUMENT')
    return private_digest(store, canonical({'v': 1, 'owner': owner_reference, 'deadline': deadline_text}))


def validate_origin(origin):
    if (not isinstance(origin, dict) or set(origin) != {'kind', 'channel_id'} or origin['kind'] not in ('channel', 'dm')
            or not isinstance(origin['channel_id'], str) or not re.fullmatch(r'[1-9][0-9]{0,19}', origin['channel_id'])):
        raise StorageError('INVALID_ARGUMENT')
    return {'kind': origin['kind'], 'channel_id': origin['channel_id']}


def _check_call(scope, slot):
    if not isinstance(scope, ExecutionScope) or scope.actor_kind != 'user' or type(slot) is not int or not 0 <= slot <= 1000:
        raise StorageError('INVALID_ARGUMENT')


def _owner_part(value):
    return {'status': 'needs_clarification', 'reason_code': value, 'user_id': None, 'candidate_ids': [],
            'more_candidates': False}


def build_outcome(owner, deadline):
    """Deterministic persisted outcome. ``owner``/``deadline`` are None for DB-only clarifications."""
    if owner is None or deadline is None:
        raise StorageError('INVALID_ARGUMENT')
    codes = [part['reason_code'] or 'UNRESOLVED' for part in (owner, deadline) if part['status'] != 'resolved']
    return {'status': 'needs_clarification' if codes else 'resolved', 'reason_codes': codes,
            'owner': owner, 'deadline': deadline}


def _db_only(reason):
    return {'status': 'needs_clarification', 'reason_codes': [reason], 'owner': None, 'deadline': None}


def _ids(value, limit=None):
    return (isinstance(value, list) and (limit is None or len(value) <= limit)
            and all(isinstance(i, str) and re.fullmatch(r'[1-9][0-9]{0,19}', i) for i in value))


def _valid_outcome(o):
    if not isinstance(o, dict) or set(o) != {'status', 'reason_codes', 'owner', 'deadline'}:
        return False
    if o['status'] not in ('resolved', 'needs_clarification') or not isinstance(o['reason_codes'], list):
        return False
    if any(not isinstance(code, str) or not code for code in o['reason_codes']):
        return False
    if (o['status'] == 'resolved') == bool(o['reason_codes']):
        return False
    if o['owner'] is None or o['deadline'] is None:
        return (o['owner'] is None and o['deadline'] is None and len(o['reason_codes']) == 1
                and o['reason_codes'][0] in DB_ONLY_REASONS)
    owner, deadline = o['owner'], o['deadline']
    if (not isinstance(owner, dict) or set(owner) != {'status', 'reason_code', 'user_id', 'candidate_ids', 'more_candidates'}
            or owner['status'] not in ('resolved', 'needs_clarification') or not _ids(owner['candidate_ids'], 10)
            or type(owner['more_candidates']) is not bool
            or (owner['user_id'] is not None and not _ids([owner['user_id']]))
            or (owner['status'] == 'resolved') != (owner['user_id'] is not None)):
        return False
    if (not isinstance(deadline, dict)
            or set(deadline) != {'status', 'reason_code', 'due_at', 'local_due_at', 'basis', 'candidates'}
            or deadline['status'] not in ('resolved', 'needs_clarification') or not isinstance(deadline['candidates'], list)
            or (deadline['status'] == 'resolved') != (deadline['due_at'] is not None)):
        return False
    for item in deadline['candidates']:
        if not isinstance(item, dict) or set(item) != {'due_at', 'local_due_at'}:
            return False
        parse_instant(item['due_at'])
    if deadline['due_at'] is not None:
        parse_instant(deadline['due_at'])
    return True


def dependency_snapshot(team_id, record):
    """Pinned dependency METADATA as a ProjectSnapshot (source versions + evidence IDs, no text).

    Only sources actually observed by the bound tracker, plus the applied-settings lineage
    at pin time, appear here. A source that is merely a scope bound is not frozen.
    """
    deps = record['dependencies']
    if (not isinstance(deps, dict) or set(deps) != DEPENDENCY_KEYS or not isinstance(deps['source_versions'], list)
            or not isinstance(deps['evidence_ids'], list)):
        raise StorageError('INVALID_EVIDENCE')
    pairs = []
    for pair in deps['source_versions']:
        if not isinstance(pair, list) or len(pair) != 2:
            raise StorageError('INVALID_EVIDENCE')
        pairs.append((pair[0], pair[1]))
    # ProjectSnapshot rejects non-str IDs, non-int/negative versions and duplicate sources.
    return ProjectSnapshot(team_id, tuple(pairs), tuple(deps['evidence_ids']))


def _dependencies_record(snapshot):
    return {'source_versions': [[s, v] for s, v in snapshot.source_versions], 'evidence_ids': list(snapshot.evidence_ids)}


def _valid_record(record, scope, slot):
    if not isinstance(record, dict) or set(record) != RECORD_KEYS:
        return False
    dependencies = dependency_snapshot(scope.team_id, record)
    settings = record['settings']
    if not isinstance(settings, dict):
        return False
    if set(settings) == {'reason_code'}:
        if settings['reason_code'] not in DB_ONLY_REASONS - {'SETTINGS_SOURCE_OUT_OF_SCOPE'}:
            return False
    elif (set(settings) != PROOF_KEYS or type(settings['version']) is not int or not isinstance(settings['timezone'], str)
          or not isinstance(settings['pending_action_id'], str) or not isinstance(settings['lineage_source_ids'], list)):
        return False
    parse_instant(record['reference_at'])
    parse_instant(record['expires_at'])
    validate_origin(record['origin'])
    return (record['v'] == RECORD_VERSION and record['event_key'] == scope.event_key and record['slot'] == slot
            and record['actor_id'] == scope.actor_id and isinstance(record['scope_source_ids'], list)
            and all(isinstance(s, str) for s in record['scope_source_ids'])
            # R7 record invariant: pinned dependency sources lie within the sealed scope bounds.
            and set(dependencies.source_ids).issubset(record['scope_source_ids'])
            and isinstance(record['input_digest'], str) and record['input_digest'].startswith('hmac-sha256:')
            and type(record['team_version']) is int and isinstance(record['leader_user_id'], str)
            and record['actor_role'] in ('leader', 'member')
            and (record['outcome'] is None or _valid_outcome(record['outcome'])))


@dataclass(frozen=True)
class LedgerEntry:
    state: str          # 'started' | 'completed'
    record: dict
    seal: str
    key: str
    fresh: bool = False  # created/completed by this call, i.e. not a replay


def _seal(store, row_id, team_id, key, actor_id, state, created_at, completed_at, record):
    return private_digest(store, canonical({'id': row_id, 'team_id': team_id, 'idempotency_key': key,
        'tool_name': TOOL_NAME, 'actor_kind': 'user', 'actor_id': actor_id, 'state': state,
        'created_at': created_at, 'completed_at': completed_at, 'result': record}))


def _load(c, store, scope, slot):
    """Verify the HMAC seal and binding; any malformation fails closed without detail."""
    key = ledger_key(scope, slot)
    row = c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=?', (scope.team_id, key)).fetchone()
    if row is None:
        return None
    try:
        if (row['id'] != identity(scope.team_id, key) or row['tool_name'] != TOOL_NAME or row['actor_kind'] != 'user'
                or row['actor_id'] != scope.actor_id or row['state'] not in ('started', 'completed')
                or row['job_id'] is not None or row['lease_token'] is not None or row['lease_until'] is not None
                or row['result_resource_id'] is not None or row['resource_kind'] is not None or row['retryable'] != 0
                or (row['state'] == 'completed') != (row['completed_at'] is not None)):
            raise StorageError('INVALID_EVIDENCE')
        record = json.loads(row['result_json'])
        expected = _seal(store, row['id'], scope.team_id, key, scope.actor_id, row['state'], row['created_at'],
                         row['completed_at'], record)
        if not isinstance(row['request_digest'], str) or not hmac.compare_digest(row['request_digest'], expected):
            raise StorageError('INVALID_EVIDENCE')
        if not _valid_record(record, scope, slot) or (row['state'] == 'completed') != (record['outcome'] is not None):
            raise StorageError('INVALID_EVIDENCE')
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
        # StorageError is a ValueError; every detail is dropped on purpose.
        raise StorageError('INVALID_EVIDENCE') from None
    return LedgerEntry(row['state'], record, row['request_digest'], key)


def _team(c, scope):
    row = c.execute('SELECT guild_id,state,version,leader_user_id FROM teams WHERE id=?', (scope.team_id,)).fetchone()
    if not row or row['state'] != 'active' or row['guild_id'] != scope.guild_id or not row['leader_user_id']:
        raise StorageError('TEAM_NOT_ACTIVE')
    return row


def _active(c, team, user):
    return c.execute("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND membership_state='active'",
                     (team, user)).fetchone() is not None


def _present(c, team, source):
    return c.execute("SELECT 1 FROM sources WHERE id=? AND team_id=? AND availability='present'",
                     (source, team)).fetchone() is not None


def _check_actor_and_sources(c, store, scope):
    if not _active(c, scope.team_id, scope.actor_id):
        raise StorageError('ROLE_REQUIRED')
    if any(not _present(c, scope.team_id, s) for s in scope.source_ids):
        raise StorageError('STALE_SOURCE')
    _validate_scope(c, store, scope, write=True)


def _stale(c, store, scope, record, now):
    """Verdict on current conditions against immutable pinned values; never persisted."""
    if now >= parse_instant(record['expires_at']):
        return 'RESOLUTION_EXPIRED'
    team = c.execute('SELECT guild_id,state,version,leader_user_id FROM teams WHERE id=?', (scope.team_id,)).fetchone()
    if (not team or team['state'] != 'active' or team['guild_id'] != scope.guild_id
            or team['version'] != record['team_version'] or team['leader_user_id'] != record['leader_user_id']):
        return 'STALE_TEAM'
    if not _active(c, scope.team_id, scope.actor_id):
        return 'ACTOR_NOT_MEMBER'
    if any(not _present(c, scope.team_id, s) for s in record['scope_source_ids']):
        return 'STALE_SOURCE'
    try:
        # Observed source versions / evidence IDs pinned at the first attempt (any later resolver,
        # including a fresh one after restart, is held to the same immutable dependency set).
        validate_snapshot(c, scope.team_id, dependency_snapshot(scope.team_id, record))
    except StorageError as exc:
        return 'STALE_SOURCE' if exc.error_code == 'HISTORY_CHANGED' else 'STALE_EVIDENCE'
    current = read_settings_proof(c, store, scope.team_id, parse_instant(record['reference_at']), now=now)
    state = current.fingerprint() if isinstance(current, SettingsProof) else {'reason_code': current}
    if state != record['settings']:
        return 'STALE_SETTINGS'
    if isinstance(current, SettingsProof) and any(not _present(c, scope.team_id, s) for s in current.lineage_source_ids):
        return 'STALE_SOURCE'
    return None


def _compare(entry, scope, *, origin, digest_value=None):
    record = entry.record
    if (record['origin'] != origin or record['scope_source_ids'] != list(scope.source_ids)
            or (digest_value is not None and record['input_digest'] != digest_value)):
        raise StorageError('RESOLUTION_CONFLICT')
    return entry


def pin_resolution(store, scope, slot, *, input_digest, origin, observed=None):
    """Write tx, no I/O: insert-or-compare the pinned attempt. DB-only outcomes complete here.

    ``observed`` is the bound ProvenanceTracker's snapshot. On the FIRST pin it must still be
    current (validate_snapshot) and its metadata is pinned with the record; an existing row
    keeps its own pinned dependencies (a retry's tracker cannot replace them).
    """
    _check_call(scope, slot)
    origin = validate_origin(origin)
    if not isinstance(input_digest, str) or not input_digest.startswith('hmac-sha256:'):
        raise StorageError('INVALID_ARGUMENT')
    if observed is None:
        observed = ProjectSnapshot(scope.team_id)
    if not isinstance(observed, ProjectSnapshot) or observed.team_id != scope.team_id:
        raise StorageError('INVALID_EVIDENCE')
    if not set(observed.source_ids).issubset(scope.source_ids):
        # R7: an observed dependency outside the bound scope is refused before ANY DB access,
        # so neither a first pin nor an existing row's early-return can admit it. No row.
        raise StorageError('INVALID_EVIDENCE')
    key = ledger_key(scope, slot)
    row_id = identity(scope.team_id, key)
    with store.connection(write=True) as c:
        _check_actor_and_sources(c, store, scope)
        team = _team(c, scope)
        now = parse_instant(store.now())
        existing = _load(c, store, scope, slot)
        if existing is not None:
            _compare(existing, scope, origin=origin, digest_value=input_digest)
            if existing.state == 'started' and now >= parse_instant(existing.record['expires_at']):
                raise StorageError('RESOLUTION_EXPIRED')
            return existing
        reference = event_instant(scope.event_key)
        if reference > now + MAX_SKEW:
            raise StorageError('EVENT_IN_FUTURE')
        if now - reference > FIRST_PIN_MAX_AGE:
            raise StorageError('EVENT_TOO_OLD')
        validate_snapshot(c, scope.team_id, observed)  # HISTORY_CHANGED / INVALID_EVIDENCE: no row
        proof = read_settings_proof(c, store, scope.team_id, reference, now=now)
        outcome = None
        if not isinstance(proof, SettingsProof):
            outcome = _db_only(proof)
        elif not set(proof.lineage_source_ids).issubset(scope.source_ids):
            outcome = _db_only('SETTINGS_SOURCE_OUT_OF_SCOPE')
        versions = dict(observed.source_versions)
        if outcome is None:
            # The timezone depends on the applied settings' lineage: pin its CURRENT history
            # version (not the historical draft-time source_versions in the redactable payload).
            for source in proof.lineage_source_ids:
                row = c.execute("SELECT history_version FROM sources WHERE id=? AND team_id=? AND availability='present'",
                                (source, scope.team_id)).fetchone()
                if not row:
                    raise StorageError('STALE_SOURCE')
                versions[source] = row[0]  # equals any observed version: validated in this same tx
        dependencies = _dependencies_record(ProjectSnapshot(scope.team_id, tuple(versions.items()), observed.evidence_ids))
        record = {'v': RECORD_VERSION, 'event_key': scope.event_key, 'slot': slot, 'actor_id': scope.actor_id,
                  'origin': origin, 'scope_source_ids': list(scope.source_ids), 'input_digest': input_digest,
                  'reference_at': utc(reference), 'expires_at': utc(reference + RECORD_TTL),
                  'team_version': team['version'], 'leader_user_id': team['leader_user_id'],
                  'actor_role': 'leader' if team['leader_user_id'] == scope.actor_id else 'member',
                  'settings': proof.fingerprint() if isinstance(proof, SettingsProof) else {'reason_code': proof},
                  'dependencies': dependencies, 'outcome': outcome}
        created_at = store.now()
        state = 'completed' if outcome else 'started'
        completed_at = created_at if outcome else None
        seal = _seal(store, row_id, scope.team_id, key, scope.actor_id, state, created_at, completed_at, record)
        c.execute('''INSERT INTO operation_requests(id,team_id,idempotency_key,tool_name,actor_kind,actor_id,
            request_digest,state,result_json,created_at,completed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT DO NOTHING''', (row_id, scope.team_id, key, TOOL_NAME, 'user', scope.actor_id, seal, state,
                                        canonical(record), created_at, completed_at))
        loaded = _load(c, store, scope, slot)
        if loaded is None:
            raise StorageError('INVALID_EVIDENCE')
        _compare(loaded, scope, origin=origin, digest_value=input_digest)
        return LedgerEntry(loaded.state, loaded.record, loaded.seal, key, fresh=loaded.seal == seal)


def _post_check(c, team, outcome, now):
    owner, deadline = dict(outcome['owner']), dict(outcome['deadline'])
    if owner['status'] == 'resolved' and not _active(c, team, owner['user_id']):
        owner = _owner_part('OWNER_NOT_TEAM_MEMBER')  # never fall back to another same-name person
    if deadline['status'] == 'resolved' and parse_instant(deadline['due_at']) <= now:
        deadline = {**deadline, 'status': 'needs_clarification', 'reason_code': 'DEADLINE_NOT_FUTURE',
                    'due_at': None, 'local_due_at': None}
    return build_outcome(owner, deadline)


def complete_resolution(store, scope, slot, seal, outcome):
    """Write tx, no I/O. Returns a completed LedgerEntry or a stale reason code (not persisted)."""
    _check_call(scope, slot)
    if not _valid_outcome(outcome) or outcome['owner'] is None:
        raise StorageError('INVALID_ARGUMENT')
    with store.connection(write=True) as c:
        entry = _load(c, store, scope, slot)
        if entry is None:
            raise StorageError('INVALID_EVIDENCE')
        if entry.state == 'completed':
            return entry  # another worker won; its pinned part is sealed with the same key
        if not hmac.compare_digest(entry.seal, seal):
            raise StorageError('INVALID_EVIDENCE')
        now = parse_instant(store.now())
        stale = _stale(c, store, scope, entry.record, now)
        if stale:
            return stale
        record = {**entry.record, 'outcome': _post_check(c, scope.team_id, outcome, now)}
        row = c.execute('SELECT id,created_at FROM operation_requests WHERE team_id=? AND idempotency_key=?',
                        (scope.team_id, entry.key)).fetchone()
        completed_at = store.now()
        new_seal = _seal(store, row['id'], scope.team_id, entry.key, scope.actor_id, 'completed', row['created_at'],
                         completed_at, record)
        changed = c.execute('''UPDATE operation_requests SET state='completed',result_json=?,request_digest=?,completed_at=?
            WHERE id=? AND state='started' AND request_digest=?''',
                            (canonical(record), new_seal, completed_at, row['id'], seal)).rowcount
        if changed != 1:
            reloaded = _load(c, store, scope, slot)
            if reloaded is None or reloaded.state != 'completed':
                raise StorageError('INVALID_EVIDENCE')
            return reloaded
        return LedgerEntry('completed', record, new_seal, entry.key, fresh=True)


def load_completed(store, scope, slot, *, origin):
    """Read tx for revalidate(): the bound scope/origin must match the sealed record."""
    _check_call(scope, slot)
    origin = validate_origin(origin)
    with store.connection() as c:
        _check_actor_and_sources(c, store, scope)
        entry = _load(c, store, scope, slot)
        if entry is None:
            raise StorageError('RESOLUTION_NOT_FOUND')
        _compare(entry, scope, origin=origin)
        if entry.state != 'completed':
            raise StorageError('RESOLUTION_INCOMPLETE')
        return entry


@dataclass(frozen=True)
class Disclosure:
    record: dict
    candidate_ids: tuple[str, ...]
    candidates_reduced: bool
    lineage_in_scope: bool


def _lineage_in_scope(record):
    settings = record['settings']
    return 'lineage_source_ids' in settings and set(settings['lineage_source_ids']).issubset(record['scope_source_ids'])


def finalize_view(store, scope, slot, seal, *, present_user_ids, provenance):
    """Read tx after fresh REST/ACL checks. Returns Disclosure or a sanitized reason code.

    ``present_user_ids`` are owner/candidate IDs that Discord REST just observed as
    human guild members. Departed candidates are dropped, never promoted or re-resolved.
    """
    _check_call(scope, slot)
    present = frozenset(present_user_ids)
    with store.connection() as c:
        entry = _load(c, store, scope, slot)
        if entry is None or entry.state != 'completed' or not hmac.compare_digest(entry.seal, seal):
            raise StorageError('INVALID_EVIDENCE')
        now = parse_instant(store.now())
        stale = _stale(c, store, scope, entry.record, now)
        if stale:
            return stale
        outcome = entry.record['outcome']
        owner, deadline = outcome['owner'], outcome['deadline']
        remaining, reduced = (), False
        if owner is not None:
            if owner['user_id'] is not None and (owner['user_id'] not in present
                                                 or not _active(c, scope.team_id, owner['user_id'])):
                return 'STALE_OWNER'
            if owner['candidate_ids']:
                remaining = tuple(i for i in owner['candidate_ids'] if i in present and _active(c, scope.team_id, i))
                if not remaining:
                    return 'STALE_OWNER'
                reduced = len(remaining) != len(owner['candidate_ids'])
        if deadline is not None:
            instants = ([deadline['due_at']] if deadline['due_at'] else []) + [x['due_at'] for x in deadline['candidates']]
            if any(parse_instant(x) <= now for x in instants):
                return 'DEADLINE_PASSED'
        in_scope = _lineage_in_scope(entry.record)
        if in_scope and provenance is not None:
            # Taint later replies with the settings lineage; lineage is within the pinned scope.
            provenance.observe_resource(store, c, entry.record['settings']['pending_action_id'])
        return Disclosure(entry.record, remaining, reduced, in_scope)


def verify_for_write(c, store, scope, slot, *, origin, owner_reference, deadline_text):
    """Call INSIDE the task write transaction (no I/O). Rechecks the HMAC-sealed record, its
    scope/origin/input binding, current team/leader/actor/sources/settings (``_stale``),
    the owner's current active membership and a future deadline.
    Returns (owner_id, due_at, pinned dependency ProjectSnapshot) so the caller can require
    that every dependency the resolution relied on is in the write's provenance.

    The returned view of a resolver is never accepted instead of this check.
    """
    owner, due, dependencies, status = _verified_parts(c, store, scope, slot, origin=origin,
                                                       owner_reference=owner_reference, deadline_text=deadline_text)
    if status != 'resolved' or owner is None or due is None:
        raise StorageError('INVALID_EVIDENCE') if status != 'resolved' else StorageError('INVALID_ARGUMENT')
    return owner, due, dependencies


def verify_partial_for_write(c, store, scope, slot, *, origin, owner_reference, deadline_text):
    """Proposal variant (inside the write tx, no I/O): same sealed/current checks, but returns
    only the parts that are currently valid: (owner_id|None, due_at|None, dependencies).
    A DB-only settings refusal yields (None, None, deps); stale/forged records raise."""
    owner, due, dependencies, _ = _verified_parts(c, store, scope, slot, origin=origin,
                                                  owner_reference=owner_reference, deadline_text=deadline_text)
    return owner, due, dependencies


def verify_field_for_write(c, store, scope, slot, *, origin, owner_reference, deadline_text, field):
    """Multi-message directive variant (inside the write tx, no I/O).

    ``scope`` is the EXACT execution scope of the message that first supplied this field (it may
    be an earlier event than the writing one); the sealed record must match that scope, slot,
    origin and keyed input digest, and pass every current team/leader/actor/source/settings check.
    Returns (value, dependencies) for ``field`` ('owner' -> active member id, 'deadline' -> future
    UTC due). Any other outcome refuses; a resolver view is never accepted instead."""
    if field not in ('owner', 'deadline'):
        raise StorageError('INVALID_ARGUMENT')
    if (field == 'owner' and not owner_reference) or (field == 'deadline' and not deadline_text):
        raise StorageError('INVALID_ARGUMENT')
    owner, due, dependencies, _ = _verified_parts(c, store, scope, slot, origin=origin,
                                                  owner_reference=owner_reference, deadline_text=deadline_text)
    value = owner if field == 'owner' else due
    if value is None:
        raise FieldUnresolved('INVALID_EVIDENCE')
    return value, dependencies


class FieldUnresolved(StorageError):
    """The sealed, CURRENT record is valid but this field has no usable value (ambiguous owner,
    date without time, past/left member...). Stale/forged/permission failures are NOT this."""


def _verified_parts(c, store, scope, slot, *, origin, owner_reference, deadline_text):
    _check_call(scope, slot)
    origin = validate_origin(origin)
    entry = _load(c, store, scope, slot)
    if entry is None or entry.state != 'completed':
        raise StorageError('INVALID_EVIDENCE')
    _compare(entry, scope, origin=origin, digest_value=input_digest(store, owner_reference, deadline_text))
    now = parse_instant(store.now())
    stale = _stale(c, store, scope, entry.record, now)
    if stale:
        raise StorageError('VERSION_CONFLICT', stale)
    outcome = entry.record['outcome']
    dependencies = dependency_snapshot(scope.team_id, entry.record)
    if outcome['owner'] is None or outcome['deadline'] is None:
        return None, None, dependencies, outcome['status']
    owner = outcome['owner']['user_id'] if outcome['owner']['status'] == 'resolved' else None
    if owner is not None and not _active(c, scope.team_id, owner):
        owner = None
    due = outcome['deadline']['due_at'] if outcome['deadline']['status'] == 'resolved' else None
    if due is not None:
        due = utc(parse_instant(due)) if parse_instant(due) > now else None
    return owner, due, dependencies, outcome['status']
