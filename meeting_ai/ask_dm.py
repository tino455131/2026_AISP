"""Trusted DM ingress. No fabricated project channel and no guild selection by the model."""
import argparse
import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
from copy import copy
from functools import partial
import json
import os
from pathlib import Path

from team_storage import TeamStore, StorageError
from team_storage.common import identity
from team_storage.private_chat import PreviewUnavailable
from team_storage.evidence import ProvenanceTracker
from team_storage.tool_operations import user_scope, validate_scope, bind_operation
from team_storage.team_identity import read_identity, PROMPT_SUFFIX
from .ask_channel import (run, failure, read_channel_history, check_source_set, ready_discord_client, _task_write_gate, _member_session)
from .task_services import TaskBinder, PREVIEW_UNSENT_TEXT
from .evidence import capture_observed_message, observe_result_resources
from .prompt_loader import load_core_prompt
from .ptc_config import load_runtime_env
from .tool_context import ToolContext, PrivateAudience, HISTORY_TOOL_NAME
from .task_resolution_runtime import TaskResolutionRuntime, Origin
from .settings_runtime import settings_registry,build_dm_settings_runtime,SettingsRuntime
from team_storage.team_settings import prepare_inputs, observe_selected_parent
from team_storage import conversation_focus as turns
from team_storage import inquiries
from team_storage import settings_lifecycle as lifecycle
from . import settings_help
from . import settings_query_runtime as settings_query
from . import member_context as members_ctx
from .conversation_context import MAX_MESSAGES
from team_storage.settings_glossary import CATALOG_REVISION
from .conversation_context import clarification_text

EXPIRED_NOTICES={
    'resumable':('上一份設定草稿已超過確認期限，這則回答沒有套用，正式設定也沒有變更。'
        '若要沿用該草稿已填的內容，請告訴我要回到該草稿（若草稿綁定頻道來源，請用 Discord 回覆那則草稿再說）；'
        '收到新版草稿後，請再回答一次剛才的內容。'),
    'unavailable':('上一份設定草稿已過期，目前無法安全恢復；這則回答沒有套用，正式設定也沒有變更。'
        '原始對話紀錄仍依歷史政策保存，但不會自動重新解析。請重新說明要設定的偏好。'),
    'stale':('上一份設定草稿已過期，而且之後正式設定、組長身分或來源已有變更，不能沿用；這則回答沒有套用，正式設定也沒有變更。'
        '請重新說明要設定的偏好。'),
}
RESUMED_TEXT=('已依你的指示，用過期草稿保存的設定內容建立新版草稿，仍未生效；舊草稿與舊按鈕維持失效。'
    '請回答下方新版草稿的問題（過期時傳的回答不會自動套用，需再傳一次），或核對後按新版草稿的確認按鈕。')
PAUSED_TEXT='已暫停自動接續設定，沒有套用或取消草稿。若有尚未生效的草稿，要繼續請告訴我要回到設定草稿；要取消請按草稿的取消按鈕。'
RESUMED_LIVE_TEXT='已回到同一份尚未生效的設定草稿；請繼續回答下方問題。'
PENDING_REVIEW_TEXT='未確認或取消任何操作。接下來會列出你目前待確認的草稿；請查看指定版本，再按該草稿的確認或取消。'
NO_DRAFT_TEXT='目前沒有可接續的有效設定草稿。要開始新的設定，請明確說明要設定或修改的項目。'


def _expired_selection(store, request, focus):
    """Expired-draft selection and its full source lineage (metadata only, no values)."""
    team=identity('guild',request['guild_id']);owner=request['member_id']
    with store.connection() as c:
        replay=lifecycle.resume_record(c,team,owner,request['event_key'])
        if replay is not None:
            inputs=replay['inputs']
            return ({'pending_id':inputs['parent_id'],'pending_version':inputs['parent_version'],'status':'resumable',
                     'replay':True,'new_pending_id':replay['pending_id'],'fields':[],
                     **({'reply_to_message_id':inputs['origin']['reply_message_id']} if inputs['origin'].get('reply_message_id') else {})},
                    list(inputs['source_ids']))
        if request.get('reply_to_message_id'):
            selection=lifecycle.expired_reply_selection(store,c,team,owner,request['dm_channel_id'],request['reply_to_message_id'])
        elif focus.get('state')=='expired':
            selection={'pending_id':focus['expired_pending_id'],'pending_version':focus['expired_pending_version'],
                       'status':'resumable','fields':focus.get('expired_fields',[])}
        elif focus.get('state') in ('expired_stale','expired_unavailable'):
            selection={'status':focus['state'].split('_',1)[1],'fields':focus.get('expired_fields',[])}
        else:
            selection=None
        lineage=lifecycle.lineage_sources(store,c,team,selection) if selection and selection.get('pending_id') else []
        return selection,lineage


