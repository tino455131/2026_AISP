"""Offline P46 check: Discord checks per natural-language assignment (counts, freshness, fail-closed).

    ./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_request_validation [--trace]

Part 1 drives the REAL ``ask_channel.answer_request`` (routing call -> task lane -> task runtime -> flow ledger ->
``assign_task`` -> ``prepare_reply``) on a temporary SQLite DB. Only the discord.py SDK edge and the OpenAI client are
fakes: the production ``check_source_set`` / ``ChannelAccess`` / ``authorize_sources``, ``TaskResolutionRuntime``,
``discord_rest_fetchers`` and ``rest_member`` all run unpatched, so every SDK operation (login included) is counted where
the real code issues it. Parts 2-5 pin the safety rules of each changed hook (resolver, ACL boundary, evidence recapture,
concurrent checks). No network, key, real DB or real Discord. Exit code 0 only if every check passes.

Reference (measured by the owner on the unmodified code, same synthetic probe): 97 SDK operations per assignment
(5 logins, 28 guild + 28 channel fetches, 28 ACL member reads, 7 REST member reads, 1 roster page).

Budget of the production fixture: the write/ingress path alone stays <= 45 (caps and stage order unchanged). The shared Member Context
(docs/member-context.md) adds OPTIONAL render-only lookups, recognised by their own function names (``OPTIONAL_SITES``) and bounded
separately: <= 2 REST member reads, <= 1 ACL boundary (guild + channel + 2 member reads), no login, no roster page: total <= 51.
"""
import asyncio
import json
import sys
from collections import Counter
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

import discord

from team_storage import TeamStore
from team_storage.access_policy import Decision, SourceRef
from team_storage.common import StorageError, settle
from . import ask_channel, discord_roster, discord_session, task_nl_runtime as nl
from .check_task_foundation import BOT, MEMBER, Walk
from .check_task_resolution_runtime import (CHANNEL, DEFAULT_MEMBERS, GUILD, LEADER, FakeAuthorizer, World, resolve)
from .check_task_semantic import Rig, cand
from .evidence import capture_observed_message, recapture_own_message
from .task_resolution_runtime import ACL_DEADLINE_S, RESOLVE_DEADLINE_S, TRUSTED_INGRESS
from .tool_context import ToolContext

import channel_access                                   # noqa: E402  (text_bot is on sys.path via ask_channel)
from channel_access import ChannelAccess               # noqa: E402
from source_access import authorize_sources            # noqa: E402

OWNER = '32'
DUE = '2026-12-10T02:00:00.000Z'                         # 明天早上10點 said on 12/09 (Asia/Taipei)
TEXT = f'<@{OWNER}> 要在明天早上10點前完成簡報'            # the synthetic probe: mention + deadline (bot mention stripped)
PROBE = cand('assign', '簡報', f'<@{OWNER}>', '明天早上10點', single=True, hint='2026-12-10 10:00')
NAME_TEXT = '把簡報交給小華，期限明天下午三點'              # same assignment by NAME: the roster walk must stay
NAME_PROBE = cand('assign', '簡報', '小華', '明天下午三點', single=True, hint='2026-12-10 15:00')
BASELINE_TOTAL = 97
DEADLINE = '2026-12-10 15:00'          # the structured local value (the resolver reads no natural-language date)


# ------------------------------------------------------------------------------------------------ SDK edge fake
def _unknown_member():
    return discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), {'code': 10007, 'message': 'Unknown Member'})


