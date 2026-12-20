"""Offline checks of the P50 native ``assign_task`` / ``create_task_proposal`` interface (schema + prompt contract).

    python -m meeting_ai.check_intent_router

P50 moved ALL natural-language interpretation of a task message into the model's native task function calls, so this module
has no phrase table. What stays checkable offline is the interface itself: the strict public schemas (every property required,
closed objects, no ids/sources/intent), the frame enums (including the pause / resume follow-ups), the tool NAME as the only
operation selector, the sealed empty INTERNAL commit schemas (never offered to the model), the prompt contract (the model supplies
the normalized deadline; the backend reads no wording) and the absence of wording helpers and of ``task_request`` in the live
modules. The end-to-end behaviour is exercised through the real ``ask_channel`` request path by ``check_task_semantic`` and
``check_task_llm``. Exit code 0 only if every named check passes.
"""
import json
import sys
from pathlib import Path

from . import intent_router, task_contract
from .intent_router import DM_TEXT, TASK_TOOL_DESCRIPTIONS, TASK_TOOL_INSTRUCTIONS, TaskFrame, candidate_from_native
from .task_contract import (ARGUMENTS, NATIVE_TASK_TOOLS, AssignTaskArgs, AssignTaskCommit, CreateTaskProposalArgs,
                            CreateTaskProposalCommit)

OWN = '<@32>'
FRAME = {'stance': 'directive', 'confidence': 'clear', 'deadline_local': '2026-12-10 15:00', 'deadline_deferred': False,
         'relates_to': None, 'followup': 'none', 'single_action': True}
ARGS = {'title': '影片拍攝', 'owner_reference': OWN, 'deadline_text': '明天下午三點', 'new_task': False, 'frame': FRAME}
PUBLIC_FIELDS = {'title', 'owner_reference', 'owner_ref', 'deadline_text', 'new_task', 'frame'}   # owner_ref: Member Context ref (required, nullable on the wire)


def why(ok, *notes):
    return bool(ok), [str(n)[:160] for n in notes]


def nodes(schema):
    yield schema
    yield from schema.get('$defs', {}).values()


def public_schemas_are_strict_and_carry_no_ids_or_intent():
    for tool, (_operation, schema_class) in NATIVE_TASK_TOOLS.items():
        schema = schema_class.model_json_schema()
        for node in nodes(schema):
            if node.get('type') == 'object' and (set(node['required']) != set(node['properties'])
                                                  or node.get('additionalProperties') is not False):
                return False, tool + ': non-strict object node'
        if set(schema['properties']) != PUBLIC_FIELDS:
            return False, tool + ': property set'
        frame = schema['$defs']['TaskFrame']['properties']
        forbidden = {'intent', 'source_id', 'source_ids', 'message_id', 'evidence_id', 'evidence_ids', 'proposal_id', 'version',
                     'idempotency_key', 'actor_id', 'team_id', 'task_id'}
        if forbidden & (set(schema['properties']) | set(frame)):
            return False, tool + ': forbidden property'
    rejected = 0
    for bad in ({**ARGS, 'x': 1}, {k: v for k, v in ARGS.items() if k != 'frame'}, {**ARGS, 'frame': None},
                {**ARGS, 'intent': 'assign'}, {**ARGS, 'frame': {k: v for k, v in FRAME.items() if k != 'single_action'}},
                {**ARGS, 'new_task': 'false'}):
        for schema_class in (AssignTaskArgs, CreateTaskProposalArgs):
            try:
                schema_class.model_validate_json(json.dumps(bad))
            except ValueError:
                rejected += 1
    return why(rejected == 12, rejected)


def frame_enums_cover_pause_and_resume_and_stay_strict():
    schema = AssignTaskArgs.model_json_schema()['$defs']['TaskFrame']
    followups = set(schema['properties']['followup']['enum'])
    stances = set(schema['properties']['stance']['enum'])
    live = AssignTaskArgs.model_validate_json(json.dumps(ARGS))
    try:
        AssignTaskArgs.model_validate_json(json.dumps({**ARGS, 'frame': {**FRAME, 'followup': 'rewrite'}}))
        bad_enum = False
    except ValueError:
        bad_enum = True
    pause = CreateTaskProposalArgs.model_validate_json(json.dumps({**ARGS, 'frame': {**FRAME, 'followup': 'pause'}}))
    resume = CreateTaskProposalArgs.model_validate_json(json.dumps({**ARGS, 'frame': {**FRAME, 'followup': 'resume'}}))
    meta = candidate_from_native('assign_task', live, model='m')[1]
    return why(followups == {'none', 'answer', 'correction', 'cancel', 'pause', 'resume',
                             'clarify_new_or_update', 'clarify_missing', 'choose_new', 'choose_existing'}
               and {'directive', 'suggestion', 'question', 'report', 'negation', 'quotation', 'hypothetical', 'other'} == stances
               and bad_enum and pause.frame.followup == 'pause' and resume.frame.followup == 'resume'
               and meta['frame'] == FRAME and meta['tool'] == 'assign_task', followups, meta)


