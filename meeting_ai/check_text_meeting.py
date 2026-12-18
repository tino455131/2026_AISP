"""Offline checks for P27 (native start_text_meeting / end_text_meeting).

    ./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_text_meeting

Drives the REAL ``ask_channel._answer_request`` path (native tool loop, tool_choice=auto, local write tool, the real
``authorize_sources`` over a fake Discord permission probe, ``prepare_reply``) on a temporary SQLite DB with the real
``meetings`` / ``operation_requests`` tables. Only the edges are fakes: the OpenAI client is a SCRIPTED stub whose "model" picks a
native function call per question text (the backend never reads that text), Discord permissions are boolean probes, and "ACK"
is a SIMULATED outbox receipt. No network, no key, no real DB. P27 has no wording gate to disable: the only language
understanding is the scripted model choice. Exit code 0 only if every named check passes.
"""
import ast
import asyncio
import inspect
import json
import sys
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from team_storage import TeamStore, meetings
from team_storage.access_policy import SourceAccessResult, SourceRef
from team_storage.common import StorageError, identity, utc
from team_storage.task_resolution import event_instant
from team_storage.time_display import clock_for
from team_storage.tool_operations import user_scope
from . import ask_channel, ask_dm, meeting_runtime
from .check_task_foundation import BOT
from .check_task_resolution_runtime import CHANNEL, GUILD, LEADER
from .check_task_semantic import Rig, why
from .tool_context import ToolContext

MEMBER, OTHER, THIRD, CHANNEL_B, THREAD, PRIVATE_THREAD = '31', '32', '33', '701', '702', '703'
START, END = ('start_text_meeting', '{}'), ('end_text_meeting', '{}')
TEXT = meeting_runtime.TEXT


def source_of(channel):
    return identity(identity('guild', GUILD), 'channel', str(channel))


class MeetingRig(Rig):
    """Rig whose scripted model returns a native function-call SEQUENCE per question text (``plan[text] = [(name, args)]``)."""

    def __init__(self, root):
        super().__init__(root)
        self.plan, self.creates, self.inputs = {}, 0, []

    async def create(self, **kw):
        self.creates += 1
        items = kw['input'] if isinstance(kw['input'], list) else [{'role': 'user', 'content': kw['input']}]
        done = sum(1 for i in items if isinstance(i, dict) and i.get('type') == 'function_call_output')
        user = items[0]['content']
        data = json.loads(user) if str(user).startswith('{') else {'question': user, 'requester': {}}
        question = data.get('question')
        if done == 0:
            self.calls.append(question)
            self.names = [t.get('name') for t in kw.get('tools', [])]
            self.inputs.append(str(user))
        steps = self.plan.get(question) or []
        if done < len(steps) and steps[done][0] in self.names:
            name, arguments = steps[done]
            call = SimpleNamespace(type='function_call', name=name, arguments=arguments, call_id='call-%d' % self.creates,
                                   caller=None, model_dump=lambda **k: {'type': 'function_call', 'name': name, 'call_id': 'x',
                                                                         'arguments': arguments})
            return SimpleNamespace(status='completed', output=[call], output_text='')
        return SimpleNamespace(status='completed', output=[], output_text='ok')

    def meetings(self):
        return self.w.rows('SELECT * FROM meetings ORDER BY started_at,id')

    def ledger(self):
        return self.w.rows('SELECT * FROM operation_requests WHERE tool_name=? ORDER BY created_at,id', meetings.TOOL)

    def side_effects(self):
        return {t: self.w.rows('SELECT COUNT(*) AS n FROM %s' % t)[0]['n']
                for t in ('tasks', 'task_proposals', 'scheduled_jobs', 'meeting_inputs')} | {
            'summaries': self.w.rows("SELECT COUNT(*) AS n FROM artifacts WHERE purpose='summary'")[0]['n']}

    def message(self, author, text, channel=CHANNEL, *, at=None):
        mid = self.world.snowflake(at)
        self.world.archive.save_message(int(mid), int(GUILD), int(channel), int(author), text, self.store.now())
        return mid


async def turn(r, text, steps=None, *, author=LEADER, channel=CHANNEL, kind='text_channel', parent=None, mid=None, post=True,
               ack=True, extra=None, advance=True):
    """One mention/reply event (a stored human message + the request Node sends for it)."""
    if advance:
        r.world.clock.advance(minutes=1)
    mid = mid or r.world.snowflake()
    if post:
        r.world.archive.save_message(int(mid), int(GUILD), int(channel), int(author), f'<@{BOT}> {text}', r.store.now())
    if steps is not None:
        r.plan[text] = steps
    req = {'guild_id': GUILD, 'channel_id': channel, 'member_id': author, 'event_key': 'message:' + mid, 'message_id': mid,
           'bot_user_id': BOT, 'question': text, 'transport': 'reply', 'private': False, 'username': 'u' + author,
           'source_kind': kind, **({'parent_channel_id': parent} if parent else {}), **(extra or {})}
    result = await r.answer(req)
    provider = r.ack(result['delivery_id']) if (ack and result.get('ok') and result.get('delivery_id')) else None
    return SimpleNamespace(text=result.get('text', ''), result=result, mid=mid, req=req, provider=provider)


