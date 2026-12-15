"""Settings workflow transactions; authority comes from native events, never model flags."""
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
import json
from .common import StorageError,canonical,digest,identity
from .evidence import ProjectSnapshot,validate_snapshot
from .private_chat import private_digest
from .tool_operations import _validate_scope
from .settings import allowed_at,minute

FIELDS=('timezone','remind_before_minutes','followup_interval_minutes','max_followups','leader_report_mode',
    'leader_report_events','leader_report_schedule','no_response_report_after_minutes','contact_failed_after_minutes',
    'daily_summary_time','delivery_windows')
REQUIRED=('timezone','remind_before_minutes','max_followups','leader_report_mode','leader_report_events','daily_summary_time','delivery_windows')

def validate_candidate(settings):
    """Return fixed field names and safe issue codes, without guessing any preference."""
    from meeting_ai.settings_contract import SettingsPatch
    from .store import TeamStore
    missing={k for k in REQUIRED if settings.get(k) is None};issues=[]
    if set(settings)-set(FIELDS):raise StorageError('INVALID_ARGUMENT')
    try:SettingsPatch.model_validate(settings,strict=True)
    except ValueError:return {'missing_fields':sorted(missing|{'settings'}),'validation_issues':['INVALID_FIELD_TYPE']}
    for event,field in [('contact_failed','contact_failed_after_minutes'),('no_response','no_response_report_after_minutes')]:
        events=settings.get('leader_report_events')
        if events is not None:
            if event in events and (type(settings.get(field)) is not int or settings[field]<=0):missing.add(field)
            elif event not in events and settings.get(field) is not None:issues.append('UNSELECTED_EVENT_THRESHOLD');missing.add('leader_report_events')
    if settings.get('max_followups',0) and (type(settings.get('followup_interval_minutes')) is not int or settings['followup_interval_minutes']<=0):missing.add('followup_interval_minutes')
    if settings.get('leader_report_mode') in ('scheduled','both') and not settings.get('leader_report_schedule'):missing.add('leader_report_schedule')
    if not missing and not issues:
        try:
            TeamStore.validate_settings(settings)
            zone=ZoneInfo(settings['timezone']);offset=minute(settings['daily_summary_time'])
            # Check every local weekday; DST UTC job materialisation remains a scheduler responsibility.
            monday=datetime(2026,1,5,tzinfo=zone)
            if any(not allowed_at(monday+timedelta(days=d,minutes=offset),settings['timezone'],settings['delivery_windows']) for d in range(7)):
                issues.append('SUMMARY_OUTSIDE_DELIVERY_WINDOWS');missing.update(('daily_summary_time','delivery_windows'))
        except (StorageError,ValueError,KeyError,TypeError):issues.append('INVALID_SETTINGS');missing.add('settings')
    if issues and not missing:missing.add('settings')
    return {'missing_fields':sorted(missing),'validation_issues':sorted(set(issues))}

def merge_patch(baseline,patch):
    settings={k:v for k,v in baseline.items() if k in FIELDS and v is not None}
    supplied={k:v for k,v in patch.items() if v is not None}
    settings.update(supplied)
    if 'leader_report_events' in supplied:
        for event,field in [('contact_failed','contact_failed_after_minutes'),('no_response','no_response_report_after_minutes')]:
            if event not in supplied['leader_report_events'] and field not in supplied:settings.pop(field,None)
    if supplied.get('max_followups')==0 and 'followup_interval_minutes' not in supplied:settings.pop('followup_interval_minutes',None)
    if supplied.get('leader_report_mode')=='event' and 'leader_report_schedule' not in supplied:settings.pop('leader_report_schedule',None)
    if 'remind_before_minutes' in settings:settings['remind_before_minutes']=sorted(set(settings['remind_before_minutes']))
    return settings