async def _resume_expired(store, request, scope, trace, context, selection, sources, authorize):
    """Explicit resume: a NEW trusted event creates a new pending/preview; old stays dead."""
    from team_storage.evidence import PrivateCommandEvent, capture_private_command
    from team_storage.team_settings import resume_expired_settings_draft
    def observe():
        # Lineage metadata only; the payload is read solely inside the resume transaction.
        with store.connection() as c:
            for resource in (selection['pending_id'],selection.get('artifact_id'),selection.get('new_pending_id')):
                if resource:trace.observe_resource(store,c,resource)
    await asyncio.to_thread(observe)
    required=tuple(sorted(set(sources)|set(trace.snapshot().source_ids)))
    if required:(await authorize(required)).require(required)
    evidence=await asyncio.to_thread(capture_private_command,store,
        PrivateCommandEvent(scope.guild_id,scope.actor_id,scope.event_key,'dm',request['question']),purpose='team_settings',ttl_seconds=3600)
    value=await asyncio.to_thread(resume_expired_settings_draft,store,scope,selection,snapshot=trace.snapshot(),
                                  private_ref=evidence,request=request)
    def guard(c):
        store.leader(c,scope.team_id,scope.actor_id)
        p=c.execute('SELECT state,expires_at,required_confirmer FROM pending_actions WHERE id=? AND team_id=?',
                    (value['pending_id'],scope.team_id)).fetchone()
        if not p or p['state'] not in lifecycle.LIVE or p['expires_at']<=store.now() or p['required_confirmer']!=scope.actor_id:
            raise StorageError('SETTINGS_DRAFT_STALE')
    runtime=SettingsRuntime(context,deliveries=[value['delivery_id']])
    return runtime,{'ok':True,'text':RESUMED_TEXT,'_model_id':'backend:conversation-control'},guard


# P50: no deterministic text routing here. Catalog help, pause/resume and typed answers are the MODEL's structured native
# tool choices (settings_help / conversation_control / draft_team_settings); this module only validates and executes them.


def _validate_request(request):
    fields={'guild_id','member_id','dm_channel_id','event_key','bot_user_id','question','source_channel_id','reply_to_message_id','inquiry_reply_message_id'}
    if set(request)-fields or not fields-{'source_channel_id','reply_to_message_id','inquiry_reply_message_id'} <= set(request):raise StorageError('INVALID_ARGUMENT')
    for key in ('reply_to_message_id','inquiry_reply_message_id'):
        if request.get(key) is not None and (not isinstance(request[key],str) or not request[key].isascii() or not request[key].isdecimal()):raise StorageError('INVALID_ARGUMENT')
    if (not isinstance(request['question'],str) or not 0<len(request['question'])<=1000
            or any(not isinstance(request[k],str) or not request[k].isascii() or not request[k].isdecimal() or int(request[k])<=0
                   for k in ('guild_id','member_id','dm_channel_id','bot_user_id'))):raise StorageError('INVALID_ARGUMENT')


