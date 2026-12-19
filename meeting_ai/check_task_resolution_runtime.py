"""P15 production adapter smoke. Default: synthetic temp DB + fake Discord REST, then deleted.

``--real-rest-readonly --guild ID`` only reads one guild roster through Discord REST with
VOICE_BOT_TOKEN: no DB, no messages, and output contains counts and a reason code only.
The fixture below drives the real native settings path so tests can reuse it.
"""
import argparse
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

from team_storage import TeamStore
from team_storage.access_policy import SourceAccessResult
from team_storage.confirmation import act_confirmation, inspect_confirmation, resolve_settings_confirmation
from team_storage.evidence import (HistorySnapshot, PrivateCommandEvent, ProjectSnapshot, ProvenanceTracker,
                                   capture_private_command)
from team_storage.membership import replace_members
from team_storage.task_resolution import snowflake_at
from team_storage.team_settings import (apply_confirmed_settings, create_settings_draft, merge_patch, pin_candidate,
                                        prepare_inputs, read_baseline)
from team_storage.tool_operations import BoundOperation, bind_operation, user_scope
from .discord_roster import RosterUnavailable, discord_rest_fetchers, fetch_guild_roster
from .task_resolution_runtime import Origin, TaskResolutionRuntime
from .tool_context import WriteInvocation

START = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
GUILD, LEADER, DM_CHANNEL, CHANNEL = '10', '30', '500', '700'
DB_MEMBERS = ('30', '31', '32', '33')
EXAMPLE_SETTINGS = {'timezone': 'Asia/Taipei', 'remind_before_minutes': [60], 'max_followups': 0,
    'leader_report_mode': 'event', 'leader_report_events': [], 'daily_summary_time': '18:00',
    'delivery_windows': [{'weekdays': list(range(7)), 'start': '00:00', 'end': '24:00'}]}
SIDE_EFFECT_TABLES = ('tasks', 'task_proposals', 'scheduled_jobs', 'deliveries', 'artifacts', 'resources',
                      'conversation_sessions', 'conversation_messages', 'pending_actions', 'confirmation_events',
                      'team_settings', 'command_evidence', 'source_refs')


def member_row(user_id, username, global_name=None, nick=None, *, bot=False, system=False):
    user = {'id': user_id, 'username': username, 'global_name': global_name}
    if bot:
        user['bot'] = True
    if system:
        user['system'] = True
    return {'user': user, 'nick': nick}


DEFAULT_MEMBERS = (
    member_row('30', 'lead', '組長'),
    member_row('31', 'alice', '小明', '前端'),
    member_row('32', 'bob', '小華', '後端'),
    member_row('33', 'charlie', '小明'),
    member_row('40', 'helper-bot', '小明', bot=True),
    member_row('50', 'visitor', '路人'),  # Discord member, not a DB team member
)


class FakeClock:
    """Instance-level clock for the temp store only."""

    def __init__(self, start=START):
        self.value = start

    def __call__(self):
        return self.value

    def advance(self, **delta):
        self.value += timedelta(**delta)


class FakeDiscord:
    """Fake REST fetchers with call counters and fault injection; never touches the network."""

    def __init__(self, rows=DEFAULT_MEMBERS):
        self.rows = {row['user']['id']: row for row in rows}
        self.sessions = self.page_calls = self.member_calls = 0
        self.page_error = None    # reason code raised by page fetches, e.g. 'ROSTER_FORBIDDEN'
        self.member_error = None  # reason code raised by single-member fetches
        self.hook = None          # called before every fetch (tests assert no open DB tx)

    def remove(self, user_id):
        self.rows.pop(user_id, None)

    @asynccontextmanager
    async def fetchers(self, token):
        self.sessions += 1

        async def page(guild, after, limit):
            self.page_calls += 1
            if self.hook:
                self.hook('page')
            if self.page_error:
                raise RosterUnavailable(self.page_error)
            ordered = sorted((r for uid, r in self.rows.items() if int(uid) > after), key=lambda r: int(r['user']['id']))
            return [json.loads(json.dumps(r)) for r in ordered[:limit]]

        async def one(guild, user):
            self.member_calls += 1
            if self.hook:
                self.hook('member')
            if self.member_error:
                raise RosterUnavailable(self.member_error)
            row = self.rows.get(user)
            return json.loads(json.dumps(row)) if row else None

        yield page, one