def _operation(store,c,team,key):
    row=c.execute("SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=?",(team,key)).fetchone()
    if not row:return None,None
    if row['state']!='completed' or not row['result_json']:raise StorageError('CONFIRMATION_REQUIRED')
    result=json.loads(row['result_json'])
    if row['tool_name']=='settings_candidate_v1':
        if row['request_digest']!=digest(result['inputs']) or result.get('candidate_digest')!=digest({k:v for k,v in result.items() if k!='candidate_digest'}):raise StorageError('INVALID_EVIDENCE')
    elif row['request_digest']!=digest(result):raise StorageError('INVALID_EVIDENCE')
    return row,result

def _record(store,c,scope,key,name,value,resource=None):
    store.insert(c,'operation_requests',id=identity(scope.team_id,key),team_id=scope.team_id,idempotency_key=key,
        tool_name=name,actor_kind='user',actor_id=scope.actor_id,request_digest=digest(value['inputs']) if name=='settings_candidate_v1' else digest(value),state='completed',
        result_json=canonical(value),result_resource_id=resource,created_at=store.now(),completed_at=store.now())

def prepare_inputs(store,request):
    """Metadata first. Caller authorizes the resulting bounded sources before reading baseline."""
    team=identity('guild',request['guild_id']);actor=request['member_id']
    origin={'raw_digest':private_digest(store,request['question']),'reply_message_id':request.get('reply_to_message_id')}
    with store.connection() as c:
        store.leader(c,team,actor)
        prior=c.execute("SELECT idempotency_key FROM operation_requests WHERE team_id=? AND actor_id=? AND tool_name='settings_draft_v1' AND json_extract(result_json,'$.event_key')=?",(team,actor,request['event_key'])).fetchone()
        if prior:
            _,value=_operation(store,c,team,prior[0])
            if value['inputs']['origin']!=origin or value['inputs'].get('dm_channel_id',request['dm_channel_id'])!=request['dm_channel_id']:raise StorageError('VERSION_CONFLICT')
            return value['inputs']
        current=c.execute('SELECT version,confirmation_event_id FROM team_settings WHERE team_id=? ORDER BY version DESC LIMIT 1',(team,)).fetchone()
        parent=None;parent_version=None;baseline_id=None;clarification=[];preview_sources=[]
        if request.get('reply_to_message_id'):
            proofs=c.execute("""SELECT op.result_json,p.kind,a.id AS preview_artifact FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id
                JOIN operation_requests op ON op.team_id=d.team_id AND op.idempotency_key='workflow-delivery:'||d.id
                JOIN pending_actions p ON p.team_id=d.team_id AND p.id=json_extract(op.result_json,'$.pending_action_id')
                WHERE d.team_id=? AND d.provider_message_id=? AND d.state='sent' AND a.destination_kind='dm'
                AND a.destination_id=? AND a.purpose='confirmation_preview'
                AND op.tool_name='workflow_delivery_v1'""",(team,request['reply_to_message_id'],actor)).fetchall()
            if len(proofs)!=1:raise StorageError('SETTINGS_DRAFT_STALE')
            proof=proofs[0]
            if proof['kind']!='team_settings':return None
            preview_sources=store.source_ids(c,proof['preview_artifact'],team)
            fixed=json.loads(proof[0])
            parent=fixed.get('pending_action_id')
            if fixed.get('preview_format') in (2,3):clarification=fixed.get('clarification_fields',[])
            row=c.execute("SELECT id,version,base_version,state,expires_at,required_confirmer FROM pending_actions WHERE id=? AND team_id=? AND kind='team_settings'",(parent,team)).fetchone()
            if (not row or row['required_confirmer']!=actor or row['state'] not in ('awaiting_confirmation','needs_clarification') or row['expires_at']<=store.now()
                    or row['base_version']!=(current['version'] if current else 0)):raise StorageError('SETTINGS_DRAFT_STALE')
            baseline_id=parent
            parent_version=row['version']
        elif current:
            baseline_id=c.execute('SELECT pending_action_id FROM confirmation_events WHERE id=? AND team_id=?',(current['confirmation_event_id'],team)).fetchone()[0]
        sources=sorted(set(store.source_ids(c,baseline_id,team) if baseline_id else [])|set(preview_sources))
        if request.get('source_channel_id'):
            source=c.execute("SELECT id FROM sources WHERE team_id=? AND channel_id=? AND availability='present'",(team,request['source_channel_id'])).fetchone()
            if not source:raise StorageError('INVALID_EVIDENCE')
            sources=sorted(set(sources)|{source[0]})
        from .settings_lifecycle import leader_epoch
        return {'origin':origin,'base_version':current['version'] if current else 0,'parent_id':parent,'parent_version':parent_version,
                'baseline_id':baseline_id,'source_ids':sources,'event_key':request['event_key'],
                'dm_channel_id':request['dm_channel_id'],'leader_epoch':leader_epoch(c,team),
                **({'clarification_fields':clarification} if clarification else {})}

