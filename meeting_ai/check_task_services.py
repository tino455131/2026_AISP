"""Offline walkthrough of TOOL06/07/08/10 (update_task, record_task_progress, get_task_progress, list_tasks).

    python -m meeting_ai.check_task_services [--module PATH_TO_YOUR_update_task.py|record_task_progress.py|get_task_progress.py|list_tasks.py]

Real SQLite (a temporary DB per tool), the real trusted loader (``task_tool_registry``), the real P45 candidate state
(``ask_channel._task_state``), the real P06 evidence capture of an ARCHIVED synthetic command, the real executor
(``execute_tool_result``) and the native tool loop. Only Discord is simulated: a fake live-ACL authorizer and a fake owner
checker. All data is synthetic; no network, no secrets, no real DB.
Fixture modules are written into a temporary package; ``--module`` copies YOUR single file into that package instead of
the fixture of the same name and runs only that tool's checks (production ``meeting_ai/task_tools`` is never written).
Exit code 0 only if every check passes.
"""
import argparse
import asyncio
import base64
import json
import shutil
import sqlite3
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial
from importlib import invalidate_caches
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from sqlite_api import SQLiteStore
from team_storage import task_ops as ops
from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError, canonical, digest, utc
from team_storage.evidence import HistorySnapshot, ProjectSnapshot, ProvenanceTracker
from team_storage.tool_operations import bind_operation, user_scope, validate_scope
from .ask_channel import _task_state
from .check_task_resolution_runtime import CHANNEL, GUILD, LEADER, World
from .evidence import capture_observed_message, observe_result_resources
from .member_context import MemberContext, MemberEntry, MemberPins, member_key
from .task_contract import TOOL_POLICY
from .task_runtime import task_registry
from .task_services import task_capabilities, task_tool_registry
from .tool_context import PrivateAudience, ToolContext
from .tool_contract import Service, ToolResult
from .tool_extensions import ExtensionPolicy, build_catalog
from .tool_loop import run_tool_loop
from .tools import DEFAULT_REGISTRY, execute_tool_result, tool_definitions

BOT, MEMBER, OTHER, THIRD = '99', '31', '32', '33'
NAMES = tuple(TOOL_POLICY)
TRACE = []      # (tool, status, error_code, data) of the latest calls; attached to a FAILED check to show what happened

# ---- fixture module SOURCE TEXT for temporary packages (test-only; never installed in meeting_ai/task_tools)
_TEMPLATE = '''from meeting_ai.task_contract import {args}
from meeting_ai.tool_contract import Tool, ToolModule


async def handle(context, args):
    return await context.invoke_service('{service}', args.model_dump(mode='json'))


TOOL = ToolModule('{name}', Tool('{description}', {args}, handle, effect='{effect}', retry_safe={retry},
                                 requires=(('{service}', 1),), modes={modes}, actor_kinds={{'user'}}))
'''
FIXTURE_TEXT = {
    'update_task': '[fixture] leader edits an existing task: reassign, change deadline, cancel or reopen; leader or owner completes it.',
    'record_task_progress': '[fixture] task owner previews progress to share; only a confirmed preview is recorded.',
    'get_task_progress': '[fixture] leader reads the latest confirmed shared progress of one task.',
    'list_tasks': '[fixture] list formal tasks (my_tasks or leader team_tasks) with status/due_before filters.',
}


def module_source(name):
    arguments, effect, modes, requires = TOOL_POLICY[name]
    mode_set = '{' + ', '.join(repr(m) for m in sorted(modes)) + '}'
    return _TEMPLATE.format(args=arguments.__name__, service=requires[0][0], name=name, description=FIXTURE_TEXT[name],
                            effect=effect, retry=effect == 'write', modes=mode_set)


def write_package(root, package, names, *, extra=None):
    path = Path(root) / package
    path.mkdir(parents=True)
    (path / '__init__.py').write_text('', encoding='utf-8')
    for name in names:
        (path / (name + '.py')).write_text(module_source(name), encoding='utf-8')
    for filename, text in (extra or {}).items():
        (path / filename).write_text(text, encoding='utf-8')
    return path


class Auth:
    """Fake live ACL: allow unless a requested source is in ``deny`` / ``unknown``, or the exact request is in ``deny_exact``.
    ``hook`` runs (once) when the ``hook_at``-th request arrives, to model a race that lands between awaits."""
    def __init__(self):
        self.deny, self.unknown, self.deny_exact, self.calls, self.hook, self.hook_at, self.log = set(), set(), set(), 0, None, 0, []

    async def __call__(self, requested):
        requested = tuple(requested)
        self.calls += 1
        self.log.append(requested)
        if self.hook and self.calls == self.hook_at:
            self.hook()
        if set(requested) & self.deny or tuple(sorted(requested)) in self.deny_exact:
            return SourceAccessResult('deny', 'ACCESS_DENIED_USER')
        if set(requested) & self.unknown:
            return SourceAccessResult('unknown', 'PERMISSION_UNVERIFIED')
        return SourceAccessResult('allow', None, requested)


class Lab:
    """One synthetic team in its own temporary DB, driven only through real store/runtime APIs."""
    def __init__(self, root, modules):
        self.root, self.modules = Path(root), modules
        self.world = World(self.root / 'db')
        self.world.archive = SQLiteStore(self.world.store.path)
        self.store, self.team, self.source = self.world.store, self.world.team, self.world.source
        with self.store.connection(write=True) as c:
            _, self.source_b = self.store.scope(c, GUILD, '701')
            _, self.source_c = self.store.scope(c, GUILD, '702')
        self.owner_decision, self.owner_deny, self.owner_calls = {}, set(), []
        if str(self.root) not in sys.path:
            sys.path.insert(0, str(self.root))

    # ---- loader / contexts
    def package(self, names, *, extra=None):
        name = self.last = 'task_svc_' + uuid.uuid4().hex
        path = write_package(self.root, name, [n for n in names if n not in self.modules], extra=extra)
        for n in names:
            if n in self.modules:
                shutil.copyfile(self.modules[n], path / (n + '.py'))
        invalidate_caches()
        return task_tool_registry(name)

    def post(self, actor, text, channel=CHANNEL):
        """Archive a synthetic guild message authored by ``actor`` and return its id (the event the command arrives as)."""
        mid = self.world.snowflake()
        self.world.archive.save_message(int(mid), int(GUILD), int(channel), int(actor), f'<@{BOT}> {text}', self.store.now())
        return mid

    def scope(self, actor, sources, *, event=None, confirmation=None):
        return user_scope(self.store, guild_id=GUILD, actor_id=actor, event_key=event or 'message:' + self.world.snowflake(),
                          source_ids=tuple(sources), confirmation_event_id=confirmation)

    def context(self, actor, *, sources=None, dm=False, private=None, auth=None, event=None, confirmation=None, mode='direct'):
        sources = (self.source,) if sources is None else tuple(sources)
        scope = self.scope(actor, sources, event=event, confirmation=confirmation)
        trace = ProvenanceTracker(scope.team_id)
        if dm if private is None else private:
            trace.observe_private(actor)

        async def history():
            return []
        return ToolContext(history, execution=scope, provenance=trace, mode=mode, authorize_sources=auth or Auth(),
                           bind_operation=partial(bind_operation, self.store), check_execution=partial(validate_scope, self.store),
                           observe_resources=partial(observe_result_resources, self.store),
                           capture_message=partial(capture_observed_message, self.store),
                           private_audience=PrivateAudience(scope, trace) if dm else None)

    async def owner_check(self, owner, sources):
        self.owner_calls.append((owner, tuple(sorted(sources))))
        hook, self.owner_hook = getattr(self, 'owner_hook', None), None
        if hook is not None:
            hook()                                        # a race that lands exactly while the owner is being checked
        decision = 'deny' if set(sources) & self.owner_deny else self.owner_decision.get(owner, 'allow')
        if decision == 'allow':
            return SourceAccessResult('allow', None, tuple(sources))
        if decision == 'deny':
            return SourceAccessResult('deny', 'ACCESS_DENIED_USER')
        return SourceAccessResult('unknown', 'PERMISSION_UNVERIFIED')

    def bound(self, reg, ctx):
        return task_capabilities(self.store, ctx, enabled=True, package=self.last_package(reg), owner_checker=self.owner_check).context

    def last_package(self, reg):
        return self.packages[id(reg)]

    async def refs(self, ctx):
        state = await _task_state(ctx, ())
        return {i['title']: i['ref'] for i in ((state or {}).get('task_candidates') or {}).get('items', [])}

    async def listed_ref(self, ctx, title):
        """What the model does for a task the 5-task P45 block does not show: list (any page, any status) and take the ref."""
        cursor, actor = None, ctx.execution.actor_id
        for _ in range(20):
            page = await self.call(ctx, 'list_tasks', listing(list_scope='team_tasks' if actor == LEADER else None, limit=20, cursor=cursor))
            for item in page.data.get('items', []):
                if item['title'] == title:
                    return item['ref']
            cursor = page.data.get('next_cursor')
            if cursor is None:
                return None
        return None

    async def call(self, ctx, name, args):
        result = await execute_tool_result(name, json.dumps(args), ctx)
        TRACE.append((name, result.status, result.error_code, json.dumps(result.data, ensure_ascii=False)[:160]))
        return result

    # ---- synthetic data (real low-level APIs)
    def iso(self, days):
        return utc(self.world.clock() + timedelta(days=days))

    def seed(self, title, owner, days, *, sources=None, status=None, collab=()):
        task = self.store.assign_task(self.team, LEADER, title, title, owner, self.iso(days), source_ids=tuple(sources or (self.source,)),
                                      assignment_event_key='seed-' + title, owner_source_access='allow', collaborators=collab)
        if status:
            stamp = ('completed_at' if status == 'completed' else 'cancelled_at') if status in ('completed', 'cancelled') else None
            with self.store.connection(write=True) as c:
                c.execute('UPDATE tasks SET status=?,version=version+1' + (f',{stamp}=?' if stamp else '') + ' WHERE id=?',
                          (status, *((self.store.now(),) if stamp else ()), task['id']))
        return task['id']

    def seed_activity(self, task_id):
        """A queued job, an unsent delivery and an open inquiry for this task (what an edit must invalidate)."""
        row = self.row('SELECT version,owner_user_id FROM tasks WHERE id=?', task_id)
        settings = self.world.rows('SELECT MAX(version) AS v FROM team_settings')[0]['v']
        tag, now = uuid.uuid4().hex[:10], self.store.now()
        with self.store.connection(write=True) as c:
            self.store.insert(c, 'scheduled_jobs', id='job-' + tag, team_id=self.team, kind='reminder', task_id=task_id,
                              settings_version=settings, task_version=row['version'], scheduled_at=self.iso(1), state='queued',
                              dedupe_key='job-' + tag)
            self.store.insert(c, 'inquiries', id='inq-' + tag, team_id=self.team, task_id=task_id, owner_id=row['owner_user_id'],
                              task_version=row['version'], state='awaiting_reply')
            self.store.resource(c, 'art-' + tag, self.team, 'artifact', sources=(self.source,))
            self.store.insert(c, 'artifacts', id='art-' + tag, team_id=self.team, purpose='task_notice', task_id=task_id,
                              content='synthetic', destination_kind='dm', destination_id=row['owner_user_id'], content_digest='d' + tag)
            self.store.insert(c, 'deliveries', id='del-' + tag, team_id=self.team, artifact_id='art-' + tag, job_id='job-' + tag,
                              inquiry_id='inq-' + tag, state='queued', available_at=now, provider_nonce='n' + tag,
                              dedupe_key='del-' + tag, created_at=now, transport_kind='dm')
        return tag

    def seed_progress(self, task_id, owner, text, *, status='in_progress', sources=None):
        self.world.clock.advance(minutes=1)
        version = self.row('SELECT version FROM tasks WHERE id=?', task_id)['version']
        draft = self.store.draft_action(self.team, owner, 'progress_share',
                                        {'status': status, 'shared_text': text, 'blockers': None, 'estimated_completion_at': None},
                                        sources=tuple(sources or (self.source,)), destinations=(('dm', LEADER),), task_id=task_id,
                                        base_version=version)
        return self.store.record_progress(self.team, task_id, owner, self.confirm(draft['id'], owner)['id'])

    def confirm(self, pending_id, actor):
        p = self.row('SELECT payload_digest,version FROM pending_actions WHERE id=?', pending_id)
        return self.store.confirm_action(self.team, pending_id, actor, 'interaction:' + self.world.snowflake(),
                                         p['payload_digest'], p['version'])

    def row(self, sql, *args):
        rows = self.world.rows(sql, *args)
        return rows[0] if rows else None

    def task_sources(self, task_id):
        with self.store.connection() as c:
            return set(self.store.source_ids(c, task_id, self.team))


def upd(action, ref, **kw):
    return {'action': action, 'task_ref': ref, 'new_owner_mention': None, 'due_at': None, **kw}


def prog(ref, text, status='in_progress', blockers=None, eta=None):
    return {'task_ref': ref, 'progress_status': status, 'shared_text': text, 'blockers': blockers, 'estimated_completion_at': eta}


HISTORY = ['in_progress', 'blocked', 'completed', 'cancelled']


def legacy_listing(**kw):
    """The exact 5-key payload an older caller sends (no new keys): the backend DEFAULT (open work) applies to it."""
    return {'list_scope': 'team_tasks', 'status': None, 'due_before': None, 'limit': 5, 'cursor': None, **kw}


def listing(**kw):
    """Fixture of the full-history assertions: EVERY status unless the call names ``status`` (legacy alias) or ``statuses``."""
    extra = {} if 'status' in kw or 'statuses' in kw else {'statuses': list(HISTORY)}
    return {**legacy_listing(), **extra, **kw}


def is_error(result, code):
    return isinstance(result, ToolResult) and result.status == 'error' and result.error_code == code and not result.data