def shown(r, mid, author=LEADER):
    scope = user_scope(r.store, guild_id=GUILD, actor_id=author, event_key='message:' + mid, source_ids=(r.world.source,))
    return clock_for(r.store, scope).format(event_instant(scope.event_key))


def scope_for(r, mid, author=LEADER, source=None):
    return user_scope(r.store, guild_id=GUILD, actor_id=author, event_key='message:' + mid, source_ids=(source or r.world.source,))


class Access:
    """Boolean permission probe in the protocol the real ``authorize_sources`` accepts (``None`` = cannot be verified)."""
    guild_id = int(GUILD)

    def __init__(self, bot=True, user=True, *, bot_by_channel=None, user_by_channel=None):
        # per-channel overrides (channel id -> True/False/None) model a revoked or unverifiable grant of ONE source
        self.bot, self.user = bot, user
        self.bot_by_channel = {int(k): v for k, v in (bot_by_channel or {}).items()}
        self.user_by_channel = {int(k): v for k, v in (user_by_channel or {}).items()}

    async def can_read_bot_history(self, channel):
        return self.bot_by_channel.get(int(channel), self.bot)

    async def can_read_history(self, member, channel):
        return self.user_by_channel.get(int(channel), self.user)


def real_acl(r, access):
    async def check(db, guild, member, bounded, requested, *, permission_client=None):
        refs = []
        with r.store.connection() as c:
            for source in requested:
                refs.append(SourceRef(str(guild), c.execute('SELECT channel_id FROM sources WHERE id=?', (source,)).fetchone()[0], source))
        return await ask_channel.authorize_sources(access, int(member), refs)
    return mock.patch.object(ask_channel, 'check_source_set', check)


# ------------------------------------------------------------------------------------------------ scenarios

async def lifecycle_pins_exact_snowflakes_and_time_one_model_call(r):
    s = await turn(r, '開始', [START])
    first = r.meetings()
    row = first[0] if first else {}
    led = r.ledger()
    ok_start = (bool(s.result.get('ok')) and '已在這個頻道開始文字會議' in s.text and shown(r, s.mid) in s.text and '000Z' not in s.text
                and r.creates == 1 and len(first) == 1 and row['state'] == 'active' and row['started_by'] == LEADER
                and row['start_message_id'] == s.mid and row['started_at'] == utc(event_instant('message:' + s.mid))
                and row['version'] == 1 and row['source_id'] == r.world.source and row['ended_at'] is None
                and len(led) == 1 and led[0]['idempotency_key'] == 'text-meeting:message:' + s.mid and led[0]['state'] == 'completed')
    before = r.creates
    e = await turn(r, '結束', [END])
    row = r.meetings()[0]
    ok_end = (bool(e.result.get('ok')) and '已結束這個頻道的文字會議' in e.text and shown(r, s.mid) in e.text and shown(r, e.mid) in e.text
              and r.creates == before + 1 and len(r.meetings()) == 1 and row['state'] == 'ended' and row['ended_by'] == LEADER
              and row['end_message_id'] == e.mid and row['ended_at'] == utc(event_instant('message:' + e.mid))
              and row['version'] == 2 and row['start_message_id'] == s.mid and len(r.ledger()) == 2)
    ok_zero = all(v == 0 for v in r.side_effects().values()) and '則訊息' not in e.text and '則訊息' not in s.text
    return why(ok_start and ok_end and ok_zero, s.text, e.text, r.side_effects())


async def wording_alone_never_acts_only_the_models_tool_choice_does(r):
    seen = []
    for text in ('開始會議', '請問怎麼開始文字會議？', '他剛剛說「結束會議」', 'start the meeting', '上次的會議結束了嗎'):
        s = await turn(r, text, [])                       # the model did not select a tool
        seen.append(bool(s.result.get('ok')) and s.text == 'ok')
    return why(all(seen) and not r.meetings() and not r.ledger() and r.creates == 5, seen, r.creates)


async def not_a_leader_gets_one_role_safe_denial_whatever_the_meeting_state(r):
    d1 = await turn(r, 'a', [START], author=MEMBER)            # nothing live
    lead = await turn(r, 'b', [START])
    d2 = await turn(r, 'c', [END], author=MEMBER)              # live meeting exists
    d3 = await turn(r, 'd', [START], author=OTHER)
    ok = (d1.text == d2.text == d3.text == TEXT['role_denied'] and len(r.meetings()) == 1 and r.meetings()[0]['state'] == 'active'
          and '已在這個頻道開始文字會議' in lead.text)
    # leadership moves: the former leader is refused, the current one ends the meeting; the old denied event stays denied
    denied_event = scope_for(r, d1.mid, MEMBER)
    r.store.configure_team(GUILD, MEMBER)
    old = await turn(r, 'e', [END])
    again = meetings.control(r.store, denied_event, 'start', message_id=d1.mid, source_kind='text_channel')
    new = await turn(r, 'f', [END], author=MEMBER)
    ok_move = (old.text == TEXT['role_denied'] and again['outcome'] == 'role_denied' and again['replayed'] is True
               and '已結束這個頻道的文字會議' in new.text and [m['state'] for m in r.meetings()] == ['ended'])
    return why(ok and ok_move, d1.text, old.text, new.text, [m['state'] for m in r.meetings()])