def _selected_parent(store,c,scope,inputs):
    """Recheck the exact delivered preview after source authorization and at commit."""
    from .confirmation import _preview
    rows=c.execute("""SELECT a.id,d.id AS delivery_id FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id
        WHERE d.team_id=? AND d.provider_message_id=? AND d.state='sent'
        AND a.destination_kind='dm' AND a.destination_id=? AND a.purpose='confirmation_preview'""",
        (scope.team_id,inputs['origin']['reply_message_id'],scope.actor_id)).fetchall()
    if len(rows)!=1:raise StorageError('SETTINGS_DRAFT_STALE')
    row=rows[0]
    try:pending,preview_sources,_=_preview(store,c,scope.team_id,scope.actor_id,row[0],inputs['origin']['reply_message_id'])
    except StorageError as exc:
        if str(exc.error_code) in ('INVALID_EVIDENCE','CONFIRMATION_REQUIRED','VERSION_CONFLICT','HISTORY_CHANGED'):
            raise StorageError('SETTINGS_DRAFT_STALE') from None
        raise
    if pending['id']!=inputs['parent_id'] or pending['version']!=inputs['parent_version']:raise StorageError('VERSION_CONFLICT')
    if not {source['id'] for source in preview_sources}.issubset(scope.source_ids):raise StorageError('SETTINGS_DRAFT_STALE')
    proof=c.execute("SELECT result_json FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name='workflow_delivery_v1'",
                    (scope.team_id,'workflow-delivery:'+row['delivery_id'])).fetchone()
    if not proof or not proof['result_json']:raise StorageError('SETTINGS_DRAFT_STALE')
    fixed=json.loads(proof['result_json'])
    expected=fixed.get('clarification_fields',[]) if fixed.get('preview_format') in (2,3) else []
    if inputs.get('clarification_fields',[])!=expected:raise StorageError('SETTINGS_DRAFT_STALE')
    return pending


def observe_selected_parent(store,scope,inputs,tracker):
    """Bind dialogue help to the exact delivered preview without reading draft values.

    Same full checks as read_baseline (scope, leader, exact preview/version/sources,
    pinned questions); then the draft and preview lineage is observed so a reply that
    reveals which questions were asked keeps the draft's source/private provenance.
    """
    if not inputs or not inputs.get('parent_id'):raise StorageError('SETTINGS_DRAFT_STALE')
    with store.connection() as c:
        _validate_scope(c,store,scope,write=True);store.leader(c,scope.team_id,scope.actor_id)
        pending=_selected_parent(store,c,scope,inputs)
        artifact=c.execute("""SELECT a.id FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id
            WHERE d.team_id=? AND d.provider_message_id=? AND d.state='sent' AND a.destination_kind='dm'
            AND a.destination_id=? AND a.purpose='confirmation_preview'""",
            (scope.team_id,inputs['origin']['reply_message_id'],scope.actor_id)).fetchone()
        if not artifact:raise StorageError('SETTINGS_DRAFT_STALE')
        for resource in (pending['id'],artifact[0]):tracker.observe_resource(store,c,resource)
        tracker.observe_private(scope.actor_id)
        return list(inputs.get('clarification_fields',[]))