class Sdk:
    """Counting fake of everything discord.py does for a request: login, fetch_guild/channel/member, REST members."""

    def __init__(self, present=(LEADER, OWNER, '31', '33', BOT), latency=0.0):
        self.n, self.log = Counter(), []
        self.present = set(present)               # members the guild still has (ACL fetch_member and REST get_member)
        self.hook = None                          # hook(name, sdk, site) before every operation: inject faults / changes
        self.opened = self.closed = 0
        self.deny = set()                         # user ids whose channel permission is gone
        self.threads = {}                         # thread id -> {'parent': channel id, 'members': {user ids}}
        self.rows = {r['user']['id']: r for r in DEFAULT_MEMBERS}
        self.latency, self.inflight, self.max_inflight = latency, 0, 0
        self.path, self.path_at = 0, []           # operations that started with NOTHING else in flight (the serial chain)

    async def op(self, name):
        self.n[name] += 1
        site = self.site()
        self.log.append((name, site))
        if self.hook:
            self.hook(name, self, site)
        if self.inflight == 0:
            self.path += 1
        self.path_at.append(self.path)
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            if self.latency:
                await asyncio.sleep(self.latency)
        finally:
            self.inflight -= 1

    @staticmethod
    def site():
        """The production call chain (innermost first) that issued this operation, for stage accounting."""
        frame, names = sys._getframe(2), []
        while frame is not None:
            path = frame.f_code.co_filename.replace('\\', '/')
            if ('/meeting_ai/' in path or '/team_storage/' in path) and not path.endswith('check_request_validation.py'):
                if frame.f_code.co_name not in names:
                    names.append(frame.f_code.co_name)
            frame = frame.f_back
        return tuple(names)

    @property
    def total(self):
        return sum(self.n.values())

    def sites(self, name):
        return [site for op, site in self.log if op == name]

    @asynccontextmanager
    async def client(self, token=None):
        await self.op('login')
        self.opened += 1
        sdk, plain = self, SimpleNamespace

        class Channel(discord.TextChannel):
            def __init__(self, channel_id):
                # like a real fetched channel/guild: roles and overwrites are a snapshot of the REST payload
                self.id, self.guild, self.snapshot = channel_id, plain(id=int(GUILD)), set(sdk.deny)

            def permissions_for(self, member):
                ok = str(member.id) not in self.snapshot
                return plain(view_channel=ok, read_message_history=ok, manage_threads=False)

        class Thread(discord.Thread):
            def __init__(self, channel_id, spec):
                self.id, self.guild, self.parent_id, self.spec = channel_id, plain(id=int(GUILD)), spec['parent'], spec

            def is_private(self):
                return True

            async def fetch_member(self, member_id):
                await sdk.op('thread_member')
                if str(member_id) not in self.spec['members']:
                    raise _unknown_member()
                return plain(id=member_id)

        class Guild:
            id = int(GUILD)

            async def fetch_channel(self, channel_id):
                await sdk.op('fetch_channel')
                return Thread(channel_id, sdk.threads[channel_id]) if channel_id in sdk.threads else Channel(channel_id)

            async def fetch_member(self, member_id):
                await sdk.op('acl_member')
                if str(member_id) not in sdk.present:
                    raise _unknown_member()
                return plain(id=member_id, bot=str(member_id) == BOT, guild=plain(id=int(GUILD)))

        class Http:
            async def get_members(self, guild_id, limit, after=None):
                await sdk.op('roster_page')
                ordered = sorted((r for uid, r in sdk.rows.items() if int(uid) > int(after or 0) and uid in sdk.present),
                                 key=lambda r: int(r['user']['id']))
                return [json.loads(json.dumps(r)) for r in ordered[:limit]]

            async def get_member(self, guild_id, member_id):
                await sdk.op('rest_member')
                if str(member_id) not in sdk.present or str(member_id) not in sdk.rows:
                    raise _unknown_member()
                return json.loads(json.dumps(sdk.rows[str(member_id)]))

        class Client:
            user = plain(id=int(BOT))
            http = Http()

            async def fetch_guild(self, guild_id):
                await sdk.op('fetch_guild')
                return Guild()
        try:
            yield Client()
        finally:
            self.closed += 1


class Probe(Rig):
    """The semantic-path rig with ONLY the SDK edge faked (see module docstring)."""

    def __init__(self, root, **kw):
        super().__init__(root)
        self.sdk = Sdk(**kw)
        self.sessions = []                         # permission_client providers handed to _answer_request

    def patches(self):
        rig, stack = self, ExitStack()

        class Client:
            def __init__(self, **kw):
                self.responses = SimpleNamespace(create=rig.create)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False
        real = ask_channel._answer_request

        async def spy(db, request, permission_client):
            rig.sessions.append(permission_client)
            return await real(db, request, permission_client)
        stack.enter_context(mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'stub', 'VOICE_BOT_TOKEN': 'stub',
                                                           'MEETING_SUMMARY_MODEL': 'stub-model'}))
        for name, value in (('AsyncOpenAI', Client), ('TeamStore', lambda db: TeamStore(db, clock=rig.world.clock)),
                            ('ready_discord_client', self.sdk.client), ('_answer_request', spy)):
            stack.enter_context(mock.patch.object(ask_channel, name, value))
        stack.enter_context(mock.patch.object(discord_session, 'rest_discord_client', self.sdk.client))
        stack.enter_context(mock.patch.object(ask_channel.ToolMode, 'from_env',
                                              staticmethod(lambda m: SimpleNamespace(mode='direct', model='stub-model'))))
        return stack

    async def answer(self, req):
        return await ask_channel.answer_request(str(self.store.path), req)


async def run_probe(root, name, *, text=TEXT, script=PROBE, **kw):
    r = Probe(Path(root) / name, **kw)
    r.script[text] = script
    return r


def committed(r, a):
    t = r.tasks()
    return (len(t) == 1 and t[0]['title'] == '簡報' and t[0]['owner_user_id'] == OWNER and '已建立正式任務' in a.text
            and bool(a.result.get('delivery_id')))


def refused(r, a):
    return not r.tasks() and '已建立正式任務' not in a.text and '已確認依' not in a.text


# ------------------------------------------------------------------------------------------------ part 1: production path
# The shared Member Context adds OPTIONAL, render-only lookups (names for the model, never part of any write): the requester's and a
# mentioned member's REST read (``member_context_fetch``) and one live ACL boundary for the mentioned member (``member_context_access``).
# Their functions have their own names, so their SDK calls are recognised by the production call chain (``Sdk.site``) and counted apart:
# the original budget (<= 45, stage order, caps) is asserted on the write/ingress path ALONE, the optional lookups are bounded separately
# (<= 2 member reads, <= 1 ACL boundary, no login, no roster page) and the grand total stays <= 51 (45 + 2 + 4).
OPTIONAL_SITES = ('member_context_fetch', 'member_context_access')


