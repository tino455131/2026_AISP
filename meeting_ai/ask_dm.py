"""Trusted DM ingress. No fabricated project channel and no guild selection by the model."""
import argparse
import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
from functools import partial
import json
import os
from pathlib import Path

from team_storage import TeamStore, StorageError
from team_storage.common import identity
from team_storage.evidence import ProvenanceTracker
from team_storage.tool_operations import user_scope, validate_scope, bind_operation
from team_storage.team_identity import read_identity, PROMPT_SUFFIX
from .ask_channel import (run, failure, read_channel_history, check_source_set, ready_discord_client)
from .evidence import capture_observed_message, observe_result_resources
from .prompt_loader import load_core_prompt
from .ptc_config import load_runtime_env
from .tool_context import ToolContext, PrivateAudience, HISTORY_TOOL_NAME
from .settings_runtime import settings_registry,build_dm_settings_runtime
from team_storage.team_settings import prepare_inputs


async def answer_dm(db, request, *, runner=run, permission_client=None,settings_package=None,settings_parser=None):
    try:
        fields={'guild_id','member_id','dm_channel_id','event_key','bot_user_id','question','source_channel_id','reply_to_message_id'}
        if set(request)-fields or not fields-{'source_channel_id','reply_to_message_id'} <= set(request):raise StorageError('INVALID_ARGUMENT')
        if request.get('reply_to_message_id') is not None and (not isinstance(request['reply_to_message_id'],str) or not request['reply_to_message_id'].isdecimal()):raise StorageError('INVALID_ARGUMENT')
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
        explicit_sources=sources
        registry,settings_ready=settings_registry() if settings_package is None else settings_registry(settings_package)
        inputs=None
        def leader_id():
            with store.connection() as c:return read_identity(c,guild).get('leader_user_id')
        if settings_ready and await asyncio.to_thread(leader_id)==owner:
            inputs=await asyncio.to_thread(prepare_inputs,store,request)
            def lineage_present():
                with store.connection() as c:
                    return all(c.execute("SELECT 1 FROM sources WHERE id=? AND team_id=? AND availability='present'",
                        (source,identity('guild',guild))).fetchone() for source in inputs['source_ids'])
            if inputs is not None and not await asyncio.to_thread(lineage_present):
                if request.get('reply_to_message_id'):raise StorageError('SETTINGS_DRAFT_STALE')
                inputs=None
            # Preserve the existing single-channel history endpoint; extra settings lineage
            # is available only in the dedicated settings DM/reply workflow.
            if inputs is not None and channel is not None and set(inputs['source_ids'])-set(explicit_sources):
                if request.get('reply_to_message_id'):raise StorageError('SETTINGS_DRAFT_STALE')
                inputs=None
            elif inputs is not None:sources=tuple(inputs['source_ids'])
        scope=await asyncio.to_thread(user_scope,store,guild_id=guild,actor_id=owner,event_key=request['event_key'],source_ids=sources)
        # Conversation selection remains exactly what the user explicitly selected.
        # Settings service capability bounds never choose a different DM session.
        memory_scope=replace(scope,source_ids=explicit_sources)
        def qualification():
            from team_storage.tool_operations import _validate_scope
            with store.connection() as c:
                _validate_scope(c,store,memory_scope,write=True)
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
            initial=tuple(sources) if request.get('reply_to_message_id') else explicit_sources
            if initial:(await authorize(initial)).require(initial)
            async def history(current):
                if channel is None:raise StorageError('TOOL_NOT_AVAILABLE')
                return await read_channel_history(db,int(guild),int(owner),int(channel),permission_client=provider,provenance=current)
            async def memory(current):
                if explicit_sources:(await authorize(explicit_sources)).require(explicit_sources)
                return await asyncio.to_thread(store.dm_context,memory_scope,request['dm_channel_id'],provenance=current)
            context=ToolContext(partial(history,trace),execution=scope,provenance=trace,scoped_history=history,
                allowed_tools=frozenset({HISTORY_TOOL_NAME}) if channel is not None else frozenset(),
                check_execution=partial(validate_scope,store),bind_operation=partial(bind_operation,store),
                authorize_sources=authorize,capture_message=partial(capture_observed_message,store),
                observe_resources=partial(observe_result_resources,store),private_audience=PrivateAudience(scope,trace),
                team_identity=official,core_prompt=core,load_conversation=memory)
            kwargs={'registry':registry}
            if settings_parser is not None:kwargs['parser']=settings_parser
            runtime=await asyncio.to_thread(build_dm_settings_runtime,store,request,context,inputs,**kwargs)
            context=runtime.context
            result=await runner(request['question'],context,{'user_id':owner,'delivery':'private',
                'source_channel_id':channel or '', 'source_selection':'explicit' if explicit_sources else 'none',
                **({'settings_reply':True} if inputs is not None and inputs.get('parent_id') else {})})
            model=result.pop('_model_id',None)
            if not result.get('ok'):return result
            if runtime.status_text:result['text']=runtime.status_text
            if await asyncio.to_thread(qualification)!=official:raise StorageError('HISTORY_CHANGED')
            actual=tuple(sorted(set(explicit_sources)|set(trace.snapshot().source_ids)))
            if actual:(await authorize(actual)).require(actual)
            saved=await asyncio.to_thread(store.prepare_dm_reply,scope,request,result['text'],snapshot=trace.snapshot(),
                model_id=model,prompt_version=core.revision+PROMPT_SUFFIX,reply_source_ids=actual,session_source_ids=explicit_sources,
                team_identity_answer=result.get('team_identity_answer',False),team_identity_self=result.get('team_identity_self',False),expected_identity=official)
            return {'ok':True,**saved,**({'workflow_delivery_ids':runtime.deliveries} if runtime.deliveries else {})}
    except StorageError as exc:return failure(str(exc.error_code))
    except Exception:return failure('UPSTREAM_UNAVAILABLE')


def main():
    load_runtime_env()
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--db',type=Path,required=True)
    args=parser.parse_args();result=asyncio.run(answer_dm(args.db,json.load(__import__('sys').stdin)))
    print('RESULT '+json.dumps(result,ensure_ascii=True));return 0


if __name__=='__main__':raise SystemExit(main())
