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


def legacy_response(route, answer='', dialogue_act='none'):
    if dialogue_act == 'settings_help':
        return function_call('settings_help')
    if route == 'capabilities':
        return function_call('capabilities')
    if route in ('team_identity', 'team_identity_self'):
        return function_call('team_identity', {'about_requester': route == 'team_identity_self'})
    if route == 'out_of_scope':
        return text(REFUSAL)
    return text(answer)


def after_tool(items):
    """True when ``input`` already carries a function_call_output (the follow-up call of the loop)."""
    return any(isinstance(i, dict) and i.get('type') == 'function_call_output' for i in (items if isinstance(items, list) else ()))