def is_optional(site):
    return any(name in site for name in OPTIONAL_SITES)


def core_log(sdk):
    return [(op, site) for op, site in sdk.log if not is_optional(site)]


def optional_log(sdk):
    return [(op, site) for op, site in sdk.log if is_optional(site)]


async def production_counts(root):
    r = await run_probe(root, 'p1')
    with r.patches():
        a = await r.say(TEXT)
    s, n = r.sdk, r.sdk.n
    t = r.tasks()
    ok = committed(r, a) and t[0]['due_at'] == DUE
    core, extra = Counter(op for op, _ in core_log(s)), Counter(op for op, _ in optional_log(s))
    boundaries = core['fetch_guild']
    facts = {'total': s.total, 'core_total': sum(core.values()), 'baseline': BASELINE_TOTAL, 'by_op': dict(n), 'core': dict(core),
             'optional': dict(extra), 'boundaries': boundaries}
    return (ok and sum(core.values()) <= 45 and sum(core.values()) < BASELINE_TOTAL // 2 + 1  # the write/ingress path alone: measurable saving
            and n['login'] == 1 and s.opened == s.closed == 1                               # ONE client per request, closed
            and core['roster_page'] == 0                                                     # trusted mention: no roster walk
            and core['fetch_guild'] == core['fetch_channel'] == boundaries and core['acl_member'] == 2 * boundaries
            and core['rest_member'] <= 4
            # the optional, render-only Member Context lookups (own function names, see OPTIONAL_SITES) are bounded on their own:
            # at most the requester + one mentioned member read, ONE ACL boundary (guild + channel + 2 member reads), no login, no page
            and extra['rest_member'] <= 2 and extra['fetch_guild'] == extra['fetch_channel'] <= 1
            and extra['acl_member'] == 2 * extra['fetch_guild'] and extra['login'] == extra['roster_page'] == 0
            and sum(extra.values()) <= 6 and s.total <= 51), facts


async def production_stage_freshness(root):
    """Every authorization stage still takes its OWN fresh check, in the right order; nothing is shared across stages."""
    r = await run_probe(root, 'p2')
    with r.patches():
        a = await r.say(TEXT)
    members = core_log(r.sdk)                                  # the WRITE path only: optional Member Context lookups are not stages
    stages = [site for op, site in members if op == 'fetch_guild']
    first = lambda *names: next((i for i, s in enumerate(stages) if all(n in s for n in names)), None)    # noqa: E731
    order = [first('lane_context'), first('capture_observed_message'), first('_check_access'),
             first('_require_grant', 'open_semantic_with_checks'), first('_execute_tool'), first('owner_access'),
             first('_require_grant', 'assign_with_checks'), first('observe_result_resources')]
    rest_sites = [site for op, site in members if op == 'rest_member']
    return (committed(r, a) and None not in order and order == sorted(order)                        # all stages, in pipeline order
            and not any('recapture_own_message' in s for s in stages)                              # same-event receipt: DB only
            and all(len(site) > 0 for site in stages)
            and sum(1 for s in stages if 'observe_result_resources' in s) >= 1                    # delivery lineage untouched
            and any('rest_member' in s for s in rest_sites)), {'order': order, 'stages': len(stages)}


async def production_name_still_walks(root):
    r = await run_probe(root, 'p3', text=NAME_TEXT, script=NAME_PROBE)
    with r.patches():
        a = await r.say(NAME_TEXT)
    log = core_log(r.sdk)                                      # write path only (optional Member Context lookups excluded)
    walk = [i for i, (op, _) in enumerate(log) if op == 'roster_page']
    gate = [i for i, (op, site) in enumerate(log) if op == 'fetch_guild' and '_check_access' in site]
    actor = [i for i, (op, site) in enumerate(log) if op == 'rest_member' and '_check_actor' in site]
    return (committed(r, a) and r.sdk.n['roster_page'] == 1 and r.sdk.n['login'] == 1 and walk and gate and actor
            and gate[0] < walk[0] and actor[0] < walk[0]                  # actor + ACL are both read BEFORE the walk
            ), {'by_op': dict(r.sdk.n), 'committed': committed(r, a), 'gate': gate[:2], 'walk': walk, 'text': a.text[:40]}


async def production_replay(root):
    r = await run_probe(root, 'p4')
    with r.patches():
        a = await r.say(TEXT)
        before, tasks = r.sdk.total, len(r.tasks())
        again = await r.answer(a.req)               # the SAME event again (redelivery): ledger replay, no new write
    return (committed(r, a) and len(r.tasks()) == tasks == 1 and again.get('ok') is True
            and '已建立正式任務' in again.get('text', '') and len(r.calls) == 1               # no second model call
            and r.sdk.total - before <= 12 and r.sdk.opened == r.sdk.closed), {'extra_ops': r.sdk.total - before}