async def one_live_per_source_and_sources_are_independent(r):
    a = await turn(r, 'a', [START])
    again = await turn(r, 'b', [START])
    t = await turn(r, 'c', [START], channel=THREAD, kind='public_thread', parent=CHANNEL)
    b = await turn(r, 'd', [START], channel=CHANNEL_B)
    rows = {m['source_id']: m for m in r.meetings()}
    live = [m for m in r.meetings() if m['state'] == 'active']
    ok_start = ('已有進行中的文字會議' in again.text and '討論串' in t.text and '已在這個頻道開始' in b.text and len(rows) == 3 and len(live) == 3
                and rows[source_of(THREAD)]['start_message_id'] == t.mid and rows[source_of(CHANNEL_B)]['start_message_id'] == b.mid
                and rows[r.world.source]['start_message_id'] == a.mid)
    kind = r.w.rows('SELECT kind FROM sources WHERE id=?', source_of(THREAD))[0]['kind']
    e1 = await turn(r, 'e', [END], channel=THREAD, kind='public_thread', parent=CHANNEL)
    states = {m['source_id']: m['state'] for m in r.meetings()}
    e2 = await turn(r, 'f', [END])
    states2 = {m['source_id']: m['state'] for m in r.meetings()}
    ok_end = (kind == 'public_thread' and '討論串' in e1.text and states[source_of(THREAD)] == 'ended'
              and states[r.world.source] == 'active' and states[source_of(CHANNEL_B)] == 'active'
              and states2[r.world.source] == 'ended' and states2[source_of(CHANNEL_B)] == 'active' and '已結束' in e2.text)
    return why(ok_start and ok_end, again.text, states, states2)


async def dm_slash_and_private_delivery_never_offer_the_tools(r):
    cases = {
        'private_delivery': dict(extra={'private': True, 'transport': 'dm'}),
        'private_delivery_in_private_thread': dict(channel=PRIVATE_THREAD, kind='private_thread', parent=CHANNEL,
                                                   extra={'private': True, 'transport': 'dm'}),
        'slash': dict(extra={'event_key': 'interaction:' + r.world.snowflake(), 'message_id': None}, post=False),
    }
    flags = {}
    for name, kw in cases.items():
        r.names, before = [], len(r.calls)
        await turn(r, 'x' + name, [START], **kw)
        flags[name] = len(r.calls) == before + 1 and 'start_text_meeting' not in r.names and 'end_text_meeting' not in r.names
    r.names = []
    await turn(r, 'public', [])
    flags['public_offers_both'] = 'start_text_meeting' in r.names and 'end_text_meeting' in r.names
    flags['dm_ingress_has_no_hook'] = 'meeting_control' not in inspect.getsource(ask_dm)
    return why(all(flags.values()) and not r.meetings() and not r.ledger(), flags)


