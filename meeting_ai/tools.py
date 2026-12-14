"""Shared tool execution boundary, with a legacy dictionary facade for existing callers."""
from dataclasses import replace
import asyncio
import json
from team_storage.common import ErrorCode, StorageError
from team_storage.access_policy import SourceAccessResult
from .tool_context import HISTORY_TOOL_NAME, ReadHistory, ToolContext, WriteBudget
from .tool_contract import Tool, ToolArguments, ToolResult, InvalidToolCall
from .tool_arguments import (RESERVED_ARGUMENTS, _argument_object, _nonfinite_argument, _finite_float)
from .tool_registry import load_registry
from . import tool_logging
from .builtin_tools.history import HISTORY_LIMIT, HISTORY_CHAR_LIMIT, get_current_channel_history

MAX_TOOL_ARGUMENT_CHARS = 64_000
DEFAULT_REGISTRY = load_registry('meeting_ai.builtin_tools')
# Trusted compatibility hook, not a model-editable registry. New packages use ToolRegistry.
TOOLS = dict(DEFAULT_REGISTRY.tools)


def _tools(context):
    return context.registry.tools if context.registry is not None else TOOLS


def tool_effect(context,name):
    tool=_tools(context).get(name)
    return tool.effect if tool is not None else None


def _module_available(tool,context):
    try:context.require_capabilities()
    except StorageError:return False
    if context.mode not in tool.modes:
        return False
    if context.provenance is not None and context.execution is not None and context.provenance.team_id!=context.execution.team_id:
        return False
    if any(name not in context.services or context.services[name].version != version for name,version in tool.requires):
        return False
    effects={context.services[name].effect for name,_ in tool.requires}
    if tool.contract_version==1 and ((tool.effect=='read' and 'write' in effects) or (tool.effect=='write' and 'write' not in effects)):
        return False
    if tool.contract_version == 1 and tool.effect == 'write':
        if context.provenance is not None and context.provenance.snapshot().private_owner_ids:
            if any(not context.services[name].private_control for name,_ in tool.requires if context.services[name].effect=='write'):
                return False
        return context.plan is not None and context.resolve_operation is not None and context.provenance is not None
    return True


def tool_definitions(context):
    actor = context.execution.actor_kind if context.execution else 'user'
    return [tool.definition(name) for name, tool in _tools(context).items()
            if name in context.allowed_tools and actor in tool.actor_kinds
            and (context.execution is not None or name == HISTORY_TOOL_NAME)
            and (context.execution is None or context.check_execution is not None)
            and (context.execution is None or not context.execution.source_ids or context.authorize_sources is not None)
            and _module_available(tool, context)
            and (tool.effect == 'read' or (tool.effect == 'write' and tool.retry_safe
                 and context.execution is not None and context.bind_operation is not None))]