async def production_resolver_failure_closed(root):
    r = await run_probe(root, 'p5')

    def boom(name, sdk, site):
        if name == 'rest_member' and any('_members' in s for s in site):
            raise RuntimeError('upstream detail must not leak')
    r.sdk.hook = boom
    with r.patches():
        a = await r.say(TEXT)
    return refused(r, a) and 'upstream' not in a.text and r.sdk.opened == r.sdk.closed, {'text': a.text[:60]}


async def production_acl_revoked_mid_request(root):
    r = await run_probe(root, 'p6')
    seen = []

    def revoke(name, sdk, site):
        if name == 'rest_member' and any('_members' in s for s in site) and not seen:
            seen.append(1)
            sdk.deny.add(LEADER)                     # revoked while the owner lookup is in flight
    r.sdk.hook = revoke
    with r.patches():
        a = await r.say(TEXT)
    return refused(r, a) and bool(seen), {'text': a.text[:60]}


async def production_actor_left_mid_request(root):
    r = await run_probe(root, 'p7')
    seen = []

    def leave(name, sdk, site):
        if name == 'rest_member' and any('_members' in s for s in site) and not seen:
            seen.append(1)
            sdk.present.discard(LEADER)              # the requester leaves the guild during the owner lookup
    r.sdk.hook = leave
    with r.patches():
        a = await r.say(TEXT)
    return refused(r, a) and bool(seen), {'text': a.text[:60]}


async def production_owner_left_before_write(root):
    r = await run_probe(root, 'p8')
    seen = []

    def leave(name, sdk, site):
        if name == 'rest_member' and any(s == 'rest_member' for s in site) and not seen:   # the write-stage presence read
            seen.append(1)
            sdk.present.discard(OWNER)
    r.sdk.hook = leave
    with r.patches():
        a = await r.say(TEXT)
    return refused(r, a) and bool(seen), {'text': a.text[:60]}


async def production_owner_acl_lost_before_write(root):
    r = await run_probe(root, 'p9')
    seen = []

    def lose(name, sdk, site):
        if name == 'fetch_channel' and any(s == 'owner_access' for s in site) and not seen:
            seen.append(1)
            sdk.deny.add(OWNER)                      # the OWNER cannot read the source any more (their own ACL)
    r.sdk.hook = lose
    with r.patches():
        a = await r.say(TEXT)
    t = r.tasks()
    # never an active task for an owner without access: refused, or stored paused by the existing P16 rules
    return bool(seen) and (not t or all(row.get('activation_state') != 'active' for row in t)), {'tasks': len(t)}


async def production_checks_overlap(root):
    """With a per-operation latency, independent checks really overlap: ``path`` counts only the operations that started
    with nothing else in flight (the serial chain a 550 ms/op network pays for), ``total`` counts all of them."""
    r = await run_probe(root, 'p10', latency=0.01)
    with r.patches():
        a = await r.say(TEXT)
    s = r.sdk
    to_tool = next(i for i, (op, site) in enumerate(s.log) if '_execute_tool' in site)      # first op of the write tool's own ACL
    facts = {'total_ops': s.total, 'serial_ops': s.path, 'serial_ops_before_write_tool': s.path_at[to_tool],
             'max_inflight': s.max_inflight}
    return (committed(r, a) and s.max_inflight >= 2 and s.path <= s.total - 3 and s.opened == s.closed == 1), facts


async def production_shared_client_lifecycle(root):
    r = await run_probe(root, 'p11')
    with r.patches():
        a = await r.say(TEXT)
    provider = r.sessions[0]
    leaked = None
    try:
        await provider()                              # a task that outlives the request must NOT get the closed client
    except Exception as exc:
        leaked = type(exc).__name__
    # the resolver/rest_member path alone, with the request context gone: logs in by itself exactly as before
    sdk = Sdk()
    with mock.patch.object(discord_session, 'rest_discord_client', sdk.client):
        async with discord_roster.discord_rest_fetchers('stub') as (_page, one):
            await discord_roster.fetch_member(one, GUILD, OWNER)
        async with discord_roster.discord_rest_fetchers('stub') as (_page, one):
            await discord_roster.fetch_member(one, GUILD, OWNER)
    return (committed(r, a) and leaked == 'AccessUnavailable' and discord_roster._REQUEST_CLIENT.get() is None
            and sdk.n['login'] == 2 and sdk.opened == sdk.closed == 2), {'leaked': leaked}


def timeouts_unchanged():
    return (RESOLVE_DEADLINE_S == 45.0 and ACL_DEADLINE_S == 15.0 and ask_channel.NL_ASSIGN_BUDGET == 45.0
            and ask_channel.NL_ASSIGN_MIN_START == 5.0 and ask_channel.ASK_TIMEOUT == 60
            and (discord_roster.ROSTER_DEADLINE_S, discord_roster.MEMBER_DEADLINE_S, discord_roster.LOGIN_DEADLINE_S)
            == (20.0, 5.0, 10.0)), {}


# ------------------------------------------------------------------------------------------------ part 2: resolver
def _gone(view):
    return view.owner_user_id is None and view.timezone is None and view.due_at is None and view.source_ids == ()


async def trusted(bound, owner, deadline, slot=0):
    return await bound.resolve_trusted(TRUSTED_INGRESS, bound.scope, bound.provenance, bound.authorize_sources, owner, deadline, slot=slot)