async def private_thread_is_its_own_source_under_a_fresh_grant_and_never_its_parents(r):
    pkw = dict(channel=PRIVATE_THREAD, kind='private_thread', parent=CHANNEL)
    psrc = source_of(PRIVATE_THREAD)
    with real_acl(r, Access()):
        parent = await turn(r, 'a', [START])
        r.names = []
        priv = await turn(r, 'b', [START], **pkw)
    rows = {m['source_id']: m for m in r.meetings()}
    kind = r.w.rows('SELECT kind,parent_channel_id FROM sources WHERE id=?', psrc)[0]
    ok_positive = ('start_text_meeting' in r.names and '已在這個討論串開始文字會議' in priv.text and len(rows) == 2
                   and rows[psrc]['state'] == 'active' and rows[psrc]['start_message_id'] == priv.mid
                   and rows[r.world.source]['state'] == 'active' and rows[r.world.source]['start_message_id'] == parent.mid
                   and kind['kind'] == 'private_thread' and kind['parent_channel_id'] == CHANNEL)
    # revoked / unverifiable grant of the thread (even if the parent is still readable): typed error, nothing changes
    before = {m['source_id']: (m['state'], m['version']) for m in r.meetings()}
    codes = {}
    for name, access in (('user_revoked', Access(user_by_channel={PRIVATE_THREAD: False})),
                         ('bot_revoked', Access(bot_by_channel={PRIVATE_THREAD: False})),
                         ('user_unknown', Access(user_by_channel={PRIVATE_THREAD: None})),
                         ('bot_unknown', Access(bot_by_channel={PRIVATE_THREAD: None}))):
        with real_acl(r, access):
            s = await turn(r, 'end' + name, [END], **pkw)
        codes[name] = (s.result.get('ok'), s.result.get('error_code'))
    unchanged = before == {m['source_id']: (m['state'], m['version']) for m in r.meetings()}
    ok_revoked = unchanged and codes == {'user_revoked': (False, 'ACCESS_DENIED_USER'), 'bot_revoked': (False, 'SOURCE_UNAVAILABLE_BOT'),
                                         'user_unknown': (False, 'PERMISSION_UNVERIFIED'), 'bot_unknown': (False, 'PERMISSION_UNVERIFIED')}
    # cross-source: a parent-only grant never reaches the thread, a thread-only grant never reaches the parent
    with real_acl(r, Access(user_by_channel={PRIVATE_THREAD: False})):
        parent_only_thread = await turn(r, 'c', [END], **pkw)
    with real_acl(r, Access(user_by_channel={CHANNEL: False})):
        thread_only_parent = await turn(r, 'd', [END])
        thread_only_thread = await turn(r, 'e', [END], **pkw)
    states = {m['source_id']: m['state'] for m in r.meetings()}
    ok_cross = (parent_only_thread.result.get('error_code') == 'ACCESS_DENIED_USER'
                and thread_only_parent.result.get('error_code') == 'ACCESS_DENIED_USER'
                and '已結束這個討論串的文字會議' in thread_only_thread.text
                and states == {r.world.source: 'active', psrc: 'ended'})
    # a private thread under another parent (or declared as another kind) is a different, unverified source
    # lookup withholds BOTH tools from the model for them (no tool, no write); direct storage still raises INVALID_EVIDENCE
    snapshot = ([(m['id'], m['state'], m['version']) for m in r.meetings()], len(r.ledger()))
    offered = []
    for text, kind, parent in (('f', 'private_thread', CHANNEL_B), ('g', 'public_thread', CHANNEL), ('h', 'private_thread', None)):
        r.names = []
        wrong = await turn(r, text, [START, END], channel=PRIVATE_THREAD, kind=kind, parent=parent)
        offered.append(bool({'start_text_meeting', 'end_text_meeting'} & set(r.names)))
    wrong_parent = wrong_kind = wrong
    ok_ident = (not any(offered) and snapshot == ([(m['id'], m['state'], m['version']) for m in r.meetings()], len(r.ledger())))
    # the parent's grant can never authorize reading the thread's inputs
    thread_meeting = rows[psrc]['id']
    leaked = None
    try:
        meetings.meeting_inputs(r.store, scope_for(r, r.world.snowflake(), source=psrc),
                                SourceAccessResult('allow', None, (r.world.source,)), thread_meeting)
    except StorageError as exc:
        leaked = str(exc.error_code)
    return why(ok_positive and ok_revoked and ok_cross and ok_ident and leaked == 'PERMISSION_UNVERIFIED',
               priv.text, codes, states, wrong_parent.result.get('error_code'), wrong_kind.result.get('error_code'), leaked)


async def private_thread_messages_never_enter_parent_inputs_and_vice_versa(r):
    pkw = dict(channel=PRIVATE_THREAD, kind='private_thread', parent=CHANNEL)
    psrc = source_of(PRIVATE_THREAD)
    ps = await turn(r, 'a', [START])
    secret_in_parent_range = r.message(MEMBER, 'private discussion', PRIVATE_THREAD)
    public = r.message(LEADER, 'public discussion')
    pe_pre = r.message(OTHER, 'more private', PRIVATE_THREAD)
    pe = await turn(r, 'b', [END])
    ts = await turn(r, 'c', [START], **pkw)
    inside = r.message(MEMBER, 'inside the private meeting', PRIVATE_THREAD)
    parent_noise = r.message(LEADER, 'parent noise during the private meeting')
    te = await turn(r, 'd', [END], **pkw)
    by_source = {m['source_id']: m for m in r.meetings()}
    parent_got = meetings.meeting_inputs(r.store, scope_for(r, r.world.snowflake()),
                                         SourceAccessResult('allow', None, (r.world.source,)), by_source[r.world.source]['id'],
                                         bot_user_ids=(BOT,))
    thread_got = meetings.meeting_inputs(r.store, scope_for(r, r.world.snowflake(), source=psrc),
                                         SourceAccessResult('allow', None, (psrc,)), by_source[psrc]['id'], bot_user_ids=(BOT,))
    pids = [m['message_id'] for m in parent_got['messages']]
    tids = [m['message_id'] for m in thread_got['messages']]
    return why(pids == [public] and tids == [inside] and secret_in_parent_range not in pids and pe_pre not in pids
               and parent_noise not in tids and ps.mid not in pids and te.mid not in tids and pe.mid not in pids
               and [m['content'] for m in parent_got['messages']] == ['public discussion'] and r.side_effects()['meeting_inputs'] == 0,
               pids, tids)


async def real_acl_denials_write_nothing_and_stay_typed(r):
    codes = {}
    for name, access in (('user', Access(user=False)), ('bot', Access(bot=False)), ('unknown_user', Access(user=None)),
                         ('unknown_bot', Access(bot=None))):
        with real_acl(r, access):
            s = await turn(r, 'a' + name, [START])
        codes[name] = (s.result.get('ok'), s.result.get('error_code'))
    none_written = not r.meetings() and not r.ledger()
    with real_acl(r, Access()):
        good = await turn(r, 'ok', [START])
    return why(codes == {'user': (False, 'ACCESS_DENIED_USER'), 'bot': (False, 'SOURCE_UNAVAILABLE_BOT'),
                         'unknown_user': (False, 'PERMISSION_UNVERIFIED'), 'unknown_bot': (False, 'PERMISSION_UNVERIFIED')}
               and none_written and '已在這個頻道開始' in good.text and len(r.meetings()) == 1, codes)