def read_baseline(store,scope,inputs,snapshot):
    with store.connection() as c:
        _validate_scope(c,store,scope,write=True);store.leader(c,scope.team_id,scope.actor_id)
        if inputs['parent_id']:_selected_parent(store,c,scope,inputs)
        versions=dict(snapshot.source_versions);evidence=set(snapshot.evidence_ids)
        for source in scope.source_ids:
            row=c.execute("SELECT history_version FROM sources WHERE id=? AND team_id=? AND availability='present'",(source,scope.team_id)).fetchone()
            if not row or (source in versions and versions[source]!=row[0]):raise StorageError('HISTORY_CHANGED')
            versions[source]=row[0]
        baseline={}
        if inputs['baseline_id']:
            p=c.execute('SELECT immutable_payload,redacted_at FROM pending_actions WHERE id=? AND team_id=?',(inputs['baseline_id'],scope.team_id)).fetchone()
            if p and p['immutable_payload'] and not p['redacted_at']:
                baseline=json.loads(p['immutable_payload'])['data']
            elif inputs['parent_id']:raise StorageError('CONFIRMATION_REQUIRED')
            else:
                row=c.execute('SELECT * FROM team_settings WHERE team_id=? AND version=?',(scope.team_id,inputs['base_version'])).fetchone()
                if row:
                    baseline={k:row[k] for k in FIELDS}
                    for k in ('remind_before_minutes','leader_report_events','leader_report_schedule','delivery_windows'):
                        if baseline[k] is not None:baseline[k]=json.loads(baseline[k])
            evidence.update(r[0] for r in c.execute('SELECT source_ref_id FROM resource_evidence WHERE resource_id=? AND team_id=?',(inputs['baseline_id'],scope.team_id)))
        extended=ProjectSnapshot(scope.team_id,tuple(versions.items()),tuple(evidence),snapshot.captured_ids,snapshot.private_owner_ids)
        validate_snapshot(c,scope.team_id,extended)
        return {k:v for k,v in baseline.items() if k in FIELDS and v is not None},extended

def draft_replay(store,scope,operation,inputs):
    with store.connection() as c:
        store.leader(c,scope.team_id,scope.actor_id)
        _,value=_operation(store,c,scope.team_id,'settings-draft:'+operation.key)
        if value and value['inputs']['origin']!=inputs['origin']:raise StorageError('VERSION_CONFLICT')
        return value

def load_candidate(store,scope,operation,inputs):
    with store.connection() as c:
        store.leader(c,scope.team_id,scope.actor_id)
        _,value=_operation(store,c,scope.team_id,'settings-candidate:'+operation.key)
        if value and (value['inputs']!=inputs or value['expires_at']<=store.now()):raise StorageError('VERSION_CONFLICT')
        return value

def pin_candidate(store,scope,operation,inputs,settings,snapshot,metadata):
    with store.connection(write=True) as c:
        _validate_scope(c,store,scope,write=True);store.leader(c,scope.team_id,scope.actor_id);validate_snapshot(c,scope.team_id,snapshot)
        key='settings-candidate:'+operation.key
        _,old=_operation(store,c,scope.team_id,key)
        if old:
            if old['inputs']!=inputs or old['expires_at']<=store.now():raise StorageError('VERSION_CONFLICT')
            return old
        value={'inputs':inputs,'settings':settings,'validation':validate_candidate(settings),
               'source_versions':list(snapshot.source_versions),'evidence_ids':list(snapshot.evidence_ids),
               'expires_at':store.later(3600),'metadata':metadata}
        value['candidate_digest']=digest(value)
        _record(store,c,scope,key,'settings_candidate_v1',value)
        return value