async def local(bound, deadline, slot=1):
    return await bound.resolve_deadline_local(TRUSTED_INGRESS, bound.scope, bound.provenance, bound.authorize_sources, deadline, slot=slot)


def channel_resolver(w, **kw):
    scope = w.scope(sources=(w.source,))
    auth = kw.pop('authorizer', None) or FakeAuthorizer()
    return w.resolver(scope, authorizer=auth, **kw), auth


async def date_only_is_local_and_not_a_disclosure(root):
    w = World(Path(root) / 'r1')
    bound, auth = channel_resolver(w)
    d = w.discord
    view = await local(bound, DEADLINE)
    quiet = (d.sessions, d.member_calls, d.page_calls, len(auth.calls)) == (0, 0, 0, 0)
    stripped = (view.timezone is None and view.settings_version is None and view.source_ids == () and view.local_due_at is None
                and view.actor_role is None and view.reference_at is None and view.owner_user_id is None
                and view.deadline_candidates == ())
    rows = w.resolution_rows()
    public = await resolve(bound, '', DEADLINE, 1)         # same slot + input: replay of the SAME sealed record, fully checked
    checked = len(auth.calls) == 1 and d.member_calls == 1 and public.timezone == 'Asia/Taipei' and public.local_due_at
    refused_no_token = []
    for call in (lambda: bound.resolve_deadline_local(object(), bound.scope, bound.provenance, bound.authorize_sources, DEADLINE, slot=2),
                 lambda: bound.resolve_trusted(None, bound.scope, bound.provenance, bound.authorize_sources, '<@32>', DEADLINE, slot=2)):
        try:
            await call()
        except StorageError as exc:
            refused_no_token.append(exc.error_code)
    hidden = not hasattr(ToolContext, 'resolve_deadline_local') and not hasattr(ToolContext, 'resolve_trusted')
    return (view.resolution_id and view.due_at == '2026-12-10T07:00:00.000Z' and quiet and stripped and len(rows) == 1
            and public.resolution_id == view.resolution_id and public.due_at == view.due_at and checked
            and refused_no_token == ['INVALID_ARGUMENT'] * 2 and hidden), {'rows': len(rows)}


async def date_only_db_refusals_stay_sanitized(root):
    bare = World(Path(root) / 'r2', settings='none')
    bound, auth = channel_resolver(bare)
    view = await local(bound, DEADLINE)
    past = World(Path(root) / 'r2b')
    bound2, _ = channel_resolver(past)
    gone = await local(bound2, '2026-12-08 15:00')             # a deadline already in the past: needs clarification, no instant
    return (view.reason_code == 'TIMEZONE_REQUIRED' and view.resolution_id is None and view.status == 'needs_clarification'
            and _gone(view) and bare.discord.sessions == 0
            and gone.due_at is None and gone.reason_code is not None and past.discord.sessions == 0
            and past.discord.member_calls == 0), {'reason': view.reason_code, 'past': gone.reason_code}


async def mention_reads_one_member(root):
    w = World(Path(root) / 'r3')
    bound, auth = channel_resolver(w)
    d = w.discord
    view = await trusted(bound, '<@32>', DEADLINE)
    exact = (view.status == 'resolved' and view.owner_user_id == OWNER and d.page_calls == 0
             and d.member_calls == 2 and len(auth.calls) == 1)             # owner read + actor read; ONE ACL, no early gate
    public_bound, public_auth = channel_resolver(w)
    public = await resolve(public_bound, '<@32>', DEADLINE)
    contract = d.page_calls == 1 and public.owner_user_id == OWNER and len(public_auth.calls) == 2   # public path still walks + gates
    return exact and contract and view.timezone == 'Asia/Taipei' and view.due_at == public.due_at, {'members': d.member_calls}


async def name_walks_behind_the_gate(root):
    w = World(Path(root) / 'r4')
    order = []
    bound, auth = channel_resolver(w)
    w.discord.hook = lambda kind: order.append((kind, len(auth.calls), w.discord.member_calls))
    view = await trusted(bound, '小華', DEADLINE)
    page = next(item for item in order if item[0] == 'page')
    walked = view.owner_user_id == OWNER and w.discord.page_calls == 1 and page[1] >= 1 and page[2] >= 1   # actor + ACL BEFORE the walk
    denied_bound, _ = channel_resolver(w, authorizer=FakeAuthorizer('deny'))
    pages = w.discord.page_calls
    no = await trusted(denied_bound, '小華', DEADLINE)
    return walked and no.reason_code == 'SOURCE_UNAUTHORIZED' and w.discord.page_calls == pages and _gone(no), {'order': order[:3]}


async def trusted_equals_public(root):
    w = World(Path(root) / 'r5')
    same = []
    for ref in ('<@31>', '<@32>', '<@!32>', '<@40>', '<@99>', '@everyone', '@here', '', '31', '@31', '小明', '小華', '路人', '不存在'):
        a, _ = channel_resolver(w)
        b, _ = channel_resolver(w)
        t, p = await trusted(a, ref, DEADLINE), await resolve(b, ref, DEADLINE)
        same.append((ref, all(getattr(t, f) == getattr(p, f) for f in ('status', 'reason_code', 'reason_codes', 'owner_user_id',
                                                                     'owner_candidate_ids', 'more_candidates', 'due_at', 'timezone'))))
    return all(ok for _, ok in same), {'differs': [ref for ref, ok in same if not ok]}


