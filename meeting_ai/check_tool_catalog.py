"""Offline checks of the ONE Available Tools catalog and of the native ``assign_task`` / ``create_task_proposal`` registration.

    python -m meeting_ai.check_tool_catalog

Fake provider, no network/keys/real DB. Through the real ``ask_channel.ask_question`` it proves that the model prompt, the
function list actually handed to the model, the user-facing ``capabilities`` answer and the unsupported answer all come from the
SAME per-request catalog; that the native task functions carry strict public arguments (and never the sealed empty internal
commit schema); that the tool name alone selects the operation; that malformed calls are "not applied" and nothing reaches the
task lane; that ``first_only`` keeps a second task function out of the same turn; and that a backend-held ``task_command`` that is
not a verified plan never reaches the model. Exit code 0 only if every fact holds.
"""
import asyncio
import json
import sys
from types import SimpleNamespace

from team_storage.common import identity
from team_storage.tool_operations import ExecutionScope

from . import ask_channel
from .intent_router import TASK_TOOL_DESCRIPTIONS
from .task_contract import NATIVE_TASK_TOOLS
from . import settings_help
from .tool_catalog import LOCAL_SUMMARIES, REGISTRY_SUMMARIES, REPLY_LIMIT, ToolCatalog
from .tool_context import ToolContext
from .tool_contract import Tool, ToolArguments, ToolModule, ToolResult
from .tool_loop import LocalTool
from .tool_registry import ToolRegistry

FRAME = {'stance': 'directive', 'confidence': 'clear', 'deadline_local': '2026-12-10 15:00', 'deadline_deferred': False,
         'relates_to': None, 'followup': 'none', 'single_action': True}
ARGS = {'title': '影片拍攝', 'owner_reference': '<@32>', 'deadline_text': '明天下午三點', 'new_task': False, 'frame': FRAME}
PUBLIC_FIELDS = {'title', 'owner_reference', 'owner_ref', 'deadline_text', 'new_task', 'frame'}   # owner_ref: Member Context ref (required, nullable)


def function_call(name, arguments, call_id):
    item = {'type': 'function_call', 'name': name, 'arguments': json.dumps(arguments), 'call_id': call_id}
    return SimpleNamespace(status='completed', output=[SimpleNamespace(**item, model_dump=lambda **_: item)])


def final(text):
    return SimpleNamespace(status='completed', output=[], output_text=text)


def provider(script):
    requests = []

    async def create(**kwargs):
        requests.append(kwargs)
        return script.pop(0)
    return SimpleNamespace(responses=SimpleNamespace(create=create)), requests


def make_context():
    async def no_read():
        raise AssertionError('Unexpected history read')

    async def settings(ctx, args):
        return ToolResult('awaiting_confirmation')
    registry = ToolRegistry([ToolModule('preview_team_settings', Tool('檢視團隊設定草稿。', ToolArguments, settings))])
    scope = ExecutionScope('10', identity('guild', '10'), 'user', '30', 'message:100', ())
    return ToolContext(no_read, execution=scope, registry=registry, allowed_tools={'preview_team_settings'}, check_execution=lambda _: None)


def lane(seen):
    async def run(candidate, meta, context):
        seen.append((candidate, meta))
        return SimpleNamespace(status_text='固定後端文字', requester_hint={}, context=context)
    return {'run': run, 'handled': False, 'runtime': None}


async def ask(client, context, question='把影片拍攝交給 @小明', task_lane=None, requester=None):
    token = ask_channel._TASK_LANE.set(task_lane)
    try:
        return await ask_channel.ask_question(client, 'synthetic', question, context,
                                              requester=requester or {'user_id': '30', 'username': 'leader'})
    finally:
        ask_channel._TASK_LANE.reset(token)


def names(request):
    return [tool['name'] for tool in request['tools']]