async def one_call(L, reg, actor, name, build, *, ctx_kw=None, title=None, say=None, say_channel=CHANNEL):
    """Fresh request: (optionally archive the actor's command and make it THIS event), bind services, build the P45 state,
    then call with the ref the backend showed for ``title``."""
    kw = dict(ctx_kw or {})
    if say is not None:
        kw['event'] = 'message:' + L.post(actor, say, say_channel)
    ctx = L.bound(reg, L.context(actor, **kw))
    refs = await L.refs(ctx)
    ref = refs.get(title)
    if ref is None and title is not None and 'list_tasks' in reg[1]:
        ref = await L.listed_ref(ctx, title)           # beyond the P45 block (cap 5) or closed: the listing issues the ref
    return await L.call(ctx, name, build(ref or 'zz')), ctx


def _remember(L, reg):
    L.packages = getattr(L, 'packages', {})
    L.packages[id(reg)] = L.last
    return reg


# ---------------------------------------------------------------------------------------------------- loader
async def t_loader(root, modules, check):
    L = Lab(root, modules)
    absent = _remember(L, L.package([]))
    ctx = L.context(LEADER)
    check('absent_modules_are_noop', absent[1] == frozenset() and absent[0] is DEFAULT_REGISTRY
          and task_capabilities(L.store, ctx, enabled=True, package=L.last).context is ctx
          and task_capabilities(L.store, ctx, enabled=True, package=L.last).installed == frozenset())
    default = task_capabilities(L.store, ctx)
    check('capabilities_entry_is_opt_in', default.context is ctx and default.installed == frozenset())
    # The four production modules are merged (Phase 3): the loader installs exactly them (the legacy TOOL04/05 files are not
    # ours), the entry stays opt-in, and what a context is offered depends only on its trusted shape.
    prod = task_tool_registry('meeting_ai.task_tools')
    off = task_capabilities(L.store, ctx)
    check('production_package_installs_the_four_task_tools', prod[1] == frozenset(NAMES) and prod[0] is not DEFAULT_REGISTRY
          and not {'assign_task', 'create_task_proposal'} & prod[1])
    check('production_capabilities_disabled_offers_nothing', off.context is ctx and off.installed == frozenset())
    on_channel = task_capabilities(L.store, ctx, enabled=True)
    on_dm = task_capabilities(L.store, L.context(MEMBER, dm=True), enabled=True)
    on_ptc = task_capabilities(L.store, L.context(LEADER, mode='ptc'), enabled=True)
    async def no_history():
        return []
    no_scope = task_capabilities(L.store, ToolContext(no_history), enabled=True)      # no trusted execution: nothing to bind to
    check('production_capabilities_enabled_per_context_shape',
          on_channel.installed == {'update_task', 'list_tasks'} and on_dm.installed == {'record_task_progress', 'get_task_progress', 'list_tasks'}
          and on_ptc.installed == {'list_tasks'} and no_scope.installed == frozenset())
    for name in NAMES:
        reg = _remember(L, L.package([name]))
        dm = name in ('record_task_progress', 'get_task_progress')
        caps = task_capabilities(L.store, L.context(LEADER, dm=dm, private=False), enabled=True, package=L.last, owner_checker=L.owner_check)
        offered = {d['name'] for d in tool_definitions(caps.context)}
        check('module_alone_loads_' + name, reg[1] == {name} and caps.installed == {name} and name in offered
              and (offered - {name}) <= {'get_current_channel_history'})
    both = _remember(L, L.package(list(NAMES)))
    check('all_four_load_independently', both[1] == set(NAMES))
    # what ``--module PATH`` does: ONE author file replaces only the fixture of the same tool, the others stay fixtures
    author = L.root / 'author_list_tasks.py'
    author.write_text(module_source('list_tasks').replace('[fixture]', '[author file]'), encoding='utf-8')
    swapped = Lab(L.root / 'override', {'list_tasks': author}).package(['list_tasks', 'update_task'])
    check('module_option_replaces_only_that_tool_with_the_authors_file', swapped[1] == {'list_tasks', 'update_task'}
          and swapped[0].tools['list_tasks'].description.startswith('[author file]')
          and swapped[0].tools['update_task'].description.startswith('[fixture]'))
    bad = ('from meeting_ai.task_contract import UpdateTaskArgs\nfrom meeting_ai.tool_contract import Tool, ToolModule\n\n\n'
           "async def handle(context, args):\n    return None\n\n\nTOOL = ToolModule('update_task', Tool('x', UpdateTaskArgs, handle, "
           "effect='write', retry_safe=True, requires=()))\n")
    ptc_only = bad.replace("'update_task'", "'get_task_progress'").replace("UpdateTaskArgs", "GetTaskProgressArgs").replace(
        "effect='write', retry_safe=True, requires=()", "effect='read', requires=(('task_progress_read', 1),), modes={'ptc'}")
    mixed = _remember(L, L.package(['list_tasks'], extra={'update_task.py': bad, 'get_task_progress.py': ptc_only,
                                                          'assign_task.py': 'raise RuntimeError("never imported as a task tool")\n',
                                                          'something_else.py': 'VALUE = 1\n'}))
    caps = task_capabilities(L.store, L.context(LEADER), enabled=True, package=L.last)
    check('invalid_or_foreign_files_skipped_one_by_one', mixed[1] == {'list_tasks'} and caps.installed == {'list_tasks'})
    legacy = L.package(list(NAMES))
    check('legacy_loader_ignores_new_names', task_registry(L.last)[1] == frozenset() and legacy[1] == set(NAMES))
    try:
        ExtensionPolicy(services={'task_list_read': Service(1, 'read', _noop, resource_results=False)})
        claimed = True
    except ValueError:
        claimed = False
    ext = ('from meeting_ai.tool_contract import Tool, ToolArguments, ToolModule, ToolResult\n\n\nasync def handle(context, args):\n'
           "    return ToolResult('completed', {})\n\n\nTOOL = ToolModule('list_tasks', Tool('x', ToolArguments, handle))\n")
    pkg2 = L.package([], extra={'list_tasks.py': ext})
    catalog = build_catalog(ExtensionPolicy(package=L.last), DEFAULT_REGISTRY)
    check('extensions_cannot_claim_task_names_or_services', not claimed and catalog.registry is DEFAULT_REGISTRY
          and not catalog.read_tools and pkg2[1] == frozenset())


async def _noop(*_):
    return ToolResult('completed', {})


