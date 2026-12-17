"""Common all-or-nothing gate. No saved content is read before both parties pass."""
import asyncio
from contextlib import nullcontext
from aiohttp import ClientError
import discord
from channel_access import AccessDenied, AccessUnavailable, ChannelAccess
from team_storage.access_policy import Decision, SourceRef, SourceAccessResult


async def authorize_sources(access, member_id, sources):
    refs = tuple(sources)
    guild_id=getattr(access,'guild_id',None)
    if guild_id is None:return SourceAccessResult(Decision.UNKNOWN,'PERMISSION_UNVERIFIED')
    # Keep the injectable boolean-probe protocol; reject the actual legacy cached adapter.
    if isinstance(access,ChannelAccess) and access.fresh is not True:
        return SourceAccessResult(Decision.UNKNOWN,'PERMISSION_UNVERIFIED')
    if (not refs or any(not isinstance(s,SourceRef) or s.guild_id != str(guild_id) for s in refs)):
        return SourceAccessResult(Decision.DENY,'INVALID_EVIDENCE')
    # Never return the subset checked before a failure or expose failed source IDs/counts.
    # One call = one authorization boundary: the bot and the member check of a source share ONE guild/channel lookup
    # (the adapter's ``boundary``); the injectable boolean-probe adapters have none and behave exactly as before.
    try:
        with (getattr(access,'boundary',None) or nullcontext)():
            for source in refs:
                bot = await access.can_read_bot_history(int(source.channel_id))
                if bot is False:
                    return SourceAccessResult(Decision.DENY,'SOURCE_UNAVAILABLE_BOT')
                if bot is not True:
                    return SourceAccessResult(Decision.UNKNOWN,'PERMISSION_UNVERIFIED')
                user = await access.can_read_history(int(member_id),int(source.channel_id))
                if user is False:
                    return SourceAccessResult(Decision.DENY,'ACCESS_DENIED_USER')
                if user is not True:
                    return SourceAccessResult(Decision.UNKNOWN,'PERMISSION_UNVERIFIED')
    except AccessDenied:
        return SourceAccessResult(Decision.DENY,'ACCESS_DENIED_USER')
    except (AccessUnavailable,discord.DiscordException,ClientError,OSError,asyncio.TimeoutError):
        return SourceAccessResult(Decision.UNKNOWN,'PERMISSION_UNVERIFIED')
    return SourceAccessResult(Decision.ALLOW,authorized_source_ids=tuple(s.source_id for s in refs))


async def authorized_messages(store,access,member_id,channel_id,limit=100,*,provenance=None):
    source = SourceRef.channel(access.guild_id,channel_id)
    result = await authorize_sources(access,member_id,(source,))
    result.require((source.source_id,))
    if provenance is not None:
        from team_storage.evidence import read_project_history
        snapshot=await asyncio.to_thread(read_project_history,store.team,access.guild_id,channel_id,limit=limit)
        provenance.observe(snapshot)
        return list(snapshot.messages)
    return await asyncio.to_thread(store.get_channel_message_list,access.guild_id,channel_id,limit)