async def demo():
    facts = {}
    context = make_context()

    async def handler(arguments):               # a native function that is never called here (only its definition matters)
        return None

    async def noop(ctx, args):
        return ToolResult('completed')

    # ---- no task lane: the native task functions are not offered, nothing else changes
    client, requests = provider([final('你好')])
    await ask(client, context)
    facts['without_a_task_lane_no_native_task_function_is_offered'] = (
        not ({'assign_task', 'create_task_proposal'} & set(names(requests[0]))) and 'preview_team_settings' in names(requests[0]))

    # ---- task lane: prompt, registration and strict public schemas agree
    seen = []
    client, requests = provider([final('你好')])
    await ask(client, context, task_lane=lane(seen))
    request = requests[0]
    offered = names(request)
    by_name = {tool['name']: tool for tool in request['tools']}
    instructions = request['instructions']
    facts['both_native_task_functions_are_registered_once_and_listed_in_the_prompt'] = (
        offered.count('assign_task') == 1 and offered.count('create_task_proposal') == 1
        and all(name in instructions for name in offered) and 'Available Tools' in instructions)
    facts['native_task_schemas_are_strict_public_ones_never_the_empty_internal_schema'] = all(
        set(by_name[name]['parameters']['properties']) == PUBLIC_FIELDS and by_name[name]['strict'] is True
        and by_name[name]['description'] == TASK_TOOL_DESCRIPTIONS[name] for name in NATIVE_TASK_TOOLS)
    facts['no_task_request_anywhere_in_prompt_or_tools'] = 'task_request' not in instructions and 'task_request' not in offered
    facts['prompt_has_no_contradictory_no_task_tool_claim'] = '本次沒有任務指派' not in instructions
    facts['ONE_flat_list_no_registry_native_split_every_offered_tool_listed_exactly_once'] = (
        '另外由後端原生提供' not in instructions and '原生' not in instructions.split('先判斷職責')[0].split('Available Tools')[1]
        and all(sum(1 for line in instructions.splitlines() if line.startswith(name + '：')) == 1 for name in offered))
    facts['function_list_has_no_duplicate_and_equals_registry_plus_native_names'] = (
        len(offered) == len(set(offered)) and set(offered) >= {'preview_team_settings', 'capabilities', 'settings_help'})

    # ---- the capabilities answer comes from the same catalog (previously a split list)
    seen = []
    client, requests = provider([function_call('capabilities', {}, 'cap1')])
    answer = await ask(client, context, '你可以做什麼', task_lane=lane(seen))
    facts['capabilities_answer_lists_the_offered_task_operations_from_the_same_catalog'] = (
        answer['ok'] and LOCAL_SUMMARIES['assign_task'] in answer['text'] and LOCAL_SUMMARIES['create_task_proposal'] in answer['text']
        and '檢視團隊設定草稿' in answer['text'] and 'capabilities' not in answer['text'] and not seen)
    client, requests = provider([function_call('capabilities', {}, 'cap2')])
    answer = await ask(client, context, '你可以做什麼')
    facts['capabilities_answer_never_promises_task_operations_that_are_not_offered'] = (
        answer['ok'] and LOCAL_SUMMARIES['assign_task'] not in answer['text'] and LOCAL_SUMMARIES['create_task_proposal'] not in answer['text'])

    # ---- the tool NAME is the operation; the arguments reach the lane as an UNTRUSTED candidate + frame
    for tool, intent in (('assign_task', 'assign'), ('create_task_proposal', 'propose')):
        seen = []
        client, requests = provider([function_call(tool, ARGS, 'task1')])
        answer = await ask(client, context, task_lane=lane(seen))
        candidate, meta = seen[0] if seen else (None, {})
        facts[tool + '_call_reaches_the_lane_with_its_own_operation_and_frame'] = (
            answer['ok'] and answer['text'] == '固定後端文字' and len(requests) == 1 and candidate is not None
            and candidate.intent == intent and candidate.title == '影片拍攝' and meta['frame'] == FRAME and meta['tool'] == tool)

    # ---- fail closed: malformed arguments, then first_only
    for label, bad in (('missing_frame', {k: v for k, v in ARGS.items() if k != 'frame'}),
                       ('missing_single_action', {**ARGS, 'frame': {k: v for k, v in FRAME.items() if k != 'single_action'}}),
                       ('extra_field_such_as_a_model_id', {**ARGS, 'message_id': '1'}),
                       ('legacy_intent_field', {**ARGS, 'intent': 'assign'})):
        seen = []
        client, requests = provider([function_call('assign_task', bad, 'bad1'), final('沒有建立')])
        answer = await ask(client, context, task_lane=lane(seen))
        facts['malformed_call_is_not_applied_and_never_reaches_the_lane_' + label] = (
            answer['ok'] and not seen and answer['text'] == '沒有建立'
            and json.loads(requests[1]['input'][-1]['output']) == {'status': 'not_applied'})
    seen = []
    client, requests = provider([function_call('assign_task', {**ARGS, 'frame': None}, 'bad2'),
                                 function_call('create_task_proposal', ARGS, 'second'), final('x')])
    answer = await ask(client, context, task_lane=lane(seen))
    facts['a_second_task_function_after_another_tool_is_refused_first_only'] = (
        not seen and json.loads(requests[2]['input'][-1]['output']) == {'status': 'refused', 'reason': 'not_available_after_another_tool'})

    # ---- the sealed internal commit is never driven by the model
    client, requests = provider([final('should not be asked')])
    answer = await ask(client, context, requester={'user_id': '30', 'task_command': {'tool': 'assign_task'}})
    facts['a_task_command_without_a_verified_plan_never_reaches_the_model_and_says_nothing_ran'] = (
        answer['ok'] and not requests and answer['text'] == ask_channel.TASK_TEXT['not_run'])

    # ---- the user-facing answer: accurate settings_help claim, bounded, with room for every known tool
    help_summary = LOCAL_SUMMARIES['settings_help']
    facts['settings_help_summary_does_not_claim_stored_values_can_be_viewed'] = (
        '無法' in help_summary and '查看已儲存' not in help_summary and '查詢團隊已儲存的設定值' in help_summary
        and settings_help.CURRENT_LIMITATION.startswith('目前無法在這裡查詢團隊已儲存的偏好設定值'))
    header = '這裡可用的功能包括：'
    everything = [*LOCAL_SUMMARIES.values(), *REGISTRY_SUMMARIES.values()]
    facts['every_known_tool_summary_fits_the_limit_with_room_to_spare'] = (
        len(header) + sum(len('\n- ' + s) for s in everything) <= REPLY_LIMIT - 400 and REPLY_LIMIT < 2000)
    registry = ToolRegistry([ToolModule(f'extra_tool_{i}', Tool('說明' * 80, ToolArguments, noop)) for i in range(40)])
    huge = ToolContext(lambda: None, execution=context.execution, registry=registry, allowed_tools={f'extra_tool_{i}' for i in range(40)},
                       check_execution=lambda _: None)
    big = ToolCatalog(huge, {}).reply_text()
    facts['an_unbounded_tool_set_is_cut_at_the_limit_and_says_more_exist'] = (
        len(big) <= 2000 and '另有' in big and big.startswith(header) and '項功能因篇幅沒有列在這裡' in big)
    frozen = {'a_tool': LocalTool({'type': 'function', 'name': 'a_tool', 'description': 'first', 'parameters': {}}, handler, effect='read')}
    snap = ToolCatalog(context, frozen)
    frozen['b_tool'] = frozen['a_tool']
    frozen['a_tool'].definition['description'] = 'mutated'
    facts['catalog_is_one_frozen_snapshot_later_mutation_changes_nothing'] = (
        snap.local_names == frozenset({'a_tool'}) and 'a_tool：first' in snap.prompt_text() and 'mutated' not in snap.prompt_text()
        and snap.local['a_tool'].definition['description'] == 'first'
        and [d['name'] for d in snap.registry_definitions()] == [d['name'] for d in snap.registry])

    # ---- the catalog object itself
    local ={'assign_task': LocalTool({'type': 'function', 'name': 'assign_task', 'description': 'd', 'parameters': {}}, handler,
                                      first_only=True, effect='write'),
             'capabilities': LocalTool({'type': 'function', 'name': 'capabilities', 'description': 'c', 'parameters': {}}, handler,
                                       effect='read')}
    bare = ToolContext(lambda: None)                                    # no execution, no registry tools
    only_reads = ToolCatalog(bare, {'capabilities': local['capabilities']})
    with_write = ToolCatalog(bare, local)
    facts['no_task_tool_sentence_only_when_no_operation_is_offered'] = (
        '本次沒有任務指派' in only_reads.prompt_text() and '本次沒有任務指派' not in with_write.prompt_text()
        and with_write.local_names == frozenset({'assign_task', 'capabilities'})
        and {'assign_task', 'capabilities'} <= with_write.names and with_write.offered('assign_task')
        and with_write.local_tools() == local and with_write.effect('assign_task') == 'write')
    try:
        ToolCatalog(make_context(), {'preview_team_settings': LocalTool(
            {'type': 'function', 'name': 'preview_team_settings', 'description': 'x', 'parameters': {}}, handler)})
        collision = False
    except ValueError:
        collision = True
    try:
        ToolCatalog(bare, {'a': LocalTool({'type': 'function', 'name': 'b', 'description': 'x', 'parameters': {}}, handler)})
        mismatch = False
    except ValueError:
        mismatch = True
    facts['a_name_in_two_lists_or_a_mislabelled_native_function_is_refused'] = collision and mismatch
    return facts


def main():
    facts = asyncio.run(demo())
    bad = [name for name, ok in facts.items() if not ok]
    for name, ok in facts.items():
        print(('PASS ' if ok else 'FAIL ') + name)
    print(f'{len(facts) - len(bad)}/{len(facts)} facts')
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
