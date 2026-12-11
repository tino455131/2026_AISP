"""Offline P07 acceptance demo. Only disposable synthetic data; no key or network."""
import asyncio
from dataclasses import replace
from functools import partial
from importlib import invalidate_caches
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

from sqlite_api import SQLiteStore
from team_storage import TeamStore
from team_storage.common import identity
from team_storage.membership import observe_member
from team_storage.evidence import ProvenanceTracker, read_project_history
from team_storage.access_policy import SourceAccessResult
from team_storage.tool_operations import user_scope, validate_scope, bind_operation
from team_storage.tool_plan import PlannedCall, save_plan, load_plan, resolve_plan_step
from .tool_context import ToolContext
from .tool_contract import Tool, ToolArguments, ToolModule, ToolResult, Service
from .tool_registry import load_registry, ToolRegistry
from .tools import execute_tool_result, DEFAULT_REGISTRY
from .tool_loop import run_tool_loop
from .evidence import observe_result_resources


class Assignment(ToolArguments):
    title: str


async def assign_example(context, args):
    return await context.invoke_service('assignment_demo', args.model_dump(mode='json'))


async def wait_example(context, args):
    return ToolResult('awaiting_confirmation', {'message': 'Synthetic preview only'})


def response_call(name, args, call_id):
    payload = {'type': 'function_call', 'name': name, 'arguments': json.dumps(args), 'call_id': call_id}
    return SimpleNamespace(status='completed', output=[SimpleNamespace(**payload, model_dump=lambda **_: payload)])