class FakeAuthorizer:
    def __init__(self, decision='allow'):
        self.decision = decision
        self.calls = []

    async def __call__(self, requested):
        requested = tuple(requested)
        self.calls.append(requested)
        if self.decision == 'allow':
            return SourceAccessResult('allow', None, requested)
        if self.decision == 'deny':
            return SourceAccessResult('deny', 'ACCESS_DENIED_USER')
        if self.decision == 'raise':
            raise RuntimeError('upstream secret detail')
        return SourceAccessResult('unknown', 'PERMISSION_UNVERIFIED')


class World:
    """One synthetic team in a temp directory, driven through real store APIs."""

    def __init__(self, root, *, settings='native', zone='Asia/Taipei', settings_source=False, members=DEFAULT_MEMBERS):
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        self.clock = FakeClock()
        self.store = TeamStore(root / 'p15.sqlite3', clock=self.clock)
        self.team = self.store.configure_team(GUILD, LEADER)
        replace_members(self.store, GUILD, DB_MEMBERS)
        with self.store.connection(write=True) as c:
            _, self.source = self.store.scope(c, GUILD, CHANNEL)
        self.discord = FakeDiscord(members)
        self._seq = 0
        self.settings = None
        if settings == 'native':
            self.settings = native_settings(self, zone=zone, source_channel_id=CHANNEL if settings_source else None)
        elif settings == 'legacy':
            self.settings = legacy_settings(self, zone=zone)
        self.clock.advance(hours=1)

    def snowflake(self, at=None):
        self._seq += 1
        return snowflake_at(at or self.clock(), self._seq)

    def scope(self, actor=LEADER, *, sources=(), at=None, kind='message'):
        return user_scope(self.store, guild_id=GUILD, actor_id=actor, event_key=f'{kind}:{self.snowflake(at)}',
                          source_ids=tuple(sources))

    def resolver(self, scope, *, origin=None, authorizer=None, token='fake-token', deadline_s=45.0, trace=None):
        runtime = TaskResolutionRuntime(self.store, token_provider=lambda: token,
                                        fetchers_factory=self.discord.fetchers, deadline_s=deadline_s)
        trace = trace if trace is not None else ProvenanceTracker(scope.team_id)
        authorizer = authorizer if authorizer is not None else FakeAuthorizer()
        origin = origin or (Origin('channel', CHANNEL) if scope.source_ids else Origin('dm', DM_CHANNEL))
        return runtime.bind(scope, origin=origin, authorize_sources=authorizer, provenance=trace)

    def rows(self, sql, *args):
        with self.store.connection() as c:
            return [dict(r) for r in c.execute(sql, args)]

    def counts(self):
        with self.store.connection() as c:
            return {t: c.execute(f'SELECT count(*) FROM {t}').fetchone()[0] for t in SIDE_EFFECT_TABLES + ('operation_requests',)}

    def resolution_rows(self):
        return self.rows("SELECT * FROM operation_requests WHERE tool_name='task_resolution_v1' ORDER BY created_at,id")

    def history_version(self, source=None):
        return self.rows('SELECT history_version FROM sources WHERE id=?', source or self.source)[0]['history_version']

    def bump_history(self, source=None):
        """Same effect as the existing edit/delete invalidation path: history_version + 1."""
        with self.store.connection(write=True) as c:
            c.execute('UPDATE sources SET history_version=history_version+1 WHERE id=?', (source or self.source,))

    def observed_trace(self, source=None):
        """A tracker that actually observed the source (metadata only, no messages)."""
        trace = ProvenanceTracker(self.team)
        trace.observe(HistorySnapshot(self.team, source or self.source, self.history_version(source), ()))
        return trace


async def resolve(bound, owner, deadline, slot=0):
    return await bound.resolve(bound.scope, bound.provenance, bound.authorize_sources, owner, deadline, slot=slot)


