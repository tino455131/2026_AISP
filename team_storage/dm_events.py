"""Gateway-observed DM invalidation. Preserve archive text, invalidate its use.

This internal bridge is not a model tool or a human confirmation event.
"""
import json
from .common import StorageError, identity, digest, canonical


def observe_change(store, request):
    required={'guild_id','dm_channel_id','message_id','kind'}
    if not required<=set(request) or set(request)-required-{'owner_user_id'}:raise StorageError('INVALID_ARGUMENT')
    if request['kind'] not in ('deleted','edited'):raise StorageError('INVALID_ARGUMENT')
    for key in required-{'kind'}:
        value=request[key]
        if not isinstance(value,str) or not value.isascii() or not value.isdecimal() or int(value)<=0:raise StorageError('INVALID_ARGUMENT')
    team=identity('guild',request['guild_id']);dm=request['dm_channel_id'];mid=request['message_id']
    with store.connection(write=True) as c:
        # P62: a speaker's private Reply that an ask draft was built on: edited/deleted -> the draft is invalidated (independent of
        # the chat-session owner logic below, which may return early); a failure here can never block the invalidation that follows
        c.execute('SAVEPOINT question_ask_dm')
        try:
            from .question_asks import on_dm_message_changed
            on_dm_message_changed(store,c,team,mid,request['kind'])
        except Exception:
            try:c.execute('ROLLBACK TO SAVEPOINT question_ask_dm')
            except Exception:pass
        try:c.execute('RELEASE SAVEPOINT question_ask_dm')
        except Exception:pass
        owners={r[0] for r in c.execute("SELECT owner_user_id FROM conversation_sessions WHERE team_id=? AND scope_kind='dm' AND origin_channel_id=?",(team,dm))}
        owners.update(r[0] for r in c.execute("SELECT actor_id FROM operation_requests WHERE team_id=? AND tool_name='dm_turn_lock_v1' AND json_extract(result_json,'$.dm')=?",(team,dm)))
        given=request.get('owner_user_id')
        if given is not None:
            if not isinstance(given,str) or not given.isascii() or not given.isdecimal() or int(given)<=0:raise StorageError('INVALID_ARGUMENT')
            if owners and owners!={given}:raise StorageError('INVALID_EVIDENCE')
            owners.add(given)
        if len(owners)!=1:return {'observed':False}
        owner=owners.pop()
        if not c.execute('SELECT 1 FROM team_members WHERE team_id=? AND user_id=?',(team,owner)).fetchone():return {'observed':False}
        # Component updates on our own delivered previews are backend transport
        # events, not changed human input (also works for uncached partials).
        if request['kind']=='edited' and c.execute("""SELECT 1 FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id
            WHERE d.team_id=? AND d.provider_message_id=? AND a.destination_kind='dm' AND a.destination_id=?""",
            (team,mid,owner)).fetchone():return {'observed':False}
        key='dm-input-invalidated:'+identity(team,dm,mid)
        if not c.execute('SELECT 1 FROM operation_requests WHERE team_id=? AND idempotency_key=?',(team,key)).fetchone():
            fixed={'dm':dm,'message_id':mid,'observed_kind':request['kind']}
            store.insert(c,'operation_requests',id=identity(team,key),team_id=team,idempotency_key=key,
                tool_name='dm_input_invalidated_v1',actor_kind='user',actor_id=owner,request_digest=digest(fixed),
                state='completed',result_json=canonical(fixed),created_at=store.now(),completed_at=store.now())
        questions=[r[0] for r in c.execute("""SELECT m.id FROM conversation_messages m JOIN conversation_sessions s ON s.id=m.conversation_id
            WHERE m.team_id=? AND s.owner_user_id=? AND s.scope_kind='dm' AND s.origin_channel_id=?
            AND m.event_key=?""",(team,owner,dm,'dm-input:message:'+mid))]
        for qid in questions:
            c.execute('UPDATE conversation_messages SET memory_expires_at=? WHERE id=?',(store.now(),qid))
            if request['kind']=='deleted':c.execute('UPDATE conversation_messages SET deleted_at=COALESCE(deleted_at,?) WHERE id=?',(store.now(),qid))
            c.execute("UPDATE artifacts SET invalidated_at=COALESCE(invalidated_at,?),invalidation_reason=COALESCE(invalidation_reason,'dm_input_changed') WHERE id IN (SELECT artifact_id FROM conversation_messages WHERE in_reply_to_id=?)",(store.now(),qid))
        # Private QA has no fine-grained private-message dependency graph yet.
        # Conservatively reset this DM's QA eligibility and fence in-flight turns;
        # keep every archived body and all already-applied formal settings.
        c.execute("""UPDATE artifacts SET invalidated_at=COALESCE(invalidated_at,?),
            invalidation_reason=COALESCE(invalidation_reason,'dm_context_changed')
            WHERE id IN (SELECT m.artifact_id FROM conversation_messages m JOIN conversation_sessions s ON s.id=m.conversation_id
                WHERE m.team_id=? AND s.owner_user_id=? AND s.scope_kind='dm' AND s.origin_channel_id=? AND m.role='assistant')""",
            (store.now(),team,owner,dm))
        c.execute("UPDATE operation_requests SET lease_until=? WHERE team_id=? AND actor_id=? AND tool_name='dm_turn_lock_v1' AND json_extract(result_json,'$.dm')=? AND lease_token IS NOT NULL",
            (store.now(),team,owner,dm))
        # Preview/answer deletion or edit: its original text remains in the archive.
        for a in c.execute("SELECT a.id,a.purpose FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id WHERE d.team_id=? AND d.provider_message_id=? AND a.destination_kind='dm' AND a.destination_id=?",(team,mid,owner)).fetchall():
            c.execute("UPDATE artifacts SET invalidated_at=COALESCE(invalidated_at,?),invalidation_reason=COALESCE(invalidation_reason,'dm_output_changed') WHERE id=?",(store.now(),a['id']))
            if request['kind']=='deleted':c.execute('UPDATE artifacts SET deleted_at=COALESCE(deleted_at,?) WHERE id=?',(store.now(),a['id']))
        roots=[]
        for op in c.execute("SELECT result_resource_id,result_json FROM operation_requests WHERE team_id=? AND actor_id=? AND tool_name='settings_draft_v1' AND json_extract(result_json,'$.event_key')=?",(team,owner,'message:'+mid)):
            value=json.loads(op['result_json'])
            if not value.get('reused') and (value['inputs'].get('dm_channel_id')==dm or questions):roots.append(op['result_resource_id'])
        # Invalidate unconfirmed descendants that inherited an edited/deleted input.
        descendants=set(roots)
        links=[(r[0],json.loads(r[1])['inputs'].get('parent_id')) for r in c.execute("SELECT result_resource_id,result_json FROM operation_requests WHERE team_id=? AND actor_id=? AND tool_name='settings_draft_v1'",(team,owner))]
        while True:
            expanded=descendants|{child for child,parent in links if parent in descendants}
            if expanded==descendants:break
            descendants=expanded
        for pending in descendants:
            c.execute("UPDATE pending_actions SET state='superseded' WHERE id=? AND team_id=? AND state IN ('needs_clarification','awaiting_confirmation')",(pending,team))
        c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE team_id=? AND state<>'sent' AND artifact_id IN (SELECT id FROM artifacts WHERE invalidated_at IS NOT NULL)",(team,))
        return {'observed':True}