# ---------------------------------------------------------------------------------------------------- TOOL10
async def t_list(root, modules, check):
    L = Lab(root, modules)
    reg = _remember(L, L.package(['list_tasks']))
    ids = {}
    for title, owner, days, kw in (('甲', MEMBER, 3, {}), ('乙', OTHER, 3, {'collab': (MEMBER,)}), ('丙', MEMBER, 5, {}),
                                   ('丁', MEMBER, 6, {'sources': (L.source_b,)}), ('戊', THIRD, 2, {'status': 'blocked'}),
                                   ('己', OTHER, 4, {'status': 'blocked'}), ('庚', OTHER, 7, {'status': 'blocked'}),
                                   ('辛', MEMBER, 1, {'sources': (L.source, L.source_b)}),
                                   ('壬', MEMBER, 9, {'sources': (L.source_b,), 'status': 'blocked'})):
        ids[title] = L.seed(title, owner, days, **kw)
    due = {t: L.row('SELECT due_at FROM tasks WHERE id=?', i)['due_at'] for t, i in ids.items()}

    def order(titles):
        return [i for _, i in sorted((due[t], ids[t]) for t in titles)]
    in_scope = ('甲', '乙', '丙', '戊', '己', '庚')            # sources inside this request's scope only
    leader = lambda **k: L.bound(reg, L.context(LEADER, **k))      # noqa: E731
    before = L.world.counts()

    full = await L.call(leader(), 'list_tasks', listing(limit=20))
    got = [i['task_id'] for i in full.data.get('items', [])]
    check('team_tasks_scope_only_stable_order_no_hidden_hint', full.status == 'completed' and got == order(in_scope)
          and 'next_cursor' not in full.data and set(full.data) == {'items'}
          and all(set(i) == {'task_id', 'title', 'status', 'due_at', 'overdue', 'ref'} and i['overdue'] is False
                  and ops.REF.fullmatch(i['ref']) for i in full.data['items']))

    pages, cursor = [], None
    for _ in range(6):
        page = await L.call(leader(), 'list_tasks', listing(limit=2, cursor=cursor))
        pages.append(page)
        cursor = page.data.get('next_cursor')
        if cursor is None:
            break
    seq = [i['task_id'] for p in pages for i in p.data['items']]
    check('keyset_pages_no_duplicate_no_gap_tie_stable', seq == order(in_scope) and len(pages) == 3
          and all('next_cursor' in p.data for p in pages[:-1]) and 'next_cursor' not in pages[-1].data)

    first = (await L.call(leader(), 'list_tasks', listing(status='blocked', limit=2)))
    second = await L.call(leader(), 'list_tasks', listing(status='blocked', limit=2, cursor=first.data.get('next_cursor')))
    check('no_cursor_when_only_hidden_rows_remain', 'next_cursor' in first.data and 'next_cursor' not in second.data
          and [i['task_id'] for i in second.data['items']] == [ids['庚']])

    boundary = await L.call(leader(), 'list_tasks', listing(status='blocked', due_before=due['己'], limit=10))
    empty = await L.call(leader(), 'list_tasks', listing(due_before=L.iso(-1), limit=10))
    check('due_before_strict_and_empty_result_is_plain', [i['task_id'] for i in boundary.data['items']] == [ids['戊']]
          and empty.status == 'completed' and empty.data == {'items': []})

    token = pages[0].data['next_cursor']
    member = lambda **k: L.bound(reg, L.context(MEMBER, **k))       # noqa: E731
    bind = ops.cursor_bind(leader().execution, ops.ListQuery('team_tasks', tuple(sorted(HISTORY))))
    key = [due['戊'], ids['戊']]
    forged = base64.urlsafe_b64encode(canonical({'k': key, 'm': digest({'bind': bind, 'key': key})}).encode()).decode().rstrip('=')
    tampered = token[:-4] + ('AAAA' if token[-4:] != 'AAAA' else 'BBBB')
    refused = [await L.call(member(), 'list_tasks', listing(list_scope='my_tasks', cursor=token)),
               await L.call(leader(), 'list_tasks', listing(status='blocked', cursor=token)),
               await L.call(leader(), 'list_tasks', listing(cursor=tampered)),
               await L.call(leader(), 'list_tasks', listing(cursor=forged)),
               await L.call(leader(), 'list_tasks', listing(cursor='not-a-cursor'))]
    check('cursor_is_keyed_and_bound_to_actor_scope_filter_and_leaks_nothing', all(is_error(r, 'INVALID_ARGUMENT') for r in refused))

    # Strict canonical encoding: EXACTLY one string is accepted per cursor. Every other single-character variant of the last
    # position (all 64 alphabet characters, so no case is left to chance), any other position, padding, junk suffixes,
    # whitespace and truncation must be refused -- and the original must still work.
    alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'
    variants = {token[:-1] + c for c in alphabet if c != token[-1]}
    variants |= {token[:i] + (alphabet[0] if token[i] != alphabet[0] else alphabet[1]) + token[i + 1:] for i in (0, len(token) // 2)}
    variants |= {token + '!!!!', token + '=', token + '==', token + '\n', ' ' + token, token[:-1], token[:-2], token + 'A', ''}
    variants.discard(token)
    verdicts = [await L.call(leader(), 'list_tasks', listing(limit=2, cursor=v)) for v in sorted(variants)]
    accepted = [v for v, r in zip(sorted(variants), verdicts) if r.status == 'completed']
    original = await L.call(leader(), 'list_tasks', listing(limit=2, cursor=token))
    check('cursor_strict_canonical_encoding_accepts_exactly_one_string', not accepted and len(variants) >= 70
          and original.status == 'completed' and all(is_error(r, 'INVALID_ARGUMENT') for r in verdicts))

    mine = await L.call(member(), 'list_tasks', listing(list_scope='my_tasks', limit=10))
    default_scope = await L.call(member(), 'list_tasks', listing(list_scope=None, limit=10))
    leader_default = await L.call(leader(), 'list_tasks', listing(list_scope=None, limit=10))
    other = await L.call(member(), 'list_tasks', listing(list_scope='team_tasks'))
    check('my_tasks_is_default_owner_or_collaborator_in_scope_only', [i['task_id'] for i in mine.data['items']] == order(('甲', '乙', '丙'))
          and default_scope.data == mine.data and leader_default.data == {'items': []} and is_error(other, 'ROLE_REQUIRED'))

    auth = Auth()
    ctx = leader(auth=auth)
    await L.call(ctx, 'list_tasks', listing(limit=2))
    auth.deny = {L.source}
    revoked = await L.call(ctx, 'list_tasks', listing(limit=2))
    auth.deny, auth.unknown = set(), {L.source}
    unverified = await L.call(ctx, 'list_tasks', listing(limit=2))
    check('revoked_or_unverified_source_returns_no_rows', is_error(revoked, 'ACCESS_DENIED_USER')
          and is_error(unverified, 'PERMISSION_UNVERIFIED'))
    bad_args = [await L.call(leader(), 'list_tasks', listing(limit=0)), await L.call(leader(), 'list_tasks', {**listing(), 'actor': '30'}),
                await L.call(leader(), 'list_tasks', listing(due_before='tomorrow'))]
    check('schema_and_reserved_names_refused', all(is_error(r, 'INVALID_ARGUMENT') for r in bad_args))
    # EVERY call above is a read (pages, filters, cursors, refusals, revocations): the row count of every table must be the
    # same as after the setup (counts, not a byte-level comparison of the contents). The injected role/assignee races below are deliberate WRITES and come strictly after.
    check('read_only_no_side_effects', L.world.counts() == before)

    # races that land BETWEEN the awaits: an assignee change and a role change (their own writes are not read side effects)
    auth = Auth()
    auth.hook_at = 2
    version = L.row('SELECT version FROM tasks WHERE id=?', ids['甲'])['version']
    auth.hook = lambda: L.store.update_task(L.team, ids['甲'], LEADER, version, {'owner_user_id': THIRD}, event_key='race-assignee',
                                            reason='reassigned during the list')
    raced = await L.call(member(auth=auth), 'list_tasks', listing(list_scope='my_tasks', limit=10))
    check('assignee_change_during_listing_is_not_returned', [i['task_id'] for i in raced.data['items']] == order(('乙', '丙')))
    auth = Auth()
    auth.hook_at = 2
    auth.hook = lambda: L.store.configure_team(GUILD, OTHER)
    role = await L.call(leader(auth=auth), 'list_tasks', listing(limit=10))
    L.store.configure_team(GUILD, LEADER)
    check('role_change_during_listing_refuses_all_rows', is_error(role, 'ROLE_REQUIRED'))

    # The EXTRA row (the one that would justify next_cursor) is revalidated too: when it stops qualifying between the scan and
    # the final snapshot, no cursor may point past it. blocked tasks by due: 戊, 己, 庚 -> limit 2 sees 庚 as the extra row.
    # The executor's own pre-check takes live-grant call 1 BEFORE any scan; call 2 is the service's grant for the scanned rows,
    # i.e. strictly AFTER the scan. The probe records how many scans had run when the race landed, so this cannot silently
    # degrade into a race that happens before the scan.
    auth = Auth()
    auth.hook_at = 2
    extra_version = L.row('SELECT version FROM tasks WHERE id=?', ids['庚'])['version']
    landed = []
    with Scans() as scans:
        auth.hook = lambda: (landed.append(scans.n), L.store.update_task(
            L.team, ids['庚'], LEADER, extra_version, {'status': 'cancelled'}, event_key='race-extra', reason='left the filter'))
        shifted = await L.call(leader(auth=auth), 'list_tasks', listing(status='blocked', limit=2))
    check('extra_row_revalidated_no_cursor_to_a_row_that_left_the_filter',
          landed == [1] and scans.n == 2 and shifted.status == 'completed'
          and [i['task_id'] for i in shifted.data['items']] == order(('戊', '己')) and 'next_cursor' not in shifted.data
          and L.row('SELECT status FROM tasks WHERE id=?', ids['庚'])['status'] == 'cancelled')

    await t_list_moved_row(Path(root) / 'moved', modules, check)
    await t_list_filters(Path(root) / 'filters', modules, check)

    ptc = L.bound(reg, L.context(LEADER, mode='ptc'))
    direct_only = L.bound(_remember(L, L.package(['get_task_progress'])), L.context(LEADER, mode='ptc', dm=True))
    check('ptc_offered_only_where_declared', 'list_tasks' in {d['name'] for d in tool_definitions(ptc)}
          and 'get_task_progress' not in {d['name'] for d in tool_definitions(direct_only)})

    exchanges = []

    async def model(**kwargs):
        exchanges.append(kwargs)
        if len(exchanges) == 1:
            payload = {'type': 'function_call', 'name': 'list_tasks', 'arguments': json.dumps(listing(limit=3)), 'call_id': 'c1'}
            return SimpleNamespace(status='completed', output=[SimpleNamespace(**payload, model_dump=lambda **_: payload)])
        return SimpleNamespace(status='completed', output=[], output_text='done')
    outcome = await run_tool_loop(SimpleNamespace(responses=SimpleNamespace(create=model)), {'model': 'synthetic', 'store': False},
                                  L.bound(reg, L.context(LEADER)), 'list tasks')
    wire = json.loads(exchanges[1]['input'][-1]['output'])
    check('native_loop_runs_installed_module', outcome.used_tools == ('list_tasks',) and outcome.read_only
          and len(wire['data']['items']) == 3 and 'next_cursor' in wire['data'])


class Scans:
    """Counts the listing's database scans (``ops.list_candidates`` calls) while active."""
    def __enter__(self):
        self.n, self.orig = 0, ops.list_candidates

        def counted(*args, **kwargs):
            self.n += 1
            return self.orig(*args, **kwargs)
        ops.list_candidates = counted
        return self

    def __exit__(self, *_):
        ops.list_candidates = self.orig


async def t_list_moved_row(root, modules, check):
    """A row that MOVES (due date changed) between the scan and the final snapshot invalidates the scan: the page is rebuilt
    from the original cursor with fresh grants, so no task appears twice or out of order across pages."""
    L = Lab(root, modules)
    reg = _remember(L, L.package(['list_tasks']))
    ids = {t: L.seed(t, MEMBER, d) for t, d in (('A', 1), ('B', 2), ('C', 3))}
    leader = lambda **k: L.bound(reg, L.context(LEADER, **k))      # noqa: E731
    auth, landed = Auth(), []
    auth.hook_at = 2                                          # call 1 = executor pre-check (before the scan), call 2 = after it
    version = L.row('SELECT version FROM tasks WHERE id=?', ids['A'])['version']
    with Scans() as scans:
        auth.hook = lambda: (landed.append(scans.n), L.store.update_task(
            L.team, ids['A'], LEADER, version, {'due_at': L.iso(9)}, event_key='race-move', reason='moved during the list'))
        first = await L.call(leader(auth=auth), 'list_tasks', listing(limit=2))
    got = [i['task_id'] for i in first.data.get('items', [])]
    second = await L.call(leader(), 'list_tasks', listing(limit=2, cursor=first.data.get('next_cursor')))
    seq = got + [i['task_id'] for i in second.data.get('items', [])]
    check('row_moved_after_the_scan_rebuilds_the_page_with_no_duplicate_or_disorder',
          landed == [1] and scans.n == 2 and auth.calls >= 3 and got == [ids['B'], ids['C']] and 'next_cursor' in first.data
          and seq == [ids['B'], ids['C'], ids['A']] and len(set(seq)) == 3 and 'next_cursor' not in second.data)
    # a race that never settles fails closed instead of returning a page built from stale rows
    moves = iter(range(1, 50))

    class Moving(Auth):
        async def __call__(self, requested):
            if self.calls >= 1:                               # every grant after the executor pre-check moves B again
                n = next(moves)
                L.store.update_task(L.team, ids['B'], LEADER, L.row('SELECT version FROM tasks WHERE id=?', ids['B'])['version'],
                                   {'due_at': L.iso(20 + n)}, event_key=f'race-{n}', reason='moving again')
            return await super().__call__(requested)
    moving = Moving()
    result = await L.call(leader(auth=moving), 'list_tasks', listing(limit=2))
    check('listing_that_keeps_moving_fails_closed', is_error(result, 'VERSION_CONFLICT'))


# ---------------------------------------------------------------------------------------------------- TOOL06
async def captured(L, actor, text, *, sources=None, channel=CHANNEL):
    """A request whose archived command is captured through the REAL trusted reader: -> (ctx, scope, snapshot, evidence)."""
    mid = L.post(actor, text, channel)
    ctx = L.context(actor, sources=sources, event='message:' + mid)
    source = await asyncio_to_thread(ops.event_source, L.store, ctx.execution)
    ref = await ctx.capture_evidence(source, mid, expected_author_id=actor)
    return ctx, ctx.execution, ctx.provenance.snapshot(), ref


async def asyncio_to_thread(fn, *args):
    return await asyncio.to_thread(fn, *args)


async def t_update(root, modules, check):
    L = Lab(root, modules)
    # update_task is under test; list_tasks (fixture) is the trusted source of refs for tasks the 5-task P45 block cannot show.
    reg = _remember(L, L.package(['update_task', 'list_tasks']))
    ids = {t: L.seed(t, o, d) for t, o, d in (('甲', MEMBER, 3), ('乙', OTHER, 3), ('丙', MEMBER, 5), ('丁', MEMBER, 4), ('戊', OTHER, 6),
                                             ('己', MEMBER, 4), ('庚', OTHER, 8))}
    tag = L.seed_activity(ids['甲'])
    draft = L.store.draft_action(L.team, MEMBER, 'progress_share', {'status': 'in_progress', 'shared_text': 'x', 'blockers': None,
                                 'estimated_completion_at': None}, sources=(L.source,), destinations=(('dm', LEADER),),
                                 task_id=ids['甲'], base_version=L.row('SELECT version FROM tasks WHERE id=?', ids['甲'])['version'])
    sources_before = L.task_sources(ids['甲'])
    tasks_before = L.row('SELECT count(*) AS n FROM tasks')['n']
    v0 = L.row('SELECT version,due_at FROM tasks WHERE id=?', ids['甲'])
    new_due = L.iso(10)

    # the reported probe: no archived command / captured evidence => nothing may change
    ghost, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('change_deadline', r, due_at=new_due), title='甲',
                              ctx_kw={'event': 'message:' + L.world.snowflake()})
    foreign = L.post(OTHER, '甲 期限改到 ' + new_due)
    notmine, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('change_deadline', r, due_at=new_due), title='甲',
                                ctx_kw={'event': 'message:' + foreign})
    check('update_without_archived_own_command_changes_nothing', is_error(ghost, 'INVALID_EVIDENCE') and is_error(notmine, 'INVALID_EVIDENCE')
          and L.row('SELECT version,due_at FROM tasks WHERE id=?', ids['甲']) == v0)

    ok, ctx1 = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('change_deadline', r, due_at=new_due), title='甲',
                              say='甲 期限改到 ' + new_due)
    event1 = ctx1.execution.event_key
    after = L.row('SELECT version,due_at FROM tasks WHERE id=?', ids['甲'])
    change = L.row('SELECT id,old_version,new_version,reason,actor_id FROM task_changes WHERE task_id=? AND new_version=?', ids['甲'], after['version'])
    cited = L.row('SELECT count(*) AS n FROM resource_evidence WHERE resource_id=?', change['id'])['n'] if change else 0
    check('change_deadline_updates_existing_task_with_change_record_and_cited_evidence', ok.status == 'completed'
          and after['version'] == v0['version'] + 1 and after['due_at'] == utc(new_due) and cited == 1
          and {k: change[k] for k in ('old_version', 'new_version', 'reason', 'actor_id')} == {
              'old_version': v0['version'], 'new_version': after['version'], 'reason': 'tool_update:change_deadline', 'actor_id': LEADER}
          and L.row('SELECT count(*) AS n FROM tasks')['n'] == tasks_before)
    check('stale_jobs_deliveries_inquiries_and_drafts_invalidated_in_same_update',
          L.row('SELECT state FROM scheduled_jobs WHERE id=?', 'job-' + tag)['state'] == 'stale'
          and L.row('SELECT processing_state,hold_reason FROM deliveries WHERE id=?', 'del-' + tag) == {'processing_state': 'stopped', 'hold_reason': 'stale'}
          and L.row('SELECT state FROM inquiries WHERE id=?', 'inq-' + tag)['state'] == 'closed'
          and L.row('SELECT state FROM pending_actions WHERE id=?', draft['id'])['state'] == 'superseded'
          and L.row("SELECT count(*) AS n FROM scheduled_jobs WHERE state='queued'")['n'] == 0)
    check('sources_only_grow_monotonic_union', sources_before <= L.task_sources(ids['甲']))

    # the reported probe: the SAME event and payload in a FRESH request (ref now resolves to the updated version)
    counts = (L.row('SELECT count(*) AS n FROM task_changes')['n'], L.row('SELECT count(*) AS n FROM operation_requests')['n'])
    again, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('change_deadline', r, due_at=new_due), title='甲',
                              ctx_kw={'event': event1})
    check('fresh_request_replay_returns_prior_result_without_a_second_write', again.status == 'completed'
          and again.data['version'] == after['version'] and L.row('SELECT version FROM tasks WHERE id=?', ids['甲'])['version'] == after['version']
          and counts == (L.row('SELECT count(*) AS n FROM task_changes')['n'], L.row('SELECT count(*) AS n FROM operation_requests')['n']))
    other_ref, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('change_deadline', r, due_at=new_due), title='乙',
                                  ctx_kw={'event': event1})
    other_payload, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('change_deadline', r, due_at=L.iso(11)), title='甲',
                                      ctx_kw={'event': event1})
    check('replay_never_crosses_task_or_payload', is_error(other_ref, 'VERSION_CONFLICT') and is_error(other_payload, 'VERSION_CONFLICT')
          and L.row('SELECT version FROM tasks WHERE id=?', ids['乙'])['version'] == 1)

    # a ref shown for the OLD version is not a ref of the changed task any more
    stale_ctx = L.bound(reg, L.context(LEADER))
    stale_ref = (await L.refs(stale_ctx)).get('甲') or await L.listed_ref(stale_ctx, '甲')
    old_ref = ops.task_ref(L.store, ctx1.execution, ids['甲'], v0['version'])
    old_call, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('cancel', old_ref), title='甲', say='甲 取消')
    check('old_version_ref_cannot_apply_to_the_changed_task', old_ref != stale_ref and old_call.status == 'needs_clarification'
          and L.row('SELECT status FROM tasks WHERE id=?', ids['甲'])['status'] == 'in_progress')

    past, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('change_deadline', r, due_at=L.iso(-1)), title='乙', say='乙 期限改過去')
    naive, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('change_deadline', r, due_at='2030-01-01T10:00:00'), title='乙', say='乙 期限')
    far, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('change_deadline', r, due_at=L.iso(3000)), title='乙', say='乙 期限很遠')
    check('deadline_must_be_aware_and_future_with_no_arbitrary_cap', is_error(past, 'INVALID_ARGUMENT') and is_error(naive, 'INVALID_ARGUMENT')
          and far.status == 'completed' and L.row('SELECT due_at FROM tasks WHERE id=?', ids['乙'])['due_at'] == utc(L.iso(3000)))

    unknown, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('cancel', r), title='不存在', say='取消不存在的')
    member_try, _ = await one_call(L, reg, MEMBER, 'update_task', lambda r: upd('cancel', r), title='丙', say='丙 取消')
    check('unknown_ref_clarifies_and_non_leader_refused', unknown.status == 'needs_clarification'
          and is_error(member_try, 'ROLE_REQUIRED') and L.row('SELECT status FROM tasks WHERE id=?', ids['丙'])['status'] == 'in_progress')

    # reassign: the owner must come from the captured command; the lineage grows only by the command's source
    L.owner_decision = {THIRD: 'allow'}
    invented, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('reassign', r, new_owner_mention='<@33>'), title='戊',
                                 say='戊 改由 <@32> 負責')
    check('new_owner_must_be_mentioned_in_the_captured_command', is_error(invented, 'INVALID_EVIDENCE')
          and L.row('SELECT owner_user_id FROM tasks WHERE id=?', ids['戊'])['owner_user_id'] == OTHER)
    auth = Auth()
    moved, ctx2 = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('reassign', r, new_owner_mention='<@33>'), title='戊',
                                 say='戊 改由 <@33> 負責', say_channel='701',
                                 ctx_kw={'sources': (L.source, L.source_b, L.source_c), 'auth': auth})
    row = L.row('SELECT owner_user_id,activation_state FROM tasks WHERE id=?', ids['戊'])
    union = tuple(sorted((L.source, L.source_b)))
    check('reassign_checks_new_owner_and_requester_on_the_full_union_and_extends_only_by_the_command_source',
          moved.status == 'completed' and row == {'owner_user_id': THIRD, 'activation_state': 'active'}
          and L.owner_calls[-1] == (THIRD, union) and union in auth.log
          and L.task_sources(ids['戊']) == {L.source, L.source_b} and L.source_c not in L.task_sources(ids['戊']))
    event2 = ctx2.execution.event_key
    deny = Auth()
    deny.deny_exact = {union}
    replay_denied, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('reassign', r, new_owner_mention='<@33>'), title='戊',
                                      ctx_kw={'event': event2, 'sources': (L.source, L.source_b, L.source_c), 'auth': deny})
    replay_ok, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('reassign', r, new_owner_mention='<@33>'), title='戊',
                                  ctx_kw={'event': event2, 'sources': (L.source, L.source_b, L.source_c)})
    check('replay_re_proves_the_extended_lineage_before_returning', is_error(replay_denied, 'ACCESS_DENIED_USER')
          and replay_ok.status == 'completed' and replay_ok.data['version'] == moved.data['version'])
    L.owner_deny = {L.source_b}
    paused, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('reassign', r, new_owner_mention='<@32>'), title='己',
                               say='己 改由 <@32> 負責', say_channel='701', ctx_kw={'sources': (L.source, L.source_b, L.source_c)})
    L.owner_deny = set()
    row = L.row('SELECT owner_user_id,activation_state,activation_reason FROM tasks WHERE id=?', ids['己'])
    check('owner_denied_on_the_command_source_pauses_the_task', paused.status == 'completed' and row == {
        'owner_user_id': OTHER, 'activation_state': 'awaiting_leader_decision', 'activation_reason': 'ACCESS_DENIED_USER'})
    outsider, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('reassign', r, new_owner_mention='<@98>'), title='丁',
                                 say='丁 改由 <@98> 負責')
    same, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('reassign', r, new_owner_mention='<@31>'), title='丁', say='丁 仍由 <@31>')
    shaped, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('reassign', r, new_owner_mention='33'), title='丁', say='丁 改由 33')
    mixed, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('reassign', r, new_owner_mention='<@33>', due_at=L.iso(9)), title='丁',
                              say='丁 改由 <@33> 期限')
    check('reassign_needs_member_distinct_owner_and_clean_shape', all(is_error(r, 'INVALID_ARGUMENT') for r in (outsider, same, shaped, mixed)))

    # evidence is checked again INSIDE the write transaction
    ctx3, scope3, snap3, ref3 = await captured(L, LEADER, '丁 取消')
    mid3 = ref3.message_id
    L.world.archive.update_message(int(mid3), int(GUILD), '丁 改成別的內容', L.store.now())
    try:
        ops.update_task_checked(L.store, scope3, task_id=ids['丁'], expected_version=1, action='cancel', evidence_id=ref3.id,
                                provenance=snap3, allowed_source_ids={L.source})
        edited = False
    except StorageError as exc:
        edited = exc.error_code == 'INVALID_EVIDENCE'
    ctx4, scope4, snap4, ref4 = await captured(L, LEADER, '丁 取消')
    L.world.bump_history()
    try:
        ops.update_task_checked(L.store, scope4, task_id=ids['丁'], expected_version=1, action='cancel', evidence_id=ref4.id,
                                provenance=snap4, allowed_source_ids={L.source})
        moved_history = False
    except StorageError as exc:
        moved_history = exc.error_code == 'HISTORY_CHANGED'
    check('edited_command_or_changed_history_blocks_the_write', edited and moved_history
          and L.row('SELECT status FROM tasks WHERE id=?', ids['丁'])['status'] == 'in_progress')

    gone, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('cancel', r), title='丙', say='丙 取消')
    again2, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('cancel', r), title='丙', say='丙 再取消')
    closed = L.row('SELECT status,cancelled_at FROM tasks WHERE id=?', ids['丙'])
    no_due, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('reopen', r), title='丙', say='丙 重開')
    past_due, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('reopen', r, due_at=L.iso(-2)),
                                 title='丙', say='丙 重開3')
    # an OPEN task cannot be reopened
    open_try, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('reopen', r, due_at=L.iso(8)), title='丁',
                                 say='丁 重開')
    reopened, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('reopen', r, due_at=L.iso(8)),
                                 title='丙', say='丙 重開4')
    now_open = L.row('SELECT status,cancelled_at,due_at FROM tasks WHERE id=?', ids['丙'])
    check('reopen_needs_an_explicit_future_deadline_and_always_returns_in_progress', gone.status == 'completed' and closed['status'] == 'cancelled'
          and closed['cancelled_at'] and is_error(again2, 'INVALID_ARGUMENT')
          and all(is_error(r, 'INVALID_ARGUMENT') for r in (no_due, past_due, open_try))
          and reopened.data['status'] == 'in_progress'
          and reopened.status == 'completed' and now_open['status'] == 'in_progress' and now_open['cancelled_at'] is None
          and now_open['due_at'] == utc(L.iso(8)))

    # ANY authorized existing task is reachable (closed, or beyond the 5-task P45 block) through a ref the listing issued; a
    # forged, foreign-actor or out-of-scope ref reaches nothing. Redeeming a ref re-authorizes exactly like a P45 pin.
    ids['壬'] = L.seed('壬', OTHER, 9)                 # six A-only tasks against a five-task block: one cannot be shown
    small_block = mock.patch.object(ops, 'CANDIDATE_LIMIT', 5)   # P52 raised the real block to 25; this check needs a block smaller than the data
    small_block.start()
    capctx = L.bound(reg, L.context(LEADER))
    shown = await L.refs(capctx)
    total = L.row('SELECT count(*) AS n FROM tasks')['n']
    hidden_title = next(t for t in ('甲', '乙', '丙', '丁', '庚', '壬') if t not in shown)
    good = await L.listed_ref(capctx, hidden_title)
    b_only = L.seed('辛', MEMBER, 5, sources=(L.source_b,))
    b_ref = await L.listed_ref(L.bound(reg, L.context(LEADER, sources=(L.source_b,))), '辛')
    member_ref = await L.listed_ref(L.bound(reg, L.context(MEMBER)), '甲')
    def flip(text, at):
        """Always change exactly one hex character (never a no-op, whatever the random key made the ref)."""
        at %= len(text)
        return text[:at] + ('0' if text[at] != '0' else '1') + text[at + 1:]
    mutated = [flip(good, at) for at in (-1, 1, 6, 11)] if good else []        # last, first-hex, middle, second-to-last positions
    check('ref_mutations_always_differ_from_the_original', len(set(mutated)) == 4 and good not in mutated)
    probes = [await one_call(L, reg, LEADER, 'update_task', lambda r, ref=ref: upd('cancel', ref), say='取消')
              for ref in (*mutated, member_ref, b_ref, 't' + '0' * 12, 'zz')]
    before_due = L.row('SELECT due_at FROM tasks WHERE id=?', ids[hidden_title])['due_at']
    reached, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('change_deadline', r, due_at=L.iso(20)), title=hidden_title,
                                say=hidden_title + ' 期限改期')
    small_block.stop()
    check('any_authorized_task_is_reachable_by_a_listed_ref_and_nothing_else', len(shown) == 5 < total and hidden_title not in shown
          and good is not None and b_ref is not None and member_ref is not None and reached.status == 'completed'
          and L.row('SELECT due_at FROM tasks WHERE id=?', ids[hidden_title])['due_at'] == utc(L.iso(20)) != before_due
          and all(p[0].status == 'needs_clarification' for p in probes)
          and L.row('SELECT status FROM tasks WHERE id=?', b_only)['status'] == 'in_progress'
          and L.row("SELECT count(*) AS n FROM tasks WHERE status='cancelled'")['n'] == 0)

    ctx = L.bound(reg, L.context(LEADER, event='message:' + L.post(LEADER, '丁 取消')))
    refs = await L.refs(ctx)
    pick = next(t for t in ('丁', '己', '甲', '乙', '庚') if t in refs)        # a task the P45 block really shows
    L.store.update_task(L.team, ids[pick], LEADER, L.row('SELECT version FROM tasks WHERE id=?', ids[pick])['version'],
                        {'description': 'changed elsewhere'}, event_key='elsewhere-1', reason='other writer')
    stale = await L.call(ctx, 'update_task', upd('cancel', refs[pick]))
    check('stale_pin_in_the_same_request_is_version_conflict_not_a_guess', is_error(stale, 'VERSION_CONFLICT')
          and L.row('SELECT status FROM tasks WHERE id=?', ids[pick])['status'] == 'in_progress')

    auth = Auth()
    ctx = L.bound(reg, L.context(LEADER, auth=auth, event='message:' + L.post(LEADER, pick + ' 取消')))
    refs = await L.refs(ctx)
    pick = next(t for t in ('丁', '己', '甲', '乙', '庚') if t in refs)
    auth.deny = {L.source}
    revoked = await L.call(ctx, 'update_task', upd('cancel', refs[pick]))
    auth.deny, auth.unknown = set(), {L.source}
    unverified = await L.call(ctx, 'update_task', upd('cancel', refs[pick]))
    check('revoked_or_unverified_source_blocks_write', is_error(revoked, 'ACCESS_DENIED_USER') and is_error(unverified, 'PERMISSION_UNVERIFIED')
          and L.row('SELECT status FROM tasks WHERE id=?', ids[pick])['status'] == 'in_progress')

    private, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('cancel', r), title='丁', say='丁 取消',
                                ctx_kw={'dm': True, 'private': True})      # not offered at all in a DM: the ref is irrelevant
    reserved = await L.call(L.bound(reg, L.context(LEADER)), 'update_task', {**upd('cancel', 'k1'), 'actor': '30'})
    check('dm_context_and_reserved_names_refused', is_error(private, 'TOOL_NOT_AVAILABLE') and is_error(reserved, 'INVALID_ARGUMENT'))

    # storage level: concurrent replay of ONE captured event, rollback and unchanged low-level behaviour
    ctx5, scope5, snap5, ref5 = await captured(L, LEADER, '丁 期限改到 ' + L.iso(12))
    version = L.row('SELECT version FROM tasks WHERE id=?', ids['丁'])['version']
    work = partial(ops.update_task_checked, L.store, scope5, task_id=ids['丁'], expected_version=version, action='change_deadline',
                   due_at=L.iso(12), evidence_id=ref5.id, provenance=snap5, allowed_source_ids={L.source})
    with ThreadPoolExecutor(2) as pool:
        results = [f.result() for f in [pool.submit(work), pool.submit(work)]]
    check('concurrent_replay_applies_once', sorted(r['replayed'] for r in results) == [False, True]
          and L.row('SELECT version FROM tasks WHERE id=?', ids['丁'])['version'] == version + 1
          and L.row("SELECT count(*) AS n FROM task_changes WHERE command_event_key=?", 'tool-update:' + scope5.event_key)['n'] == 1)
    ctx6, scope6, snap6, ref6 = await captured(L, LEADER, '丁 取消')
    try:
        ops.update_task_checked(L.store, scope6, task_id=ids['丁'], expected_version=version, action='cancel', evidence_id=ref6.id,
                                provenance=snap6, allowed_source_ids={L.source})
        stale_write = False
    except StorageError as exc:
        stale_write = exc.error_code == 'VERSION_CONFLICT'
    check('write_enforces_expected_version', stale_write)

    def boom(*_a, **_k):
        raise RuntimeError('injected failure after the task row changed')
    ctx7, scope7, snap7, ref7 = await captured(L, LEADER, '丁 取消')
    cur = L.row('SELECT version FROM tasks WHERE id=?', ids['丁'])['version']
    snapshot_before = (L.row('SELECT version,due_at,status FROM tasks WHERE id=?', ids['丁']),
                       L.row("SELECT count(*) AS n FROM operation_requests")['n'], L.row('SELECT count(*) AS n FROM task_changes')['n'])
    L.store._change = boom
    try:
        ops.update_task_checked(L.store, scope7, task_id=ids['丁'], expected_version=cur, action='cancel', evidence_id=ref7.id,
                                provenance=snap7, allowed_source_ids={L.source})
        raised = False
    except RuntimeError:
        raised = True
    finally:
        del L.store._change
    snapshot_after = (L.row('SELECT version,due_at,status FROM tasks WHERE id=?', ids['丁']),
                      L.row("SELECT count(*) AS n FROM operation_requests")['n'], L.row('SELECT count(*) AS n FROM task_changes')['n'])
    check('failure_rolls_back_whole_update', raised and snapshot_before == snapshot_after)

    legacy_version = L.row('SELECT version FROM tasks WHERE id=?', ids['乙'])['version']
    legacy = L.store.update_task(L.team, ids['乙'], LEADER, legacy_version, {'owner_user_id': OTHER}, event_key='legacy-1', reason='legacy')
    check('low_level_update_task_unchanged', legacy['activation_state'] == 'awaiting_leader_decision'
          and legacy['activation_reason'] == 'PERMISSION_UNVERIFIED')

    # RFC 3339 only: other ISO 8601 shapes datetime.fromisoformat happens to accept must not reach the task
    when = L.world.clock() + timedelta(days=10)
    year, week, weekday = when.isocalendar()
    base = L.iso(10)                                          # canonical 'YYYY-MM-DDTHH:MM:SS.mmmZ'
    malformed = [base.replace('T', ' '), base.replace('T', '_'), base[:-1] + '+0000', base[:-1], base[:10].replace('-', '') + base[10:],
                 f'{year}-W{week:02d}-{weekday}T10:00:00Z', f'{year}-W{week:02d}-{weekday}', base[:10], base[:16] + 'Z',
                 base.replace('2', '２', 1), base + '\n', ' ' + base, base + ' ', base.replace('Z', 'UTC'), '']
    # offsets: hour 00..23 and minute 00..59 for BOTH signs (datetime.fromisoformat turns +08:75 into +09:15), and the clock
    # fields themselves; sub-millisecond precision is refused (the database stores milliseconds); out-of-range UTC results too
    for sign in '+-':
        malformed += [base[:-1] + f'{sign}08:75', base[:-1] + f'{sign}08:60', base[:-1] + f'{sign}24:00', base[:-1] + f'{sign}8:00',
                      base[:-1] + f'{sign}08:5', base[:-1] + f'{sign}08']
    malformed += [base[:-1] + '5Z', base[:-1] + '000001Z', base[:11] + '24:00:00.000Z',
                  base[:14] + '60:00.000Z', base[:17] + '60.000Z',
                  '0001-01-01T00:00:00.000+23:59', '9999-12-31T23:59:59.999-23:59']
    before_due = L.row('SELECT due_at,version FROM tasks WHERE id=?', ids['庚'])
    refused = [(await one_call(L, reg, LEADER, 'update_task', lambda r, v=v: upd('change_deadline', r, due_at=v), title='庚',
                               say='庚 期限 ' + str(n)))[0] for n, v in enumerate(malformed)]
    plus8 = f'{when:%Y-%m-%d}T18:30:00+08:00'
    accepted, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('change_deadline', r, due_at=plus8), title='庚', say='庚 期限 ok')
    check('only_rfc3339_deadlines_are_accepted', all(is_error(r, 'INVALID_ARGUMENT') for r in refused)
          and len(set(malformed)) == len(malformed) and accepted.status == 'completed'
          and L.row('SELECT due_at FROM tasks WHERE id=?', ids['庚'])['due_at'] == f'{when:%Y-%m-%d}T10:30:00.000Z'
          and before_due['due_at'] != f'{when:%Y-%m-%d}T10:30:00.000Z')
    listed = [await L.call(L.bound(reg, L.context(LEADER)), 'list_tasks', listing(due_before=v)) for v in malformed if v]
    check('list_due_before_accepts_only_rfc3339', all(is_error(r, 'INVALID_ARGUMENT') for r in listed))
    day = f'{when:%Y-%m-%d}'
    valid = [f'{day}T10:00:00Z', f'{day}T10:00:00.5-23:59', f'{day}T10:00:00.12+23:59', f'{day}T10:00:00.123+00:00',
             f'{day}t10:00:00z', f'{day}T10:00:00-00:00']
    fine = [await L.call(L.bound(reg, L.context(LEADER)), 'list_tasks', listing(due_before=v)) for v in valid]
    check('valid_offsets_of_both_signs_and_millisecond_fractions_are_accepted', all(r.status == 'completed' for r in fine))
    # strict less-than at millisecond resolution: the boundary instant itself is excluded, one millisecond later includes it
    edge = L.row('SELECT due_at FROM tasks WHERE id=?', ids['庚'])['due_at']
    stamp = datetime.fromisoformat(edge.replace('Z', '+00:00'))
    at = await L.call(L.bound(reg, L.context(LEADER)), 'list_tasks', listing(due_before=edge, limit=20))
    after_ms = await L.call(L.bound(reg, L.context(LEADER)), 'list_tasks',
                            listing(due_before=(stamp + timedelta(milliseconds=1)).isoformat(timespec='milliseconds').replace('+00:00', 'Z'), limit=20))
    check('due_before_is_strict_at_millisecond_resolution', all(i['task_id'] != ids['庚'] for i in at.data['items'])
          and any(i['task_id'] == ids['庚'] for i in after_ms.data['items']))

    await t_update_lineage(Path(root) / 'lineage', modules, check)


