"""Offline checks of the P50 task_request interface (schema + prompt contract).

    python -m meeting_ai.check_intent_router

P50 moved ALL natural-language interpretation of a task message into the model's native ``task_request`` call, so this
module no longer has a phrase table: the old relation-rule / hard-reject / trigger-word scenarios tested code that no longer
exists on the live path. What stays checkable offline is the interface itself: the strict schema (every property
required, closed objects), the frame enums (including the pause / resume follow-ups), the frame-less legacy compatibility,
the prompt contract (the model supplies the normalized deadline; the backend reads no wording) and the absence of wording
helpers in the module. The end-to-end behaviour (immediate leader assignment, follow-ups, ambiguity questions, proposals,
the check-mark control) is exercised through the real ``ask_channel`` request path by ``check_task_semantic`` and
``check_task_llm``. Exit code 0 only if every named check passes.
"""
import json
import sys

from . import intent_router
from .intent_router import DM_TEXT, TASK_ROUTE_INSTRUCTIONS, RouteTask, TaskFrame, candidate_from_route

OWN = '<@32>'
FRAME = {'stance': 'directive', 'confidence': 'clear', 'deadline_local': '2026-12-10 15:00', 'deadline_deferred': False,
         'relates_to': None, 'followup': 'none', 'single_action': True}
TASK = {'intent': 'assign', 'title': '影片拍攝', 'owner_reference': OWN, 'deadline_text': '明天下午三點', 'new_task': False}


def why(ok, *notes):
    return bool(ok), [str(n)[:160] for n in notes]


def routed_schema_is_strict_and_legacy_compatible():
    def nodes(schema):
        yield schema
        yield from schema.get('$defs', {}).values()
    new = RouteTask.model_json_schema()          # the parameters of the native task_request function (strict)
    for node in nodes(new):
        if node.get('type') == 'object' and (set(node['required']) != set(node['properties']) or node.get('additionalProperties') is not False):
            return False, 'non-strict object node'
    if set(new['properties']) != {'intent', 'title', 'owner_reference', 'deadline_text', 'new_task', 'frame'}:
        return False, 'property sets'
    legacy_task = {k: v for k, v in TASK.items() if k != 'deadline_text'} | {'deadline_text': None}
    with_task = RouteTask.model_validate_json(json.dumps(legacy_task))
    rejected = 0
    for bad in ({'intent': 'delete', 'title': None, 'owner_reference': None, 'deadline_text': None, 'new_task': False},
                {'intent': 'assign', 'title': None, 'owner_reference': None, 'deadline_text': None, 'new_task': False, 'x': 1},
                {'intent': 'assign', 'title': None, 'owner_reference': None, 'deadline_text': None}):
        try:
            RouteTask.model_validate_json(json.dumps(bad))
        except ValueError:
            rejected += 1
    return why(with_task.title == '影片拍攝' and with_task._legacy and rejected == 3, rejected)


def frame_enums_cover_pause_and_resume_and_stay_strict():
    schema = RouteTask.model_json_schema()['$defs']['TaskFrame']
    followups = set(schema['properties']['followup']['enum'])
    stances = set(schema['properties']['stance']['enum'])
    live = RouteTask.model_validate_json(json.dumps({**TASK, 'frame': FRAME}))
    try:
        RouteTask.model_validate_json(json.dumps({**TASK, 'frame': {**FRAME, 'followup': 'rewrite'}}))
        bad_enum = False
    except ValueError:
        bad_enum = True
    pause = RouteTask.model_validate_json(json.dumps({**TASK, 'frame': {**FRAME, 'followup': 'pause'}}))
    resume = RouteTask.model_validate_json(json.dumps({**TASK, 'frame': {**FRAME, 'followup': 'resume'}}))
    meta = candidate_from_route(live, model='m')[1]
    return why(followups == {'none', 'answer', 'correction', 'cancel', 'pause', 'resume'}
               and {'directive', 'suggestion', 'question', 'report', 'negation', 'quotation', 'hypothetical', 'other'} == stances
               and bad_enum and not live._legacy and pause.frame.followup == 'pause' and resume.frame.followup == 'resume'
               and meta['frame'] == FRAME and 'frame' not in candidate_from_route(
                   RouteTask.model_validate_json(json.dumps({**TASK, 'deadline_text': None})), model='m')[1],
               followups, meta)


def prompt_contract_makes_the_model_own_language():
    text = TASK_ROUTE_INSTRUCTIONS
    return why('deadline_local' in text and '後端不會解析原文期限' in text and 'followup=pause' in text and 'followup=resume' in text
               and '<@ID>' in text and 'single_action' in text and '關鍵字' not in text.replace('不需要固定句型或關鍵字', ''),
               len(text))


def no_wording_helpers_remain():
    gone = ('analyze', 'dm_blocks_task', 'is_read_request', 'ground_body', 'TRIGGER_WORDS', 'READ_ONLY', 'READ_LEADING')
    return why(not [n for n in gone if hasattr(intent_router, n)] and 'DM_TEXT' in intent_router.__all__ and DM_TEXT.startswith('私訊'),
               [n for n in gone if hasattr(intent_router, n)])


def frame_defaults_are_conservative():
    frame = TaskFrame.model_validate({k: v for k, v in FRAME.items() if k != 'single_action'})
    return why(frame.single_action is False, frame)


CHECKS = [
    ('task_request_schema_strict_and_legacy_candidates_parse', routed_schema_is_strict_and_legacy_compatible),
    ('frame_enums_include_pause_resume_and_reject_unknown_values', frame_enums_cover_pause_and_resume_and_stay_strict),
    ('prompt_contract_model_owns_deadline_followups_and_owner_text', prompt_contract_makes_the_model_own_language),
    ('no_wording_helper_remains_in_the_interface', no_wording_helpers_remain),
    ('missing_single_action_is_never_automatic', frame_defaults_are_conservative),
]


def verdict(value):
    if isinstance(value, tuple):
        return {'passed': bool(value[0]), ('note' if value[0] else 'why'): str(value[1])[:300]}
    return {'passed': bool(value)}


def main(argv=None):
    results = []
    for name, check in CHECKS:
        try:
            results.append({'name': name, **verdict(check())})
        except Exception as exc:   # type only; never message text or secrets
            results.append({'name': name, 'passed': False, 'error': type(exc).__name__})
    report = {'offline': True, 'network': False, 'checks': results, 'all_passed': all(c['passed'] for c in results)}
    print(json.dumps(report, ensure_ascii=True, indent=2))
    return 0 if report['all_passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
