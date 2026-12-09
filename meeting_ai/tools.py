"""Registered read-only tools for channel questions."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any
import asyncio
import json
import math

from team_storage.common import ErrorCode
from team_storage.access_policy import SourceAccessResult
from .tool_context import HISTORY_TOOL_NAME, ReadHistory, ToolContext

from pydantic import BaseModel, ConfigDict, ValidationError

HISTORY_LIMIT = 100
HISTORY_CHAR_LIMIT = 12_000
MAX_TOOL_ARGUMENT_CHARS = 64_000

class ToolArguments(BaseModel):
    """Base for strict OpenAI schemas and server-side argument validation."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


@dataclass(frozen=True)
class Tool:
    description: str
    arguments: type[ToolArguments]
    handler: Callable[[ToolContext, Any], Awaitable[dict]]
    effect: str = 'read'
    retry_safe: bool = False
    actor_kinds: frozenset[str] = frozenset({'user'})

    def __post_init__(self):
        object.__setattr__(self, 'actor_kinds', frozenset(self.actor_kinds))
        if self.effect not in ('read','write') or not self.actor_kinds or self.actor_kinds - {'user','scheduler'} or not isinstance(self.retry_safe, bool):
            raise ValueError('Invalid backend tool policy')

    def definition(self, name: str) -> dict:
        return {
            "type": "function",
            "name": name,
            "description": self.description,
            "parameters": self.arguments.model_json_schema(),
            "strict": True,
        }


class InvalidToolCall(ValueError):
    """The model requested an unknown tool or supplied invalid arguments."""
    def __init__(self, message, error_code=ErrorCode.INVALID_ARGUMENT):
        self.error_code = str(error_code)
        super().__init__(message)


async def get_current_channel_history(context: ToolContext, _args: ToolArguments) -> dict:
    """Return the latest authorized messages, ordered oldest first for the model."""
    rows = await context.read_history()
    messages = []
    remaining = HISTORY_CHAR_LIMIT
    truncated = False
    for row in reversed(rows[-HISTORY_LIMIT:]):
        content = row["content"].strip()
        if not content:
            continue
        if not remaining:
            truncated = True
            break
        messages.append({
            "message_id": str(row["message_id"]),
            "user_id": str(row["user_id"]),
            "created_at": row["created_at"],
            "content": content[:remaining],
        })
        truncated |= len(content) > remaining
        remaining -= len(messages[-1]["content"])
    return {"messages": messages[::-1], "truncated": truncated}


TOOLS = {
    HISTORY_TOOL_NAME: Tool(
        "讀取目前 Discord 頻道最近保存的歷史文字，可用來回答討論內容、決定或頻道摘要。",
        ToolArguments,
        get_current_channel_history,
    ),
}


RESERVED_ARGUMENTS = frozenset({'actor','actor_id','actor_kind','team','team_id','guild_id','member_id',
    'event_key','context','execution','confirmation','confirmation_event_id','job','job_id','job_lease_token',
    'operation','operation_key','operation_index','source_ids','allowed_source_ids',
    'confirmed','lease_token','lease_until','requester','requester_user_id','job_digest',
    'allowed_tools','bind_operation','check_execution','authorize_sources','authorized_source_ids',
    'provenance','evidence','source_ref_id','source_ref_ids','command_evidence_id','private_evidence','capture_evidence',
    'private_evidence_ref','evidence_ids','captured_ids','source_versions','expected_author_id'})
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


def tool_definitions(context):
    actor = context.execution.actor_kind if context.execution else 'user'
    return [tool.definition(name) for name, tool in TOOLS.items()
            if name in context.allowed_tools and actor in tool.actor_kinds
            and (context.execution is not None or name == HISTORY_TOOL_NAME)
            and (context.execution is None or context.check_execution is not None)
            and (context.execution is None or not context.execution.source_ids or context.authorize_sources is not None)
            and (tool.effect == 'read' or (tool.effect == 'write' and tool.retry_safe
                 and context.execution is not None and context.bind_operation is not None))]


async def execute_tool(name: str, arguments: str, context: ToolContext, *, operation_index: int | None = None) -> dict:
    """Validate a model request before executing an explicitly registered handler."""
    tool = TOOLS.get(name)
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
        params = tool.arguments.model_validate_json(arguments)
    except (ValueError, TypeError, RecursionError) as exc:
        raise InvalidToolCall("Invalid tool arguments") from exc
    invocation = replace(context, operation=None)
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
        if not tool.retry_safe or context.execution is None or context.bind_operation is None or type(operation_index) is not int:
            raise InvalidToolCall('A write needs trusted scope, slot and domain idempotency', ErrorCode.TOOL_NOT_AVAILABLE)
        operation = await asyncio.to_thread(context.bind_operation, context.execution, operation_index, name, params.model_dump(mode='json'))
        invocation = replace(invocation, operation=operation)
    elif tool.effect != 'read':
        raise InvalidToolCall('Unknown tool effect', ErrorCode.TOOL_NOT_AVAILABLE)
    return await tool.handler(invocation, params)