async def revalidate(bound, slot=0):
    return await bound.revalidate(bound.scope, bound.provenance, bound.authorize_sources, slot=slot)


def native_settings(world, *, zone='Asia/Taipei', source_channel_id=None):
    """Real native path: draft -> preview sent -> act_confirmation(yes) -> apply_confirmed_settings."""
    store, guild, leader = world.store, GUILD, LEADER
    request = {'guild_id': guild, 'member_id': leader, 'dm_channel_id': DM_CHANNEL, 'bot_user_id': '99',
               'event_key': 'message:' + world.snowflake(), 'question': '請設定團隊偏好'}
    if source_channel_id:
        request['source_channel_id'] = source_channel_id
    inputs = prepare_inputs(store, request)
    scope = user_scope(store, guild_id=guild, actor_id=leader, event_key=request['event_key'], source_ids=inputs['source_ids'])
    trace = ProvenanceTracker(scope.team_id)
    trace.observe_private(leader)
    operation = bind_operation(store, scope, 0, 'draft_team_settings', {})
    baseline, snapshot = read_baseline(store, scope, inputs, trace.snapshot())
    settings = merge_patch(baseline, {**EXAMPLE_SETTINGS, 'timezone': zone})
    candidate = pin_candidate(store, scope, operation, inputs, settings, snapshot,
                              {'model_id': 'fixture-no-network', 'parser_version': 'p15-fixture'})
    evidence = capture_private_command(store, PrivateCommandEvent(guild, leader, request['event_key'], 'dm', request['question']),
                                       purpose='team_settings', ttl_seconds=3600)
    draft = create_settings_draft(store, WriteInvocation(scope, operation, trace.snapshot()), inputs, candidate, evidence)
    claim = store.claim_delivery(draft['delivery_id'])
    if not claim:
        raise AssertionError('preview delivery was not claimable')
    message_id = world.snowflake()
    store.start_delivery_attempt(claim['id'], claim['lease_token'])
    store.finish_delivery(claim['id'], claim['lease_token'], message_id=message_id)
    artifact = world.rows('SELECT artifact_id FROM deliveries WHERE id=?', draft['delivery_id'])[0]['artifact_id']
    base = {'guild_id': guild, 'actor_id': leader, 'artifact_id': artifact, 'message_id': message_id}
    inspected = inspect_confirmation(store, base)
    act = act_confirmation(store, {**base, 'event_id': world.snowflake(), 'action': 'yes', 'binding': inspected['binding'],
                                   'authorized_source_ids': [s['id'] for s in inspected['sources']]})
    resolved = resolve_settings_confirmation(store, base)
    apply_scope = user_scope(store, guild_id=guild, actor_id=leader, event_key=resolved['confirmation_event_key'],
                             source_ids=[s['id'] for s in resolved['sources']],
                             confirmation_event_id=resolved['confirmation_event_id'])
    applied = apply_confirmed_settings(store, WriteInvocation(apply_scope, BoundOperation('fixture', 'fixture'),
                                                              ProjectSnapshot(apply_scope.team_id)),
                                       {'draft_id': apply_scope.confirmation.pending_id,
                                        'draft_version': apply_scope.confirmation.pending_version})
    if applied.get('state') != 'applied':
        raise AssertionError('settings were not applied')
    return {'pending_id': draft['pending_id'], 'confirmation_event_id': act['confirmation_event_id'],
            'version': applied['version'], 'effective_at': applied['effective_at'], 'preview_artifact_id': artifact,
            'lineage': [s['id'] for s in resolved['sources']]}


def legacy_settings(world, *, zone='Asia/Taipei'):
    """Low-level seed helpers without human_confirmation_v1: must be rejected by P15."""
    store = world.store
    pending = store.draft_action(world.team, LEADER, 'team_settings', {**EXAMPLE_SETTINGS, 'timezone': zone})
    event = store.confirm_action(world.team, pending['id'], LEADER, 'interaction:' + world.snowflake(),
                                 pending['payload_digest'], 1)
    version = store.apply_settings(world.team, LEADER, event['id'])
    return {'pending_id': pending['id'], 'confirmation_event_id': event['id'], 'version': version}


