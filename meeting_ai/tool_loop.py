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
    final: dict | None = None        # backend-authored final reply of a LocalTool (never model text)
    read_only: bool = False          # TRUSTED: a tool SUCCEEDED and every successful tool declares effect 'read'


@dataclass(frozen=True)
class LocalData:
    """A LocalTool handler result that is NOT final: ``wire`` goes back to the model as the function output."""
    wire: dict


@dataclass(frozen=True)
class LocalTool:
    """A native function offered next to the registry tools but executed by the caller's backend handler.
    ``handler(arguments_json)`` returns a final reply dict (the loop ends, the text is backend-authored) or None
    ("not applied": the model gets a neutral tool result and may still answer). ``first_only`` tools are refused after
    any other tool ran, so a write-capable local tool never follows another tool in the same turn."""
    definition: dict
    handler: object
    first_only: bool = False
    effect: str = 'unknown'          # declared by the registering backend; only an explicit 'read' ever counts as a read


async def run_tool_loop(client, settings, context, user_input, *, max_calls=3, timeout=60,
                        first_tool=None, history_compat=False, raise_tool_errors=False,
                        require_tool=False, stop_after_write=False, empty_history_is_terminal=False, local_tools=None,
                        definitions=None):
    """``definitions``: the registry function definitions of ONE frozen snapshot (``ToolCatalog.registry_definitions()``) so the
    prompt and the function list the model gets can never be generated twice and differ. None = derive them from the context
    (every other caller). Execution is unchanged: ``invoke_tool`` still re-verifies each call against the context."""
    local_tools = dict(local_tools or {})
    return await _run(client, settings, context, user_input, max_calls=max_calls, timeout=timeout, first_tool=first_tool,
                      history_compat=history_compat, raise_tool_errors=raise_tool_errors, require_tool=require_tool,
                      stop_after_write=stop_after_write, empty_history_is_terminal=empty_history_is_terminal, local=local_tools,
                      snapshot=definitions)


class NoToolSelected(InvalidToolCall):
    """Normal unsupported request, distinguishable from malformed provider output."""


async def _run(client, settings, context, user_input, *, max_calls, timeout, first_tool, history_compat, raise_tool_errors,
               require_tool, stop_after_write, empty_history_is_terminal, local, snapshot=None):
    if type(max_calls) is not int or not 1<=max_calls<=32 or not 0<timeout<=300:
        raise ValueError('Invalid tool loop limits')
    if context.mode!='direct':raise InvalidToolCall('Direct adapter requires direct context', 'PTC_PROTOCOL_ERROR')
    definitions=tool_definitions(context) if snapshot is None else list(snapshot)
    if first_tool is not None and first_tool not in {d['name'] for d in definitions}:
        raise InvalidToolCall('Forced tool unavailable')
    if {lt.definition['name'] for lt in local.values()}!=set(local) or set(local)&{d['name'] for d in definitions}:
        raise InvalidToolCall('Local tool name conflict')
    registry_names={d['name'] for d in definitions}
    definitions=[*definitions,*(lt.definition for lt in local.values())]
    options={**settings,'store':False,'tools':definitions,'parallel_tool_calls':False}
    history=[{'role':'user','content':user_input}]
    used=[];seen=set();tried=set();effects=[]
    ro=lambda:bool(effects) and all(e=='read' for e in effects)   # noqa: E731 - false once any write/unknown tool succeeded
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
                return LoopOutcome(text=text.strip(),used_tools=tuple(used),read_only=ro())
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
            if call.name in local:
                lt=local[call.name]
                if lt.first_only and (used or call.name in tried):
                    wire={'status':'refused','reason':'not_available_after_another_tool'}   # never a write after another tool
                else:
                    tried.add(call.name)
                    got=await lt.handler(call.arguments)
                    used.append(call.name)
                    if got is not None:effects.append(lt.effect)
                    if isinstance(got,LocalData):wire=got.wire
                    elif got is not None:return LoopOutcome(final=got,used_tools=tuple(used),stop_reason='local_final',read_only=ro())
                    else:wire={'status':'not_applied'}
                history.extend(item.model_dump(mode='json',exclude_none=True) for item in response.output)
                history.append({'type':'function_call_output','call_id':call.call_id,
                                'output':json.dumps(wire,ensure_ascii=False,allow_nan=False)})
                response=await client.responses.create(**options,input=history.copy(),
                    tool_choice='none' if count+1==max_calls else 'auto')
                continue
            if used and call.name in registry_names and tool_effect(context,call.name)=='write':
                # Read->write in one turn is never executed (history/recall then draft settings, ...): the model only
                # gets a neutral refusal and may answer in text; nothing is written and nothing may be claimed.
                history.extend(item.model_dump(mode='json',exclude_none=True) for item in response.output)
                history.append({'type':'function_call_output','call_id':call.call_id,
                                'output':json.dumps({'status':'refused','reason':'write_after_another_tool'})})
                response=await client.responses.create(**options,input=history.copy(),
                    tool_choice='none' if count+1==max_calls else 'auto')
                continue
            if raise_tool_errors:
                result=await invoke_tool(call.name,call.arguments,context)
            else:
                result=await execute_tool_result(call.name,call.arguments,context)
            used.append(call.name)
            if result.status=='completed':effects.append(tool_effect(context,call.name) or 'unknown')
            if (history_compat or empty_history_is_terminal) and call.name==HISTORY_TOOL_NAME and result.status=='completed' and not result.data['messages']:
                return LoopOutcome(result=ToolResult('completed',{'empty_history':True}),used_tools=tuple(used),stop_reason='empty_history',read_only=ro())
            if result.status in TERMINAL_STATUSES:
                return LoopOutcome(result=result,used_tools=tuple(used),read_only=ro())
            if stop_after_write and tool_effect(context,call.name)=='write':
                return LoopOutcome(result=result,used_tools=tuple(used),stop_reason='write_completed',read_only=ro())
            # Preserve encrypted reasoning and the provider's exact call ID; neither
            # field participates in durable write identity.
            history.extend(item.model_dump(mode='json',exclude_none=True) for item in response.output)
            wire=result.data if history_compat and call.name==HISTORY_TOOL_NAME else result.to_wire()
            history.append({'type':'function_call_output','call_id':call.call_id,
                            'output':json.dumps(wire,ensure_ascii=False,allow_nan=False)})
            response=await client.responses.create(**options,input=history.copy(),
                tool_choice='none' if count+1==max_calls else 'auto')
    raise ValueError('Missing final answer')
