"""Native human confirmation controllers. Never register these methods as model tools."""
import json
import re
from .common import StorageError,canonical,digest,identity
from .evidence import ProjectSnapshot
from .membership import require_member
from .private_proof import bind_confirmation
from .tool_operations import user_scope
from .workflow_delivery import _pending,delivery_authority


def confirm_in_transaction(store,c,team,pending_id,actor,event_key,expected_digest,expected_version,*,strict=False):
    require_member(c,team,actor)
    row=c.execute('SELECT * FROM pending_actions WHERE id=? AND team_id=?',(pending_id,team)).fetchone()
    if not row or row['required_confirmer']!=str(actor):raise StorageError('ROLE_REQUIRED')
    if row['payload_digest']!=expected_digest or row['version']!=expected_version:raise StorageError('VERSION_CONFLICT')
    previous=c.execute('SELECT * FROM confirmation_events WHERE team_id=? AND event_key=?',(team,event_key)).fetchone()
    _pending(store,c,team,pending_id,confirmed=previous is not None,valid_at=previous['confirmed_at'] if previous else None)
    if previous:
        if previous['pending_action_id']!=pending_id:raise StorageError('INVALID_EVIDENCE')
        bind_confirmation(c,row,previous,store.now(),strict=strict)
        return dict(previous)
    event_id=identity(team,'confirm',event_key)
    store.insert(c,'confirmation_events',id=event_id,team_id=team,pending_action_id=pending_id,confirmer_user_id=str(actor),
        payload_digest=expected_digest,pending_version=expected_version,event_key=event_key,confirmed_at=store.now(),action_kind=row['kind'])
    c.execute("UPDATE pending_actions SET state='confirmed' WHERE id=? AND state='awaiting_confirmation'",(pending_id,))
    event=dict(c.execute('SELECT * FROM confirmation_events WHERE id=?',(event_id,)).fetchone())
    bind_confirmation(c,row,event,store.now(),strict=strict)
    return event


def _descriptor(store,c,team,pending_id,actor):
    p,payload=_pending(store,c,team,pending_id,allow_clarification=True)
    if p['required_confirmer']!=str(actor):raise StorageError('ROLE_REQUIRED')
    sources=[dict(r) for r in c.execute('''SELECT s.* FROM sources s JOIN resource_sources rs ON rs.source_id=s.id AND rs.team_id=s.team_id
        WHERE rs.resource_id=? AND s.team_id=? ORDER BY s.id''',(pending_id,team))]
    if any(s['availability']!='present' for s in sources):raise StorageError('INVALID_EVIDENCE')
    if sources and payload.get('source_versions')!=[[s['id'],s['history_version']] for s in sources]:
        raise StorageError('HISTORY_CHANGED')
    current=c.execute('SELECT version FROM teams WHERE id=?',(team,)).fetchone()
    fixed={'pending_id':p['id'],'version':p['version'],'payload_digest':p['payload_digest'],
           'actor':str(actor),'kind':p['kind'],'state':p['state'],'destinations':payload['destinations'],
           'team_version':current[0],'sources':[(s['id'],s['history_version']) for s in sources]}
    return p,sources,digest(fixed)


def pending_metadata(store,guild_id,actor):
    team=identity('guild',str(guild_id))
    with store.connection() as c:
        require_member(c,team,actor)
        rows=c.execute("""SELECT p.id FROM pending_actions p JOIN resources r ON r.id=p.id AND r.team_id=p.team_id
            WHERE p.team_id=? AND p.required_confirmer=? AND p.state IN ('awaiting_confirmation','needs_clarification') AND p.expires_at>?
            ORDER BY r.created_at DESC,p.id""",(team,str(actor),store.now()))
        result=[]
        for row in rows:
            try:p,sources,binding=_descriptor(store,c,team,row[0],actor)
            except StorageError:continue
            result.append({'pending_id':p['id'],'binding':binding,'sources':sources})
            if len(result)==10:break
        return result


def preview_pending(store,request):
    team=identity('guild',str(request['guild_id']))
    with store.connection() as c:
        p,sources,binding=_descriptor(store,c,team,request['pending_id'],request['actor_id'])
        if binding!=request['binding']:raise StorageError('VERSION_CONFLICT')
    scope=user_scope(store,guild_id=request['guild_id'],actor_id=request['actor_id'],event_key='message:'+request['event_id'],source_ids=[s['id'] for s in sources])
    snapshot=ProjectSnapshot(team,tuple((s['id'],s['history_version']) for s in sources),private_owner_ids=(str(request['actor_id']),))
    return store.queue_confirmation_preview(scope,p['id'],snapshot=snapshot)


