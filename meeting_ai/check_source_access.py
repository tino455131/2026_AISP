"""Read-only live P05 permission probe; no content, model calls or Discord messages."""
import argparse
import asyncio
import json
import os
import sys

import discord
from aiohttp import ClientError
from dotenv import load_dotenv
from sqlite_api import PROJECT_ROOT
from team_storage.access_policy import SourceRef, SourceAccessResult, Decision
from .discord_session import rest_discord_client as ready_discord_client, DiscordNotReady

sys.path.insert(0,str(PROJECT_ROOT/'text_bot'))
from channel_access import ChannelAccess  # noqa: E402
from source_access import authorize_sources  # noqa: E402


async def probe(guild_id,member_id,channel_id):
    token=os.getenv('VOICE_BOT_TOKEN','').strip()
    if not token:return SourceAccessResult(Decision.UNKNOWN,'PERMISSION_UNVERIFIED')
    try:
        async with ready_discord_client(token) as client:
            return await authorize_sources(ChannelAccess(client,guild_id,True),member_id,
                (SourceRef.channel(guild_id,channel_id),))
    except (discord.DiscordException,DiscordNotReady,ClientError,OSError,TimeoutError):
        return SourceAccessResult(Decision.UNKNOWN,'PERMISSION_UNVERIFIED')


def main():
    load_dotenv(PROJECT_ROOT/'.env',interpolate=False)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--guild-id',type=int,default=os.getenv('DISCORD_GUILD_ID'))
    parser.add_argument('--member-id',type=int,required=True)
    parser.add_argument('--channel-id',type=int,required=True)
    args=parser.parse_args()
    if any(v is None or v<=0 for v in (args.guild_id,args.member_id,args.channel_id)):
        parser.error('guild/member/channel IDs must be positive')
    result=asyncio.run(probe(args.guild_id,args.member_id,args.channel_id))
    # Only requested scope's yes/no/unknown: no source names, members, counts or text.
    print(json.dumps({'decision':str(result.decision),'error_code':result.error_code},ensure_ascii=True))
    return 0 if result.decision==Decision.ALLOW else 1


if __name__=='__main__':raise SystemExit(main())
