"""Backend-only evidence capture capability bound to P04 scope and P05 live grants."""
import asyncio
from team_storage.common import StorageError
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


async def observe_result_resources(store,scope,tracker,authorize,resource_ids):
    """Observe complete authorized result lineage before it reaches a handler/model.

    P07 admits source_readers projections only. Private/owner-and-leader projection
    services need the P11 audience capability; guessing from a DM transport is unsafe.
    """
    await asyncio.to_thread(validate_scope,store,scope)
    if tracker.team_id!=scope.team_id:raise StorageError('INVALID_EVIDENCE')
    def descriptors(c):
        records=[]
        for rid in resource_ids:
            row=c.execute('SELECT visibility FROM resources WHERE id=? AND team_id=?',(rid,scope.team_id)).fetchone()
            if not row or row['visibility']!='source_readers':raise StorageError('INVALID_EVIDENCE')
            artifact=c.execute('SELECT deleted_at,invalidated_at FROM artifacts WHERE id=? AND team_id=?',(rid,scope.team_id)).fetchone()
            if artifact and (artifact['deleted_at'] or artifact['invalidated_at']):raise StorageError('INVALID_EVIDENCE')
            labels=tuple(sorted(store.source_ids(c,rid,scope.team_id)))
            if not labels:raise StorageError('INVALID_EVIDENCE')
            records.append((rid,labels))
        return tuple(records)
    def metadata():
        with store.connection() as c:return descriptors(c)
    before=await asyncio.to_thread(metadata)
    sources=set(scope.source_ids)|set(tracker.snapshot().source_ids)
    for _,labels in before:sources.update(labels)
    if not sources.issubset(scope.source_ids):raise StorageError('INVALID_EVIDENCE')
    if sources:
        grant=await authorize(tuple(sorted(sources)))
        if not isinstance(grant,SourceAccessResult):raise StorageError('PERMISSION_UNVERIFIED')
        grant.require(sources)
    def observe():
        with store.connection() as c:
            if descriptors(c)!=before:raise StorageError('HISTORY_CHANGED')
            for rid,_ in before:tracker.observe_resource(store,c,rid)
    await asyncio.to_thread(observe)
