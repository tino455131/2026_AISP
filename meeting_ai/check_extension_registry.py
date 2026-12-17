"""Offline P44 acceptance check. Disposable synthetic DB and temporary one-file modules; no key, network or .env."""
import asyncio
import inspect
import json
import sys
from dataclasses import replace
from functools import partial
from importlib import invalidate_caches
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

from sqlite_api import SQLiteStore
from team_storage.access_policy import SourceAccessResult
from team_storage.common import identity
from team_storage.evidence import ProvenanceTracker, read_project_history
from team_storage.membership import observe_member
from team_storage.tool_operations import bind_operation, user_scope, validate_scope
from team_storage.tool_plan import PlannedCall, resolve_plan_step, save_plan
from . import ask_channel
from .evidence import observe_result_resources
from .tool_context import HISTORY_TOOL_NAME, PrivateAudience, ToolContext
from .tool_contract import Service, Tool, ToolArguments, ToolModule, ToolResult
from .settings_runtime import NAMES
from .settings_query_tools.get_team_setting import TOOL as QUERY
from .task_contract import TOOL_SERVICES
from .tool_extensions import (BACKEND_SERVICE_NAMES, BACKEND_TOOL_NAMES, ExtensionPolicy, build_catalog,
                              enable_planned_write, extend_context)
from .tool_loop import run_tool_loop
from .tool_registry import ToolRegistry
from .tools import DEFAULT_REGISTRY, execute_tool_result, tool_definitions

READ_BODY = "rows = await context.read_history()\n    return ToolResult('completed', {'message_count': len(rows)})"
SERVICE_BODY = "return await context.invoke_service('synthetic_read', {})"
WRITE_BODY = "return await context.invoke_service('synthetic_write', args.model_dump(mode='json'))"
BAD_ARGS = "class Bad(ToolArguments):\n    x: str = 'a'\n"
TITLE_ARGS = "class Title(ToolArguments):\n    title: str\n"


def source(name, *, body=READ_BODY, extra='', defs='', arguments='ToolArguments'):
    return ('from meeting_ai.tool_contract import Tool, ToolArguments, ToolModule, ToolResult\n' + defs
            + '\nasync def handle(context, args):\n    ' + body + '\n\nTOOL = ToolModule(' + repr(name)
            + ", Tool('Synthetic extension.', " + arguments + ', handle' + extra + '))\n')


def read_service_extra(): return ", requires=(('synthetic_read', 1),)"


def call(name, args, call_id):
    payload = {'type': 'function_call', 'name': name, 'arguments': json.dumps(args), 'call_id': call_id}
    return SimpleNamespace(status='completed', output=[SimpleNamespace(**payload, model_dump=lambda **_: payload)])


