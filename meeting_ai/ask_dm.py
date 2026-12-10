"""Trusted DM ingress. No fabricated project channel and no guild selection by the model."""
import argparse
import asyncio
from contextlib import AsyncExitStack
from functools import partial
import json
import os
from pathlib import Path

from team_storage import TeamStore, StorageError
from team_storage.common import identity
from team_storage.evidence import ProvenanceTracker
from team_storage.tool_operations import user_scope, validate_scope, bind_operation
from team_storage.team_identity import read_identity
from .ask_channel import (run, failure, read_channel_history, check_source_set, ready_discord_client)
from .evidence import capture_observed_message, observe_result_resources
from .prompt_loader import load_core_prompt
from .ptc_config import load_runtime_env
from .tool_context import ToolContext, PrivateAudience, HISTORY_TOOL_NAME


async def answer_dm(db, request, *, runner=run, permission_client=None):
    try:
        fields={'guild_id','member_id','dm_channel_id','event_key','bot_user_id','question','source_channel_id'}
        if set(request)-fields or not fields-{'source_channel_id'} <= set(request):raise StorageError('INVALID_ARGUMENT')
        if (not isinstance(request['question'],str) or not 0<len(request['question'])<=1000
                or any(not isinstance(request[k],str) or not request[k].isascii() or not request[k].isdecimal() or int(request[k])<=0
                       for k in ('guild_id','member_id','dm_channel_id','bot_user_id'))):raise StorageError('INVALID_ARGUMENT')
        store=await asyncio.to_thread(TeamStore,db)
        guild,owner=request['guild_id'],request['member_id']
        sources=()
        channel=request.get('source_channel_id')
        if channel is not None:
            if not isinstance(channel,str) or not channel.isascii() or not channel.isdecimal() or int(channel)<=0:
                raise StorageError('INVALID_ARGUMENT')
            # Only bind an existing project source; never fabricate one for a DM.
            def lookup():
                with store.connection() as c:
                    row=c.execute("SELECT id FROM sources WHERE team_id=? AND channel_id=? AND availability='present'",
                                  (identity('guild',guild),channel)).fetchone()
                    if not row:raise StorageError('INVALID_EVIDENCE')
                    return (row[0],)
            sources=await asyncio.to_thread(lookup)
        scope=await asyncio.to_thread(user_scope,store,guild_id=guild,actor_id=owner,event_key=request['event_key'],source_ids=sources)
        def qualification():
            from team_storage.tool_operations import _validate_scope
            with store.connection() as c:
                _validate_scope(c,store,scope,write=True)
                official=read_identity(c,guild)
                if official['state']!='active':raise StorageError('ROLE_REQUIRED')
                return official
        official=await asyncio.to_thread(qualification)
        trace=ProvenanceTracker(scope.team_id);trace.observe_private(owner)
        core=load_core_prompt()
        async with AsyncExitStack() as stack:
            rest=None
            async def provider():
                nonlocal rest
                if permission_client is not None:return await permission_client()
                if rest is None:
                    token=os.getenv('VOICE_BOT_TOKEN','').strip()
                    if not token:raise StorageError('PERMISSION_UNVERIFIED')
                    rest=await stack.enter_async_context(ready_discord_client(token))
                return rest
            authorize=partial(check_source_set,db,guild,owner,sources,permission_client=provider)
            if sources:
                (await authorize(sources)).require(sources)
            async def history(current):
                if channel is None:raise StorageError('TOOL_NOT_AVAILABLE')
                return await read_channel_history(db,int(guild),int(owner),int(channel),permission_client=provider,provenance=current)
            async def memory(current):
                if sources:(await authorize(sources)).require(sources)
                return await asyncio.to_thread(store.dm_context,scope,request['dm_channel_id'],provenance=current)
            context=ToolContext(partial(history,trace),execution=scope,provenance=trace,scoped_history=history,
                allowed_tools=frozenset({HISTORY_TOOL_NAME}) if sources else frozenset(),
                check_execution=partial(validate_scope,store),bind_operation=partial(bind_operation,store),
                authorize_sources=authorize,capture_message=partial(capture_observed_message,store),
                observe_resources=partial(observe_result_resources,store),private_audience=PrivateAudience(scope,trace),
                team_identity=official,core_prompt=core,load_conversation=memory)
            result=await runner(request['question'],context,{'user_id':owner,'delivery':'private',
                'source_channel_id':channel or '', 'source_selection':'explicit' if sources else 'none'})
            model=result.pop('_model_id',None)
            if not result.get('ok'):return result
            if await asyncio.to_thread(qualification)!=official:raise StorageError('HISTORY_CHANGED')
            if sources:(await authorize(sources)).require(sources)
            saved=await asyncio.to_thread(store.prepare_dm_reply,scope,request,result['text'],snapshot=trace.snapshot(),
                model_id=model,prompt_version=core.revision)
            return {'ok':True,**saved}
    except StorageError as exc:return failure(str(exc.error_code))
    except Exception:return failure('UPSTREAM_UNAVAILABLE')


def main():
    load_runtime_env()
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--db',type=Path,required=True)
    args=parser.parse_args();result=asyncio.run(answer_dm(args.db,json.load(__import__('sys').stdin)))
    print('RESULT '+json.dumps(result,ensure_ascii=True));return 0


if __name__=='__main__':raise SystemExit(main())
