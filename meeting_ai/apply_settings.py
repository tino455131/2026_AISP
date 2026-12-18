"""Native-only settings apply entry. It never calls a model or trusts a caller source list."""
import argparse,asyncio,json,os,sys
from contextlib import AsyncExitStack
from functools import partial
from pathlib import Path
from team_storage import TeamStore,StorageError
from team_storage.common import identity
from team_storage.time_display import settings_display
from team_storage.confirmation import resolve_confirmation
from .ask_channel import check_source_set,ready_discord_client
from .settings_runtime import build_confirmed_settings_runtime
from .task_services import build_confirmed_progress_runtime
from .tools import execute_tool_result
from .ptc_config import load_runtime_env,ToolMode
from .openai import DEFAULT_MODEL

async def apply_from_confirmation(db,request,*,registry=None,permission_client=None):
    try:
        if set(request)!={'guild_id','actor_id','artifact_id','message_id','event_id'}:raise StorageError('INVALID_ARGUMENT')
        if any(not isinstance(request[k],str) or not request[k].isascii() or not request[k].isdecimal() or int(request[k])<=0
               for k in ('guild_id','actor_id','message_id','event_id')):raise StorageError('INVALID_ARGUMENT')
        store=await asyncio.to_thread(TeamStore,db)
        base={k:request[k] for k in ('guild_id','actor_id','artifact_id','message_id')}
        # ONE native apply entry for both human-confirmed kinds: team settings (leader) and TOOL07 progress (task owner)
        resolved=await asyncio.to_thread(resolve_confirmation,store,base)
        progress=resolved['kind']=='progress_share'
        sources=tuple(s['id'] for s in resolved['sources']);resolved['guild_id']=request['guild_id']
        async with AsyncExitStack() as stack:
            rest=None
            async def provider():
                nonlocal rest
                if permission_client:return await permission_client()
                if rest is None:
                    token=os.getenv('VOICE_BOT_TOKEN','').strip()
                    if not token:raise StorageError('PERMISSION_UNVERIFIED')
                    rest=await stack.enter_async_context(ready_discord_client(token))
                return rest
            authorize=partial(check_source_set,db,request['guild_id'],request['actor_id'],sources,permission_client=provider)
            if sources:(await authorize(sources)).require(sources)
            if progress:
                if resolved['state']=='applied':return {'ok':True,'kind':'progress_share','state':'applied','status':resolved['status']}
                context,args=await asyncio.to_thread(build_confirmed_progress_runtime,store,resolved,request['actor_id'],authorize)
                outcome=await execute_tool_result('record_task_progress',json.dumps(args),context)
                if outcome.status!='completed':return {'ok':False,'error_code':outcome.error_code or 'CONFIRMATION_REQUIRED'}
                return {'ok':True,'kind':'progress_share','state':'applied','status':outcome.data['status']}
            team=identity('guild',request['guild_id'])
            if resolved['state']=='applied':
                done={'ok':True,'state':'applied','version':resolved['version'],'effective_at':resolved['effective_at']}
                return {**done,**await asyncio.to_thread(settings_display,store,team,done)}      # P51: raw fields unchanged + '*_display' (DB read off the loop)
            mode=ToolMode.from_env(os.getenv('MEETING_SUMMARY_MODEL') or DEFAULT_MODEL).mode
            context,args=await asyncio.to_thread(build_confirmed_settings_runtime,store,resolved,request['actor_id'],authorize,registry=registry,mode=mode)
            outcome=await execute_tool_result('apply_team_settings',json.dumps(args),context)
            if outcome.status=='error':return {'ok':False,'error_code':outcome.error_code}
            done={'ok':True,**outcome.data}
            return {**done,**await asyncio.to_thread(settings_display,store,team,done)}
    except StorageError as exc:return {'ok':False,'error_code':str(exc.error_code)}
    except Exception:return {'ok':False,'error_code':'UPSTREAM_UNAVAILABLE'}

def main():
    load_runtime_env();parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--db',type=Path,required=True)
    args=parser.parse_args();result=asyncio.run(apply_from_confirmation(args.db,json.load(sys.stdin)))
    print('RESULT '+json.dumps(result,ensure_ascii=True));return 0

if __name__=='__main__':raise SystemExit(main())