async def t_update_lineage(root, modules, check):
    """Which sources a TOOL06 write must prove: task sources + the command's source + every PROJECT source this request
    actually observed -- never a source that is merely authorized in the scope."""
    L = Lab(root, modules)
    reg = _remember(L, L.package(['update_task', 'list_tasks']))
    ids = {t: L.seed(t, o, d) for t, o, d in (('子', OTHER, 3), ('丑', OTHER, 4), ('寅', MEMBER, 5), ('卯', OTHER, 6))}
    both = (L.source, L.source_b)
    wide = (L.source, L.source_b, L.source_c)

    # authorized-but-unobserved B: scope A+B, no task and no command on B -> the proof stays on A alone
    plain, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('reassign', r, new_owner_mention='<@33>'), title='子',
                              say='子 改由 <@33> 負責', ctx_kw={'sources': both})
    check('authorized_but_unobserved_source_is_not_added_to_the_lineage', plain.status == 'completed'
          and L.owner_calls[-1] == (THIRD, (L.source,)) and L.task_sources(ids['子']) == {L.source}
          and L.row('SELECT owner_user_id FROM tasks WHERE id=?', ids['子'])['owner_user_id'] == THIRD)

    # the command itself arrived on B: ANY action that grows the lineage proves it for the current owner too
    grown, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('change_deadline', r, due_at=L.iso(15)), title='丑',
                              say='丑 期限改期', say_channel='701', ctx_kw={'sources': both})
    check('non_reassign_expansion_checks_the_current_owner_on_the_full_union', grown.status == 'completed'
          and L.owner_calls[-1] == (OTHER, tuple(sorted(both))) and L.task_sources(ids['丑']) == set(both)
          and L.row('SELECT activation_state FROM tasks WHERE id=?', ids['丑'])['activation_state'] == 'active')
    L.owner_deny = {L.source_b}
    paused, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('change_deadline', r, due_at=L.iso(16)), title='寅',
                               say='寅 期限改期', say_channel='701', ctx_kw={'sources': both})
    L.owner_deny = set()
    row = L.row('SELECT owner_user_id,activation_state,activation_reason FROM tasks WHERE id=?', ids['寅'])
    check('non_reassign_expansion_the_owner_cannot_see_pauses_instead_of_staying_active', paused.status == 'completed'
          and row == {'owner_user_id': MEMBER, 'activation_state': 'awaiting_leader_decision', 'activation_reason': 'ACCESS_DENIED_USER'})

    # a source observed during the request after the checks started is NOT covered by them: refuse, change nothing
    ctx = L.bound(reg, L.context(LEADER, sources=wide, event='message:' + L.post(LEADER, '卯 改由 <@33> 負責')))
    refs = await L.refs(ctx)
    before = L.row('SELECT version,status,owner_user_id FROM tasks WHERE id=?', ids['卯'])
    L.owner_hook = lambda: ctx.provenance.observe(HistorySnapshot(L.team, L.source_c, L.world.history_version(L.source_c), ()))
    late = await L.call(ctx, 'update_task', upd('reassign', refs['卯'], new_owner_mention='<@33>'))
    unchanged = L.row('SELECT version,status,owner_user_id FROM tasks WHERE id=?', ids['卯']) == before
    # the executor publishes a stale-lineage refusal under its sanitized public code; the identical call WITHOUT the race succeeds
    retry, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('reassign', r, new_owner_mention='<@33>'), title='卯',
                              say='卯 改由 <@33> 負責', ctx_kw={'sources': wide})
    check('source_observed_after_the_checks_is_rejected_and_nothing_changes', is_error(late, 'UPSTREAM_UNAVAILABLE') and unchanged
          and L.owner_hook is None)
    # 丑 and 寅 now carry B, the P45 block shows them (an observed project source) and source C was never observed: the proof is
    # exactly A+B for the new owner, and C -- authorized in the scope all along -- stays out.
    check('same_call_without_the_late_source_succeeds_and_proves_exactly_the_observed_union', retry.status == 'completed'
          and L.owner_calls[-1] == (THIRD, tuple(sorted(both))) and L.task_sources(ids['卯']) == set(both)
          and L.row('SELECT owner_user_id FROM tasks WHERE id=?', ids['卯'])['owner_user_id'] == THIRD)

    # a project source the request really observed (a listing returned a task of B) IS part of the proof
    M = Lab(Path(root) / 'observed', modules)
    mreg = _remember(M, M.package(['update_task', 'list_tasks']))
    target = M.seed('子', OTHER, 3)
    M.seed('辰', MEMBER, 4, sources=(M.source_b,))
    octx = M.bound(mreg, M.context(LEADER, sources=(M.source, M.source_b), event='message:' + M.post(LEADER, '子 期限改期')))
    oref = await M.listed_ref(octx, '子')
    observed = octx.provenance.snapshot().source_ids
    seen = await M.call(octx, 'update_task', upd('change_deadline', oref, due_at=M.iso(12)))
    check('observed_project_source_is_proved_for_requester_and_owner_and_recorded', M.source_b in observed and seen.status == 'completed'
          and M.owner_calls[-1] == (OTHER, tuple(sorted((M.source, M.source_b)))) and M.task_sources(target) == {M.source, M.source_b})