def tool_name_alone_selects_the_operation():
    assign, proposal = AssignTaskArgs.model_validate_json(json.dumps(ARGS)), CreateTaskProposalArgs.model_validate_json(json.dumps(ARGS))
    a, _ = candidate_from_native('assign_task', assign, model='m')
    p, _ = candidate_from_native('create_task_proposal', proposal, model='m')
    errors = 0
    for tool, wrong in (('assign_task', proposal), ('create_task_proposal', assign), ('task_request', assign)):
        try:
            candidate_from_native(tool, wrong, model='m')
        except (TypeError, KeyError):
            errors += 1
    return why((a.intent, p.intent) == ('assign', 'propose') and a.title == p.title == '影片拍攝' and errors == 3,
               a.intent, p.intent, errors)


def internal_commit_schemas_are_empty_and_separate():
    """The registry modules keep EMPTY arguments (a backend-saved plan binds everything); they are different classes from the
    public ones, so the empty schema can never be what the model is offered."""
    empty = all(not cls.model_fields for cls in (AssignTaskCommit, CreateTaskProposalCommit))
    separate = (ARGUMENTS == {'assign_task': AssignTaskCommit, 'create_task_proposal': CreateTaskProposalCommit}
                and AssignTaskCommit is not AssignTaskArgs and CreateTaskProposalCommit is not CreateTaskProposalArgs
                and set(NATIVE_TASK_TOOLS) == set(ARGUMENTS))
    return why(empty and separate, empty, separate)


def prompt_contract_makes_the_model_own_language():
    text = TASK_TOOL_INSTRUCTIONS
    descriptions = ' '.join(TASK_TOOL_DESCRIPTIONS.values())
    return why('deadline_local' in text and '後端不會解析原文期限' in text and 'followup=pause' in text and 'followup=resume' in text
               and '<@ID>' in text and 'single_action' in text and 'assign_task' in text and 'create_task_proposal' in text
               and set(TASK_TOOL_DESCRIPTIONS) == set(NATIVE_TASK_TOOLS) and 'update_task' in descriptions
               and '絕不會立即建立正式任務' in TASK_TOOL_DESCRIPTIONS['create_task_proposal']
               and '關鍵字' not in text.replace('不需要固定句型或關鍵字', ''), len(text))


def no_wording_helpers_or_task_request_remain():
    gone = ('analyze', 'dm_blocks_task', 'is_read_request', 'ground_body', 'TRIGGER_WORDS', 'READ_ONLY', 'READ_LEADING',
            'RouteTask', 'TASK_ROUTE_INSTRUCTIONS', 'candidate_from_route')
    root = Path(__file__).resolve().parent
    live = [name for name in ('ask_channel.py', 'intent_router.py', 'task_contract.py', 'task_semantic.py', 'task_nl_runtime.py',
                              'task_runtime.py', 'task_services.py', 'tool_extensions.py', 'tool_catalog.py', 'routing.py',
                              'prompts/core.md')
            if 'task_request' in (root / name).read_text(encoding='utf-8')]
    return why(not [n for n in gone if hasattr(intent_router, n)] and 'DM_TEXT' in intent_router.__all__
               and DM_TEXT.startswith('私訊') and not live and not hasattr(task_contract, 'RouteTask'), live)


def missing_single_action_is_rejected_never_automatic():
    try:
        TaskFrame.model_validate({k: v for k, v in FRAME.items() if k != 'single_action'})
    except ValueError:
        return why(True)
    return why(False, 'single_action defaulted')


CHECKS = [
    ('public_native_schemas_strict_and_carry_no_ids_sources_or_intent', public_schemas_are_strict_and_carry_no_ids_or_intent),
    ('frame_enums_include_pause_resume_and_reject_unknown_values', frame_enums_cover_pause_and_resume_and_stay_strict),
    ('tool_name_alone_selects_assign_or_propose', tool_name_alone_selects_the_operation),
    ('internal_commit_schemas_are_empty_and_never_the_public_ones', internal_commit_schemas_are_empty_and_separate),
    ('prompt_contract_model_owns_deadline_followups_and_owner_text', prompt_contract_makes_the_model_own_language),
    ('no_wording_helper_or_task_request_remains_in_live_modules', no_wording_helpers_or_task_request_remain),
    ('missing_single_action_is_rejected', missing_single_action_is_rejected_never_automatic),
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
