"""Trusted local administration bridge, never a model tool or public HTTP endpoint.

Discord authorization belongs to team_setup.js; actor/event values here must come only
from that authenticated adapter. Host users who can run Python already control this DB.
"""
import json
from .common import StorageError,identity,digest,canonical

def configure_from_event(store,guild_id,leader_user_id,actor_id,event_id):
    guild,leader,actor,event=map(str,(guild_id,leader_user_id,actor_id,event_id))
    if any(not v.isdecimal() or int(v)<=0 for v in (guild,leader,actor,event)): raise StorageError('INVALID_ARGUMENT')
    team=identity('guild',guild);key='team-configure:'+event
    fingerprint=digest({'guild':guild,'leader':leader,'actor':actor,'event':event})
    with store.connection(write=True) as c:
        previous=c.execute('SELECT * FROM teams WHERE id=?',(team,)).fetchone()
        operation=c.execute('SELECT * FROM operation_requests WHERE team_id=? AND idempotency_key=?',(team,key)).fetchone()
        if operation:
            if operation['request_digest']!=fingerprint: raise StorageError('VERSION_CONFLICT')
            result=json.loads(operation['result_json'])
            result['superseded']=not previous or previous['version']!=result['version'] or previous['leader_user_id']!=leader
            return result
        # A delayed old interaction must not undo a more recent administrator's selection.
        events=[int(r[0].split(':',1)[1]) for r in c.execute("SELECT idempotency_key FROM operation_requests WHERE team_id=? AND tool_name='configure_team' AND idempotency_key LIKE 'team-configure:%'",(team,))]
        if events and int(event)<=max(events): raise StorageError('VERSION_CONFLICT')
        now=store.now();old=previous['leader_user_id'] if previous else None
        changed=not previous or previous['state']!='active' or old!=leader
        version=(previous['version']+1 if previous else 1) if changed else previous['version']
        c.execute("INSERT INTO teams(id,guild_id,leader_user_id,state,version,created_at) VALUES(?,?,?,'active',?,?) ON CONFLICT(id) DO UPDATE SET leader_user_id=excluded.leader_user_id,state='active',version=excluded.version",(team,guild,leader,version,now))
        c.execute("INSERT INTO team_members(team_id,user_id,membership_state,joined_at) VALUES(?,?,'active',?) ON CONFLICT(team_id,user_id) DO UPDATE SET membership_state='active',left_at=NULL",(team,leader,now))
        if changed and old and old!=leader:
            c.execute("""UPDATE deliveries SET processing_state='stopped',hold_reason='stale'
                WHERE team_id=? AND state<>'sent' AND artifact_id IN (
                  SELECT a.id FROM artifacts a JOIN resources r ON r.id=a.id
                  LEFT JOIN pending_actions p ON p.id=a.pending_action_id
                  WHERE a.team_id=? AND ((a.purpose='leader_report' AND a.destination_kind='dm' AND a.destination_id=?)
                    OR (p.kind IN ('team_settings','announcement') AND p.required_confirmer=?)))""",(team,team,old,old))
            c.execute("UPDATE pending_actions SET state='superseded' WHERE team_id=? AND required_confirmer=? AND kind IN ('team_settings','announcement') AND state IN ('needs_clarification','awaiting_confirmation','confirmed')",(team,old))
        if changed:
            from .team_identity import BACKEND_MODEL
            c.execute("UPDATE artifacts SET invalidated_at=COALESCE(invalidated_at,?),invalidation_reason=COALESCE(invalidation_reason,'team_identity_changed') WHERE team_id=? AND purpose='query_answer' AND (model_id=? OR prompt_version LIKE '%+team-identity')",(now,team,BACKEND_MODEL))
            c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE team_id=? AND state<>'sent' AND artifact_id IN (SELECT id FROM artifacts WHERE team_id=? AND (model_id=? OR prompt_version LIKE '%+team-identity') AND invalidated_at IS NOT NULL)",(team,team,BACKEND_MODEL))
        result={'team_id':team,'leader_user_id':leader,'version':version,'changed':changed,'superseded':False}
        oid=identity(team,key)
        store.insert(c,'operation_requests',id=oid,team_id=team,idempotency_key=key,tool_name='configure_team',actor_kind='user',actor_id=actor,request_digest=fingerprint,state='completed',result_json=canonical(result),created_at=now,completed_at=now)
        store.insert(c,'audit_events',id=identity(oid,'audit'),team_id=team,request_id=event,actor_id=actor,tool='configure_team',resource_id=team,resource_kind='team',result_code='OK',resource_version=version,timestamp=now)
        return result