# ---------------------------------------------------------------------------------------------------- TOOL07
async def t_record(root, modules, check):
    L = Lab(root, modules)
    reg = _remember(L, L.package(['record_task_progress']))
    ids = {t: L.seed(t, o, d) for t, o, d in (('甲', MEMBER, 3), ('乙', OTHER, 3), ('丙', MEMBER, 5))}
    eta = L.iso(6)
    before = L.row('SELECT version,due_at FROM tasks WHERE id=?', ids['甲'])
    event = 'message:' + L.world.snowflake()

    async def preview(actor, title, text, *, event=None, status='in_progress', **ctx_kw):
        return await one_call(L, reg, actor, 'record_task_progress', lambda r: prog(r, text, status, eta=eta), title=title,
                              ctx_kw={'dm': True, 'event': event, **ctx_kw})

    shown, _ = await preview(MEMBER, '甲', '完成一半', event=event)
    pending = L.row("SELECT * FROM pending_actions WHERE kind='progress_share'")
    payload = json.loads(pending['immutable_payload'])
    proof = L.row("SELECT request_digest,result_json FROM operation_requests WHERE tool_name='task_progress_draft_v1'")
    check('owner_dm_preview_creates_one_bound_draft_with_service_proof_and_changes_nothing', shown.status == 'awaiting_confirmation'
          and shown.data['audience'] == 'task_owner_and_current_leader' and pending['state'] == 'awaiting_confirmation'
          and pending['base_version'] == before['version'] and pending['required_confirmer'] == MEMBER
          and L.world.rows('SELECT kind,destination_id FROM pending_action_destinations') == []       # P49: no person is pinned
          and proof and proof['request_digest'] == digest(json.loads(proof['result_json']))
          and json.loads(proof['result_json'])['audience_policy'] == 'task_current_leader_v1'
          and json.loads(proof['result_json'])['leader_epoch'] == L.row('SELECT version FROM teams')['version']
          and L.row('SELECT count(*) AS n FROM progress_updates')['n'] == 0
          and L.row('SELECT version,due_at FROM tasks WHERE id=?', ids['甲']) == before)
    check('draft_holds_only_the_four_shared_fields_no_private_evidence', set(payload['data']) == {
        'status', 'shared_text', 'blockers', 'estimated_completion_at'} and pending['command_evidence_id'] is None)

    again, _ = await preview(MEMBER, '甲', '完成一半', event=event)
    changed, _ = await preview(MEMBER, '甲', '另一段文字', event=event)
    other_task, _ = await preview(MEMBER, '丙', '完成一半', event=event)
    check('same_event_replays_but_other_content_or_other_task_conflicts', again.status == 'awaiting_confirmation'
          and L.row("SELECT count(*) AS n FROM pending_actions WHERE kind='progress_share'")['n'] == 1
          and is_error(changed, 'VERSION_CONFLICT') and is_error(other_task, 'VERSION_CONFLICT'))

    not_owner, _ = await preview(OTHER, '甲', '代報')
    leader_try, _ = await preview(LEADER, '甲', '組長代報')
    in_channel, _ = await one_call(L, reg, MEMBER, 'record_task_progress', lambda r: prog(r, 'x'), title='甲')
    closed_id = L.seed('丁', MEMBER, 4, status='completed')
    on_closed, _ = await preview(MEMBER, '丁', '已結案')
    check('owner_only_dm_only_open_tasks_only', is_error(not_owner, 'INVALID_ARGUMENT') and is_error(leader_try, 'ROLE_REQUIRED')
          and is_error(in_channel, 'TOOL_NOT_AVAILABLE') and (on_closed.status == 'error') and closed_id)

    ce = L.confirm(pending['id'], MEMBER)
    ours = {'dm': True, 'private': False, 'event': ce['event_key'], 'confirmation': ce['id']}
    done, _ = await one_call(L, reg, MEMBER, 'record_task_progress', lambda r: prog(r, '完成一半', eta=eta), ctx_kw=ours)
    row = L.row('SELECT status,shared_text,estimated_completion_at,task_version FROM progress_updates')
    task = L.row('SELECT status,due_at,version FROM tasks WHERE id=?', ids['甲'])
    check('apply_records_the_confirmed_draft', done.status == 'completed' and row['shared_text'] == '完成一半'
          and task['status'] == 'in_progress' and task['version'] == before['version'] + 1)
    check('status_and_eta_never_change_the_due_date', task['due_at'] == before['due_at'] and row['estimated_completion_at'] == utc(eta))
    replay, _ = await one_call(L, reg, MEMBER, 'record_task_progress', lambda r: prog(r, '完成一半', eta=eta), ctx_kw=ours)
    L.store.update_task(L.team, ids['甲'], LEADER, task['version'], {'description': 'edited after the share'}, event_key='after-share', reason='edit')
    replay2, _ = await one_call(L, reg, MEMBER, 'record_task_progress', lambda r: prog(r, '完成一半', eta=eta), ctx_kw=ours)
    check('apply_replay_is_idempotent_even_after_the_task_changed', replay.status == 'completed' and replay2.status == 'completed'
          and L.row('SELECT count(*) AS n FROM progress_updates')['n'] == 1)

    # a changed text on ANOTHER confirmed draft is refused (the confirmed payload is the only thing that can be recorded)
    await preview(MEMBER, '甲', '要被改的文字', status='blocked')
    pw = L.row("SELECT id FROM pending_actions WHERE task_id=? AND state='awaiting_confirmation'", ids['甲'])['id']
    cew = L.confirm(pw, MEMBER)
    wrong, _ = await one_call(L, reg, MEMBER, 'record_task_progress', lambda r: prog(r, '被改過的文字', 'blocked', eta=eta),
                              ctx_kw={'dm': True, 'private': False, 'event': cew['event_key'], 'confirmation': cew['id']})
    check('apply_refuses_text_that_was_not_confirmed', is_error(wrong, 'VERSION_CONFLICT')
          and L.row('SELECT count(*) AS n FROM progress_updates')['n'] == 1)

    try:
        L.scope(OTHER, (L.source,), event=ce['event_key'], confirmation=ce['id'])
        foreign = False
    except StorageError as exc:
        foreign = exc.error_code == 'CONFIRMATION_REQUIRED'
    current = L.row("SELECT MAX(version) AS v FROM team_settings")['v']
    settings_draft = L.store.draft_action(L.team, LEADER, 'team_settings', {'timezone': 'Asia/Taipei'}, base_version=current)
    other_ce = L.confirm(settings_draft['id'], LEADER)
    legacy, _ = await one_call(L, reg, LEADER, 'record_task_progress', lambda r: prog(r, '完成一半', eta=eta), title='甲',
                               ctx_kw={'dm': True, 'private': False, 'event': other_ce['event_key'], 'confirmation': other_ce['id']})
    check('foreign_or_other_kind_confirmation_cannot_apply', foreign and is_error(legacy, 'CONFIRMATION_REQUIRED'))

    # stale draft: confirmed, then the task changes before the apply
    pend2, _ = await preview(MEMBER, '甲', '第二版', status='blocked')
    p2 = L.row("SELECT id FROM pending_actions WHERE task_id=? AND state='awaiting_confirmation'", ids['甲'])['id']
    ce2 = L.confirm(p2, MEMBER)
    cur = L.row('SELECT version FROM tasks WHERE id=?', ids['甲'])['version']
    L.store.update_task(L.team, ids['甲'], LEADER, cur, {'description': 'moved on'}, event_key='stale-1', reason='edit')
    stale, _ = await one_call(L, reg, MEMBER, 'record_task_progress', lambda r: prog(r, '第二版', 'blocked', eta=eta),
                              ctx_kw={'dm': True, 'private': False, 'event': ce2['event_key'], 'confirmation': ce2['id']})
    check('draft_stale_after_task_change_cannot_apply', pend2.status == 'awaiting_confirmation' and is_error(stale, 'VERSION_CONFLICT')
          and L.row('SELECT count(*) AS n FROM progress_updates')['n'] == 1)

    # preview re-checks the selected version: in the request (pin) and in the transaction
    ctx = L.bound(reg, L.context(MEMBER, dm=True))
    refs = await L.refs(ctx)
    cur = L.row('SELECT version FROM tasks WHERE id=?', ids['丙'])['version']
    L.store.update_task(L.team, ids['丙'], LEADER, cur, {'description': 'edited after the ref was shown'}, event_key='pin-1', reason='edit')
    pinned = await L.call(ctx, 'record_task_progress', prog(refs['丙'], '舊版本的回報'))
    try:
        ops.preview_progress(L.store, L.scope(MEMBER, (L.source,)), task_id=ids['丙'], expected_version=cur, data=ops.progress_data(
            'in_progress', 'x', None, None), provenance=ProjectSnapshot(L.team))
        tx_version = False
    except StorageError as exc:
        tx_version = exc.error_code == 'VERSION_CONFLICT'
    check('preview_rechecks_the_selected_task_version', is_error(pinned, 'VERSION_CONFLICT') and tx_version)

    # superseded drafts and invalidation by the leader's checked edit
    await preview(MEMBER, '丙', '第一個草稿')
    first = L.row("SELECT id FROM pending_actions WHERE task_id=? AND state='awaiting_confirmation'", ids['丙'])['id']
    await preview(MEMBER, '丙', '第二個草稿')
    states = {r['id']: r['state'] for r in L.world.rows('SELECT id,state FROM pending_actions WHERE task_id=?', ids['丙'])}
    newest = [i for i, s in states.items() if s == 'awaiting_confirmation']
    try:
        L.confirm(first, MEMBER)
        old_confirms = True
    except StorageError:
        old_confirms = False
    ctx8, scope8, snap8, ref8 = await captured(L, LEADER, f'丙 改由 <@{THIRD}> 負責')
    ops.update_task_checked(L.store, scope8, task_id=ids['丙'], expected_version=L.row('SELECT version FROM tasks WHERE id=?', ids['丙'])['version'],
                            action='reassign', owner_user_id=THIRD, owner_access='allow', owner_checked_sources=(L.source,),
                            evidence_id=ref8.id, provenance=snap8, allowed_source_ids={L.source})
    try:
        L.confirm(newest[0], MEMBER)
        old_owner_confirms = True
    except StorageError:
        old_owner_confirms = False
    check('older_drafts_and_old_owner_drafts_invalidated', states[first] == 'superseded' and len(newest) == 1 and not old_confirms
          and not old_owner_confirms)

    await t_preview_replay(Path(root) / 'replay', modules, check)

    auth = Auth()
    ctx = L.bound(reg, L.context(MEMBER, dm=True, auth=auth))
    refs = await L.refs(ctx)
    auth.deny = {L.source}
    revoked = await L.call(ctx, 'record_task_progress', prog(refs.get('甲', 'zz'), '撤權後'))
    check('revoked_source_blocks_preview', is_error(revoked, 'ACCESS_DENIED_USER'))

    await t_record_binding(Path(root) / 'binding', modules, check)

    # an expired confirmation can no longer build an apply scope
    await preview(MEMBER, '甲', '要過期的草稿')
    p3 = L.row("SELECT id FROM pending_actions WHERE task_id=? AND state='awaiting_confirmation'", ids['甲'])
    if p3:
        ce3 = L.confirm(p3['id'], MEMBER)
        L.world.clock.advance(hours=2)
        try:
            L.scope(MEMBER, (L.source,), event=ce3['event_key'], confirmation=ce3['id'])
            expired = False
        except StorageError as exc:
            expired = exc.error_code == 'CONFIRMATION_REQUIRED'
        check('expired_confirmation_cannot_apply', expired)