def create_settings_draft(store,invocation,inputs,candidate,private_ref):
    scope=invocation.execution;key='settings-draft:'+invocation.operation.key
    snapshot=ProjectSnapshot(scope.team_id,tuple(tuple(pair) for pair in candidate['source_versions']),
        tuple(candidate['evidence_ids']),(),invocation.provenance.private_owner_ids)
    with store.connection(write=True) as c:
        _validate_scope(c,store,scope,write=True);store.leader(c,scope.team_id,scope.actor_id)
        validate_snapshot(c,scope.team_id,invocation.provenance)
        _,old=_operation(store,c,scope.team_id,key)
        if old:
            if old['inputs']['origin']!=inputs['origin']:raise StorageError('VERSION_CONFLICT')
            return old
        validate_snapshot(c,scope.team_id,snapshot)
        from .settings_lifecycle import leader_epoch
        if 'leader_epoch' in inputs and inputs['leader_epoch']!=leader_epoch(c,scope.team_id):raise StorageError('VERSION_CONFLICT')
        current=c.execute('SELECT COALESCE(MAX(version),0) FROM team_settings WHERE team_id=?',(scope.team_id,)).fetchone()[0]
        if current!=inputs['base_version'] or candidate['expires_at']<=store.now():
            raise StorageError('SETTINGS_DRAFT_STALE' if inputs['parent_id'] else 'VERSION_CONFLICT')
        if inputs['parent_id']:
            _selected_parent(store,c,scope,inputs)
            p=c.execute('SELECT state,version,required_confirmer,expires_at,immutable_payload FROM pending_actions WHERE id=? AND team_id=?',(inputs['parent_id'],scope.team_id)).fetchone()
            if not p or p['required_confirmer']!=scope.actor_id or p['version']!=inputs['parent_version'] or p['expires_at']<=store.now() or p['state'] not in ('awaiting_confirmation','needs_clarification'):raise StorageError('SETTINGS_DRAFT_STALE')
            if json.loads(p['immutable_payload'])['data']==candidate['settings']:
                delivery=store._queue_confirmation_preview_in_transaction(c,scope,inputs['parent_id'],snapshot=snapshot)
                value={'inputs':inputs,'event_key':scope.event_key,'pending_id':inputs['parent_id'],'version':p['version'],
                       'delivery_id':delivery['delivery_id'],'missing_fields':candidate['validation']['missing_fields'],'reused':True}
                _record(store,c,scope,key,'settings_draft_v1',value,inputs['parent_id'])
                return value
        validation=candidate['validation'];rid=identity(scope.team_id,'settings-draft',invocation.operation.key)
        result=store._draft_action_in_transaction(c,scope.team_id,scope.actor_id,'team_settings',candidate['settings'],
            base_version=inputs['base_version'],sources=scope.source_ids,provenance=snapshot,private_evidence_ref=private_ref,
            missing_fields=validation['missing_fields'],rid=rid,validation_issues=validation['validation_issues'])
        # Candidate deadline is absolute: replay cannot extend the human confirmation window.
        c.execute('UPDATE pending_actions SET expires_at=? WHERE id=?',(candidate['expires_at'],rid))
        delivery=store._queue_confirmation_preview_in_transaction(c,scope,rid,snapshot=snapshot)
        if inputs['parent_id']:c.execute("UPDATE pending_actions SET state='superseded' WHERE id=?",(inputs['parent_id'],))
        value={'inputs':inputs,'event_key':scope.event_key,'pending_id':rid,'version':result['version'],
               'delivery_id':delivery['delivery_id'],'missing_fields':validation['missing_fields']}
        _record(store,c,scope,key,'settings_draft_v1',value,rid)
        return value