async def replay_and_revalidation_read_fresh(root):
    w = World(Path(root) / 'r6')
    bound, auth = channel_resolver(w)
    first = await trusted(bound, '<@31>', DEADLINE)
    reads = w.discord.member_calls
    w.discord.remove('31')                                   # the owner leaves after the first resolution
    again = await trusted(bound, '<@31>', DEADLINE)          # replay of the same event: nothing is remembered from before
    return (first.status == 'resolved' and again.reason_code == 'STALE_OWNER' and again.owner_user_id is None
            and w.discord.member_calls > reads), {'again': again.reason_code}


async def faults_during_lookup_never_disclose(root):
    seen = {}
    for name, fault in (('acl', lambda w, auth: setattr(auth, 'decision', 'deny')), ('actor', lambda w, auth: w.discord.remove(LEADER))):
        w = World(Path(root) / ('r7' + name))
        bound, auth = channel_resolver(w)
        w.discord.hook = lambda kind, w=w, auth=auth, fault=fault: fault(w, auth) if kind == 'member' else None
        seen[name] = await trusted(bound, '<@32>', DEADLINE)
    w = World(Path(root) / 'r7e')
    bound, auth = channel_resolver(w)
    w.discord.member_error = 'ROSTER_FORBIDDEN'
    erred = await trusted(bound, '<@32>', DEADLINE)
    state = w.resolution_rows()[0]['state']
    w.discord.member_error = None
    retried = await trusted(bound, '<@32>', DEADLINE)
    w = World(Path(root) / 'r7p')                          # priority when several checks fail: actor first, then ACL
    bound, auth = channel_resolver(w)
    await trusted(bound, '<@32>', DEADLINE)
    w.discord.remove(LEADER)
    auth.decision = 'deny'
    first_failure = await trusted(bound, '<@32>', DEADLINE)
    return (seen['acl'].reason_code == 'SOURCE_UNAUTHORIZED' and _gone(seen['acl'])
            and seen['actor'].reason_code == 'ACTOR_NOT_MEMBER' and _gone(seen['actor'])
            and erred.status == 'unavailable' and _gone(erred) and state == 'started' and retried.status == 'resolved'
            and first_failure.reason_code == 'ACTOR_NOT_MEMBER' and _gone(first_failure)
            ), {'acl': seen['acl'].reason_code, 'actor': seen['actor'].reason_code, 'first': first_failure.reason_code}


# ------------------------------------------------------------------------------------------------ part 3: ACL boundary
def source(channel_id):
    return SourceRef.channel(GUILD, str(channel_id))


async def acl(sdk, sources, member=LEADER):
    async with sdk.client() as client:
        return await authorize_sources(ChannelAccess(client, int(GUILD), True), int(member), sources)


async def boundary_shares_guild_and_channel_only(root):
    sdk = Sdk()
    one = await acl(sdk, (source(700),))
    mark = dict(sdk.n)
    two = await acl(sdk, (source(700), source(701)))
    both = Counter(sdk.n) - Counter(mark)
    sdk2 = Sdk()
    await acl(sdk2, (source(700),))
    await acl(sdk2, (source(700),))
    ok = (one.decision == Decision.ALLOW and two.decision == Decision.ALLOW
          and mark['fetch_guild'] == 1 and mark['fetch_channel'] == 1 and mark['acl_member'] == 2         # bot + actor read separately
          and both['fetch_guild'] == 1 and both['fetch_channel'] == 2 and both['acl_member'] == 4         # one guild, a channel per source
          and sdk2.n['fetch_guild'] == 2 and sdk2.n['fetch_channel'] == 2)                                  # NOTHING shared across calls
    return ok and channel_access._BOUNDARY.get() is None, {'one': mark, 'two': dict(both)}


async def boundary_never_serves_a_stale_grant(root):
    sdk = Sdk()
    async with sdk.client() as client:
        access = ChannelAccess(client, int(GUILD), True)
        first = await authorize_sources(access, int(LEADER), (source(700),))
        sdk.deny.add(LEADER)                                    # revoked between two stages (same access object)
        second = await authorize_sources(access, int(LEADER), (source(700),))
        sdk.deny.discard(LEADER)
        sdk.present.discard(LEADER)
        third = await authorize_sources(access, int(LEADER), (source(700),))
    return (first.decision == Decision.ALLOW and second.error_code == 'ACCESS_DENIED_USER'
            and third.error_code == 'ACCESS_DENIED_USER'), {}