async def t_preview_replay(root, modules, check):
    """Replaying an old preview event may only ever report a draft that is STILL a valid awaiting_confirmation proposal for the
    same task version, payload and audience. Every state transition below is driven by real store calls or a clock advance."""
    L = Lab(root, modules)
    reg = _remember(L, L.package(['record_task_progress']))
    titles = ('甲', '乙', '丙', '丁', '戊', '己')
    ids = {t: L.seed(t, MEMBER, 3 + n) for n, t in enumerate(titles)}
    eta = L.iso(12)
    events = {t: 'message:' + L.world.snowflake() for t in titles}

    async def preview(title, text, event=None):
        return (await one_call(L, reg, MEMBER, 'record_task_progress', lambda r: prog(r, text, eta=eta), title=title,
                               ctx_kw={'dm': True, 'event': event or events[title]}))[0]

    def awaiting(title):
        return L.world.rows("SELECT id FROM pending_actions WHERE task_id=? AND state='awaiting_confirmation'", ids[title])

    def never_claims_a_live_draft(result):
        return result.status != 'awaiting_confirmation' and result.status == 'error'

    # superseded: v1 (event E1) is replaced by v2 (another event) -> replaying v1 must not resurrect it
    v1 = await preview('甲', '第一版')
    v2 = await preview('甲', '第二版', event='message:' + L.world.snowflake())
    replay_v1 = await preview('甲', '第一版')
    check('superseded_preview_replay_does_not_report_awaiting_confirmation', v1.status == v2.status == 'awaiting_confirmation'
          and never_claims_a_live_draft(replay_v1) and len(awaiting('甲')) == 1)

    # confirmed
    await preview('乙', '乙的草稿')
    L.confirm(awaiting('乙')[0]['id'], MEMBER)
    confirmed = await preview('乙', '乙的草稿')
    # rejected / cancelled by the lifecycle (state written directly: the replay must read the CURRENT state)
    await preview('丙', '丙的草稿')
    with L.store.connection(write=True) as c:
        c.execute("UPDATE pending_actions SET state='rejected' WHERE task_id=? AND state='awaiting_confirmation'", (ids['丙'],))
    rejected = await preview('丙', '丙的草稿')
    check('confirmed_or_rejected_preview_replay_does_not_report_awaiting_confirmation',
          never_claims_a_live_draft(confirmed) and never_claims_a_live_draft(rejected) and not awaiting('乙') and not awaiting('丙'))

    # the audience changes: the leader the owner was shown is no longer the leader
    await preview('丁', '丁的草稿')
    L.store.configure_team(GUILD, OTHER)
    moved = await preview('丁', '丁的草稿')
    L.store.configure_team(GUILD, LEADER)
    restored = await preview('丁', '丁的草稿')
    # P49: a real leader transfer retires every unfinished progress draft (history kept); restoring the old leader (A->B->A) does
    # NOT revive it - the owner has to report again
    check('transfer_retires_the_preview_and_a_restored_leader_does_not_revive_it', never_claims_a_live_draft(moved)
          and never_claims_a_live_draft(restored) and len(awaiting('丁')) == 0
          and L.world.rows("SELECT state FROM pending_actions WHERE task_id=?", ids['丁']) == [{'state': 'superseded'}])

    # the task moved on (new version): the old preview cannot be replayed against it
    await preview('戊', '戊的草稿')
    L.store.update_task(L.team, ids['戊'], LEADER, L.row('SELECT version FROM tasks WHERE id=?', ids['戊'])['version'],
                        {'description': 'edited after the preview'}, event_key='replay-edit', reason='edit')
    stale = await preview('戊', '戊的草稿')
    left = L.world.rows("SELECT base_version FROM pending_actions WHERE task_id=? AND state='awaiting_confirmation'", ids['戊'])
    now_version = L.row('SELECT version FROM tasks WHERE id=?', ids['戊'])['version']
    # whatever the lifecycle did to the old row, the replay may not describe it as live for a version it was not made for
    check('task_version_change_preview_replay_does_not_report_awaiting_confirmation', is_error(stale, 'VERSION_CONFLICT')
          and all(r['base_version'] != now_version for r in left))

    # expiry: the clock is advanced past the confirmation window, never slept
    await preview('己', '己的草稿')
    L.world.clock.advance(hours=2)
    expired = await preview('己', '己的草稿')
    check('expired_preview_replay_does_not_report_awaiting_confirmation', never_claims_a_live_draft(expired))

    # the estimated completion time is RFC 3339 too
    base = L.iso(12)
    bad_eta = [base.replace('T', ' '), base[:-1], base[:-1] + '+0000', base[:10].replace('-', '') + base[10:], base + '\n', '']
    drafts_before = L.row('SELECT count(*) AS n FROM pending_actions')['n']
    refused = [(await one_call(L, reg, MEMBER, 'record_task_progress', lambda r, v=v: prog(r, '時間格式', eta=v), title='甲',
                               ctx_kw={'dm': True, 'event': 'message:' + L.world.snowflake()}))[0] for v in bad_eta]
    check('estimated_completion_accepts_only_rfc3339', all(is_error(r, 'INVALID_ARGUMENT') for r in refused)
          and L.row('SELECT count(*) AS n FROM pending_actions')['n'] == drafts_before)


async def t_record_binding(root, modules, check):
    """Confirmation binding: audience, draft proof, tampered payload."""
    L = Lab(root, modules)
    reg = _remember(L, L.package(['record_task_progress']))
    ids = {t: L.seed(t, MEMBER, d) for t, d in (('甲', 3), ('乙', 4), ('丙', 5))}
    eta = L.iso(6)

    async def apply(ce, text='完成一半'):
        return (await one_call(L, reg, MEMBER, 'record_task_progress', lambda r: prog(r, text, eta=eta),
                               ctx_kw={'dm': True, 'private': False, 'event': ce['event_key'], 'confirmation': ce['id']}))[0]

    async def preview(title, text='完成一半'):
        return (await one_call(L, reg, MEMBER, 'record_task_progress', lambda r: prog(r, text, eta=eta), title=title, ctx_kw={'dm': True}))[0]

    await preview('甲')
    pid = L.row("SELECT id FROM pending_actions WHERE task_id=?", ids['甲'])['id']
    ce = L.confirm(pid, MEMBER)
    L.store.configure_team(GUILD, OTHER)                      # the leader changes AFTER the owner confirmed
    async def refused_apply():
        """The retired confirmation is refused at EITHER boundary: building the apply scope, or the tool's own error result."""
        try:
            result = await apply(ce)
        except StorageError as exc:
            return exc.error_code
        return result.error_code if isinstance(result, ToolResult) and result.status == 'error' else 'APPLIED'

    moved = await refused_apply()
    none = L.row('SELECT count(*) AS n FROM progress_updates')['n']
    L.store.configure_team(GUILD, LEADER)
    back = await refused_apply()
    # P49: the transfer retired the confirmed-but-unrecorded draft; A->B->A cannot bring the old consent back
    check('leader_change_after_confirmation_needs_reapproval_even_after_a_b_a', moved == 'CONFIRMATION_REQUIRED' and none == 0
          and back == 'CONFIRMATION_REQUIRED' and L.row('SELECT count(*) AS n FROM progress_updates')['n'] == 0)

    version = L.row('SELECT version FROM tasks WHERE id=?', ids['乙'])['version']
    legacy = L.store.draft_action(L.team, MEMBER, 'progress_share', {'status': 'in_progress', 'shared_text': '完成一半', 'blockers': None,
                                  'estimated_completion_at': utc(eta)}, sources=(L.source,), destinations=(('dm', LEADER),),
                                  task_id=ids['乙'], base_version=version)
    lce = L.confirm(legacy['id'], MEMBER)
    lres = await apply(lce)
    check('draft_without_this_services_proof_is_rejected', is_error(lres, 'CONFIRMATION_REQUIRED')
          and L.row('SELECT count(*) AS n FROM progress_updates')['n'] == 0)

    await preview('丙')
    tid = L.row("SELECT id FROM pending_actions WHERE task_id=?", ids['丙'])['id']
    raw = L.row('SELECT immutable_payload FROM pending_actions WHERE id=?', tid)['immutable_payload']
    fixed = json.loads(raw)
    fixed['injected'] = '未經確認的欄位'
    try:
        with L.store.connection(write=True) as c:
            c.execute('UPDATE pending_actions SET immutable_payload=?,payload_digest=? WHERE id=?', (canonical(fixed), digest(fixed), tid))
        tce = L.confirm(tid, MEMBER)
        tres = await apply(tce)
        tampered = is_error(tres, 'CONFIRMATION_REQUIRED')
    except (sqlite3.DatabaseError, StorageError):
        tampered = True                                       # the database or the confirmation lifecycle itself refused it
    check('tampered_or_injected_payload_cannot_be_applied', tampered and L.row('SELECT count(*) AS n FROM progress_updates')['n'] == 0)