async def _execute_tool(name: str, arguments: str, context: ToolContext, *, operation_index: int | None = None) -> dict:
    """Validate a model request before executing an explicitly registered handler."""
    tool = _tools(context).get(name)
    actor = context.execution.actor_kind if context.execution else 'user'
    if (tool is None or name not in context.allowed_tools or actor not in tool.actor_kinds
            or (context.execution is None and name != HISTORY_TOOL_NAME)):
        raise InvalidToolCall("Tool not available", ErrorCode.TOOL_NOT_AVAILABLE)
    if not isinstance(arguments,str) or len(arguments)>MAX_TOOL_ARGUMENT_CHARS:
        raise InvalidToolCall('Tool argument size exceeded')
    try:
        decoded = json.loads(arguments, object_pairs_hook=_argument_object, parse_constant=_nonfinite_argument, parse_float=_finite_float)
        if not isinstance(decoded, dict):
            raise InvalidToolCall('Tool arguments must be an object')
        params = tool.arguments.model_validate_json(arguments,strict=True)
    except (ValueError, TypeError, RecursionError) as exc:
        raise InvalidToolCall("Invalid tool arguments") from exc
    if not _module_available(tool,context):
        raise InvalidToolCall('Module requirements unavailable',ErrorCode.TOOL_NOT_AVAILABLE)
    invocation = replace(context, operation=None,service_names=frozenset(name for name,_ in tool.requires),
        _write_budget=WriteBudget() if tool.contract_version==1 and tool.effect=='write' else None)
    if context.execution is not None:
        if context.check_execution is None:
            raise InvalidToolCall('Trusted execution needs a scope verifier', ErrorCode.TOOL_NOT_AVAILABLE)
        await asyncio.to_thread(context.check_execution, context.execution)
        required=tuple(sorted(set(context.execution.source_ids)|(set(context.provenance.snapshot().source_ids) if context.provenance else set())))
        if required:
            if context.authorize_sources is None:
                raise InvalidToolCall('Source-bound execution needs a live checker', ErrorCode.TOOL_NOT_AVAILABLE)
            access = await context.authorize_sources(required)
            if not isinstance(access,SourceAccessResult):
                from team_storage.common import StorageError
                raise StorageError(ErrorCode.PERMISSION_UNVERIFIED)
            access.require(required)
    if tool.effect == 'write':
        if tool.contract_version == 1:
            if operation_index is not None or context.plan is None or context.resolve_operation is None or context.provenance is None:
                raise InvalidToolCall('Write needs a persisted named plan and snapshot',ErrorCode.TOOL_NOT_AVAILABLE)
            operation_index=await asyncio.to_thread(context.resolve_operation,context.execution,context.plan,name,params.model_dump(mode='json'),context.planned_step)
        if not tool.retry_safe or context.execution is None or context.bind_operation is None or type(operation_index) is not int:
            raise InvalidToolCall('A write needs trusted scope, slot and domain idempotency', ErrorCode.TOOL_NOT_AVAILABLE)
        operation = await asyncio.to_thread(context.bind_operation, context.execution, operation_index, name, params.model_dump(mode='json'))
        invocation = replace(invocation, operation=operation)
    elif tool.effect != 'read':
        raise InvalidToolCall('Unknown tool effect', ErrorCode.TOOL_NOT_AVAILABLE)
    result=await tool.handler(invocation, params)
    if tool.contract_version == 1:
        return await invocation.track_result(result)
    return result


def _begin_log(name, context):
    """Metadata-only usage log for one actual attempt; called once the lock is held."""
    try:
        registered = isinstance(name, str) and name in _tools(context)
    except Exception:
        registered = False
    return tool_logging.begin(name, context, registered)


async def execute_tool(name, arguments, context, *, operation_index=None):
    # Serialize a request's tools. Trusted handlers must await every capability call;
    # they must not spawn background reads/writes past their return boundary.
    async with context.execution_lock:
        call=_begin_log(name,context)
        try:
            result=await _execute_tool(name,arguments,context,operation_index=operation_index)
        except BaseException as exc:
            call.failed(exc);raise
    if isinstance(result,ToolResult):
        try:
            wire=result.data if name == HISTORY_TOOL_NAME else result.to_wire()
        except BaseException as exc:
            call.failed(exc);raise
        call.finished(result.status,result.error_code)
        return wire
    call.finished('returned')  # contract-0 dictionary: no status envelope to report
    return result


async def execute_tool_result(name, arguments, context):
    """v1 result contract used by both direct and future PTC transports."""
    call=None
    try:
        try:
            async with context.execution_lock:
                call=_begin_log(name,context)
                result=await _execute_tool(name,arguments,context)
            if not isinstance(result,ToolResult):
                raise ValueError('Legacy result is not a module result')
            result.to_wire()
        except (StorageError,InvalidToolCall) as exc:
            code=str(exc.error_code)
            if code not in {str(c) for c in ErrorCode}:code='UPSTREAM_UNAVAILABLE'
            result=ToolResult('error',error_code=code)
        except TimeoutError:
            result=ToolResult('error',error_code='TIMED_OUT')
        except Exception:
            # Handler exceptions may contain private content or keys; never forward text.
            result=ToolResult('error',error_code='UPSTREAM_UNAVAILABLE')
    except BaseException as exc:
        if call is not None:call.failed(exc)
        raise
    if call is not None:call.finished(result.status,result.error_code)
    return result


async def invoke_tool(name,arguments,context):
    """Internal adapter entry: preserve typed exceptions for the existing QA mapper."""
    async with context.execution_lock:
        call=_begin_log(name,context)
        try:
            result=await _execute_tool(name,arguments,context)
        except BaseException as exc:
            call.failed(exc);raise
    if not isinstance(result,ToolResult):
        error=ValueError('Module result required');call.failed(error);raise error
    call.finished(result.status,result.error_code)
    return result
