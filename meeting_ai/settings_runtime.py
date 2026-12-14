"""Backend-owned settings services and plans. Extension authors submit only TOOL modules."""
import asyncio,json,logging
from dataclasses import dataclass,field,replace
from functools import partial
from importlib import import_module
from pkgutil import iter_modules
from team_storage.common import StorageError
from team_storage.evidence import (ProvenanceTracker,HistorySnapshot,PrivateCommandEvent,capture_private_command)
from team_storage.tool_operations import user_scope,validate_scope,bind_operation
from team_storage.tool_plan import save_plan,PlannedCall,resolve_plan_step
from team_storage import team_settings as domain
from .tool_context import ToolContext,PrivateAudience
from .tool_contract import ToolArguments,Service,ToolResult
from .tools import DEFAULT_REGISTRY
from .tool_registry import load_registry,RegistryError
from .settings_contract import SettingsPatch,ApplyTeamSettingsArgs
from .settings_parser import extract_settings_patch
from .evidence import observe_result_resources

NAMES={'draft_team_settings':'team_settings_draft','apply_team_settings':'team_settings_apply'}

def _schema(value):
    if isinstance(value,dict):return {k:_schema(v) for k,v in value.items() if k!='title'}
    if isinstance(value,list):return [_schema(v) for v in value]
    return value

def settings_registry(package='meeting_ai.team_tools'):
    """Atomic extension failure disables settings only. Package name is backend-selected."""
    try:
        root=import_module(package)
        files={m.name for m in iter_modules(root.__path__)}
        if not files.issubset(NAMES):raise RegistryError('Unexpected settings module')
        for name in files:
            if getattr(getattr(import_module(package+'.'+name),'TOOL',None),'name',None)!=name:raise RegistryError('File/manifest mismatch')
        registry=load_registry(package,base=DEFAULT_REGISTRY,service_versions={s:1 for s in NAMES.values()})
        installed=set(registry.tools)-set(DEFAULT_REGISTRY.tools)
        for name in installed:
            if name not in NAMES:raise RegistryError('Unexpected manifest')
            tool=registry.tools[name];args=ToolArguments if name=='draft_team_settings' else ApplyTeamSettingsArgs
            if (tool.effect!='write' or not tool.retry_safe or tool.requires!=((NAMES[name],1),)
                    or tool.modes!=frozenset({'direct','ptc'}) or tool.actor_kinds!=frozenset({'user'})
                    or _schema(tool.arguments.model_json_schema())!=_schema(args.model_json_schema())):
                raise RegistryError('Settings contract mismatch')
        return registry,installed==set(NAMES)
    except Exception:
        logging.warning('[settings] extension disabled: invalid module contract')
        return DEFAULT_REGISTRY,False

@dataclass
class SettingsRuntime:
    context:ToolContext
    deliveries:list[str]=field(default_factory=list)
    status_text:str|None=None