# ---------------------------------------------------------------------------------------------------- TOOL08
async def t_progress(root, modules, check):
    L = Lab(root, modules)
    reg = _remember(L, L.package(['get_task_progress']))
    ids = {t: L.seed(t, o, d, **kw) for t, o, d, kw in (('甲', MEMBER, 3, {}), ('乙', OTHER, 3, {}), ('丙', MEMBER, 5, {'sources': (L.source_b,)}),
                                                       ('丁', MEMBER, 4, {}))}
    dm = {'dm': True}
    unknown, ctx = await one_call(L, reg, LEADER, 'get_task_progress', lambda r: {'task_ref': r}, title='乙', ctx_kw=dm)
    check('no_confirmed_progress_is_unknown', unknown.status == 'completed' and unknown.data['state'] == 'unknown'
          and unknown.data['progress'] is None and unknown.data['title'] == '乙')
    L.seed_progress(ids['甲'], MEMBER, '第一版進度')
    L.seed_progress(ids['甲'], MEMBER, '第二版進度', status='blocked')
    latest, ctx = await one_call(L, reg, LEADER, 'get_task_progress', lambda r: {'task_ref': r}, title='甲', ctx_kw=dm)
    snap = ctx.provenance.snapshot()
    check('leader_dm_sees_only_latest_confirmed_progress', latest.data.get('state') == 'known'
          and latest.data['progress']['shared_text'] == '第二版進度' and '第一版進度' not in json.dumps(latest.data, ensure_ascii=False)
          and L.source in snap.source_ids and snap.private_owner_ids == (LEADER,))
    member, _ = await one_call(L, reg, MEMBER, 'get_task_progress', lambda r: {'task_ref': r}, title='甲', ctx_kw=dm)
    channel, _ = await one_call(L, reg, LEADER, 'get_task_progress', lambda r: {'task_ref': r}, title='甲')
    outside, _ = await one_call(L, reg, LEADER, 'get_task_progress', lambda r: {'task_ref': r}, title='丙', ctx_kw=dm)
    try:                                                   # a member never reads a task they do not own (no existence oracle either)
        ops.progress_sources(L.store, L.scope(MEMBER, (L.source,)), ids['乙'])
        foreign = False
    except StorageError as exc:
        foreign = exc.error_code == 'ROLE_REQUIRED'
    # P49: the live OWNER of the task may read its latest confirmed progress (legacy rows stay audience-bound, author reads own)
    check('leader_dm_only_and_no_scope_expansion', member.status == 'completed' and member.data['state'] == 'known'
          and member.data['progress']['shared_text'] == '第二版進度' and foreign and is_error(channel, 'TOOL_NOT_AVAILABLE')
          and outside.status == 'needs_clarification')
    L.seed_progress(ids['丁'], MEMBER, '含另一來源', sources=(L.source, L.source_b))
    both, _ = await one_call(L, reg, LEADER, 'get_task_progress', lambda r: {'task_ref': r}, title='丁', ctx_kw=dm)
    check('progress_sources_checked_too_never_falls_back', is_error(both, 'ACCESS_DENIED_USER'))
    auth = Auth()
    ctx = L.bound(reg, L.context(LEADER, dm=True, auth=auth))
    refs = await L.refs(ctx)
    auth.deny = {L.source}
    revoked = await L.call(ctx, 'get_task_progress', {'task_ref': refs['甲']})
    check('revoked_source_returns_nothing', is_error(revoked, 'ACCESS_DENIED_USER'))

    # version recheck: in the request (pin) and in the read snapshot
    ctx = L.bound(reg, L.context(LEADER, dm=True))
    refs = await L.refs(ctx)
    version = L.row('SELECT version FROM tasks WHERE id=?', ids['乙'])['version']
    L.store.update_task(L.team, ids['乙'], LEADER, version, {'description': 'edited after the ref was shown'}, event_key='ver-1', reason='edit')
    stale = await L.call(ctx, 'get_task_progress', {'task_ref': refs['乙']})
    try:
        ops.progress_for_leader(L.store, L.scope(LEADER, (L.source,)), ids['乙'], {L.source}, expected_version=version)
        tx_stale = False
    except StorageError as exc:
        tx_stale = exc.error_code == 'VERSION_CONFLICT'
    check('progress_read_rechecks_the_pinned_version', is_error(stale, 'VERSION_CONFLICT') and tx_stale)

    await t_progress_audience(Path(root) / 'audience', modules, check)


async def t_progress_audience(root, modules, check):
    """TOOL08 shows the latest report only to the audience it was confirmed for and only while its author is the assignee."""
    L = Lab(root, modules)
    reg = _remember(L, L.package(['get_task_progress']))
    ids = {t: L.seed(t, o, d) for t, o, d in (('甲', MEMBER, 3), ('乙', MEMBER, 4), ('丙', LEADER, 5), ('丁', MEMBER, 6), ('戊', MEMBER, 7))}

    async def read(actor, title):
        return (await one_call(L, reg, actor, 'get_task_progress', lambda r: {'task_ref': r}, title=title, ctx_kw={'dm': True}))[0]

    def unknown_without(result, *texts):
        dump = json.dumps(result.data, ensure_ascii=False)
        return (result.status == 'completed' and result.data.get('state') == 'unknown' and result.data.get('progress') is None
                and not any(text in dump for text in texts))

    # supported confirmed row with an explicit destination for the current leader stays readable
    L.seed_progress(ids['丁'], MEMBER, '丁的已確認進度')
    legacy = await read(LEADER, '丁')
    check('confirmed_report_with_explicit_current_leader_destination_is_readable', legacy.data.get('state') == 'known'
          and legacy.data['progress']['shared_text'] == '丁的已確認進度')

    # the team leader changes: a report confirmed for the previous leader is not handed to the new one, and no older text is used
    L.seed_progress(ids['甲'], MEMBER, '甲舊版')
    L.seed_progress(ids['甲'], MEMBER, '甲最新')
    L.store.configure_team(GUILD, OTHER)
    to_new = await read(OTHER, '甲')
    to_old = await read(LEADER, '甲')
    L.store.configure_team(GUILD, LEADER)
    back = await read(LEADER, '甲')
    check('report_confirmed_for_the_previous_leader_is_unknown_for_the_new_leader_with_no_fallback',
          unknown_without(to_new, '甲舊版', '甲最新') and to_old.status in ('needs_clarification', 'error')
          and not any(t in json.dumps(to_old.data, ensure_ascii=False) for t in ('甲舊版', '甲最新'))
          and back.data.get('state') == 'known' and back.data['progress']['shared_text'] == '甲最新')

    # the assignee changes: the old owner's text is not presented as the new owner's, and the older report is not used either
    L.seed_progress(ids['乙'], MEMBER, '乙舊版')
    L.seed_progress(ids['乙'], MEMBER, '乙最新')
    before = await read(LEADER, '乙')
    L.store.update_task(L.team, ids['乙'], LEADER, L.row('SELECT version FROM tasks WHERE id=?', ids['乙'])['version'],
                        {'owner_user_id': THIRD}, event_key='owner-moves', reason='reassigned')
    after = await read(LEADER, '乙')
    check('report_of_the_previous_owner_is_unknown_after_reassignment_with_no_fallback',
          before.data.get('state') == 'known' and unknown_without(after, '乙舊版', '乙最新'))

    # no explicit destination data at all: nothing is assumed
    # (destination rows are immutable in the schema, so "wrong audience" is built honestly: a draft confirmed for a CHANNEL)
    L.world.clock.advance(minutes=1)
    wrong = L.store.draft_action(L.team, MEMBER, 'progress_share',
                                 {'status': 'in_progress', 'shared_text': '戊給頻道', 'blockers': None, 'estimated_completion_at': None},
                                 sources=(L.source,), destinations=(('channel', CHANNEL),), task_id=ids['戊'],
                                 base_version=L.row('SELECT version FROM tasks WHERE id=?', ids['戊'])['version'])
    L.store.record_progress(L.team, ids['戊'], MEMBER, L.confirm(wrong['id'], MEMBER)['id'])
    elsewhere = await read(LEADER, '戊')
    check('report_confirmed_for_another_audience_is_unknown', unknown_without(elsewhere, '戊給頻道'))

    # policy: the leader does not share progress with themself, so a report authored by the leader is never shown as progress
    L.seed_progress(ids['丙'], LEADER, '組長自己的進度')
    own = await read(LEADER, '丙')
    check('leader_authored_report_is_never_shown_as_shared_progress', unknown_without(own, '組長自己的進度'))


# ---------------------------------------------------------------------------------------------------- combined
async def t_combined(root, modules, check):
    L = Lab(root, modules)
    reg = _remember(L, L.package(list(NAMES)))
    gid = L.seed('甲', MEMBER, 3)
    names = lambda **kw: {d['name'] for d in tool_definitions(L.bound(reg, L.context(**kw)))}      # noqa: E731
    channel, dm, tainted = names(actor=LEADER), names(actor=LEADER, dm=True, private=False), names(actor=LEADER, dm=True)
    member_dm = names(actor=MEMBER, dm=True)
    check('offered_by_context_kind', {'update_task', 'list_tasks'} <= channel and not channel & {'record_task_progress', 'get_task_progress'}
          and {'record_task_progress', 'get_task_progress', 'list_tasks'} <= dm and 'update_task' not in dm
          and 'update_task' not in tainted and {'record_task_progress', 'get_task_progress', 'list_tasks'} <= tainted
          and {'record_task_progress', 'list_tasks'} <= member_dm)
    # fail closed: a missing capability, an unreviewed flag value, an unknown mode or an existing plan offers NOTHING (the very
    # same context comes back) -- and a direct call to a name that is not offered is refused rather than guessed.
    package = L.last_package(reg)
    task_names = set(NAMES)

    def offered_with(actor, *, enabled=True, **changes):
        ctx = replace(L.context(actor), **changes)
        caps = task_capabilities(L.store, ctx, enabled=enabled, package=package, owner_checker=L.owner_check)
        return caps, ({d['name'] for d in tool_definitions(caps.context)} & task_names), ctx
    controls = offered_with(LEADER)
    broken = {'authorize_sources': None, 'check_execution': None, 'bind_operation': None, 'observe_resources': None,
              'provenance': None}
    try:
        replace(L.context(LEADER), mode='unknown')
        unknown_mode = False
    except ValueError:
        unknown_mode = True                               # the context type itself refuses a mode it does not know
    refusals = {key: offered_with(LEADER, **{key: value}) for key, value in broken.items()}
    flags = {repr(flag): offered_with(LEADER, enabled=flag) for flag in (False, None, 1, 'yes', 'True', ())}
    no_capture = offered_with(LEADER, capture_message=None)
    check('missing_capability_unknown_mode_or_unreviewed_flag_offers_nothing_and_returns_the_same_context',
          {'update_task', 'list_tasks'} <= controls[1] and unknown_mode
          and all(not names and caps.context is ctx and not caps.installed for caps, names, ctx in refusals.values())
          and all(not names and caps.context is ctx and not caps.installed for caps, names, ctx in flags.values())
          and 'update_task' not in no_capture[1] and 'list_tasks' in no_capture[1])
    already = replace(L.context(LEADER), allowed_tools=L.context(LEADER).allowed_tools | {'list_tasks'})
    pre = task_capabilities(L.store, already, enabled=True, package=package, owner_checker=L.owner_check)
    fresh = task_capabilities(L.store, L.context(LEADER), enabled=True, package=package, owner_checker=L.owner_check)
    check('installed_counts_only_newly_offered_tool_names', 'list_tasks' in fresh.installed and 'update_task' in fresh.installed
          and pre.installed == fresh.installed - {'list_tasks'} and 'list_tasks' in pre.context.allowed_tools)
    counts = L.world.counts()
    bare = await L.call(L.context(LEADER), 'update_task', upd('cancel', 'k1'))
    check('tool_not_offered_is_refused_not_guessed', is_error(bare, 'TOOL_NOT_AVAILABLE') and L.world.counts() == counts)

    preview, _ = await one_call(L, reg, MEMBER, 'record_task_progress', lambda r: prog(r, '完成一半'), title='甲', ctx_kw={'dm': True})
    pid = L.row("SELECT id FROM pending_actions WHERE kind='progress_share'")['id']
    ce = L.confirm(pid, MEMBER)
    applied, _ = await one_call(L, reg, MEMBER, 'record_task_progress', lambda r: prog(r, '完成一半'),
                                ctx_kw={'dm': True, 'private': False, 'event': ce['event_key'], 'confirmation': ce['id']})
    seen, _ = await one_call(L, reg, LEADER, 'get_task_progress', lambda r: {'task_ref': r}, title='甲', ctx_kw={'dm': True})
    edit, _ = await one_call(L, reg, LEADER, 'update_task', lambda r: upd('change_deadline', r, due_at=L.iso(9)), title='甲', say='甲 期限改期')
    listed = await L.call(L.bound(reg, L.context(LEADER)), 'list_tasks', listing())
    check('preview_confirm_apply_read_edit_list_flow', preview.status == 'awaiting_confirmation' and applied.status == 'completed'
          and seen.data['progress']['shared_text'] == '完成一半' and edit.status == 'completed'
          and [i['task_id'] for i in listed.data['items']] == [gid] and listed.data['items'][0]['status'] == 'in_progress')


