"""Model argument parsing and reserved backend namespaces."""
import math
from .tool_contract import InvalidToolCall

RESERVED_ARGUMENTS = frozenset({'actor','actor_id','actor_kind','team','team_id','guild_id','member_id',
    'event_key','context','execution','confirmation','confirmation_event_id','job','job_id','job_lease_token',
    'operation','operation_key','operation_index','source_ids','allowed_source_ids',
    'confirmed','lease_token','lease_until','requester','requester_user_id','job_digest',
    'allowed_tools','bind_operation','check_execution','authorize_sources','authorized_source_ids',
    'provenance','evidence','source_ref_id','source_ref_ids','command_evidence_id','private_evidence','capture_evidence',
    'private_evidence_ref','evidence_ids','captured_ids','source_versions','expected_author_id','services','invoke_service','plan','planned_step','resolve_operation','mode','resource_ids','operation_digest','capture_message','capability_scope','capability_provenance','scoped_history','service_names','execution_lock','write_budget','core_prompt','load_conversation','private_audience','private_owner_ids','private_control','dm_channel_id','task_resolver','resolve_task_fields'})
_RESERVED_NAMES = frozenset(key.replace('_','').casefold() for key in RESERVED_ARGUMENTS)


def _argument_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value or key.replace('_','').casefold() in _RESERVED_NAMES:
            raise InvalidToolCall('Duplicate or reserved tool argument')
        value[key] = item
    return value


def _nonfinite_argument(_value):
    raise InvalidToolCall('Non-finite JSON number')


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise InvalidToolCall('Non-finite JSON number')
    return number



def reserved_name(name):
    return name.replace('_','').casefold() in _RESERVED_NAMES