async def redelivery_cross_action_and_older_end_never_duplicate_or_close_a_newer_meeting(r):
    s = await turn(r, 'a', [START])
    again = await r.answer(s.req)                              # the very same event delivered again
    r.plan['a'] = [END]                                        # ... and the model now picks the OTHER action for it
    cross = await r.answer(s.req)
    ok_start = (again.get('text') == s.text and cross.get('text') == s.text and len(r.meetings()) == 1
                and r.meetings()[0]['state'] == 'active' and len(r.ledger()) == 1)
    e = await turn(r, 'b', [END])
    s2 = await turn(r, 'c', [START])
    r.plan['b'] = [END]
    old_again = await r.answer(e.req)                          # older duplicated end after a NEW meeting is live
    rows = r.meetings()
    first, second = rows[0], rows[1]
    ok_old = (old_again.get('text') == e.text and len(rows) == 2 and first['state'] == 'ended' and first['version'] == 2
              and first['end_message_id'] == e.mid and second['state'] == 'active' and second['start_message_id'] == s2.mid
              and second['version'] == 1 and len(r.ledger()) == 3)
    # never-processed OLDER events (no ledger row yet): ignored by currentness, nothing changes
    old_id = r.message(LEADER, f'<@{BOT}> old end', at=r.world.clock() - timedelta(days=1))
    old_start = r.message(LEADER, f'<@{BOT}> old start', at=r.world.clock() - timedelta(days=2))
    stale_end = meetings.control(r.store, scope_for(r, old_id), 'end', message_id=old_id, source_kind='text_channel')
    stale_start = meetings.control(r.store, scope_for(r, old_start), 'start', message_id=old_start, source_kind='text_channel')
    after = r.meetings()
    ok_stale = (stale_end['outcome'] == 'stale' and stale_start['outcome'] == 'stale' and len(after) == 2
                and after[1]['state'] == 'active' and after[1]['version'] == 1 and after[0]['version'] == 2)
    return why(ok_start and ok_old and ok_stale, again.get('text'), old_again.get('text'), stale_end['outcome'], stale_start['outcome'])


async def concurrent_events_leave_exactly_one_live_meeting(r):
    ids = []
    for _ in range(6):
        r.world.clock.advance(seconds=5)
        ids.append(r.message(LEADER, f'<@{BOT}> go'))
    results = await asyncio.gather(*[asyncio.to_thread(meetings.control, r.store, scope_for(r, i), 'start', message_id=i,
                                                        source_kind='text_channel') for i in ids])
    outcomes = [x['outcome'] for x in results]
    live = [m for m in r.meetings() if m['state'] == 'active']
    ok_service = (outcomes.count('started') == 1 and set(outcomes) <= {'started', 'already_active', 'stale'}
                  and len(live) == 1 and len(r.ledger()) == 6)
    r.plan['p'], r.plan['q'] = [START], [START]
    p, q = await asyncio.gather(turn(r, 'p', channel=CHANNEL_B), turn(r, 'q', channel=CHANNEL_B))
    started = [x for x in (p, q) if '已在這個頻道開始' in x.text]
    rows_b = [m for m in r.meetings() if m['source_id'] == source_of(CHANNEL_B)]
    return why(ok_service and len(started) == 1 and len(rows_b) == 1, outcomes, p.text, q.text)


async def restart_keeps_the_lifecycle_and_replays_exactly(r):
    s = await turn(r, 'a', [START])
    path = r.store.path
    fresh = TeamStore(path, clock=r.world.clock)               # a new process: new store object, migrations re-run
    replay = meetings.control(fresh, scope_for(r, s.mid), 'end', message_id=s.mid, source_kind='text_channel')
    rows = r.meetings()
    ok_replay = (replay['replayed'] is True and replay['outcome'] == 'started' and len(rows) == 1 and rows[0]['state'] == 'active')
    e = await turn(r, 'b', [END])
    fresh2 = TeamStore(path, clock=r.world.clock)
    replay_end = meetings.control(fresh2, scope_for(r, e.mid), 'start', message_id=e.mid, source_kind='text_channel')
    s2 = await turn(r, 'c', [START])
    rows = r.meetings()
    ok_next = (replay_end['outcome'] == 'ended' and replay_end['replayed'] is True and [m['state'] for m in rows] == ['ended', 'active']
               and rows[0]['id'] != rows[1]['id'] and rows[1]['start_message_id'] == s2.mid)
    return why(ok_replay and ok_next, replay['outcome'], [m['state'] for m in rows])


