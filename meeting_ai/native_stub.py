"""Offline check helper: a scripted MODEL for the native tool loop (tool_choice=auto).

Production has no routing/classification call any more; the model either answers in text or calls a function. The tracked
``check_*.py`` stubs were written as "route JSON" scripts. ``legacy_response`` keeps those scripts readable by translating the
route/answer/dialogue_act they describe into what a native model would return, so every assertion keeps its meaning:

  general / conversation_context / clarify_context  -> a direct text answer
  out_of_scope                                      -> the fixed refusal as a direct text answer
  capabilities                                      -> function_call capabilities
  team_identity / team_identity_self                -> function_call team_identity(about_requester)
  dialogue_act == settings_help (any route)         -> function_call settings_help
  tools                                             -> text (the caller scripts the real tool call itself)
"""
import json
from types import SimpleNamespace

from .routing import REFUSAL


def function_call(name, arguments=None, call_id='native_1'):
    item = {'type': 'function_call', 'name': name, 'arguments': json.dumps(arguments or {}), 'call_id': call_id}
    return SimpleNamespace(status='completed', output=[SimpleNamespace(**item, caller=None, model_dump=lambda **_: dict(item))],
                           output_text='')


def text(answer):
    return SimpleNamespace(status='completed', output=[], output_text=answer or 'ok')


def help_call(mode='which', fields=(), question_numbers=()):
    """The model's STRUCTURED settings_help choice (P50): a mode, canonical catalog keys, 1-based draft question numbers."""
    return function_call('settings_help', {'mode': mode, 'fields': list(fields), 'question_numbers': list(question_numbers)})


def legacy_response(route, answer='', dialogue_act='none'):
    """dialogue_act: 'none' | 'settings_help' (model unsure which item: mode=which) | a dict for a structured P50 choice:
    {'help': {'mode':..., 'fields':[...], 'question_numbers':[...]}} or {'control': 'pause'|'resume'|'list_pending'}."""
    if isinstance(dialogue_act, dict):
        if 'control' in dialogue_act:
            return function_call('conversation_control', {'action': dialogue_act['control']})
        return help_call(**dialogue_act.get('help', {}))
    if dialogue_act == 'settings_help':
        return help_call()
    if route == 'capabilities':
        return function_call('capabilities')
    if route in ('team_identity', 'team_identity_self'):
        return function_call('team_identity', {'about_requester': route == 'team_identity_self'})
    if route == 'out_of_scope':
        return text(REFUSAL)
    return text(answer)


def task_tool_for(task):
    """Scripted (legacy-shaped) task candidate -> the NATIVE function the model would call. The tool NAME is the operation:
    ``assign`` -> assign_task; ``propose`` -> create_task_proposal; ``clarify`` with ``frame.followup == 'answer'`` (completing the
    leader's own draft) -> assign_task; every other legacy intent (cancel / update / other clarify) -> create_task_proposal."""
    operation = task_operation(task.get('intent'), (task.get('frame') or {}).get('followup'))
    return 'assign_task' if operation == 'assign' else 'create_task_proposal'


def task_operation(intent, followup='none'):
    """The operation (``assign`` / ``propose``) a legacy scripted intent stands for under the native tool pair."""
    return 'assign' if intent == 'assign' or (intent == 'clarify' and followup in ('answer', 'choose_new')) else 'propose'


def task_arguments(task):
    """The PUBLIC native arguments of a scripted candidate: everything except the legacy ``intent`` (the tool name replaces it)."""
    return {key: value for key, value in task.items() if key != 'intent'}


def task_function_call(task, call_id='task_1'):
    """(tool name, function_call response) for a scripted candidate."""
    name = task_tool_for(task)
    return name, function_call(name, task_arguments(task), call_id)


def after_tool(items):
    """True when ``input`` already carries a function_call_output (the follow-up call of the loop)."""
    return any(isinstance(i, dict) and i.get('type') == 'function_call_output' for i in (items if isinstance(items, list) else ()))