def build_dm_settings_runtime(store,request,context,inputs,*,registry=None,parser=None):
    runtime=SettingsRuntime(context)
    if inputs is None:return runtime
    registry,ready=settings_registry() if registry is None else (registry,set(NAMES).issubset(registry.tools))
    if not ready:return runtime
    scope=context.execution
    if parser is None:
        async def parser(text,baseline):
            return await extract_settings_patch(text,baseline,clarification_fields=inputs.get('clarification_fields',()))
    async def draft(invocation,payload):
        replay=await asyncio.to_thread(domain.draft_replay,store,scope,invocation.operation,inputs)
        if replay is None:
            candidate=await asyncio.to_thread(domain.load_candidate,store,scope,invocation.operation,inputs)
            if candidate is None:
                baseline,snapshot=await asyncio.to_thread(domain.read_baseline,store,scope,inputs,invocation.provenance)
                async with asyncio.timeout(20):patch,metadata=await parser(request['question'],baseline)
                if not isinstance(patch,SettingsPatch):raise StorageError('INVALID_ARGUMENT')
                settings=domain.merge_patch(baseline,patch.model_dump(exclude_none=True))
                candidate=await asyncio.to_thread(domain.pin_candidate,store,scope,invocation.operation,inputs,settings,snapshot,metadata)
            evidence=await asyncio.to_thread(capture_private_command,store,
                PrivateCommandEvent(scope.guild_id,scope.actor_id,scope.event_key,'dm',request['question']),purpose='team_settings',ttl_seconds=3600)
            replay=await asyncio.to_thread(domain.create_settings_draft,store,invocation,inputs,candidate,evidence)
        def state():
            with store.connection() as c:return c.execute('SELECT state,expires_at FROM pending_actions WHERE id=? AND team_id=?',(replay['pending_id'],scope.team_id)).fetchone()
        row=await asyncio.to_thread(state)
        if not row or row['expires_at']<=store.now() or row['state'] not in ('awaiting_confirmation','needs_clarification'):
            runtime.status_text='這則訊息的草稿已處理或到期；沒有重建草稿或再次套用。'
            status='needs_clarification'
        else:
            if replay['delivery_id'] not in runtime.deliveries:runtime.deliveries.append(replay['delivery_id'])
            status='needs_clarification' if replay['missing_fields'] else 'awaiting_confirmation'
            runtime.status_text='已建立團隊偏好草稿，尚未生效。請用 Discord 的「回覆」功能回答下方草稿的問題。' if replay['missing_fields'] else '團隊設定已整理好，尚未生效。請核對下方草稿，再按該則訊息的「確認此版本」。'
            if replay['missing_fields'] and not scope.source_ids:
                runtime.status_text='已建立團隊偏好草稿，尚未生效。若只有一份有效設定草稿，可直接回答下方問題；多份或要指定版本時，請用 Discord 的「回覆」功能選擇。'
            if replay.get('reused'):
                runtime.status_text='未修改或套用設定；下方是同一份尚未生效的草稿。請繼續回答問題，或明確說明要修改的項目。'
        return ToolResult(status,{'pending_id':replay['pending_id'],'version':replay['version'],'missing_fields':replay['missing_fields']},resource_ids=(replay['pending_id'],))
    plan=save_plan(store,scope,'team_settings_draft',[PlannedCall.from_arguments('draft','draft_team_settings',{})])
    runtime.context=replace(context,registry=registry,allowed_tools=context.allowed_tools|{'draft_team_settings'},
        services={**context.services,'team_settings_draft':Service(1,'write',draft,private_control=True)},
        plan=plan,resolve_operation=partial(resolve_plan_step,store))
    return runtime

def build_confirmed_settings_runtime(store,resolved,actor,authorize,*,registry=None,mode='direct'):
    registry,ready=settings_registry() if registry is None else (registry,set(NAMES).issubset(registry.tools))
    if not ready:raise StorageError('TOOL_NOT_AVAILABLE')
    # Only a previously verified native preview/ce can select this new workflow.
    scope=user_scope(store,guild_id=resolved['guild_id'],actor_id=actor,event_key=resolved['confirmation_event_key'],
        source_ids=tuple(s['id'] for s in resolved['sources']),confirmation_event_id=resolved['confirmation_event_id'])
    if scope.confirmation.pending_id!=resolved['pending_id'] or scope.confirmation.kind!='team_settings':raise StorageError('INVALID_EVIDENCE')
    trace=ProvenanceTracker(scope.team_id)
    for source in resolved['sources']:trace.observe(HistorySnapshot(scope.team_id,source['id'],source['history_version'],()))
    async def history():raise StorageError('TOOL_NOT_AVAILABLE')
    async def apply(invocation,payload):
        result=await asyncio.to_thread(domain.apply_confirmed_settings,store,invocation,payload)
        return ToolResult('completed' if result['state']=='applied' else 'needs_clarification',result,resource_ids=(scope.confirmation.pending_id,))
    args={'draft_id':scope.confirmation.pending_id,'draft_version':scope.confirmation.pending_version}
    plan=save_plan(store,scope,'team_settings_apply',[PlannedCall.from_arguments('apply','apply_team_settings',args)])
    context=ToolContext(history,execution=scope,mode=mode,registry=registry,allowed_tools={'apply_team_settings'},
        provenance=trace,private_audience=PrivateAudience(scope,trace),authorize_sources=authorize,
        bind_operation=partial(bind_operation,store),check_execution=partial(validate_scope,store),
        observe_resources=partial(observe_result_resources,store),services={'team_settings_apply':Service(1,'write',apply)},
        plan=plan,resolve_operation=partial(resolve_plan_step,store))
    return context,args