async def boundary_keeps_member_permissions_distinct(root):
    only_bot = Sdk()
    only_bot.deny = {BOT}
    only_user = Sdk()
    only_user.deny = {LEADER}
    no_bot = Sdk()
    no_bot.present.discard(BOT)
    a, b, c = await acl(only_bot, (source(700),)), await acl(only_user, (source(700),)), await acl(no_bot, (source(700),))
    return (a.error_code == 'SOURCE_UNAVAILABLE_BOT' and only_bot.n['acl_member'] == 1                     # the member is never read
            and b.error_code == 'ACCESS_DENIED_USER' and c.error_code == 'SOURCE_UNAVAILABLE_BOT'), {}


async def boundary_failures_are_typed_and_not_remembered(root):
    sdk = Sdk()
    arm = [True]

    def flake(name, s, site):
        if name == 'fetch_guild' and arm[0]:
            arm[0] = False
            raise discord.HTTPException(SimpleNamespace(status=500, reason='x'), 'boom')
    sdk.hook = flake
    async with sdk.client() as client:
        access = ChannelAccess(client, int(GUILD), True)
        down = await authorize_sources(access, int(LEADER), (source(700),))
        up = await authorize_sources(access, int(LEADER), (source(700),))
    return down.error_code == 'PERMISSION_UNVERIFIED' and down.decision == Decision.UNKNOWN and up.decision == Decision.ALLOW, {}


async def private_thread_protection_is_per_member(root):
    cases = {}
    for name, members in (('both', {LEADER, BOT}), ('actor_only', {LEADER}), ('bot_only', {BOT}), ('nobody', set())):
        sdk = Sdk()
        sdk.threads[900] = {'parent': 700, 'members': members}
        result = await acl(sdk, (source(900),))
        cases[name] = (result.error_code, sdk.n['fetch_channel'], sdk.n['thread_member'], sdk.n['fetch_guild'])
    return (cases['both'] == (None, 2, 2, 1)                                   # thread + parent fetched once; both memberships read
            and cases['actor_only'][0] == 'SOURCE_UNAVAILABLE_BOT' and cases['bot_only'][0] == 'ACCESS_DENIED_USER'
            and cases['nobody'][0] == 'SOURCE_UNAVAILABLE_BOT'), cases


async def probe_adapters_without_boundary_still_work(root):
    class Plain:
        guild_id = int(GUILD)

        async def can_read_bot_history(self, channel_id):
            return True

        async def can_read_history(self, member_id, channel_id):
            return member_id == int(LEADER)
    ok = await authorize_sources(Plain(), int(LEADER), (source(700),))
    no = await authorize_sources(Plain(), int(MEMBER), (source(700),))
    return ok.decision == Decision.ALLOW and no.error_code == 'ACCESS_DENIED_USER', {}


# ------------------------------------------------------------------------------------------------ part 4: evidence
async def recapture_rules(root):
    w = Walk(Path(root) / 'e1', {})
    old = w.post(LEADER, '舊的指令')
    other = w.post(MEMBER, '別人的訊息')
    mid = w.post(LEADER, '把登入頁交給小華')
    ctx = w.context(LEADER, mid)
    scope, trace, auth = ctx.execution, ctx.provenance, ctx.authorize_sources
    store, src = w.world.store, scope.source_ids[0]
    ref = await ctx.capture_evidence(src, mid, expected_author_id=LEADER)
    after_capture = len(auth.calls)
    same = await recapture_own_message(store, scope, trace, auth, src, mid)            # this event, already captured in THIS tracker
    skipped = same == ref.id and len(auth.calls) == after_capture
    fresh_ctx = w.context(LEADER, mid)                                               # same event, nothing captured here yet
    n = len(fresh_ctx.authorize_sources.calls)
    full = await recapture_own_message(store, fresh_ctx.execution, fresh_ctx.provenance, fresh_ctx.authorize_sources, src, mid)
    not_captured_checks = full == ref.id and len(fresh_ctx.authorize_sources.calls) == n + 1     # one grant (was two)
    n = len(auth.calls)
    earlier = await recapture_own_message(store, scope, trace, auth, src, old)       # an EARLIER message keeps a live grant
    earlier_fresh = bool(earlier) and len(auth.calls) == n + 1
    n = len(auth.calls)
    await recapture_own_message(store, scope, trace, auth, src, old)                 # captured earlier in THIS request: still fresh
    earlier_fresh = earlier_fresh and len(auth.calls) == n + 1
    foreign = []
    try:
        await recapture_own_message(store, scope, trace, auth, src, other)
    except StorageError as exc:
        foreign.append(exc.error_code)
    auth.decision = 'deny'
    denied = []
    try:
        await recapture_own_message(store, scope, trace, auth, src, old)
    except StorageError as exc:
        denied.append(exc.error_code)
    auth.decision = 'allow'
    n = len(auth.calls)
    await capture_observed_message(store, scope, trace, auth, src, mid, expected_author_id=LEADER)   # public capture: always its own grant
    public_checks = len(auth.calls) == n + 1
    with store.connection(write=True) as c:                                          # the message is edited after its capture
        c.execute('UPDATE messages SET content=?, edited_at=? WHERE message_id=?', ('改過了', store.now(), int(mid)))
    edited = []
    try:
        await recapture_own_message(store, scope, trace, auth, src, mid)
    except StorageError as exc:
        edited.append(exc.error_code)
    return (skipped and not_captured_checks and earlier_fresh and foreign == ['INVALID_EVIDENCE'] and bool(denied)
            and public_checks and len(edited) == 1), {'foreign': foreign, 'denied': denied, 'edited': edited}


