"""P28 TOOL03: the dedicated, one-tick worker CLI of the durable meeting-summary jobs (never a model tool).

    python -m meeting_ai.meeting_summary_worker --db DB --guild-id GUILD --bot-user-id BOT --one

The Node app (``voice_bot/src/meeting_summary.js``) starts it from its existing background loop, never overlapping itself and never
blocking the reminder / outbox tick. One run: probe the ledger (an idle tick is ONE indexed read: no import of Discord / OpenAI, no
migration) -> claim at most one due job -> process it with live services -> print ``RESULT {json}`` with codes only (no meeting text,
no secrets). Discord access reuses the request path's helpers (``ask_channel.check_source_set`` for actor / bot / owner ACL,
``discord_roster`` for fresh member reads) over ONE lazily logged-in REST client; the model is the OpenAI Responses adapter.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from team_storage import TeamStore
from team_storage import meeting_summary_jobs as jobs


@asynccontextmanager
async def live_services(db, guild_id, bot_user_id):
    """Production seams over Discord REST + the OpenAI adapter. Nothing connects until a check actually needs it."""
    from . import ask_channel
    from .discord_roster import discord_rest_fetchers, fetch_member, request_rest_client
    from .meeting_summary import Services
    from .meeting_summary_adapter import OpenAIAnalysisAdapter
    async with AsyncExitStack() as stack:
        state = {'client': None, 'finished': False}
        lock = asyncio.Lock()

        async def permission_client():
            async with lock:
                if state['finished']:
                    raise ask_channel.AccessUnavailable('Worker finished')
                if state['client'] is None:
                    token = os.getenv('VOICE_BOT_TOKEN', '').strip()
                    if not token:
                        raise ask_channel.AccessUnavailable('Missing bot credentials')
                    state['client'] = await stack.enter_async_context(ask_channel.ready_discord_client(token))
            return state['client']

        async def authorize(member_id, source_ids):
            # the live ACL of ``member_id`` (the leader, or a task owner) AND of the bot, for exactly these sources
            return await ask_channel.check_source_set(db, guild_id, member_id, tuple(source_ids), tuple(source_ids),
                                                      permission_client=permission_client)

        async def member(user_id):
            token = os.getenv('VOICE_BOT_TOKEN', '').strip()
            with request_rest_client(permission_client):
                async with discord_rest_fetchers(token) as (_page, one):
                    return await fetch_member(one, guild_id, str(user_id))

        try:
            # P62: the proactive question asks (routed v4 request + private asks after the post is ACKed); ``MEETING_QUESTION_ASKS=0`` is
            # the kill switch (the P59 behaviour: questions are only listed in the post)
            yield Services(authorize=authorize, member=member, adapter=OpenAIAnalysisAdapter(), bot_user_id=str(bot_user_id),
                           guild_id=str(guild_id), proactive=os.getenv('MEETING_QUESTION_ASKS', '').strip() != '0',
                           # P63: eligible changes become P53 proposals (preview after the post's ACK); ``MEETING_TASK_CHANGES=0`` = only listed
                           task_changes=os.getenv('MEETING_TASK_CHANGES', '').strip() != '0',
                           # shared Member Context + verified task-operation facts for the model; ``MEETING_MEMBER_CONTEXT=0`` = the earlier request
                           member_context=os.getenv('MEETING_MEMBER_CONTEXT', '').strip() != '0')
        finally:
            state['finished'] = True


async def run(db, guild_id, bot_user_id, *, services=None):
    store = TeamStore(db, initialize=False)             # the main app migrated the schema; an idle probe must stay cheap
    try:
        due = await asyncio.to_thread(jobs.has_due, store)
    except sqlite3.Error:
        due = False                                     # no ledger yet (older schema): nothing to do
    if not due:
        return {'ok': True, 'data': {'idle': True}}
    from .meeting_summary import run_one
    if services is not None:
        return {'ok': True, 'data': await run_one(store, services)}
    from .ptc_config import load_runtime_env
    load_runtime_env()
    async with live_services(db, guild_id, bot_user_id) as live:
        return {'ok': True, 'data': await run_one(store, live)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--guild-id', required=True)
    parser.add_argument('--bot-user-id', required=True)
    parser.add_argument('--one', action='store_true', required=True, help='process at most one due job, then exit')
    args = parser.parse_args()
    try:
        result = asyncio.run(run(args.db, args.guild_id, args.bot_user_id))
    except Exception as exc:                            # a code only: never provider text, never meeting text
        result = {'ok': False, 'error_code': type(exc).__name__}
    print('RESULT ' + json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