def _preview(store,c,team,actor,artifact_id,message_id):
    row=c.execute('''SELECT d.*,a.deleted_at AS artifact_deleted,a.invalidated_at AS artifact_invalidated,
        a.redacted_at AS artifact_redacted,a.expires_at AS artifact_expires FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id
        WHERE a.id=? AND a.team_id=? AND a.purpose='confirmation_preview' AND a.destination_kind='dm'
        AND a.destination_id=? AND d.state='sent' AND d.provider_message_id=?''',(artifact_id,team,str(actor),str(message_id))).fetchone()
    if not row or row['artifact_deleted'] or row['artifact_invalidated'] or row['artifact_redacted'] or (row['artifact_expires'] and row['artifact_expires']<=store.now()):
        raise StorageError('INVALID_EVIDENCE')
    proof=c.execute("SELECT result_json FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name='workflow_delivery_v1'",(team,'workflow-delivery:'+row['id'])).fetchone()
    if not proof:raise StorageError('INVALID_EVIDENCE')
    fixed=json.loads(proof['result_json'])
    if fixed['kind']!='control':raise StorageError('INVALID_EVIDENCE')
    # The original delivered preview and its pinned sources must still be valid.
    delivery_authority(store,c,row)
    p,sources,binding=_descriptor(store,c,team,fixed['pending_action_id'],actor)
    sources=[dict(s) for s in c.execute('''SELECT s.* FROM sources s JOIN resource_sources rs ON rs.source_id=s.id AND rs.team_id=s.team_id
        WHERE rs.resource_id=? AND s.team_id=? ORDER BY s.id''',(artifact_id,team))]
    if any(s['availability']!='present' for s in sources):raise StorageError('INVALID_EVIDENCE')
    return p,sources,digest({'pending_binding':binding,'artifact_id':artifact_id,'message_id':str(message_id),
                           'preview_sources':[(s['id'],s['history_version']) for s in sources]})


def inspect_confirmation(store,request):
    team=identity('guild',str(request['guild_id']))
    with store.connection() as c:
        p,sources,binding=_preview(store,c,team,request['actor_id'],request['artifact_id'],request['message_id'])
        return {'binding':binding,'sources':sources,'pending_id':p['id']}


def act_confirmation(store,request):
    if request['action'] not in ('yes','no') or not re.fullmatch(r'[1-9][0-9]*',request['event_id']):raise StorageError('INVALID_ARGUMENT')
    team=identity('guild',str(request['guild_id']));actor=str(request['actor_id'])
    event_key='interaction:'+request['event_id'];key='human-confirmation:'+event_key
    fingerprint=digest(request)
    with store.connection(write=True) as c:
        require_member(c,team,actor)
        prior=c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=?',(team,key)).fetchone()
        if prior:
            if prior['request_digest']!=fingerprint or prior['actor_id']!=actor:raise StorageError('INVALID_EVIDENCE')
            result=json.loads(prior['result_json'])
            p=c.execute('SELECT * FROM pending_actions WHERE id=? AND team_id=?',(result['pending_id'],team)).fetchone()
            if not p or p['required_confirmer']!=actor:raise StorageError('ROLE_REQUIRED')
            if p['kind']!='progress_share':store.leader(c,team,actor)
            return result
        p,sources,binding=_preview(store,c,team,actor,request['artifact_id'],request['message_id'])
        if request['binding']!=binding:raise StorageError('VERSION_CONFLICT')
        if sorted(request['authorized_source_ids'])!=sorted(s['id'] for s in sources):raise StorageError('PERMISSION_UNVERIFIED')
        if request['action']=='yes':
            event=confirm_in_transaction(store,c,team,p['id'],actor,event_key,p['payload_digest'],p['version'],strict=True)
            result={'state':'confirmed','pending_id':p['id'],'confirmation_event_id':event['id']}
        else:
            changed=c.execute("UPDATE pending_actions SET state='rejected' WHERE id=? AND state IN ('awaiting_confirmation','needs_clarification')",(p['id'],)).rowcount
            if changed!=1:raise StorageError('CONFIRMATION_REQUIRED')
            result={'state':'rejected','pending_id':p['id']}
        store.insert(c,'operation_requests',id=identity(team,key),team_id=team,idempotency_key=key,tool_name='human_confirmation_v1',
            actor_kind='user',actor_id=actor,request_digest=fingerprint,state='completed',result_json=canonical(result),
            result_resource_id=p['id'],created_at=store.now(),completed_at=store.now())
        return result


def confirmation_controls(store,delivery_id,token):
    with store.connection() as c:
        row=c.execute('''SELECT d.team_id,d.artifact_id,a.purpose FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id AND a.team_id=d.team_id
            WHERE d.id=? AND d.lease_token=?''',(delivery_id,token)).fetchone()
        if not row or row['purpose']!='confirmation_preview':return None
    store.delivery_content(delivery_id,token)
    with store.connection() as c:
        proof=c.execute("SELECT result_json FROM operation_requests WHERE team_id=? AND idempotency_key=? AND tool_name='workflow_delivery_v1' AND state='completed'",(row['team_id'],'workflow-delivery:'+delivery_id)).fetchone()
        if not proof:raise StorageError('INVALID_EVIDENCE')
        fixed=json.loads(proof[0])
        p=c.execute('SELECT state FROM pending_actions WHERE id=? AND team_id=?',(fixed['pending_action_id'],row['team_id'])).fetchone()
        if not p:raise StorageError('INVALID_EVIDENCE')
        return {'artifact_id':row['artifact_id'],'can_confirm':p['state']=='awaiting_confirmation'}
