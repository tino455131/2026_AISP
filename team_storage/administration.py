"""Trusted local administration bridge, never a model tool or public HTTP endpoint.

Discord authorization belongs to team_setup.js; actor/event values here must come only
from that authenticated adapter. Host users who can run Python already control this DB.
"""
import json
from .common import StorageError,identity,digest,canonical
from .authority import change_leader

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
        now=store.now()
        # ONE shared epoch/retirement implementation (authority.change_leader); same person re-selected = no change at all
        change=change_leader(store,c,team,guild,leader,now)
        version,changed=change['version'],change['changed']
        # Only a REAL transfer (an already-active team gets a different leader) notifies the new leader, once per epoch.
        handover=bool(change['transferred']) and store.queue_leader_handover(c,team,leader,version,actor) is not None
        result={'team_id':team,'leader_user_id':leader,'version':version,'changed':changed,'transferred':bool(change['transferred']),'handover':handover,'superseded':False}
        oid=identity(team,key)
        store.insert(c,'operation_requests',id=oid,team_id=team,idempotency_key=key,tool_name='configure_team',actor_kind='user',actor_id=actor,request_digest=fingerprint,state='completed',result_json=canonical(result),created_at=now,completed_at=now)
        store.insert(c,'audit_events',id=identity(oid,'audit'),team_id=team,request_id=event,actor_id=actor,tool='configure_team',resource_id=team,resource_kind='team',result_code='OK',resource_version=version,timestamp=now)
        return result