async def answer_dm(db, request, *, runner=run, permission_client=None,settings_package=None,settings_parser=None):
    store=None;lease=None
    try:
        _validate_request(request)
        store=copy(await asyncio.to_thread(TeamStore,db))
        # P21: ``inquiry_reply_message_id`` is an UNVERIFIED candidate (a Reply to some other message of this bot). It is checked here
        # against this bot's own delivery receipts and is never a settings reply: it is always removed before the settings path,
        # and only a verified {'inquiry_id','task_id','delivery_id'} travels on. ``reply_to_message_id`` (settings drafts) is untouched.
        inquiry_reply=await asyncio.to_thread(inquiries.reminder_reply,store,request)
        request={k:v for k,v in request.items() if k!='inquiry_reply_message_id'}
        for attempt in range(21):
            try:
                lease=await asyncio.to_thread(turns.acquire_turn,store,request)
                break
            except StorageError as exc:
                if (str(exc.error_code)!='CONVERSATION_BUSY' or attempt==20
                        or not await asyncio.to_thread(turns.same_turn_busy,store,request)):raise
                await asyncio.sleep(.05)  # Bounded duplicate-event wait; never runs another model.
        store._write_guard=partial(turns.guard_turn,store,lease)
        fixed,cached=await asyncio.to_thread(turns.pin_turn,store,request)
        if cached is not None:return cached
        focus=fixed['focus']
        selected={**request,**({'reply_to_message_id':focus['reply_to_message_id']} if focus.get('reply_to_message_id') else {})}
        result=await _answer_dm(db,selected,store=store,focus=focus,runner=runner,permission_client=permission_client,
            settings_package=settings_package,settings_parser=settings_parser,inquiry_reply=inquiry_reply)
        topic=result.pop('_turn_topic','general');act=result.pop('_turn_act',None);catalog=result.pop('_turn_catalog',None)
        kind=turns.event_kind(request,topic,read=bool(result.pop('_turn_query',False)),control=result.pop('_turn_control',None))
        await asyncio.to_thread(turns.complete_turn,store,request,fixed,result,topic,act=act,catalog=catalog,kind=kind)
        return result
    except StorageError as exc:return failure(str(exc.error_code))
    except Exception:return failure('UPSTREAM_UNAVAILABLE')
    finally:
        if store is not None and lease is not None:
            # to_thread survives coroutine cancellation. Keep its guard installed
            # and revoke it in memory before a releaser can wait for the DB lock.
            lease['cancelled']=True
            releaser=copy(store);releaser._write_guard=None
            try:await asyncio.to_thread(turns.release_turn,releaser,lease)
            except Exception:pass  # Finite lease recovers after a process/DB failure.


