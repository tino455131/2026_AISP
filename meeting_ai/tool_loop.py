"""Bounded serial Responses transport; routing, real PTC and human UI are separate."""
from dataclasses import dataclass
import asyncio
import json

from .tool_contract import InvalidToolCall, ToolResult, TERMINAL_STATUSES
from .tool_context import HISTORY_TOOL_NAME
from .tools import tool_definitions, invoke_tool, execute_tool_result, tool_effect


@dataclass(frozen=True)
class LoopOutcome:
    text: str | None = None
    result: ToolResult | None = None
    used_tools: tuple[str, ...] = ()
    stop_reason: str | None = None


class NoToolSelected(InvalidToolCall):
    """Normal unsupported request, distinguishable from malformed provider output."""


async def run_tool_loop(client, settings, context, user_input, *, max_calls=3, timeout=60,
                        first_tool=None, history_compat=False, raise_tool_errors=False,
                        require_tool=False, stop_after_write=False, empty_history_is_terminal=False):
    if type(max_calls) is not int or not 1<=max_calls<=32 or not 0<timeout<=300:
        raise ValueError('Invalid tool loop limits')
    if context.mode!='direct':raise InvalidToolCall('Direct adapter requires direct context', 'PTC_PROTOCOL_ERROR')
    definitions=tool_definitions(context)
    if first_tool is not None and first_tool not in {d['name'] for d in definitions}:
        raise InvalidToolCall('Forced tool unavailable')
    options={**settings,'store':False,'tools':definitions,'parallel_tool_calls':False}
    history=[{'role':'user','content':user_input}]
    used=[];seen=set()
    async with asyncio.timeout(timeout):
        response=await client.responses.create(**options,input=history.copy(),
            tool_choice={'type':'function','name':first_tool} if first_tool else 'auto')
        for count in range(max_calls+1):
            if response.status!='completed':raise ValueError('Incomplete model response')
            calls=[item for item in response.output if item.type=='function_call']
            if not calls:
                if (first_tool or require_tool) and not used:raise NoToolSelected('Required tool missing')
                text=getattr(response,'output_text','')
                if not isinstance(text,str) or not text.strip():raise ValueError('Empty final answer')
                return LoopOutcome(text=text.strip(),used_tools=tuple(used))
            # Reject a whole parallel batch before executing any of it.
            if len(calls)!=1 or count==max_calls:raise InvalidToolCall('Tool call budget exceeded')
            call=calls[0]
            caller=getattr(call,'caller',None)
            if caller is not None:
                caller=caller.model_dump(mode='json',exclude_none=True) if hasattr(caller,'model_dump') else caller
                if caller!={'type':'direct'}:raise InvalidToolCall('Program caller on direct adapter','PTC_PROTOCOL_ERROR')
            if first_tool and not used and call.name!=first_tool:raise InvalidToolCall('Wrong first tool')
            if not isinstance(call.call_id,str) or not call.call_id or call.call_id in seen:
                raise InvalidToolCall('Invalid or duplicate call ID')
            seen.add(call.call_id)
            if raise_tool_errors:
                result=await invoke_tool(call.name,call.arguments,context)
            else:
                result=await execute_tool_result(call.name,call.arguments,context)
            used.append(call.name)
            if (history_compat or empty_history_is_terminal) and call.name==HISTORY_TOOL_NAME and result.status=='completed' and not result.data['messages']:
                return LoopOutcome(result=ToolResult('completed',{'empty_history':True}),used_tools=tuple(used),stop_reason='empty_history')
            if result.status in TERMINAL_STATUSES:
                return LoopOutcome(result=result,used_tools=tuple(used))
            if stop_after_write and tool_effect(context,call.name)=='write':
                return LoopOutcome(result=result,used_tools=tuple(used),stop_reason='write_completed')
            # Preserve encrypted reasoning and the provider's exact call ID; neither
            # field participates in durable write identity.
            history.extend(item.model_dump(mode='json',exclude_none=True) for item in response.output)
            wire=result.data if history_compat and call.name==HISTORY_TOOL_NAME else result.to_wire()
            history.append({'type':'function_call_output','call_id':call.call_id,
                            'output':json.dumps(wire,ensure_ascii=False,allow_nan=False)})
            response=await client.responses.create(**options,input=history.copy(),
                tool_choice='none' if count+1==max_calls else 'auto')
    raise ValueError('Missing final answer')
