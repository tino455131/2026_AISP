"""Backend-only evidence capture capability bound to P04 scope and P05 live grants."""
import asyncio
from team_storage.common import StorageError, identity
from team_storage.evidence import capture_project_evidence, read_project_history
from team_storage.access_policy import SourceAccessResult
from team_storage.tool_operations import validate_scope


async def capture_observed_message(store,scope,tracker,authorize,source_id,message_id,*,expected_author_id=None,start=0,length=2000):
    await asyncio.to_thread(validate_scope,store,scope)
    if tracker.team_id!=scope.team_id:raise StorageError('INVALID_EVIDENCE')
    if source_id not in scope.source_ids:raise StorageError('INVALID_EVIDENCE')
    grant=await authorize((source_id,))
    if not isinstance(grant,SourceAccessResult):raise StorageError('PERMISSION_UNVERIFIED')
    grant.require((source_id,))
    return await _capture_granted(store,scope,tracker,source_id,message_id,expected_author_id=expected_author_id,start=start,length=length)


async def _capture_granted(store,scope,tracker,source_id,message_id,*,expected_author_id=None,start=0,length=2000):
    """The capture proper. PRIVATE: only a caller that ITSELF just obtained the live grant for exactly this source in the
    same operation may call it (never exposed through ToolContext, so it cannot be driven with a forged grant)."""
    try:
        tracker.receipt(source_id,message_id)
    except StorageError:
        # A direct Discord message command is another trusted entry: actor/event must match.
        if scope.actor_kind!='user' or scope.event_key!='message:'+str(message_id):
            raise StorageError('INVALID_EVIDENCE')
        if expected_author_id is not None and str(expected_author_id)!=scope.actor_id:
            raise StorageError('INVALID_EVIDENCE')
        def load():
            with store.connection() as c:
                row=c.execute('SELECT channel_id FROM sources WHERE id=? AND team_id=?',(source_id,scope.team_id)).fetchone()
                if not row:raise StorageError('INVALID_EVIDENCE')
                return row[0]
        channel=await asyncio.to_thread(load)
        snapshot=await asyncio.to_thread(read_project_history,store,scope.guild_id,channel,message_id=message_id)
        if len(snapshot.messages)!=1 or str(snapshot.messages[0]['user_id'])!=scope.actor_id:
            raise StorageError('INVALID_EVIDENCE')
        tracker.observe(snapshot)
        expected_author_id=scope.actor_id
    return await asyncio.to_thread(capture_project_evidence,store,tracker,source_id,message_id,
        expected_author_id=expected_author_id,start=start,length=length)


async def recapture_own_message(store,scope,tracker,authorize,source_id,message_id):
    """Re-observe an EARLIER message of this actor through the trusted reader, then capture it into
    this execution (fresh live ACL; edited/deleted/foreign-author messages fail closed)."""
    await asyncio.to_thread(validate_scope,store,scope)
    if tracker.team_id!=scope.team_id or source_id not in scope.source_ids or scope.actor_kind!='user':
        raise StorageError('INVALID_EVIDENCE')
    def load():
        with store.connection() as c:
            row=c.execute('SELECT channel_id FROM sources WHERE id=? AND team_id=?',(source_id,scope.team_id)).fetchone()
            if not row:raise StorageError('INVALID_EVIDENCE')
            channel=row[0]
        return read_project_history(store,scope.guild_id,channel,message_id=message_id)
    async def reobserve():
        snapshot=await asyncio.to_thread(load)
        if len(snapshot.messages)!=1 or str(snapshot.messages[0]['user_id'])!=scope.actor_id:
            raise StorageError('INVALID_EVIDENCE')
        tracker.observe(snapshot)               # an edit/delete/other history change since the first observation fails closed
    if _own_event_already_captured(scope,tracker,source_id,message_id):
        # THIS event's own message, already captured into THIS execution (one live grant for exactly this source was
        # taken at that capture, this same request) and scoped to it: nothing new is read from Discord. The DB is
        # re-read and re-validated instead (same message, author, digest, source version); the fresh actor ACL is
        # taken again at the next stage (open grant / tool ACL / final write grant). Any EARLIER message below still
        # gets its own full live grant.
        await reobserve()
        ref=await asyncio.to_thread(capture_project_evidence,store,tracker,source_id,message_id,expected_author_id=scope.actor_id)
        return ref.id
    # Full live grant BEFORE any raw read; the capture below is the same operation (no second grant needed).
    grant=await authorize((source_id,))
    if type(grant) is not SourceAccessResult:raise StorageError('PERMISSION_UNVERIFIED')
    grant.require((source_id,))
    await reobserve()
    ref=await _capture_granted(store,scope,tracker,source_id,message_id,expected_author_id=scope.actor_id)
    return ref.id