def expire_and_cleanup(world, hours=25):
    """Advance past pending (1h) and preview (24h) expiry, then run the real cleanup."""
    world.clock.advance(hours=hours)
    world.store.cleanup_expired()
    pending = world.rows('SELECT immutable_payload,redacted_at FROM pending_actions WHERE id=?', world.settings['pending_id'])[0]
    preview = world.rows('SELECT expires_at FROM artifacts WHERE id=?', world.settings['preview_artifact_id'])[0]
    return pending['immutable_payload'] is None and pending['redacted_at'] is not None and preview['expires_at'] <= world.store.now()


async def walkthrough(root):
    root = Path(root)
    facts = {}

    world = World(root / 'cleanup')
    facts['applied_payload_redacted_and_preview_expired'] = expire_and_cleanup(world)
    before = world.counts()
    scope = world.scope()
    first = await resolve(world.resolver(scope), '<@31>', '2026-12-11 15:00')
    facts['resolved_after_cleanup'] = (first.status == 'resolved' and first.owner_user_id == '31'
        and first.due_at == '2026-12-11T07:00:00.000Z' and first.timezone == 'Asia/Taipei' and not first.replayed)
    after = world.counts()
    facts['only_one_ledger_row_written'] = (after['operation_requests'] == before['operation_requests'] + 1
        and all(after[t] == before[t] for t in SIDE_EFFECT_TABLES))
    stored = world.resolution_rows()[0]['result_json']
    facts['no_text_or_names_persisted'] = not any(word in stored for word in ('明天', '下午', 'alice', '小明', '<@31>'))
    world.clock.advance(hours=10)  # Already the next local day in Taipei; "明天" must not move.
    again = await resolve(world.resolver(scope), '<@31>', '2026-12-11 15:00')
    facts['next_day_replay_keeps_due_at'] = again.replayed and again.due_at == first.due_at
    changed = await resolve(world.resolver(scope), '<@32>', '2026-12-11 15:00')
    facts['same_event_new_text_conflicts'] = changed.status == 'needs_clarification' and changed.reason_code == 'RESOLUTION_CONFLICT'

    ambiguous = await resolve(world.resolver(world.scope()), '小明', '2026-12-11 15:00')
    facts['same_name_returns_ids_only'] = (ambiguous.reason_code == 'OWNER_AMBIGUOUS'
        and ambiguous.owner_candidate_ids == ('31', '33') and ambiguous.owner_user_id is None)

    bare = World(root / 'no-settings', settings='none')
    pages = bare.discord.page_calls
    missing = await resolve(bare.resolver(bare.scope()), '<@31>', '2026-12-11 15:00')
    facts['timezone_required_without_roster'] = missing.reason_code == 'TIMEZONE_REQUIRED' and bare.discord.page_calls == pages

    legacy = World(root / 'legacy', settings='legacy')
    rejected = await resolve(legacy.resolver(legacy.scope()), '<@31>', '2026-12-11 15:00')
    facts['legacy_settings_rejected'] = rejected.reason_code == 'SETTINGS_PROOF_INVALID' and rejected.timezone is None

    sourced = World(root / 'acl', settings_source=True)
    denied = await resolve(sourced.resolver(sourced.scope(sources=(sourced.source,)), authorizer=FakeAuthorizer('deny')),
                           '<@31>', '2026-12-11 15:00')
    facts['acl_denied_is_sanitized'] = (denied.reason_code == 'SOURCE_UNAUTHORIZED' and denied.timezone is None
        and denied.owner_user_id is None and denied.source_ids == () and denied.resolution_id is None)
    dm_only = await resolve(sourced.resolver(sourced.scope()), '<@31>', '2026-12-11 15:00')
    facts['source_free_dm_cannot_use_sourced_settings'] = dm_only.reason_code == 'SETTINGS_SOURCE_OUT_OF_SCOPE'

    flaky = World(root / 'transient')
    flaky.discord.page_error = 'ROSTER_FORBIDDEN'
    flaky_scope = flaky.scope()
    failed = await resolve(flaky.resolver(flaky_scope), '<@31>', '2026-12-11 15:00')
    state = flaky.resolution_rows()[0]['state']
    flaky.discord.page_error = None
    retried = await resolve(flaky.resolver(flaky_scope), '<@31>', '2026-12-11 15:00')
    facts['transient_failure_not_cached'] = (failed.status == 'unavailable' and failed.reason_code == 'ROSTER_FORBIDDEN'
        and state == 'started' and retried.status == 'resolved')

    no_token = await resolve(world.resolver(world.scope(), token=''), '<@31>', '2026-12-11 15:00')
    facts['missing_credentials_unavailable'] = no_token.status == 'unavailable' and no_token.reason_code == 'ROSTER_UNAVAILABLE'

    # Same bound resolver: the roster walked on resolve must not vouch for the owner later.
    gone = World(root / 'owner-left')
    same = gone.resolver(gone.scope())
    resolved_once = (await resolve(same, '<@31>', '2026-12-11 15:00')).status == 'resolved'
    gone.discord.remove('31')
    left = await revalidate(same)
    facts['owner_left_same_resolver_is_stale'] = (resolved_once and left.status == 'needs_clarification'
        and left.reason_code == 'STALE_OWNER' and left.owner_user_id is None and left.due_at is None)

    # ACL allowed before the roster walk, revoked during it: nothing is disclosed.
    revoked = World(root / 'acl-revoked')
    authorizer = FakeAuthorizer()
    revoked.discord.hook = lambda kind: setattr(authorizer, 'decision', 'deny') if kind == 'page' else None
    walked = await resolve(revoked.resolver(revoked.scope(sources=(revoked.source,)), authorizer=authorizer),
                           '<@31>', '2026-12-11 15:00')
    facts['acl_revoked_during_walk_is_sanitized'] = (walked.reason_code == 'SOURCE_UNAUTHORIZED'
        and walked.timezone is None and walked.owner_user_id is None and walked.due_at is None)

    # The tracker observed the source before resolve; a later history change makes the record stale.
    drift = World(root / 'observed-drift')
    observed = drift.resolver(drift.scope(sources=(drift.source,)), trace=drift.observed_trace())
    resolved_before = (await resolve(observed, '<@31>', '2026-12-11 15:00')).status == 'resolved'
    drift.bump_history()
    drifted = await revalidate(observed)
    facts['observed_source_drift_is_stale'] = (resolved_before and drifted.reason_code == 'STALE_SOURCE'
        and drifted.timezone is None and drifted.due_at is None)
    return facts