async def _answer_dm(db, request, *, store, focus, runner, permission_client,settings_package,settings_parser,inquiry_reply=None):
    try:
        fields={'guild_id','member_id','dm_channel_id','event_key','bot_user_id','question','source_channel_id','reply_to_message_id'}
        if set(request)-fields or not fields-{'source_channel_id','reply_to_message_id'} <= set(request):raise StorageError('INVALID_ARGUMENT')
        if request.get('reply_to_message_id') is not None and (not isinstance(request['reply_to_message_id'],str) or not request['reply_to_message_id'].isdecimal()):raise StorageError('INVALID_ARGUMENT')
        if (not isinstance(request['question'],str) or not 0<len(request['question'])<=1000
                or any(not isinstance(request[k],str) or not request[k].isascii() or not request[k].isdecimal() or int(request[k])<=0
                       for k in ('guild_id','member_id','dm_channel_id','bot_user_id'))):raise StorageError('INVALID_ARGUMENT')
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
        question=request['question'].strip()
        def leader_id():
            with store.connection() as c:return read_identity(c,guild).get('leader_user_id')
        formal_leader=(await asyncio.to_thread(leader_id))==owner     # P40: the read-only settings query needs no draft workflow
        is_leader=bool(settings_ready and formal_leader)
        # P38-C: classify an expired draft from metadata only, before the live-draft path
        # (which rejects expired parents). No draft values are read here.
        expired,lineage=(await asyncio.to_thread(_expired_selection,store,request,focus)) if is_leader else (None,[])
        # P50: an expired selection is decided by TRUSTED state only (this event's own backend replay record, an explicit Reply
        # to the expired preview, or the verified expired focus); the message text never selects it. Whether to RESUME it is the
        # model's structured ``conversation_control`` choice, executed below by the same trusted code.
        resume_mode=bool(expired and expired.get('replay'))
        expired_mode=bool(expired and not resume_mode and (request.get('reply_to_message_id') or focus.get('state')=='expired'))
        # Non-resumable (stale/unavailable) expired lifecycle WITHOUT a Reply: normal drafting stays available; the model is only
        # shown the state (leader only, state name only) and may choose conversation_control to get the backend's no-apply receipt.
        expired_notice=bool(expired and not resume_mode and not expired_mode
                            and focus.get('state') in ('expired_stale','expired_unavailable'))
        if resume_mode:
            # Source-bound lineage needs an explicit preview reply; an explicit history
            # channel cannot silently widen into extra settings lineage.
            if lineage and not request.get('reply_to_message_id'):raise StorageError('SETTINGS_DRAFT_STALE')
            if channel is not None and set(lineage)-set(explicit_sources):raise StorageError('SETTINGS_DRAFT_STALE')
            sources=tuple(sorted(set(lineage)|set(explicit_sources)))
        elif expired_mode and request.get('reply_to_message_id') and lineage:
            # A reply about a source-bound expired preview needs the same live ACL before anything is saved or resumed.
            if channel is not None and set(lineage)-set(explicit_sources):raise StorageError('SETTINGS_DRAFT_STALE')
            sources=tuple(sorted(set(lineage)|set(explicit_sources)))
        elif expired_mode:pass
        elif is_leader:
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
        if focus['state'] in ('paused','selection_required','awaiting_delivery','expired') and not request.get('reply_to_message_id'):
            inputs=None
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
            rest=None;rest_lock=asyncio.Lock()    # P47: concurrent live checks of one lookup share ONE REST session
            async def provider():
                nonlocal rest
                if permission_client is not None:return await permission_client()
                async with rest_lock:
                    if rest is None:
                        token=os.getenv('VOICE_BOT_TOKEN','').strip()
                        if not token:raise StorageError('PERMISSION_UNVERIFIED')
                        rest=await stack.enter_async_context(ready_discord_client(token))
                return rest
            authorize=partial(check_source_set,db,guild,owner,sources,permission_client=provider)
            def phase_checker(bounded):
                # P47: a FRESH least-privilege live checker for ONE permission phase of the lazy task lookup; its bound is exactly
                # the sources that phase needs (the checker never grants anything outside it), and it is never shared by phases.
                return partial(check_source_set,db,guild,owner,tuple(bounded),permission_client=provider)
            initial=tuple(sources) if request.get('reply_to_message_id') else explicit_sources
            if initial:(await authorize(initial)).require(initial)
            if inputs is not None and inputs.get('parent_id'):
                from team_storage.team_settings import _selected_parent
                def verify_parent():
                    with store.connection() as c:_selected_parent(store,c,scope,inputs)
                await asyncio.to_thread(verify_parent)
            async def history(current):
                if channel is None:raise StorageError('TOOL_NOT_AVAILABLE')
                return await read_channel_history(db,int(guild),int(owner),int(channel),permission_client=provider,provenance=current)
            async def memory(current):
                if explicit_sources:(await authorize(explicit_sources)).require(explicit_sources)
                return await asyncio.to_thread(store.dm_context,memory_scope,request['dm_channel_id'],provenance=current,
                                               limit=MAX_MESSAGES,strict=True)
            async def preload(current):
                # Metadata first: an empty session never triggers the explicit source's remote ACL.
                if explicit_sources and not await asyncio.to_thread(store.dm_memory_exists,memory_scope,request['dm_channel_id']):
                    return []
                return await memory(current)
            draft_pending=turns.public_hint(focus).get('state')!='none'
            # Numbered catalog offers stay in the plain source-free DM; never with a source or reply.
            offerable=not (request.get('source_channel_id') or request.get('reply_to_message_id'))
            # Dialogue help binds only to the exact, currently selected and delivered draft
            # (auto-focus active or explicit reply). Paused/invalid focus gets public meanings only.
            bound=bool(inputs is not None and inputs.get('parent_id') and focus['state'] in ('active','explicit'))
            helped={}
            queried={}   # P40: backend-only pin of the leader's read-only "current settings" answer (never from the model or the text)
            async def query_hook(selection):
                # The model only chose mode=current + catalog fields; WHO may read, WHICH version and the values are re-derived by
                # the backend. Non-leaders (and anything unprovable) fall through to the honest limitation text: no value is read.
                if not formal_leader or selection['question_numbers']:return None
                registry_=settings_query.query_registry()
                if registry_ is None:return None
                pin={}
                service=settings_query.team_settings_service(store,scope,selection['fields'],phase_checker,pin)
                # the REAL empty-argument module, executed through the shared tool boundary; its text is the only output
                result=await settings_query.run_query(context,registry_,service)
                if not pin:raise StorageError('INVALID_EVIDENCE')
                queried.clear();queried.update(pin)
                return {'text':result.data['text'],'outcome':{'kind':'settings_current','bound':False,'fields':list(pin['fields'])}}
            async def help_hook(selection):
                if selection['mode']=='current':
                    answered=await query_hook(selection)
                    if answered is not None:return answered
                asked=None
                if bound:
                    asked=await asyncio.to_thread(observe_selected_parent,store,scope,inputs,trace)
                    lineage=tuple(sorted(set(explicit_sources)|set(trace.snapshot().source_ids)))
                    if lineage:(await authorize(lineage)).require(lineage)
                text,outcome=(settings_help.render(selection,asked=asked) if bound else
                              settings_help.render(selection,offer=focus.get('last_offer'),draft_pending=draft_pending,followup=offerable))
                helped.clear();helped.update(outcome)
                return {'text':text,'outcome':outcome}
            ctl={}   # backend-executed outcome of the model's ``conversation_control`` choice (never read from message text)
            async def control_hook(action):
                if action=='pause':
                    ctl['action']='pause'
                    return PAUSED_TEXT
                if action=='list_pending':
                    # Structured request only: the trusted Node layer lists the member's drafts with signed buttons; nothing
                    # is confirmed, cancelled or selected here and no message text is ever read for it.
                    ctl['review']=True
                    return PENDING_REVIEW_TEXT
                if not is_leader:return NO_DRAFT_TEXT
                if expired_notice:
                    ctl['noticed']=True    # the tool reply IS the truthful receipt: the old draft cannot be resumed, nothing was applied
                    return EXPIRED_NOTICES.get(expired.get('status'),NO_DRAFT_TEXT)
                if expired_mode and expired:
                    # the verified expired selection (explicit Reply / expired focus); only a resumable one can be resumed
                    if expired.get('status')!='resumable':
                        ctl['noticed']=True   # this tool reply IS the backend receipt; do not append it a second time
                        return EXPIRED_NOTICES.get(expired.get('status'),NO_DRAFT_TEXT)
                    if lineage and not request.get('reply_to_message_id'):raise StorageError('SETTINGS_DRAFT_STALE')
                    if channel is not None and set(lineage)-set(explicit_sources):raise StorageError('SETTINGS_DRAFT_STALE')
                    rt,res,guard=await _resume_expired(store,request,scope,trace,context,expired,sources,authorize)
                    ctl.update(action='resume',runtime=rt,guard=guard)
                    return res['text']
                target=inputs if (inputs is not None and inputs.get('parent_id')) else None
                if target is None and focus.get('state')=='paused' and focus.get('resume_reply_to_message_id'):
                    # the paused, delivered, source-free draft the backend itself selected (re-verified below)
                    held=await asyncio.to_thread(prepare_inputs,store,{**request,'reply_to_message_id':focus['resume_reply_to_message_id']})
                    if held is not None and held.get('parent_id') and not held.get('source_ids'):
                        from team_storage.team_settings import _selected_parent
                        def verify_held():
                            with store.connection() as c:_selected_parent(store,c,scope,held)
                        await asyncio.to_thread(verify_held)
                        target=held
                if target is None:
                    return clarification_text({'conversation_focus':turns.public_hint(focus)}) if focus.get('state','none')!='none' else NO_DRAFT_TEXT
                preview=await asyncio.to_thread(store.queue_confirmation_preview,scope,target['parent_id'],snapshot=trace.snapshot())
                ctl.update(action='resume',runtime=SettingsRuntime(context,deliveries=[preview['delivery_id']]))
                return RESUMED_LIVE_TEXT
            try:
                # P15: lazy bound capability (no I/O until a trusted caller invokes it; none does yet).
                resolver=TaskResolutionRuntime(store).bind(scope,origin=Origin('dm',request['dm_channel_id']),
                    authorize_sources=authorize,provenance=trace)
            except StorageError:
                resolver=None  # Unusual ingress IDs keep the pre-P15 behavior; the capability stays absent.
            context=ToolContext(partial(history,trace),execution=scope,provenance=trace,scoped_history=history,
                allowed_tools=frozenset({HISTORY_TOOL_NAME}) if channel is not None else frozenset(),
                check_execution=partial(validate_scope,store),bind_operation=partial(bind_operation,store),
                authorize_sources=authorize,capture_message=partial(capture_observed_message,store),
                observe_resources=partial(observe_result_resources,store),private_audience=PrivateAudience(scope,trace),
                team_identity=official,core_prompt=core,load_conversation=memory,task_resolver=resolver,
                settings_help=help_hook,conversation_control=control_hook,preload_conversation=preload,
                # Shared Member Context, DM minimal: the requester only (nobody else's name, role or channel is disclosed here)
                load_member_context=members_ctx.request_loader(store,scope,guild,actor_only=True,bot_user_id=request.get('bot_user_id'),
                                                               session=_member_session),
                member_pins=members_ctx.MemberPins(),
                # Phase 3: ordinary DM chat gets TOOL07/08/10 through the central binder (run applies it to unbound turns only;
                # an explicit #channel mention is the only source, no source = no task tool)
                task_binder=TaskBinder(store,write_gate=_task_write_gate,surface=('dm',request['dm_channel_id']),
                                       explicit_sources=explicit_sources,lazy=phase_checker,inquiry_reply=inquiry_reply))
            kwargs={'registry':registry}
            if settings_parser is not None:kwargs['parser']=settings_parser
            resumed_guard=None
            if resume_mode:
                runtime,result,resumed_guard=await _resume_expired(store,request,scope,trace,context,expired,sources,authorize)
            else:
                if expired_mode and expired.get('pending_id') and request.get('reply_to_message_id'):
                    def observe():  # keep the selected expired lineage on the saved reply (metadata only)
                        with store.connection() as c:
                            for resource in (expired['pending_id'],expired.get('artifact_id')):
                                if resource:trace.observe_resource(store,c,resource)
                    await asyncio.to_thread(observe)
                runtime=await asyncio.to_thread(build_dm_settings_runtime,store,request,context,inputs,**kwargs)
                context=runtime.context
                result=await runner(request['question'],context,{'user_id':owner,'delivery':'private',
                    'source_channel_id':channel or '', 'source_selection':'explicit' if explicit_sources else 'none',
                    'conversation_focus':{**turns.public_hint(focus),**({'state':focus['state']} if expired_notice else {})},
                    **({'settings_questions':inputs.get('clarification_fields',[])} if inputs is not None and inputs.get('parent_id') else {}),
                    **({'settings_reply':True} if inputs is not None and inputs.get('parent_id') else {})})
                if ctl.get('runtime') is not None:
                    # the backend executed the model's validated ``resume``: its runtime carries the new delivery/guard
                    runtime=ctl['runtime'];resumed_guard=ctl.get('guard')
            model=result.pop('_model_id',None)
            # P49-C: backend-only marker (never from the model or the user's words). A tool-free direct reply, or the unbound static
            # settings catalog help, never read leader/identity/progress/history data, so its memory survives a leader transfer.
            independent=bool(result.pop('_identity_independent',False)) or (model==turns.SETTINGS_HELP_MODEL and not bound and not resume_mode and not expired_mode)
            result.pop('dialogue_outcome',None)  # runner output never decides binding/topic
            read_only=bool(result.pop('_read_only',False))  # trusted declared-effect signal; internal, never public
            if not result.get('ok'):return result
            if runtime.status_text:result['text']=runtime.status_text
            if (expired_mode and request.get('reply_to_message_id') and ctl.get('action')!='resume' and not ctl.get('noticed') and not runtime.deliveries
                    and expired.get('status') in EXPIRED_NOTICES):
                # A reply to an expired preview was NOT applied (no draft tool exists for it): append the backend receipt so a
                # model sentence can never imply the old answer took effect.
                result['text']=(result['text']+'\n\n'+EXPIRED_NOTICES[expired['status']]).strip()
            # TOOL07 owner preview(s) of THIS turn: queue the human-readable owner-only preview + buttons through the existing
            # workflow delivery. Kept apart from runtime.deliveries so a progress preview never becomes settings focus.
            task_deliveries=[]
            binder=context.task_binder
            # A turn whose ONE outcome is a single successful new TOOL07 progress preview answers with that button-bearing
            # preview itself (created inside the reply's own transaction below); no second plain message. Anything else (several
            # previews, settings drafts, a control action...) keeps the existing two-step path exactly.
            single=(binder.previews[0] if binder is not None and len(binder.previews)==1 and result.get('workflow_status')=='awaiting_confirmation'
                    and not runtime.deliveries and not runtime.status_text and not ctl.get('action') and not ctl.get('review')
                    and not (expired_mode and request.get('reply_to_message_id')) else None)
            async def queue_previews(pending_ids):
                for pending_id in pending_ids:
                    try:
                        preview_scope=scope
                        chosen=binder.preview_scope.get(pending_id)
                        if chosen and not scope.source_ids:
                            # P0-5: a source-free DM's preview is queued on a scope narrowed to the selected task's sources (fresh live
                            # check of exactly those); nothing broader than what this request actually observed.
                            needed=tuple(sorted(set(chosen)|set(trace.snapshot().source_ids)))
                            if not set(needed)<=set(binder.observed):raise StorageError('INVALID_EVIDENCE')
                            preview_scope=await asyncio.to_thread(partial(user_scope,store,guild_id=guild,actor_id=owner,
                                                                          event_key=request['event_key'],source_ids=needed))
                            (await phase_checker(needed)(needed)).require(needed)
                        queued=await asyncio.to_thread(store.queue_confirmation_preview,preview_scope,pending_id,snapshot=trace.snapshot())
                        task_deliveries.append(queued['delivery_id'])
                    except StorageError:
                        result['text']=PREVIEW_UNSENT_TEXT;break
            if binder is not None and binder.previews and single is None:await queue_previews(binder.previews)
            if await asyncio.to_thread(qualification)!=official:raise StorageError('HISTORY_CHANGED')
            help_bound=bool(helped.get('bound') and bound and not runtime.deliveries)
            # Backend-rendered help is marked by its trusted outcome, independent of whether
            # a model was used for classification (the delivered-proof hint relies on it).
            if helped and not runtime.deliveries:model=turns.SETTINGS_HELP_MODEL
            actual=tuple(sorted(set(explicit_sources)|set(trace.snapshot().source_ids)))
            reply_trace=trace
            if queried:
                # P40: the settings answer is the backend's own render of the confirmed settings: its provenance is ONLY the owner and the
                # restricted lineage the hook proved a live grant for (none when withheld). Whatever else this turn observed (an explicit
                # channel, memory, history) never rides along on it, and it is never written to the DM memory.
                actual=tuple(sorted(queried['lineage'])) if queried['mode']=='values' else ()
                reply_trace=ProvenanceTracker(scope.team_id);reply_trace.observe_private(owner)
            reply_scope=scope
            if set(actual)-set(scope.source_ids):
                # P47: only the lazy task lookup may observe more than the DM scope; the reply/delivery is narrowed to exactly
                # those observed sources (fresh check below, same session id: session_source_ids stays the explicit selection).
                if not queried and (binder is None or not set(actual)-set(explicit_sources)<=binder.observed):raise StorageError('INVALID_EVIDENCE')
                reply_scope=await asyncio.to_thread(partial(user_scope,store,guild_id=guild,actor_id=owner,
                                                            event_key=request['event_key'],source_ids=actual))
                (await phase_checker(actual)(actual)).require(actual)
            elif actual:(await authorize(actual)).require(actual)
            # Bound help re-verifies the exact selected draft inside the reply's own write
            # transaction (same connection), so cancellation/replacement after any earlier
            # check cannot be saved as a bound answer.
            from team_storage.team_settings import _selected_parent
            guard=(lambda c:_selected_parent(store,c,scope,inputs)) if help_bound else resumed_guard
            if runtime.deliveries or task_deliveries or help_bound or actual or queried or (binder is not None and binder.previews):independent=False
            def prepare(**extra):
                # P40: a settings answer is re-derived and sealed inside the reply's own transaction (never the model's text) and is
                # never written to the DM memory; its session binds no explicit source because no memory row exists.
                return store.prepare_dm_reply(reply_scope,request,result['text'],snapshot=reply_trace.snapshot(),
                    model_id=model,prompt_version=core.revision+('' if independent else PROMPT_SUFFIX),reply_source_ids=actual,
                    session_source_ids=() if queried else explicit_sources,
                    team_identity_answer=result.get('team_identity_answer',False),team_identity_self=result.get('team_identity_self',False),
                    expected_identity=official,**({'commit_guard':guard} if guard else {}),
                    **({'settings_query':dict(queried)} if queried else {}),**extra)
            saved=None
            if single is not None:
                # the preview is created inside this reply's own transaction on the reply's real (narrowed) scope and source set;
                # a refusal stores nothing of the turn, and the plain reply below then says truthfully that it was not sent
                chosen=binder.preview_scope.get(single) or ()
                if set(chosen)<=set(reply_scope.source_ids):
                    try:saved=await asyncio.to_thread(partial(prepare,progress_preview=single))
                    except PreviewUnavailable:saved=None
                if saved is None:result['text']=PREVIEW_UNSENT_TEXT
                elif saved.get('preview_bound') is False:await queue_previews([single])   # event already answered by a plain reply (replay)
            if saved is None:saved=await asyncio.to_thread(prepare)
            saved.pop('preview_bound',None)
            if binder is not None and saved.get('delivery_id'):
                # list-page handoff, only now that the reply of this turn is stored (usable next turn once it is really sent)
                await asyncio.to_thread(binder.persist,scope,saved['delivery_id'])
            # Explicit backend dialogue outcome: verified bound help/clarification keeps the
            # settings focus even without a new delivery; unbound help never resumes it.
            topic=('settings' if runtime.deliveries or help_bound else
                   'team_identity' if result.get('team_identity_answer') else 'general')
            act=(('settings_which' if helped.get('kind')=='settings_clarify' else 'settings_help') if help_bound else None)
            # Unbound numbered catalog offer: a read-only hint for the next turn only, valid
            # once delivered and while this catalog revision is current. Topic stays general.
            if (not help_bound and helped and not bound and not runtime.deliveries and topic=='general'
                    and not request.get('source_channel_id') and not request.get('reply_to_message_id')):
                act=turns.OFFER_ACTS.get(helped.get('offer'))
            # P42: identity/help/history answers are queries by their ACTUAL outcome; they keep an open focus untouched.
            # A conversation_control outcome is never a read/query (pause/resume/notice change or report focus state); only the
            # trusted pending-listing request (a pure read of the member's drafts, nothing mutated) keeps an open focus untouched.
            controlled=bool(ctl.get('action') or ctl.get('noticed'))
            query=bool(not runtime.deliveries and not controlled and (helped or queried or read_only or ctl.get('review')))
            workflow_ids=[*runtime.deliveries,*task_deliveries]
            return {'ok':True,**saved,**({'workflow_delivery_ids':workflow_ids} if workflow_ids else {}),
                    **({'review_pending':True} if ctl.get('review') else {}),
                    '_turn_topic':topic,**({'_turn_query':True} if query else {}),**({'_turn_control':ctl['action']} if ctl.get('action') else {}),**({'_turn_act':act} if act else {}),
                    **({'_turn_catalog':CATALOG_REVISION} if act in turns.OFFER_ACTS.values() else {})}
    except StorageError as exc:return failure(str(exc.error_code))
    except Exception:return failure('UPSTREAM_UNAVAILABLE')


def main():
    load_runtime_env()
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--db',type=Path,required=True)
    args=parser.parse_args();result=asyncio.run(answer_dm(args.db,json.load(__import__('sys').stdin)))
    print('RESULT '+json.dumps(result,ensure_ascii=True));return 0


if __name__=='__main__':raise SystemExit(main())