async def boundary_message_must_be_the_events_own_live_unedited_human_row(r):
    # wrong author in the stored row -> refused (typed), nothing written
    mid = r.world.snowflake()
    r.world.archive.save_message(int(mid), int(GUILD), int(CHANNEL), int(MEMBER), f'<@{BOT}> x', r.store.now())
    wrong = await turn(r, 'w', [START], mid=mid, post=False)
    # wrong channel
    mid2 = r.world.snowflake()
    r.world.archive.save_message(int(mid2), int(GUILD), int(CHANNEL_B), int(LEADER), f'<@{BOT}> x', r.store.now())
    elsewhere = await turn(r, 'x', [START], mid=mid2, post=False)
    # no stored row at all
    missing = await turn(r, 'm', [START], post=False)
    # edited before it is processed
    mid3 = r.message(LEADER, f'<@{BOT}> y')
    r.edit(mid3, f'<@{BOT}> changed')
    edited = await turn(r, 'e', [START], mid=mid3, post=False)
    # deleted before it is processed
    mid4 = r.message(LEADER, f'<@{BOT}> z')
    r.world.archive.delete_message(int(mid4), int(GUILD), channel_id=int(CHANNEL))
    deleted = await turn(r, 'd', [START], mid=mid4, post=False)
    ok = (wrong.result.get('error_code') == 'INVALID_EVIDENCE' and elsewhere.result.get('error_code') == 'INVALID_EVIDENCE'
          and missing.text == TEXT['unverified'] and edited.text == TEXT['edited'] and deleted.result.get('error_code') == 'STALE_JOB'
          and not r.meetings() and not r.ledger())
    return why(ok, wrong.result.get('error_code'), missing.text, edited.text, deleted.result.get('error_code'))


async def edited_or_deleted_start_boundary_never_traps_a_live_meeting(r):
    s = await turn(r, 'a', [START])
    r.edit(s.mid, f'<@{BOT}> something else')
    r.world.archive.delete_message(int(s.mid), int(GUILD), channel_id=int(CHANNEL))
    again = await turn(r, 'b', [START])
    e = await turn(r, 'c', [END])
    row = r.meetings()[0]
    return why('已有進行中的文字會議' in again.text and '已結束' in e.text and row['state'] == 'ended' and row['end_message_id'] == e.mid,
               again.text, e.text)


async def source_kind_and_event_identity_are_verified_in_storage(r):
    with r.store.connection(write=True) as c:
        r.store.scope(c, GUILD, PRIVATE_THREAD, kind='private_thread', parent_channel_id=CHANNEL)
    priv = source_of(PRIVATE_THREAD)
    pid = r.message(LEADER, f'<@{BOT}> x', PRIVATE_THREAD)
    mid = r.message(LEADER, f'<@{BOT}> y')

    def code(**kw):
        try:
            meetings.control(r.store, kw.pop('scope'), kw.pop('action', 'start'), **kw)
        except StorageError as exc:
            return str(exc.error_code)
        return 'no error'
    checks = {
        'private_thread_under_a_foreign_parent': code(scope=scope_for(r, pid, source=priv), message_id=pid,
                                                      source_kind='private_thread', parent_channel_id=CHANNEL_B),
        'private_thread_without_parent': code(scope=scope_for(r, pid, source=priv), message_id=pid, source_kind='private_thread'),
        'private_row_declared_public': code(scope=scope_for(r, pid, source=priv), message_id=pid, source_kind='public_thread',
                                            parent_channel_id=CHANNEL),
        'declared_kind_must_match_row': code(scope=scope_for(r, mid), message_id=mid, source_kind='public_thread'),
        'message_id_must_be_the_event': code(scope=scope_for(r, mid), message_id=pid, source_kind='text_channel'),
        'unknown_action': code(scope=scope_for(r, mid), action='pause', message_id=mid, source_kind='text_channel'),
        'one_source_only': code(scope=user_scope(r.store, guild_id=GUILD, actor_id=LEADER, event_key='message:' + mid,
                                                 source_ids=(r.world.source, source_of(CHANNEL_B))), message_id=mid,
                                source_kind='text_channel'),
    }
    return why(checks == {'private_thread_under_a_foreign_parent': 'INVALID_EVIDENCE', 'private_thread_without_parent': 'INVALID_EVIDENCE',
                          'private_row_declared_public': 'INVALID_EVIDENCE', 'declared_kind_must_match_row': 'INVALID_EVIDENCE',
                          'message_id_must_be_the_event': 'INVALID_ARGUMENT', 'unknown_action': 'INVALID_ARGUMENT',
                          'one_source_only': 'INVALID_ARGUMENT'} and not r.meetings() and not r.ledger(), checks)


async def model_supplied_arguments_never_write_and_trusted_ids_stay_out_of_the_prompt(r):
    args = [json.dumps({'meeting_id': '1'}), json.dumps({'source_id': r.world.source}), json.dumps({'message_id': '5', 'action': 'end'}),
            '[]', 'not json', json.dumps({'x': None})]
    refused = []
    for i, arguments in enumerate(args):
        s = await turn(r, 'bad%d' % i, [('start_text_meeting', arguments)])
        refused.append(s.text == 'ok')                       # "not applied": the model got a neutral result and answered itself
    none = not r.meetings() and not r.ledger()
    hidden = r.world.snowflake()
    good = await turn(r, 'good', [START], mid=hidden)
    prompt = r.inputs[-1]
    ok_input = hidden not in prompt and r.world.source not in prompt and r.store.path.name not in prompt
    return why(all(refused) and none and ok_input and '已在這個頻道開始' in good.text and len(r.meetings()) == 1
               and r.meetings()[0]['start_message_id'] == hidden, refused, good.text)