# ------------------------------------------------------------------------------------------------ part 5: settle
async def settle_runs_concurrently_and_leaves_nothing(root):
    async def value(x, delay=0.0):
        await asyncio.sleep(delay)
        return x

    async def boom():
        raise ValueError('x')
    out = await settle(value(1, 0.02), boom(), value(3))
    empty = await settle()
    seen = []

    async def slow(tag):
        try:
            await asyncio.sleep(5)
        finally:
            seen.append(tag)
    timed_out = False
    try:
        async with asyncio.timeout(0.05):
            await settle(slow('a'), slow('b'))
    except TimeoutError:
        timed_out = True
    rest = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    return (out[0] == 1 and isinstance(out[1], ValueError) and out[2] == 3 and empty == []
            and timed_out and sorted(seen) == ['a', 'b'] and not rest), {'out': [repr(x) for x in out]}


MEASURED = frozenset({'production_assignment_commits_with_far_fewer_discord_operations',
                      'production_independent_checks_really_overlap'})

CHECKS = (
    ('production_assignment_commits_with_far_fewer_discord_operations', production_counts),
    ('production_every_stage_keeps_its_own_fresh_check_in_order', production_stage_freshness),
    ('production_name_reference_still_walks_roster_behind_early_gate', production_name_still_walks),
    ('production_redelivery_replays_without_model_or_second_write', production_replay),
    ('production_resolver_rest_failure_fails_closed_without_leak', production_resolver_failure_closed),
    ('production_acl_revoked_during_owner_lookup_writes_nothing', production_acl_revoked_mid_request),
    ('production_requester_leaves_during_owner_lookup_writes_nothing', production_actor_left_mid_request),
    ('production_owner_leaves_before_write_writes_nothing', production_owner_left_before_write),
    ('production_owner_acl_lost_before_write_never_activates', production_owner_acl_lost_before_write),
    ('production_independent_checks_really_overlap', production_checks_overlap),
    ('production_one_shared_client_closed_and_unreachable_afterwards', production_shared_client_lifecycle),
    ('timeouts_and_budgets_unchanged', lambda root: asyncio.sleep(0, timeouts_unchanged())),
    ('resolver_date_only_is_local_checks_nothing_and_discloses_nothing', date_only_is_local_and_not_a_disclosure),
    ('resolver_date_only_db_refusals_stay_sanitized', date_only_db_refusals_stay_sanitized),
    ('resolver_exact_mention_reads_one_member_public_resolve_unchanged', mention_reads_one_member),
    ('resolver_name_walks_only_behind_actor_and_acl_gate', name_walks_behind_the_gate),
    ('resolver_trusted_and_public_agree_for_every_reference_shape', trusted_equals_public),
    ('resolver_replay_never_reuses_membership', replay_and_revalidation_read_fresh),
    ('resolver_faults_and_priorities_never_disclose', faults_during_lookup_never_disclose),
    ('acl_boundary_shares_only_guild_and_channel_within_one_call', boundary_shares_guild_and_channel_only),
    ('acl_boundary_never_serves_a_stale_grant', boundary_never_serves_a_stale_grant),
    ('acl_boundary_keeps_member_permissions_distinct', boundary_keeps_member_permissions_distinct),
    ('acl_boundary_failures_are_typed_and_not_remembered', boundary_failures_are_typed_and_not_remembered),
    ('acl_boundary_private_thread_membership_per_member', private_thread_protection_is_per_member),
    ('acl_boolean_probe_adapters_unchanged', probe_adapters_without_boundary_still_work),
    ('evidence_recapture_same_event_db_only_earlier_events_fresh', recapture_rules),
    ('settle_overlaps_orders_and_cancels_children', settle_runs_concurrently_and_leaves_nothing),
)


async def walkthrough(root, trace):
    results = []
    for index, (name, check) in enumerate(CHECKS):
        try:
            outcome = await check(Path(root) / f'c{index}')
            ok, facts = outcome if isinstance(outcome, tuple) else (bool(outcome), {})
            show = not ok or trace or name in MEASURED          # the measurements are always printed
            results.append({'name': name, 'passed': bool(ok), **({'facts': facts} if show else {})})
        except Exception as exc:                  # type + short message only: offline fixtures, no secrets
            results.append({'name': name, 'passed': False, 'error': f'{type(exc).__name__}: {str(exc)[:200]}'})
    return results


def main(argv=None):
    trace = '--trace' in (argv if argv is not None else sys.argv[1:])
    with TemporaryDirectory() as root:
        results = asyncio.run(walkthrough(root, trace))
    for item in results:
        extra = {k: v for k, v in item.items() if k not in ('name', 'passed')}
        print(('PASS ' if item['passed'] else 'FAIL ') + item['name'] + (' ' + json.dumps(extra, ensure_ascii=False) if extra else ''))
    passed = all(item['passed'] for item in results)
    print(json.dumps({'passed': passed, 'checks': len(results), 'offline': True, 'network': False}))
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