def resume_expired_settings_draft(store,scope,selection,*,snapshot,private_ref,request):
    """P38-C explicit resume (trusted backend control, never a model tool).

    The caller already ran live membership/source ACL checks outside this transaction.
    Here every DB-side authority fact is re-read first (role, leader epoch, formal base,
    exact selection/preview proof, DM binding, sources/history, eligibility); only then
    are the saved structured values read. A new immutable pending + preview is created
    and the expired parent becomes superseded; the old pending/buttons are never revived.
    A retry of the same event returns the committed result (never resumes the root twice).
    """
    from .settings_lifecycle import (LIVE,RESUME_MARKER,RESUME_TOOL_KEY,classify_expired,expired_focus,
        expired_reply_selection,leader_epoch,lineage_sources,resume_record,verify_preview_content)
    team=scope.team_id;owner=scope.actor_id;dm=request['dm_channel_id']
    origin={'raw_digest':private_digest(store,request['question']),'reply_message_id':request.get('reply_to_message_id')}
    with store.connection(write=True) as c:
        _validate_scope(c,store,scope,write=True);store.leader(c,team,owner)
        epoch=leader_epoch(c,team)
        current=c.execute('SELECT COALESCE(MAX(version),0) FROM team_settings WHERE team_id=?',(team,)).fetchone()[0]
        prior=resume_record(c,team,owner,scope.event_key)
        if prior:
            fixed=prior['inputs']
            if fixed['origin']!=origin or fixed['dm_channel_id']!=dm:raise StorageError('VERSION_CONFLICT')
            if fixed['leader_epoch']!=epoch or fixed['base_version']!=current or set(fixed['source_ids'])!=set(scope.source_ids):
                raise StorageError('SETTINGS_DRAFT_STALE')
            p=c.execute('SELECT state,expires_at,required_confirmer FROM pending_actions WHERE id=? AND team_id=?',(prior['pending_id'],team)).fetchone()
            if not p or p['state'] not in LIVE or p['expires_at']<=store.now() or p['required_confirmer']!=owner:
                raise StorageError('SETTINGS_DRAFT_STALE')
            validate_snapshot(c,team,snapshot)
            return prior
        if selection.get('replay'):raise StorageError('SETTINGS_DRAFT_STALE')
        if selection.get('reply_to_message_id'):
            again=expired_reply_selection(store,c,team,owner,dm,selection['reply_to_message_id'])
            if not again or again['pending_id']!=selection['pending_id'] or again['pending_version']!=selection['pending_version']:
                raise StorageError('SETTINGS_DRAFT_STALE')
            verify_preview_content(c,team,again['artifact_id'])  # full-text proof only after live ACL
        else:
            # Without an explicit reply, re-derive the whole focus at write time (metadata
            # only): any live, undelivered or source-bound live draft that appeared after the
            # turn was pinned makes the implicit selection stale; a live draft always wins.
            from .conversation_focus import _settings_candidates
            live,waiting,restricted=_settings_candidates(store,c,request)
            if live or waiting or restricted:raise StorageError('SETTINGS_DRAFT_STALE')
            again=expired_focus(store,c,team,owner,dm) or {}
            if (again.get('state')!='expired' or again['expired_pending_id']!=selection['pending_id']
                    or again['expired_pending_version']!=selection['pending_version']):raise StorageError('SETTINGS_DRAFT_STALE')
        p=c.execute("SELECT * FROM pending_actions WHERE id=? AND team_id=? AND kind='team_settings'",(selection['pending_id'],team)).fetchone()
        if (not p or p['state'] not in LIVE or p['expires_at']>store.now() or p['required_confirmer']!=owner
                or p['version']!=selection['pending_version'] or p['base_version']!=current
                or classify_expired(c,team,owner,p['id'])!='resumable'):raise StorageError('SETTINGS_DRAFT_STALE')
        lineage=lineage_sources(store,c,team,{**selection,**({'artifact_id':again.get('artifact_id')} if again.get('artifact_id') else {})})
        if (set(lineage)-set(scope.source_ids)) or (lineage and not selection.get('reply_to_message_id')):
            raise StorageError('SETTINGS_DRAFT_STALE')
        validate_snapshot(c,team,snapshot)
        # Authority established: only now read the saved, schema-limited values.
        fixed=json.loads(p['immutable_payload'])
        if digest(fixed)!=p['payload_digest']:raise StorageError('INVALID_EVIDENCE')
        for source,version in fixed.get('source_versions',[]):
            row=c.execute("SELECT history_version FROM sources WHERE id=? AND team_id=? AND availability='present'",(source,team)).fetchone()
            if not row or row[0]!=version:raise StorageError('SETTINGS_DRAFT_STALE')
        data={k:v for k,v in fixed['data'].items() if k in FIELDS and v is not None}
        validation=validate_candidate(data)
        rid=identity(team,'settings-resume',scope.event_key)
        result=store._draft_action_in_transaction(c,team,owner,'team_settings',data,base_version=current,sources=lineage,
            provenance=snapshot,private_evidence_ref=private_ref,missing_fields=validation['missing_fields'],rid=rid,
            validation_issues=validation['validation_issues'])
        if c.execute("UPDATE pending_actions SET state='superseded' WHERE id=? AND team_id=? AND state IN ('needs_clarification','awaiting_confirmation')",
                     (p['id'],team)).rowcount!=1:raise StorageError('VERSION_CONFLICT')
        delivery=store._queue_confirmation_preview_in_transaction(c,scope,rid,snapshot=snapshot)
        inputs={'origin':origin,'base_version':current,'parent_id':p['id'],'parent_version':p['version'],'baseline_id':p['id'],
                'source_ids':sorted(scope.source_ids),'event_key':scope.event_key,'dm_channel_id':dm,'leader_epoch':epoch,
                'resume':RESUME_MARKER}
        value={'inputs':inputs,'event_key':scope.event_key,'pending_id':rid,'version':result['version'],
               'delivery_id':delivery['delivery_id'],'missing_fields':validation['missing_fields']}
        _record(store,c,scope,RESUME_TOOL_KEY+scope.event_key,'settings_draft_v1',value,rid)
        return value

