"""OpenAI-hosted PTC transport. Generated JavaScript is never executed locally."""
import asyncio
import json

from team_storage.common import StorageError
from .tool_contract import TERMINAL_STATUSES
from .tool_context import HISTORY_TOOL_NAME
from .tool_loop import LoopOutcome,NoToolSelected
from .tools import tool_definitions,tool_effect,invoke_tool

MAX_REPLAY_CHARS=256_000
OUTPUT_SCHEMA={'type':'object','properties':{
    'status':{'type':'string','enum':['completed',*sorted(TERMINAL_STATUSES)]},
    'data':{'type':'object','additionalProperties':True},
    'error_code':{'anyOf':[{'type':'string'},{'type':'null'}]}},
    'required':['status','data','error_code'],'additionalProperties':False}


def _fail():raise StorageError('PTC_PROTOCOL_ERROR')


def _wire(item):
    value=item.model_dump(mode='json',exclude_none=True,by_alias=True)
    if not isinstance(value,dict):_fail()
    return value


def _identifier(value):
    if not isinstance(value,str) or not 1<=len(value)<=256:_fail()
    return value


async def run_ptc_loop(client,settings,context,user_input,*,max_calls=3,max_turns=8,timeout=60,force_program=False):
    if context.mode!='ptc':raise StorageError('PTC_UNSUPPORTED')
    if type(max_calls) is not int or not 1<=max_calls<=32 or type(max_turns) is not int or not 1<=max_turns<=16:
        raise ValueError('Invalid PTC limits')
    if not 0<timeout<=300:raise ValueError('Invalid PTC timeout')
    definitions=tool_definitions(context)
    names={d['name'] for d in definitions}
    if not names:raise StorageError('TOOL_NOT_AVAILABLE')
    functions=[{**d,'allowed_callers':['programmatic'],'output_schema':OUTPUT_SCHEMA} for d in definitions]
    options={**settings,'store':False,'tools':[*functions,{'type':'programmatic_tool_calling'}],
             'parallel_tool_calls':False}
    # These objects exist only for this request. Never import program state from memory.
    history=[{'role':'user','content':user_input}];programs={};closed=set();seen_calls=set();used=[]
    async with asyncio.timeout(timeout):
        for turn in range(max_turns):
            choice=({'type':'programmatic_tool_calling'} if force_program and turn==0
                    else ('none' if len(used)>=max_calls else 'auto'))
            response=await client.responses.create(**options,input=history.copy(),tool_choice=choice)
            if response.status!='completed':_fail()
            output=[_wire(item) for item in response.output]
            if any(item.get('type') not in {'reasoning','message','program','program_output','function_call'} for item in output):_fail()
            for item in output:
                if item['type']=='program':
                    pid=_identifier(item.get('call_id'));record=(item.get('id'),item.get('code'))
                    if not all(isinstance(v,str) and v for v in (*record,item.get('fingerprint'))):_fail()
                    if pid in closed or (pid in programs and programs[pid]!=record):_fail()
                    programs[pid]=record
                elif item['type']=='program_output':
                    pid=_identifier(item.get('call_id'))
                    if pid not in programs or pid in closed or item.get('status')!='completed' or not isinstance(item.get('result'),str):_fail()
                    closed.add(pid)
            calls=[item for item in output if item['type']=='function_call']
            # Validate the entire batch before any client-owned side effect.
            if len(used)+len(calls)>max_calls:_fail()
            ids=set()
            for call in calls:
                cid=_identifier(call.get('call_id'));caller=call.get('caller')
                if cid in ids or cid in seen_calls or call.get('name') not in names:_fail()
                # With a completed response, in_progress means the hosted program
                # is waiting for this client result; it is not truncated arguments.
                if call.get('status') not in (None,'in_progress','completed'):_fail()
                if call.get('namespace') is not None or call.get('async') not in (None,False):_fail()
                if (not isinstance(caller,dict) or set(caller)!={'type','caller_id'} or caller['type']!='program'
                        or _identifier(caller['caller_id']) not in programs or caller['caller_id'] in closed):_fail()
                if not isinstance(call.get('arguments'),str):_fail()
                ids.add(cid)
            if len(calls)>1 and any(tool_effect(context,c['name'])=='write' for c in calls):_fail()
            history.extend(output)
            if len(json.dumps(history,ensure_ascii=False,allow_nan=False))>MAX_REPLAY_CHARS:_fail()
            for call in calls:
                seen_calls.add(call['call_id'])
                # All source checks, trusted plans, snapshot services and replay are shared.
                result=await invoke_tool(call['name'],call['arguments'],context)
                used.append(call['name'])
                if call['name']==HISTORY_TOOL_NAME and result.status=='completed' and not result.data['messages']:
                    return LoopOutcome(result=result,used_tools=tuple(used),stop_reason='empty_history')
                if result.status in TERMINAL_STATUSES:
                    return LoopOutcome(result=result,used_tools=tuple(used))
                if tool_effect(context,call['name'])=='write':
                    return LoopOutcome(result=result,used_tools=tuple(used),stop_reason='write_completed')
                history.append({'type':'function_call_output','call_id':call['call_id'],
                                'caller':call['caller'],'output':json.dumps(result.to_wire(),ensure_ascii=False,allow_nan=False)})
            if len(json.dumps(history,ensure_ascii=False,allow_nan=False))>MAX_REPLAY_CHARS:_fail()
            if not calls:
                messages=[item for item in output if item['type']=='message']
                if messages:
                    if not used:raise NoToolSelected('No program-owned tool result')
                    if set(programs)-closed:_fail()
                    text=getattr(response,'output_text','')
                    if not text:
                        text=next((part.get('refusal') for message in messages for part in message.get('content',[])
                                   if part.get('type')=='refusal'),'')
                    if not isinstance(text,str) or not text.strip():_fail()
                    return LoopOutcome(text=text.strip(),used_tools=tuple(used))
        _fail()