async def deadline_and_timeout_never_duplicate_or_encourage_resending(r):
    with mock.patch.object(ask_channel, '_path_remaining', lambda: 2.0):
        late = await turn(r, 'a', [START])
    none_written = not r.meetings() and not r.ledger() and late.text == TEXT['not_started']
    real = meetings.control

    def slow(*a, **k):
        time.sleep(1.6)
        return real(*a, **k)
    with mock.patch.object(meeting_runtime, 'WRITE_BUDGET', 1.0), mock.patch.object(meetings, 'control', slow):
        stuck = await turn(r, 'b', [START])
    await asyncio.sleep(2.2)                                    # the abandoned transaction finishes on its own
    rows = r.meetings()
    replayed = await r.answer(stuck.req)                        # later redelivery: answered from the ledger, no model
    again = await turn(r, 'c', [START])
    ok_slow = (stuck.result.get('ok') is False and stuck.result.get('error_code') == ask_channel.MEETING_OUTCOME_UNCONFIRMED
               and len(rows) == 1 and rows[0]['state'] == 'active'
               and '已在這個頻道開始文字會議' in replayed.get('text', '')
               and '已有進行中的文字會議' in again.text and len(r.meetings()) == 1)
    return why(none_written and ok_slow, late.text, stuck.result, replayed.get('text'), again.text)


async def bounded_input_contract_is_strict_human_nondeleted_and_same_source(r):
    pre = r.message(LEADER, 'before the meeting', at=r.world.clock() - timedelta(hours=1))
    s = await turn(r, 'a', [START])
    human = r.message(LEADER, '討論 A')
    other = r.message(MEMBER, '討論 B')
    r.message(BOT, 'bot output')                      # a bot author
    deleted = r.message(OTHER, '將被刪除')               # soft-deleted
    r.message(THIRD, '   ')                           # blank
    r.message(MEMBER, '別的頻道', CHANNEL_B)             # another source
    # a stored row carrying the ID of a message the bot itself delivered (a legacy mis-attribution): excluded structurally
    r.world.archive.save_message(int(s.provider), int(GUILD), int(CHANNEL), int(MEMBER), 'delivered bot answer', r.store.now())
    r.world.archive.delete_message(int(deleted), int(GUILD), channel_id=int(CHANNEL))
    live_scope = scope_for(r, r.world.snowflake())
    grant = SourceAccessResult('allow', None, (r.world.source,))
    meeting_id = r.meetings()[0]['id']

    def code(fn):
        try:
            fn()
        except StorageError as exc:
            return str(exc.error_code)
        return 'no error'
    active_refused = code(lambda: meetings.meeting_inputs(r.store, live_scope, grant, meeting_id))
    e = await turn(r, 'b', [END])
    after = r.message(LEADER, 'after the meeting')
    got = meetings.meeting_inputs(r.store, live_scope, grant, meeting_id, bot_user_ids=(BOT,))
    ids = [m['message_id'] for m in got['messages']]
    one = meetings.meeting_inputs(r.store, live_scope, grant, meeting_id, bot_user_ids=(BOT,), limit=1)
    ok_rows = (ids == [human, other] and s.mid not in ids and e.mid not in ids and pre not in ids and after not in ids
               and deleted not in ids and str(s.provider) not in ids)
    ok_extra = [m['content'] for m in got['messages']] == ['討論 A', '討論 B']
    ok_edges = (got['after_message_id'] == s.mid and got['before_message_id'] == e.mid and got['truncated'] is False
                and len(one['messages']) == 1 and one['truncated'] is True)
    ok_auth = (active_refused == 'INVALID_EVIDENCE'
               and code(lambda: meetings.meeting_inputs(r.store, live_scope, SourceAccessResult('deny', 'ACCESS_DENIED_USER'), meeting_id)) == 'ACCESS_DENIED_USER'
               and code(lambda: meetings.meeting_inputs(r.store, live_scope, SourceAccessResult('allow', None, (source_of(CHANNEL_B),)), meeting_id)) == 'PERMISSION_UNVERIFIED'
               and code(lambda: meetings.meeting_inputs(r.store, scope_for(r, r.world.snowflake(), source=source_of(CHANNEL_B)),
                                                        SourceAccessResult('allow', None, (source_of(CHANNEL_B),)), meeting_id)) == 'NOT_FOUND'
               and code(lambda: meetings.meeting_inputs(r.store, live_scope, grant, meeting_id, limit=0)) == 'INVALID_ARGUMENT')
    return why(ok_rows and ok_extra and ok_edges and ok_auth and r.side_effects()['meeting_inputs'] == 0,
               ids, [m['content'] for m in got['messages']], active_refused)