async def t_list_filters(root, modules, check):
    """General list filters: DEFAULT open work (also for the legacy 5-key payload), explicit history, legacy ``status`` alias,
    owner only through the request's Member Context (narrowing, never widening), inclusive/exclusive due window, overdue at ONE
    sealed instant, sort, every filter bound into the cursor, obsolete state failing closed, and the backend-written header."""
    from .task_list_render import render_list
    from .task_services import _page_query
    L = Lab(root, modules)
    reg = _remember(L, L.package(['list_tasks']))
    ids = {}
    for title, owner, days, kw in (('甲', MEMBER, 1, {}), ('乙', OTHER, 2, {'status': 'blocked', 'collab': (MEMBER,)}), ('丙', MEMBER, 3, {}),
                                   ('丁', MEMBER, 4, {'status': 'completed'}), ('戊', OTHER, 5, {'status': 'cancelled'}),
                                   ('己', THIRD, 6, {})):
        ids[title] = L.seed(title, owner, days, **kw)
    due = {t: L.row('SELECT due_at FROM tasks WHERE id=?', i)['due_at'] for t, i in ids.items()}
    order = lambda titles: [i for _, i in sorted((due[t], ids[t]) for t in titles)]       # noqa: E731
    got = lambda r: [i['task_id'] for i in r.data.get('items', [])]                       # noqa: E731
    leader = lambda **k: L.bound(reg, L.context(LEADER, **k))                              # noqa: E731
    five = legacy_listing(limit=20)
    every = ('甲', '乙', '丙', '丁', '戊', '己')
    L.world.clock.advance(hours=60)                       # 甲 (24h) and 乙 (48h) are now past due, 丙 (72h) is not

    # ---- status default / explicit history / legacy alias
    default = await L.call(leader(), 'list_tasks', five)
    nulls = await L.call(leader(), 'list_tasks', {**five, 'statuses': None, 'owner_ref': None, 'due_after': None, 'overdue': None, 'sort_by': None})
    hist = await L.call(leader(), 'list_tasks', {**five, 'statuses': ['completed', 'cancelled']})
    alles = await L.call(leader(), 'list_tasks', {**five, 'statuses': list(HISTORY)})
    alias = await L.call(leader(), 'list_tasks', {**five, 'status': 'completed'})
    check('default_is_open_work_for_the_legacy_five_key_payload_and_explicit_nulls',
          got(default) == order(('甲', '乙', '丙', '己')) and default.data == nulls.data)
    check('explicit_statuses_reach_closed_history_and_legacy_status_alias_still_works',
          got(hist) == order(('丁', '戊')) and got(alles) == order(every) and got(alias) == order(('丁',)))
    check('conflicting_empty_or_overdue_with_only_closed_statuses_are_refused',
          all([is_error(await L.call(leader(), 'list_tasks', {**five, **bad}), 'INVALID_ARGUMENT')
               for bad in ({'status': 'blocked', 'statuses': ['completed']}, {'statuses': []}, {'statuses': ['completed'], 'overdue': True},
                           {'statuses': ['bogus']}, {'sort_by': 'sideways'})]))

    # ---- due window (inclusive start, exclusive end) and sort
    window = await L.call(leader(), 'list_tasks', {**five, 'statuses': list(HISTORY), 'due_after': due['丙'], 'due_before': due['戊']})
    inverted = [await L.call(leader(), 'list_tasks', {**five, 'due_after': due['戊'], 'due_before': due['丙']}),
                await L.call(leader(), 'list_tasks', {**five, 'due_after': due['丙'], 'due_before': due['丙']})]
    check('due_after_is_inclusive_due_before_exclusive_and_an_empty_window_is_refused',
          got(window) == order(('丙', '丁')) and all(is_error(r, 'INVALID_ARGUMENT') for r in inverted))
    seq, cursor = [], None
    for _ in range(6):
        page = await L.call(leader(), 'list_tasks', {**five, 'statuses': list(HISTORY), 'sort_by': 'due_desc', 'limit': 2, 'cursor': cursor})
        seq += got(page)
        cursor = page.data.get('next_cursor')
        if cursor is None:
            break
    check('due_desc_pages_without_duplicate_or_gap', seq == order(every)[::-1])

    # ---- every filter is bound into the cursor; the status set is normalized; obsolete cursors fail closed
    first = await L.call(leader(), 'list_tasks', {**five, 'limit': 1})
    token = first.data['next_cursor']
    refused = [await L.call(leader(), 'list_tasks', {**five, 'limit': 1, 'cursor': token, **change})
               for change in ({'statuses': ['blocked']}, {'statuses': ['in_progress', 'blocked', 'completed']}, {'due_after': due['甲']},
                              {'due_before': due['己']}, {'overdue': False}, {'sort_by': 'due_desc'}, {'list_scope': 'my_tasks'})]
    same = await L.call(leader(), 'list_tasks', {**five, 'limit': 1, 'cursor': token, 'statuses': ['blocked', 'in_progress', 'blocked'],
                                                 'sort_by': 'due_asc'})
    old_bind = {'team': L.team, 'actor': LEADER, 'scope': 'team_tasks', 'status': None, 'due_before': None}
    obsolete = await L.call(leader(), 'list_tasks', {**five, 'limit': 1, 'cursor': ops.seal_cursor(L.store, old_bind, [due['甲'], ids['甲']])})
    check('every_filter_and_the_sort_are_bound_into_the_cursor_and_statuses_are_order_independent',
          all(is_error(r, 'INVALID_ARGUMENT') for r in refused) and same.status == 'completed' and got(same) == [ids['乙']]
          and is_error(obsolete, 'INVALID_ARGUMENT'))

    # ---- owner: only through the request's Member Context; it only NARROWS what is already visible
    def members(actor, *pairs):
        ctx = L.context(actor)
        pins = MemberPins()
        pins.bind(member_key(ctx.execution), MemberContext(tuple(MemberEntry(ref, uid, 'n' + ref, 'N' + ref, None, 'member') for ref, uid in pairs),
                                                           True, actor))
        return L.bound(reg, replace(ctx, member_pins=pins))
    every_status = {**five, 'statuses': list(HISTORY)}
    by_other = await L.call(members(LEADER, ('u1', OTHER), ('u2', MEMBER)), 'list_tasks', {**every_status, 'owner_ref': 'u1'})
    none_bound = await L.call(leader(), 'list_tasks', {**every_status, 'owner_ref': 'u1'})
    invented = await L.call(members(LEADER, ('u1', OTHER)), 'list_tasks', {**every_status, 'owner_ref': 'u9'})
    mine = {**every_status, 'list_scope': 'my_tasks'}
    narrowed = await L.call(members(MEMBER, ('u1', OTHER), ('u2', THIRD)), 'list_tasks', {**mine, 'owner_ref': 'u1'})
    nobody = await L.call(members(MEMBER, ('u1', OTHER), ('u2', THIRD)), 'list_tasks', {**mine, 'owner_ref': 'u2'})
    check('owner_filter_uses_member_context_only_and_never_widens_visibility',
          got(by_other) == order(('乙', '戊')) and is_error(none_bound, 'INVALID_ARGUMENT') and is_error(invented, 'INVALID_ARGUMENT')
          and got(narrowed) == [ids['乙']] and nobody.status == 'completed' and got(nobody) == [])
    page_a = await L.call(members(LEADER, ('u1', OTHER)), 'list_tasks', {**every_status, 'owner_ref': 'u1', 'limit': 1})
    swapped = members(LEADER, ('u1', THIRD))                       # the same ref now names someone else in a later request
    stale = [await L.call(swapped, 'list_tasks', {**every_status, 'owner_ref': 'u1', 'limit': 1, 'cursor': page_a.data['next_cursor']}),
             await L.call(leader(), 'list_tasks', {**every_status, 'limit': 1, 'cursor': page_a.data['next_cursor']})]
    check('a_cursor_cannot_be_retargeted_by_a_stale_or_missing_owner_ref',
          got(page_a) == [ids['乙']] and all(is_error(r, 'INVALID_ARGUMENT') for r in stale))

    # ---- overdue: open tasks only, judged at the instant sealed in the first page's cursor
    late = await L.call(leader(), 'list_tasks', {**five, 'overdue': True, 'limit': 1})
    early = await L.call(leader(), 'list_tasks', {**five, 'overdue': False, 'limit': 1})
    mixed = await L.call(leader(), 'list_tasks', {**five, 'statuses': list(HISTORY), 'overdue': True})
    check('overdue_true_false_cover_open_tasks_only_at_one_instant',
          got(late) == [ids['甲']] and got(early) == [ids['丙']] and got(mixed) == order(('甲', '乙')) and late.data['items'][0]['overdue'] is True
          and early.data['items'][0]['overdue'] is False and late.data['next_cursor'] and early.data['next_cursor'])
    raw = base64.urlsafe_b64decode(late.data['next_cursor'] + '=' * (-len(late.data['next_cursor']) % 4))
    body = json.loads(raw)
    forged = base64.urlsafe_b64encode(canonical({**body, 's': L.iso(30)}).encode()).decode().rstrip('=')
    plain = {k: v for k, v in body.items() if k != 's'}
    stripped = base64.urlsafe_b64encode(canonical(plain).encode()).decode().rstrip('=')
    L.world.clock.advance(days=2)                           # 丙 (due at 72h) passes its deadline between the pages
    late2 = await L.call(leader(), 'list_tasks', {**five, 'overdue': True, 'limit': 1, 'cursor': late.data['next_cursor']})
    early2 = await L.call(leader(), 'list_tasks', {**five, 'overdue': False, 'limit': 1, 'cursor': early.data['next_cursor']})
    fresh_late = await L.call(leader(), 'list_tasks', {**five, 'overdue': True})
    fresh_early = await L.call(leader(), 'list_tasks', {**five, 'overdue': False})
    tampered = [await L.call(leader(), 'list_tasks', {**five, 'overdue': True, 'limit': 1, 'cursor': t}) for t in (forged, stripped)]
    check('overdue_boundary_does_not_move_between_pages_and_the_snapshot_is_signed',
          got(late2) == [ids['乙']] and 'next_cursor' not in late2.data and got(early2) == [ids['己']] and early2.data['items'][0]['overdue'] is False
          and got(fresh_late) == order(('甲', '乙', '丙')) and got(fresh_early) == [ids['己']]
          and all(is_error(r, 'INVALID_ARGUMENT') for r in tampered))

    # ---- saved pages of an older filter shape are obsolete (the owner-scoped handoff across turns: check_task_ingress)
    old_body = {'list_scope': 'team_tasks', 'status': None, 'due_before': None, 'limit': 5}
    new_body = {'v': ops.QUERY_VERSION, 'list_scope': 'team_tasks', 'statuses': ['blocked'], 'sort': 'due_asc', 'owner': None, 'due_after': None,
                'due_before': None, 'overdue': None}
    check('obsolete_saved_pages_fail_closed',
          _page_query(old_body) is None and _page_query({**old_body, 'v': 1, 'statuses': ['blocked'], 'sort': 'due_asc'}) is None
          and _page_query(new_body) == ops.ListQuery('team_tasks', ('blocked',)))

    # ---- the backend-written header always states the effective filters (also for an empty page)
    scope = L.context(LEADER).execution
    query = ops.ListQuery('team_tasks', ('blocked', 'in_progress'), OTHER, due['丙'], due['己'], True, 'due_desc', L.store.now())
    row = {'title': '甲', 'status': 'in_progress', 'due_at': due['甲'], 'owner': OTHER, 'channels': (), 'overdue': True}
    text = render_list(L.store, scope, {'rows': [row], 'first': True, 'more': False, 'query': query, 'cross': False})
    empty = render_list(L.store, scope, {'rows': [], 'first': True, 'more': False, 'cross': False,
                                         'query': ops.ListQuery('my_tasks', ('blocked', 'in_progress'))})
    unverified = render_list(L.store, scope, {'rows': [], 'first': False, 'more': False, 'cross': False,
                                              'query': ops.ListQuery('team_tasks', ('blocked',), OTHER)})
    history = render_list(L.store, scope, {'rows': [row], 'first': True, 'more': False, 'cross': False,
                                           'query': ops.ListQuery('team_tasks', tuple(sorted(HISTORY)))})
    check('header_states_status_owner_overdue_window_sort_and_the_default_exclusion',
          all(w in text for w in ('狀態：進行中、受阻（未含已完成與已取消）', f'負責人：<@{OTHER}>', '僅已逾期', '截止不早於：', '截止早於：', '由晚到早'))
          and '目前沒有符合條件的任務。' in empty and '狀態：進行中、受阻（未含已完成與已取消）' in empty
          and '狀態：進行中、受阻、已完成、已取消' in history and '未含已完成' not in history
          and text.count('未結案') == 0 and '負責人：已依指定負責人篩選' in unverified and f'<@{OTHER}>' not in unverified)


TESTS = {'update_task': t_update, 'record_task_progress': t_record, 'get_task_progress': t_progress, 'list_tasks': t_list}


async def walkthrough(root, modules):
    checks = []

    def check(name, ok):
        checks.append({'name': name, 'passed': bool(ok)} if ok else {'name': name, 'passed': False, 'recent_calls': TRACE[-4:]})

    async def guarded(label, fn):
        before = len(checks)
        try:
            await fn(Path(root) / label, modules, check)
        except Exception as exc:
            checks.append({'name': label + ':crashed', 'passed': False, 'error': type(exc).__name__ + ': ' + str(exc)[:300],
                           'recent_calls': TRACE[-4:]})
        if len(checks) == before:
            checks.append({'name': label + ':no_checks_ran', 'passed': False})
    if not modules:
        await guarded('loader', t_loader)
    for name in NAMES:
        if not modules or name in modules:
            await guarded(name, TESTS[name])
    if not modules:
        await guarded('combined', t_combined)
    return checks


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--module', type=Path, help='your ONE update_task.py / record_task_progress.py / get_task_progress.py / list_tasks.py')
    args = parser.parse_args(argv)
    modules = {}
    if args.module is not None:
        if args.module.stem not in TOOL_POLICY or not args.module.is_file():
            parser.error('--module must be an existing update_task.py, record_task_progress.py, get_task_progress.py or list_tasks.py')
        modules[args.module.stem] = args.module.resolve()
    with TemporaryDirectory(ignore_cleanup_errors=True) as root:
        checks = asyncio.run(walkthrough(root, modules))
    report = {'offline': True, 'network': False, 'module_under_test': sorted(modules) or 'fixtures_only',
              'production_task_tools_installed': sorted(task_tool_registry('meeting_ai.task_tools')[1]),
              'checks': checks, 'all_passed': all(c['passed'] for c in checks)}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['all_passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