async def real_rest_readonly(guild):
    token = os.getenv('VOICE_BOT_TOKEN', '').strip()
    try:
        async with discord_rest_fetchers(token) as (page, _):
            snapshot = await fetch_guild_roster(page, guild)
    except RosterUnavailable as exc:
        return {'ok': False, 'mode': 'real-rest-readonly', 'pages': 0, 'humans': 0, 'bots': 0,
                'complete': False, 'reason_code': exc.reason_code}
    humans = len(snapshot.humans)
    return {'ok': True, 'mode': 'real-rest-readonly', 'pages': snapshot.pages, 'humans': humans,
            'bots': len(snapshot.members) - humans, 'complete': True, 'reason_code': None}


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--real-rest-readonly', action='store_true')
    parser.add_argument('--guild')
    args = parser.parse_args()
    if args.real_rest_readonly:
        if not args.guild or not re.fullmatch(r'[1-9][0-9]{0,19}', args.guild):
            parser.error('--real-rest-readonly requires --guild with a numeric Discord guild ID')
        from .ptc_config import load_runtime_env
        load_runtime_env()
        value = asyncio.run(real_rest_readonly(args.guild))
        print(json.dumps(value))
        return 0 if value['ok'] else 1
    if args.guild:
        parser.error('--guild is only used with --real-rest-readonly')
    with TemporaryDirectory(prefix='p15-runtime-') as root:
        facts = asyncio.run(walkthrough(root))
    value = {'ok': all(facts.values()), 'offline': True, 'checks': facts}
    print(json.dumps(value, ensure_ascii=False, indent=2))
    return 0 if value['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