async def run_demo(directory):
    legacy = SQLiteStore(directory / 'synthetic.sqlite3'); store = legacy.team
    team = store.configure_team('10', '30'); observe_member(store, '10', '31', active=True)
    for mid, channel in ((1, 20), (2, 21)):
        legacy.save_message(mid, 10, channel, 30, 'Synthetic project discussion', '2026-12-09T00:00:00Z')
        store.history_version_snapshot('10', str(channel))
    a, b = (identity(team, 'channel', str(n)) for n in (20, 21))
    scope = user_scope(store, guild_id='10', actor_id='30', event_key='message:100', source_ids=[a, b])

    async def grant(ids):
        return SourceAccessResult('allow', authorized_source_ids=ids)

    def new_context(registry, names, channels=(20,)):
        trace = ProvenanceTracker(team)
        for channel in channels:
            trace.observe(read_project_history(store, 10, channel))
        async def history(current_trace):
            snapshot = read_project_history(store, 10, 20); current_trace.observe(snapshot)
            return list(snapshot.messages)
        return ToolContext(partial(history,trace), scoped_history=history, execution=scope, allowed_tools=frozenset(names), registry=registry,
            check_execution=partial(validate_scope, store), bind_operation=partial(bind_operation, store),
            authorize_sources=grant, provenance=trace, resolve_operation=partial(resolve_plan_step, store),
            observe_resources=partial(observe_result_resources, store))

    # Baseline has a preapproved empty package. Only one tool file is added.
    package = 'p07_extension_' + uuid4().hex
    folder = directory / package; folder.mkdir(); (folder / '__init__.py').write_text('', encoding='utf-8')
    sys.path.insert(0, str(directory))
    try:
        baseline = load_registry(package, base=DEFAULT_REGISTRY)
        shutil.copyfile(Path(__file__).with_name('tool_examples') / 'count_discussion.py', folder / 'count_discussion.py')
        invalidate_caches(); extension = load_registry(package, base=DEFAULT_REGISTRY)
        read = await execute_tool_result('count_discussion_messages', '{}', new_context(extension, extension.tools))
        history_result = await execute_tool_result('get_current_channel_history', '{}', new_context(extension, extension.tools))
        single_module = (set(extension.tools)-set(baseline.tools)=={'count_discussion_messages'}
                         and read.status=='completed' and read.data=={'message_count':1}
                         and history_result.status=='completed' and len(history_result.data['messages'])==1)
    finally:
        sys.path.remove(str(directory))

    module = ToolModule('assign_demo', Tool('Synthetic project assignment', Assignment, assign_example,
        effect='write', retry_safe=True, requires=(('assignment_demo', 1),)))
    registry = ToolRegistry([module], service_versions={'assignment_demo': 1})
    committed = []
    async def writer(invocation, payload):
        task = await asyncio.to_thread(store.assign_task, team, invocation.execution.actor_id,
            payload['title'], 'Synthetic only', '31', '2099-12-10T10:00:00Z', source_ids=[a],
            assignment_event_key=invocation.operation.key, operation_digest=invocation.operation.request_digest,
            provenance=invocation.provenance)
        committed.append(task['id'])
        return ToolResult('completed', {'task_id': task['id']}, resource_ids=(task['id'],))
    service = Service(1, 'write', writer)
    calls = [PlannedCall.from_arguments('report', 'assign_demo', {'title': 'Report'})]
    plan = save_plan(store, scope, 'demo_assignment', calls)
    context = replace(new_context(registry, registry.tools), services={'assignment_demo': service}, plan=plan)
    first = await execute_tool_result('assign_demo', '{"title":"Report"}', context)
    # New request, different observed set and different provider call ID: same named operation.
    again = replace(new_context(registry, registry.tools, (20, 21)), services={'assignment_demo': service},
                    plan=load_plan(TeamStore(store.path), scope, 'demo_assignment'))
    second = await execute_tool_result('assign_demo', '{"title":"Report"}', again)
    denied = await execute_tool_result('assign_demo', '{"title":"Report"}', replace(again, allowed_tools=frozenset()))
    with store.connection() as c:
        task_count = c.execute('SELECT count(*) FROM tasks').fetchone()[0]

    waiting = ToolRegistry([ToolModule('preview_demo', Tool('Synthetic confirmation', ToolArguments, wait_example))])
    wait_ctx = new_context(waiting, waiting.tools)
    model_calls = []
    async def model(**kwargs):
        model_calls.append(kwargs)
        if len(model_calls) != 1:
            raise AssertionError('A waiting result must not request more model output')
        return response_call('preview_demo', {}, 'provider_wait_1')
    stopped = await run_tool_loop(SimpleNamespace(responses=SimpleNamespace(create=model)),
        {'model': 'synthetic', 'store': False}, wait_ctx, 'Prepare preview')
    # Two rounds exercise call-ID matching and result envelopes without any external API.
    exchanges = []
    async def read_model(**kwargs):
        exchanges.append(kwargs)
        if len(exchanges) == 1:
            return response_call('count_discussion_messages', {}, 'provider_read_2')
        return SimpleNamespace(status='completed', output=[], output_text='One saved discussion message')
    answer = await run_tool_loop(SimpleNamespace(responses=SimpleNamespace(create=read_model)),
        {'model': 'synthetic', 'store': False}, new_context(extension, extension.tools), 'Count discussions')
    output = exchanges[-1]['input'][-1]
    return {
        'single_module_loaded_and_executed': single_module,
        'named_plan_retry_has_one_task': first.status == second.status == 'completed' and first.data == second.data and task_count == 1,
        'unauthorized_call_has_no_write': denied.error_code == 'TOOL_NOT_AVAILABLE' and len(committed) == 2,
        'confirmation_stops_model_loop': stopped.result.status == 'awaiting_confirmation' and len(model_calls) == 1,
        'multi_round_output_matches_call': bool(answer.text) and output['call_id'] == 'provider_read_2' and json.loads(output['output'])['status'] == 'completed',
    }


def main():
    with TemporaryDirectory(prefix='aisp-p07-') as directory:
        result = asyncio.run(run_demo(Path(directory)))
    print(json.dumps(result, indent=2, ensure_ascii=True))
    return 0 if all(result.values()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