def apply_confirmed_settings(store,invocation,payload):
    scope=invocation.execution;ref=scope.confirmation
    if (not ref or ref.kind!='team_settings' or payload!={'draft_id':ref.pending_id,'draft_version':ref.pending_version}
            or invocation.provenance.private_owner_ids):raise StorageError('CONFIRMATION_REQUIRED')
    with store.connection(write=True) as c:
        _validate_scope(c,store,scope,write=True);store.leader(c,scope.team_id,scope.actor_id)
        ce=c.execute('SELECT * FROM confirmation_events WHERE id=? AND team_id=?',(ref.event_id,scope.team_id)).fetchone()
        validate_snapshot(c,scope.team_id,invocation.provenance)
        if not ce or ce['event_key']!=scope.event_key:raise StorageError('INVALID_EVIDENCE')
        native=c.execute("SELECT result_json FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name='human_confirmation_v1'",(scope.team_id,'human-confirmation:'+ce['event_key'])).fetchone()
        if not native or json.loads(native[0]).get('confirmation_event_id')!=ce['id']:raise StorageError('INVALID_EVIDENCE')
        old=c.execute('SELECT version,effective_at FROM team_settings WHERE team_id=? AND confirmation_event_id=?',(scope.team_id,ce['id'])).fetchone()
        if old:return {'state':'applied',**dict(old)}
        p=c.execute('SELECT * FROM pending_actions WHERE id=? AND team_id=?',(ref.pending_id,scope.team_id)).fetchone()
        if not p or not p['immutable_payload'] or p['redacted_at'] or p['expires_at']<=store.now() or ce['confirmed_at']>=p['expires_at']:raise StorageError('CONFIRMATION_REQUIRED')
        fixed=json.loads(p['immutable_payload'])
        if digest(fixed)!=ref.payload_digest or p['version']!=ref.pending_version or p['required_confirmer']!=scope.actor_id:raise StorageError('INVALID_EVIDENCE')
        if not set(store.source_ids(c,p['id'],scope.team_id)).issubset(scope.source_ids):raise StorageError('INVALID_EVIDENCE')
        for source,version in fixed.get('source_versions',[]):
            row=c.execute("SELECT history_version FROM sources WHERE id=? AND team_id=? AND availability='present'",(source,scope.team_id)).fetchone()
            if not row or row[0]!=version:raise StorageError('HISTORY_CHANGED')
        validation=validate_candidate(fixed['data'])
        if validation['missing_fields'] or validation['validation_issues']:raise StorageError('INVALID_ARGUMENT')
        high=c.execute("SELECT MAX(window_end) FROM daily_summary_windows WHERE team_id=? AND state<>'superseded'",(scope.team_id,)).fetchone()[0]
        if high and high>store.now():return {'state':'blocked','reason_code':'SEALED_WINDOW_CONFLICT','sealed_until':high,'expires_at':p['expires_at']}
        version=store._apply_settings_in_transaction(c,scope.team_id,scope.actor_id,ce['id'],strict=True)
        row=c.execute('SELECT effective_at FROM team_settings WHERE team_id=? AND version=?',(scope.team_id,version)).fetchone()
        return {'state':'applied','version':version,'effective_at':row[0]}
