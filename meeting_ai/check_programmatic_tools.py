"""Offline P09 protocol demo; not an OpenAI capability check. No keys/network/live DB."""
import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace

from team_storage.common import StorageError,identity
from team_storage.tool_operations import ExecutionScope
from .tool_context import ToolContext
from .tool_contract import Tool,ToolArguments,ToolModule,ToolResult
from .tool_registry import ToolRegistry
from .ptc import run_ptc_loop
from .tool_loop import run_tool_loop


def item(data):
    return SimpleNamespace(**data,model_dump=lambda **_:dict(data))


def response(*items,text=''):
    return SimpleNamespace(status='completed',output=list(items),output_text=text)


def program(pid='program_1'):
    return item({'type':'program','id':'prog_'+pid,'call_id':pid,'fingerprint':'opaque_'+pid,
                 'code':'const result = await tools.project_probe({}); text(result.data);'})


def call(name='project_probe',pid='program_1',cid='function_1',arguments='{}'):
    return item({'type':'function_call','name':name,'arguments':arguments,'call_id':cid,
                 'caller':{'type':'program','caller_id':pid},'status':'in_progress'})


def done(pid='program_1'):
    return item({'type':'program_output','id':'out_'+pid,'call_id':pid,'status':'completed','result':'{"count":1}'})


def message(text='One saved project discussion'):
    return item({'type':'message','id':'msg_1','role':'assistant','status':'completed',
                 'content':[{'type':'output_text','text':text,'annotations':[]}]})


async def demo():
    effects=[]
    async def probe(ctx,args):effects.append(ctx.execution.actor_id);return ToolResult('completed',{'count':1})
    async def wait(ctx,args):return ToolResult('awaiting_confirmation')
    modules=[ToolModule('project_probe',Tool('Synthetic project count.',ToolArguments,probe,modes={'direct','ptc'})),
             ToolModule('preview_probe',Tool('Synthetic waiting result.',ToolArguments,wait,modes={'direct','ptc'}))]
    registry=ToolRegistry(modules)
    scope=ExecutionScope('1',identity('guild','1'),'user','10','message:100',())
    ctx=ToolContext(lambda:None,execution=scope,registry=registry,allowed_tools=registry.tools,mode='ptc',check_execution=lambda _:None)
    exchanges=[]
    async def provider(**kwargs):
        exchanges.append(kwargs)
        if len(exchanges)==1:return response(program(),call())
        if len(exchanges)==2:return response(done())
        return response(message(),text='One saved project discussion')
    result=await run_ptc_loop(SimpleNamespace(responses=SimpleNamespace(create=provider)),{'model':'synthetic'},ctx,'Count')
    feedback=exchanges[1]['input'][-1]
    direct_exchanges=[]
    async def direct_provider(**kwargs):
        direct_exchanges.append(kwargs)
        if len(direct_exchanges)==1:
            return response(item({'type':'function_call','name':'project_probe','arguments':'{}','call_id':'direct_1'}))
        return response(message(),text='One saved project discussion')
    direct=await run_tool_loop(SimpleNamespace(responses=SimpleNamespace(create=direct_provider)),{},replace(ctx,mode='direct'),'Count')
    before=len(effects);blocked=False
    async def forged(**kwargs):return response(call(pid='another_request_program'))
    try:await run_ptc_loop(SimpleNamespace(responses=SimpleNamespace(create=forged)),{},ctx,'Forged')
    except StorageError:blocked=True
    wait_exchanges=[]
    async def waiting(**kwargs):
        wait_exchanges.append(kwargs)
        return response(program(),call('preview_probe'))
    pending=await run_ptc_loop(SimpleNamespace(responses=SimpleNamespace(create=waiting)),{},ctx,'Preview')
    return {'hosted_caller_and_fingerprint_roundtrip':feedback['caller']=={'type':'program','caller_id':'program_1'}
                and exchanges[1]['input'][1]['fingerprint']=='opaque_program_1',
            'program_output_continues_until_final_message':len(exchanges)==3 and bool(result.text),
            'direct_and_ptc_share_results':result.text==direct.text and json.loads(feedback['output'])['data']=={'count':1},
            'foreign_program_has_zero_effects':blocked and len(effects)==before,
            'waiting_stops_without_resuming_program':pending.result.status=='awaiting_confirmation' and len(wait_exchanges)==1}


def main():
    result=asyncio.run(demo());print(json.dumps(result,ensure_ascii=True,indent=2))
    return 0 if all(result.values()) else 1


if __name__=='__main__':raise SystemExit(main())
