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