def static_contract_has_no_wording_logic_and_no_other_writes():
    paths = {name: Path(inspect.getsourcefile(module)) for name, module in (('storage', meetings), ('runtime', meeting_runtime))}
    sources = {name: path.read_text(encoding='utf-8') for name, path in paths.items()}
    imported = set()
    for source in sources.values():
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imported |= {a.name.split('.')[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split('.')[0])
    control_params = set(inspect.signature(meetings.control).parameters)
    call_params = set(inspect.signature(meeting_runtime.MeetingControl.__call__).parameters)
    storage = sources['storage']
    # extra trusted metadata parameters are fine; raw user/model text, pattern or entity/keyword inputs are not
    freetext = {'question', 'text', 'content', 'message', 'prompt', 'pattern', 'regex', 'keyword', 'keywords', 'phrase', 'entities',
                'words', 'query', 'utterance', 'raw'}
    # the native tool shape: strict empty object, write effect, first (and only) tool of the turn; absent without the hook
    async def hook(action):
        return 'x'
    base = ToolContext(lambda: None)
    offered = ask_channel._local_tools(replace(base, meeting_control=hook), {}, '', 'm', None, False)
    absent = ask_channel._local_tools(base, {}, '', 'm', None, False)
    shape = all(name in offered and offered[name].first_only and offered[name].effect == 'write'
                and offered[name].definition['strict'] is True
                and offered[name].definition['parameters'] == {'type': 'object', 'properties': {}, 'required': [],
                                                               'additionalProperties': False}
                for name in meeting_runtime.TOOLS) and not any(name in absent for name in meeting_runtime.TOOLS)
    return why(shape and not imported & {'re', 'fnmatch', 'difflib', 'unicodedata'}
               and {'store', 'scope', 'action', 'message_id', 'source_kind'} <= control_params
               and 'action' in call_params and 'self' in call_params
               and not (control_params | call_params) & freetext
               and not (imported & {'regex', 'html', 'spacy', 'nltk', 'jieba', 'opencc'})
               and 'INSERT INTO meeting_inputs' not in storage and 'meeting_inputs(' in storage
               and not any(f'INTO {t}' in storage or f'UPDATE {t}' in storage for t in ('tasks', 'task_proposals', 'scheduled_jobs', 'artifacts'))
               and meeting_runtime.TOOLS == {'start_text_meeting': 'start', 'end_text_meeting': 'end'},
               sorted(imported), control_params, call_params)


SCENARIOS = (
    ('lifecycle_pins_snowflakes_and_p51_time_with_one_model_call', lifecycle_pins_exact_snowflakes_and_time_one_model_call),
    ('wording_alone_never_acts', wording_alone_never_acts_only_the_models_tool_choice_does),
    ('non_leader_gets_role_safe_denial_and_leader_transfer_is_respected', not_a_leader_gets_one_role_safe_denial_whatever_the_meeting_state),
    ('one_live_per_source_sources_and_threads_independent', one_live_per_source_and_sources_are_independent),
    ('dm_slash_and_private_delivery_not_offered', dm_slash_and_private_delivery_never_offer_the_tools),
    ('private_thread_is_its_own_source_under_fresh_grant', private_thread_is_its_own_source_under_a_fresh_grant_and_never_its_parents),
    ('private_thread_messages_never_enter_parent_inputs', private_thread_messages_never_enter_parent_inputs_and_vice_versa),
    ('real_acl_denials_write_nothing', real_acl_denials_write_nothing_and_stay_typed),
    ('redelivery_cross_action_older_end_and_stale_events', redelivery_cross_action_and_older_end_never_duplicate_or_close_a_newer_meeting),
    ('concurrent_events_one_live_meeting', concurrent_events_leave_exactly_one_live_meeting),
    ('restart_and_replay', restart_keeps_the_lifecycle_and_replays_exactly),
    ('boundary_message_integrity', boundary_message_must_be_the_events_own_live_unedited_human_row),
    ('edited_or_deleted_start_never_traps_the_meeting', edited_or_deleted_start_boundary_never_traps_a_live_meeting),
    ('storage_verifies_source_kind_and_event_identity', source_kind_and_event_identity_are_verified_in_storage),
    ('model_supplied_arguments_never_write_and_trusted_ids_stay_out_of_the_prompt', model_supplied_arguments_never_write_and_trusted_ids_stay_out_of_the_prompt),
    ('deadline_and_timeout_are_safe', deadline_and_timeout_never_duplicate_or_encourage_resending),
    ('bounded_input_contract', bounded_input_contract_is_strict_human_nondeleted_and_same_source),
)


async def walkthrough(root):
    checks = []

    def record(name, outcome, error=None):
        ok, facts = outcome if isinstance(outcome, tuple) else (bool(outcome), [])
        checks.append({'name': name, 'passed': ok, **({'facts': facts} if not ok else {}), **({'error': error} if error else {})})
    record('static_contract_no_wording_logic_no_other_writes', static_contract_has_no_wording_logic_and_no_other_writes())
    for index, (name, scenario) in enumerate(SCENARIOS):
        try:
            rig = MeetingRig(Path(root) / f'w{index}')
            with rig.patches():
                record(name, await scenario(rig))
        except Exception as exc:           # type + short message only: offline fixtures, no secrets
            record(name, (False, []), f'{type(exc).__name__}: {str(exc)[:200]}')
    return checks


def main():
    with TemporaryDirectory() as root:
        checks = asyncio.run(walkthrough(root))
    for check in checks:
        print(('PASS ' if check['passed'] else 'FAIL ') + check['name'] + ('' if check['passed'] else ' ' + json.dumps(
            {k: v for k, v in check.items() if k not in ('name', 'passed')}, ensure_ascii=True)))
    passed = all(c['passed'] for c in checks)
    print(json.dumps({'passed': passed, 'checks': len(checks)}))
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