def _own_event_already_captured(scope,tracker,source_id,message_id):
    if scope.event_key!='message:'+str(message_id) or source_id not in scope.source_ids:return False
    try:
        version,witness=tracker.receipt(source_id,message_id)
    except StorageError:
        return False
    return identity(tracker.team_id,'message-evidence',source_id,str(message_id),witness,0,2000) in tracker.snapshot().captured_ids


async def observe_result_resources(store,scope,tracker,authorize,resource_ids,*,audience=None):
    """Observe complete authorized result lineage before it reaches a handler/model.

    P07 admits source_readers projections only. Private/owner-and-leader projection
    services need the P11 audience capability; guessing from a DM transport is unsafe.
    """
    await asyncio.to_thread(validate_scope,store,scope)
    if tracker.team_id!=scope.team_id:raise StorageError('INVALID_EVIDENCE')
    def descriptors(c):
        records=[]
        for rid in resource_ids:
            row=c.execute('SELECT visibility,private_owner_user_id FROM resources WHERE id=? AND team_id=?',(rid,scope.team_id)).fetchone()
            if not row:raise StorageError('INVALID_EVIDENCE')
            private=row['visibility']!='source_readers'
            if private:
                from .tool_context import PrivateAudience
                from team_storage.membership import require_member
                if not isinstance(audience,PrivateAudience) or audience.execution!=scope or audience.provenance is not tracker:
                    raise StorageError('INVALID_EVIDENCE')
                require_member(c,scope.team_id,scope.actor_id)
                allowed={row['private_owner_user_id']}
                if row['visibility']=='owner_and_leader':
                    team=c.execute("SELECT leader_user_id FROM teams WHERE id=? AND state='active'",(scope.team_id,)).fetchone()
                    if team:allowed.add(team[0])
                if scope.actor_id not in allowed:raise StorageError('ROLE_REQUIRED')
            artifact=c.execute('SELECT redacted_at,deleted_at,invalidated_at FROM artifacts WHERE id=? AND team_id=?',(rid,scope.team_id)).fetchone()
            if artifact and (artifact['redacted_at'] or artifact['deleted_at'] or artifact['invalidated_at']):raise StorageError('INVALID_EVIDENCE')
            labels=tuple(sorted(store.source_ids(c,rid,scope.team_id)))
            if not labels and not private:raise StorageError('INVALID_EVIDENCE')
            records.append((rid,labels,private))
        return tuple(records)
    def metadata():
        with store.connection() as c:return descriptors(c)
    before=await asyncio.to_thread(metadata)
    sources=set(scope.source_ids)|set(tracker.snapshot().source_ids)
    for _,labels,_ in before:sources.update(labels)
    if not sources.issubset(scope.source_ids):raise StorageError('INVALID_EVIDENCE')
    if sources:
        grant=await authorize(tuple(sorted(sources)))
        if not isinstance(grant,SourceAccessResult):raise StorageError('PERMISSION_UNVERIFIED')
        grant.require(sources)
    def observe():
        with store.connection() as c:
            if descriptors(c)!=before:raise StorageError('HISTORY_CHANGED')
            for rid,_,private in before:
                tracker.observe_resource(store,c,rid)
                if private:tracker.observe_private(scope.actor_id)
    await asyncio.to_thread(observe)
