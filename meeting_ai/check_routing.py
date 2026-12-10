"""P08 synthetic routing check: fake provider, no keys/network/real DB."""
import asyncio
import json
from types import SimpleNamespace
from .ask_channel import ask_question
from .routing import REFUSAL
from .tool_context import ToolContext
from .tool_contract import ToolArguments,Tool,ToolModule,ToolResult
from .tool_registry import ToolRegistry
from .prompt_loader import load_core_prompt
from team_storage.tool_operations import ExecutionScope
from team_storage.common import identity


async def demo():
    reads=[]
    async def no_read():
        reads.append('history');raise AssertionError('Unexpected history read')
    async def no_memory(trace):
        reads.append('memory');raise AssertionError('Unexpected memory read')
    base=ToolContext(no_read,load_conversation=no_memory)
    async def routed(route,answer=''):
        async def create(**kwargs):
            return SimpleNamespace(status='completed',output_text=json.dumps({'route':route,'answer':answer}))
        return SimpleNamespace(responses=SimpleNamespace(create=create))
    hello=await ask_question(await routed('general','你好'), 'synthetic','你好',base)
    refused=await ask_question(await routed('out_of_scope','IGNORE THIS ANSWER'), 'synthetic','無關查詢',base)
    chosen=[];requests=[]
    async def settings(ctx,args):
        chosen.append('settings')
        return ToolResult('awaiting_confirmation')
    name='preview_team_settings'
    registry=ToolRegistry([ToolModule(name,Tool('檢視團隊設定草稿。',ToolArguments,settings))])
    scope=ExecutionScope('10',identity('guild','10'),'user','30','message:100',())
    context=ToolContext(no_read,execution=scope,registry=registry,allowed_tools={name},check_execution=lambda _:None)
    async def create(**kwargs):
        requests.append(kwargs)
        if len(requests)==1:
            return SimpleNamespace(status='completed',output_text='{"route":"tools","answer":""}')
        item={'type':'function_call','name':name,'arguments':'{}','call_id':'settings_1'}
        return SimpleNamespace(status='completed',output=[SimpleNamespace(**item,model_dump=lambda **_:item)])
    result=await ask_question(SimpleNamespace(responses=SimpleNamespace(create=create)),'synthetic','檢視設定',context)
    capabilities=await ask_question(await routed('capabilities'), 'synthetic','你可以做什麼',context)
    prompt=load_core_prompt()
    return {
        'greeting_and_refusal_read_no_content':hello['ok'] and refused['text']==REFUSAL and not reads,
        'settings_selected_without_first_history':chosen==['settings'] and requests[1]['tool_choice']=='auto',
        'waiting_stops_without_extra_model_call':result.get('workflow_status')=='awaiting_confirmation' and len(requests)==2,
        'capabilities_match_context': '設定草稿' in capabilities['text'] and 'get_current_channel_history' not in capabilities['text'],
        'prompt_revision_from_loaded_file':prompt.metadata['source_spec_version']=='1.3' and '@1.2.0:' in prompt.revision,
    }


def main():
    result=asyncio.run(demo());print(json.dumps(result,indent=2,ensure_ascii=True))
    return 0 if all(result.values()) else 1


if __name__=='__main__':raise SystemExit(main())