async def run(directory):
    legacy = SQLiteStore(directory / 'synthetic.sqlite3'); store = legacy.team
    team = store.configure_team('10', '30'); observe_member(store, '10', '31', active=True)
    legacy.save_message(1, 10, 20, 30, 'Synthetic project discussion', '2026-12-09T00:00:00Z')
    store.history_version_snapshot('10', '20')
    channel = identity(team, 'channel', '20')
    scope = user_scope(store, guild_id='10', actor_id='30', event_key='message:100', source_ids=[channel])

    async def grant(ids):
        return SourceAccessResult('allow', authorized_source_ids=ids)

    def new_context(*, allowed=(HISTORY_TOOL_NAME,), execution=True, **overrides):
        trace = ProvenanceTracker(team)
        trace.observe(read_project_history(store, 10, 20))
        async def history(current_trace):
            snapshot = read_project_history(store, 10, 20); current_trace.observe(snapshot)
            return list(snapshot.messages)
        base = dict(scoped_history=history, allowed_tools=frozenset(allowed), provenance=trace)
        if execution:
            base.update(execution=scope, check_execution=partial(validate_scope, store),
                        bind_operation=partial(bind_operation, store), authorize_sources=grant,
                        resolve_operation=partial(resolve_plan_step, store),
                        observe_resources=partial(observe_result_resources, store))
        return ToolContext(partial(history, trace), **{**base, **overrides})

    commits = []
    async def read_service(invocation, payload):
        return ToolResult('completed', {'service_count': len(await invocation.read_history())})
    async def write_service(invocation, payload):
        commits.append(payload['title'])
        return ToolResult('completed', {'saved': True})
    services = {'synthetic_read': Service(1, 'read', read_service, resource_results=False),
                'synthetic_write': Service(1, 'write', write_service, resource_results=False)}

    sys.path.insert(0, str(directory))
    def package(files):
        name = 'p44_ext_' + uuid4().hex
        folder = directory / name; folder.mkdir(); (folder / '__init__.py').write_text('', encoding='utf-8')
        for file, text in files.items():
            (folder / (file + '.py')).write_text(text, encoding='utf-8')
        invalidate_caches()
        return name

    def policy_for(files, **kwargs):
        return ExtensionPolicy(package=package(files), services=kwargs.pop('services', services), **kwargs)

    def rejected(files, base=DEFAULT_REGISTRY, **kwargs):
        catalog = build_catalog(policy_for(files, **kwargs), base)
        return catalog.registry is base and not catalog.read_tools and not catalog.write_tools

    names = lambda context: {d['name'] for d in tool_definitions(context)}   # noqa: E731
    checks = {}
    try:
        # 1. One file => discovered and offered in the real native loop; services only via backend policy.
        ok_files = {'ext_count': source('ext_count'),
                    'ext_service': source('ext_service', body=SERVICE_BODY, extra=read_service_extra())}
        policy = policy_for(ok_files)
        context = extend_context(new_context(), policy)
        checks['one_file_read_offered'] = names(context) == {HISTORY_TOOL_NAME, 'ext_count', 'ext_service'}
        checks['native_history_unchanged_without_package'] = (
            extend_context(new_context(), ExtensionPolicy(package=package({}))).allowed_tools == {HISTORY_TOOL_NAME})
        exchanges = []
        async def model(**kwargs):
            exchanges.append(kwargs)
            steps = {1: call('ext_count', {}, 'p_1'), 2: call('ext_service', {}, 'p_2')}
            return steps.get(len(exchanges)) or SimpleNamespace(status='completed', output=[], output_text='done')
        answer = await run_tool_loop(SimpleNamespace(responses=SimpleNamespace(create=model)),
                                     {'model': 'synthetic', 'store': False}, context, 'Count it')
        outputs = [json.loads(e['input'][-1]['output']) for e in exchanges[1:]]
        checks['native_loop_executes_one_file_and_service'] = (
            answer.text == 'done' and answer.used_tools == ('ext_count', 'ext_service') and len(exchanges) == 3
            and outputs[0]['data'] == {'message_count': 1} and outputs[1]['data'] == {'service_count': 1}
            and exchanges[1]['input'][-1]['call_id'] == 'p_1' and answer.read_only
            and {t['name'] for t in exchanges[0]['tools']} == {HISTORY_TOOL_NAME, 'ext_count', 'ext_service'})

        # 2. Scope gates: nothing is exposed without a valid trusted scope, history, actor, mode or non-private audience.
        no_scope = extend_context(new_context(execution=False), policy)
        no_history = extend_context(new_context(allowed=()), policy)
        ptc = extend_context(new_context(mode='ptc'), policy)
        scheduler = extend_context(new_context(), ExtensionPolicy(package=policy.package, services=services,
                                                                  actor_kinds={'scheduler'}))
        private = new_context()
        private = extend_context(replace(private, private_audience=PrivateAudience(scope, private.provenance)), policy)
        checks['scope_gates_fail_closed'] = (
            names(no_scope) == {HISTORY_TOOL_NAME} and no_history.allowed_tools == frozenset()
            and ptc.registry is None and scheduler.registry is None and 'ext_service' not in private.allowed_tools
            and {'ext_count'} <= private.allowed_tools)

        # 3. Fail-closed package rejections (atomic: base registry returned unchanged).
        checks['rejects_bad_schema'] = rejected({'bad': source('bad_schema', defs=BAD_ARGS, arguments='Bad')})
        checks['rejects_unknown_service'] = rejected({'u': source('ext_u', extra=", requires=(('nope', 1),)")})
        checks['rejects_version_mismatch'] = rejected({'v': source('ext_v', body=SERVICE_BODY, extra=", requires=(('synthetic_read', 2),)")})
        checks['rejects_duplicate_name'] = rejected({'a': source('ext_same'), 'b': source('ext_same')})
        checks['rejects_native_name'] = rejected({'n': source(HISTORY_TOOL_NAME)})
        checks['rejects_local_tool_name'] = rejected({'l': source('capabilities')})
        checks['rejects_read_with_write_service'] = rejected({'r': source('ext_r', body=WRITE_BODY, extra=", requires=(('synthetic_write', 1),)")})
        checks['rejects_mode_outside_policy'] = rejected({'m': source('ext_m', extra=", modes={'direct', 'ptc'}")})
        checks['rejects_actor_outside_policy'] = rejected({'s': source('ext_s', extra=", actor_kinds={'scheduler'}")})
        checks['rejects_unapproved_write'] = rejected({'w': source('ext_w', body=WRITE_BODY, defs=TITLE_ARGS, arguments='Title',
            extra=", effect='write', retry_safe=True, requires=(('synthetic_write', 1),)")})
        checks['rejects_long_description'] = rejected({'d': source('ext_d').replace('Synthetic extension.', 'x' * 601)})
        checks['rejects_missing_tool_export'] = rejected({'e': 'VALUE = 1\n'})
        checks['rejects_import_error'] = rejected({'i': 'raise RuntimeError("private detail")\n'})
        base_writer = ToolRegistry([ToolModule('base_write', Tool('Base write', ToolArguments, write_service, effect='write',
            retry_safe=True, requires=(('synthetic_write', 1),)))], service_versions={'synthetic_write': 1})
        checks['rejects_service_colliding_with_base'] = rejected({'ok': source('ext_ok')}, base=base_writer)
        try:
            ToolRegistry([ToolModule('bad_effect', Tool('x', ToolArguments, read_service, requires=(('synthetic_write', 1),)))],
                         service_versions={'synthetic_write': (1, 'write')})
            checks['registry_load_time_effect_check'] = False
        except Exception:
            checks['registry_load_time_effect_check'] = True

        # 4. Writes: preapproved, never offered by extend_context, only through a trusted saved plan.
        write_files = {'ext_write': source('ext_write', body=WRITE_BODY, defs=TITLE_ARGS, arguments='Title',
            extra=", effect='write', retry_safe=True, requires=(('synthetic_write', 1),)")}
        write_policy = policy_for(write_files, write_tools={'ext_write'})
        catalog = build_catalog(write_policy, DEFAULT_REGISTRY)
        plain = extend_context(new_context(), write_policy, catalog)
        denied = await execute_tool_result('ext_write', '{"title":"Report"}', plain)
        plan = save_plan(store, scope, 'p44_workflow', [PlannedCall.from_arguments('report', 'ext_write', {'title': 'Report'})])
        planned = enable_planned_write(replace(plain, plan=plan), catalog, 'ext_write')
        done = await execute_tool_result('ext_write', '{"title":"Report"}', planned)
        try:
            enable_planned_write(plain, catalog, 'ext_write'); no_plan_ok = False
        except Exception:
            no_plan_ok = True
        checks['write_only_in_planned_workflow'] = (
            catalog.write_tools == {'ext_write'} and 'ext_write' not in names(plain) and denied.error_code == 'TOOL_NOT_AVAILABLE'
            and no_plan_ok and done.status == 'completed' and commits == ['Report'] and 'ext_write' in names(planned))

        # 4b. Reviewer hardening: reserved names/services, stale catalogs, bound plans, plan/scope matching.
        reserved = ('assign_task', 'draft_team_settings', 'apply_team_settings', 'create_task_proposal', 'list_tasks',
                    'update_task', 'search_project_history')
        checks['backend_names_always_reserved'] = (
            all(rejected({'r': source(n)}) for n in reserved)
            and all(rejected({'r': source(n)}, reserved_names=frozenset()) for n in reserved)
            and set(NAMES) | set(TOOL_SERVICES) <= BACKEND_TOOL_NAMES
            and set(NAMES.values()) | set(TOOL_SERVICES.values()) | {'team_settings_read'} == BACKEND_SERVICE_NAMES)
        def invalid_policy(**kwargs):
            try:
                ExtensionPolicy(package='x', **kwargs); return False
            except ValueError:
                return True
        shadow = Service(1, 'read', read_service, resource_results=False)
        checks['policy_rejects_service_shadowing_and_reserved_writes'] = (
            all(invalid_policy(services={n: shadow}) for n in BACKEND_SERVICE_NAMES)
            and invalid_policy(write_tools={'assign_task'}))
        catalog_ok = build_catalog(policy, DEFAULT_REGISTRY)
        def raises(fn):
            try:
                fn(); return False
            except Exception:
                return True
        other_registry = ToolRegistry([ToolModule('other_read', Tool('Other', ToolArguments, read_service))])
        checks['stale_or_unrelated_catalog_rejected'] = (
            raises(lambda: extend_context(new_context(), ExtensionPolicy(package=policy.package, services=services), catalog_ok))
            and raises(lambda: extend_context(new_context(registry=other_registry), policy, catalog_ok))
            and extend_context(new_context(), policy, catalog_ok).registry is catalog_ok.registry)
        aliased = new_context(services={'synthetic_read': Service(1, 'read', read_service, resource_results=False)})
        checks['service_override_not_exposed'] = extend_context(aliased, policy).registry is None
        scope_b = user_scope(store, guild_id='10', actor_id='30', event_key='message:101', source_ids=[channel])
        plan_a = save_plan(store, scope, 'p44_bound', [PlannedCall.from_arguments('draft', 'draft_team_settings', {})])
        bound = extend_context(replace(new_context(), plan=plan_a, resolve_operation=partial(resolve_plan_step, store)), policy)
        checks['bound_write_plan_gets_no_extension_reads'] = (
            bound.registry is None and names(bound) == {HISTORY_TOOL_NAME}
            and extend_context(replace(new_context(), planned_step='draft'), policy).registry is None)
        wrong_tool = save_plan(store, scope, 'p44_other', [PlannedCall.from_arguments('x', 'other_tool', {})])
        foreign = save_plan(store, scope_b, 'p44_workflow', [PlannedCall.from_arguments('report', 'ext_write', {'title': 'Report'})])
        write_ctx = extend_context(new_context(), write_policy, catalog)
        prebound = replace(write_ctx, plan=plan, services={'synthetic_write': services['synthetic_write']})
        checks['enable_write_requires_matching_plan_scope_and_services'] = (
            raises(lambda: enable_planned_write(replace(write_ctx, plan=wrong_tool), catalog, 'ext_write'))
            and raises(lambda: enable_planned_write(replace(write_ctx, plan=foreign), catalog, 'ext_write'))
            and raises(lambda: enable_planned_write(prebound, catalog, 'ext_write'))
            and raises(lambda: enable_planned_write(replace(write_ctx, plan=plan), build_catalog(write_policy, other_registry), 'ext_write'))
            and 'ext_write' in names(enable_planned_write(replace(write_ctx, plan=plan), catalog, 'ext_write')))

        # 4c. P40/TOOL12 stays reserved; implicit DM draft plan keeps ONLY service-free scoped reads.
        checks['p40_get_team_setting_reserved'] = (
            rejected({'g': source('get_team_setting')}) and invalid_policy(services={'team_settings_read': shadow})
            and QUERY.name in BACKEND_TOOL_NAMES and {s for s, _ in QUERY.tool.requires} <= BACKEND_SERVICE_NAMES)
        draft_plan = save_plan(store, scope, 'team_settings_draft', [PlannedCall.from_arguments('draft', 'draft_team_settings', {})])
        foreign_draft = save_plan(store, scope_b, 'team_settings_draft', [PlannedCall.from_arguments('draft', 'draft_team_settings', {})])
        draft_service = {'team_settings_draft': Service(1, 'write', write_service, private_control=True)}
        def dm_context(**overrides):
            base = new_context()
            fields = dict(private_audience=PrivateAudience(scope, base.provenance), services=draft_service, plan=draft_plan,
                          resolve_operation=partial(resolve_plan_step, store))
            return replace(base, **{**fields, **overrides})
        chat = {'delivery': 'private', 'source_channel_id': '20'}
        offered = extend_context(dm_context(), policy, requester=chat)
        checks['implicit_dm_draft_plan_keeps_scoped_reads'] = (
            offered.allowed_tools == {HISTORY_TOOL_NAME, 'ext_count'} and set(offered.services) == {'team_settings_draft'}
            and offered.plan is draft_plan and offered.private_audience is not None and 'ext_service' not in names(offered))
        locked = [
            extend_context(dm_context(), policy, requester={**chat, 'settings_reply': True}),
            extend_context(dm_context(), policy, requester={**chat, 'settings_questions': ['f']}),
            extend_context(dm_context(), policy, requester={**chat, 'task_command': {'kind': 'assign'}}),
            extend_context(dm_context(), policy, requester={'delivery': 'private', 'source_channel_id': ''}),
            extend_context(dm_context(), policy),
            extend_context(dm_context(private_audience=None), policy, requester=chat),
            extend_context(dm_context(services={**draft_service, **services}), policy, requester=chat),
            extend_context(dm_context(plan=plan_a), policy, requester=chat),
            extend_context(dm_context(plan=foreign_draft), policy, requester=chat),
            extend_context(dm_context(planned_step='draft'), policy, requester=chat),
            extend_context(replace(dm_context(), allowed_tools=frozenset()), policy, requester=chat)]
        checks['other_bound_writes_stay_locked'] = all(c.registry is None for c in locked)

        # 5. Wiring: the shared final hook is on the production path used by both channel and DM lanes.
        checks['shared_run_hook_installed'] = 'extend_context(' in inspect.getsource(ask_channel.run)
    finally:
        sys.path.remove(str(directory))
    return checks


def main():
    with TemporaryDirectory(prefix='aisp-p44-') as directory:
        result = asyncio.run(run(Path(directory)))
    print(json.dumps(result, indent=2, ensure_ascii=True))
    return 0 if result and all(result.values()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
