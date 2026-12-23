"""P31: the dedicated, one-tick worker CLI of the daily summaries (never a model tool).

    python -m meeting_ai.daily_summary_worker --db DB --guild-id GUILD --bot-user-id BOT --one

The Node app (``voice_bot/src/daily_summary.js``) starts it from its existing background loop, never overlapping itself and never blocking
the reminder / outbox tick. One run: probe the ledger (an idle tick is one read-only query: no Discord / OpenAI import, no migration) -> claim
at most one due window -> process it with live services -> print ``RESULT {json}`` with codes only (no message text, no secrets).

The service actor is the scheduler job; the only Discord check is the BOT's own right on the window's one source (the outbox proves it again
before the send). Without a model key / bot token or with ``DAILY_SUMMARY_DISABLED=1`` nothing is claimed, so no attempt is burned.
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
from team_storage import daily_summary_jobs as jobs
from team_storage.access_policy import Decision, SourceAccessResult


def configured(env=None):
    env = os.environ if env is None else env
    return bool(env.get('DAILY_SUMMARY_DISABLED', '').strip() != '1' and env.get('OPENAI_API_KEY', '').strip() and env.get('VOICE_BOT_TOKEN', '').strip())


@asynccontextmanager
async def live_services(db, guild_id, bot_user_id):
    """Production seams over Discord REST + the OpenAI adapter. Nothing connects until a check actually needs it."""
    from . import ask_channel
    from .daily_summary import Services
    from .meeting_summary_adapter import OpenAIAnalysisAdapter
    async with AsyncExitStack() as stack:
        state = {'client': None, 'finished': False}
        lock = asyncio.Lock()
        store = TeamStore(db, initialize=False)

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

        def channel_of(source_id):
            with store.connection() as c:
                row = c.execute("SELECT s.channel_id FROM sources s JOIN teams t ON t.id=s.team_id WHERE s.id=? AND t.guild_id=? AND s.availability='present'",
                                (source_id, str(guild_id))).fetchone()
            return row[0] if row else None

        async def authorize(source_id):
            """The BOT's own fresh view / read / history right on exactly this source (private-thread membership included, the same adapter the
            other flows use). No human is involved; anything that is not a clear yes is a no."""
            channel = await asyncio.to_thread(channel_of, source_id)
            if channel is None:
                return SourceAccessResult(Decision.DENY, 'INVALID_EVIDENCE')
            try:
                client = await permission_client()
                access = ask_channel.ChannelAccess(client, int(guild_id), True)
                with access.boundary():
                    readable = await access.can_read_bot_history(int(channel))
            except asyncio.CancelledError:
                raise
            except ask_channel.AccessDenied:
                return SourceAccessResult(Decision.DENY, 'SOURCE_UNAVAILABLE_BOT')
            except Exception:
                return SourceAccessResult(Decision.UNKNOWN, 'PERMISSION_UNVERIFIED')
            if readable is True:
                return SourceAccessResult(Decision.ALLOW, authorized_source_ids=(source_id,))
            if readable is False:
                return SourceAccessResult(Decision.DENY, 'SOURCE_UNAVAILABLE_BOT')
            return SourceAccessResult(Decision.UNKNOWN, 'PERMISSION_UNVERIFIED')

        try:
            yield Services(authorize=authorize, adapter=OpenAIAnalysisAdapter(model=os.environ.get('DAILY_SUMMARY_MODEL', '').strip() or None),
                           bot_user_id=str(bot_user_id), guild_id=str(guild_id))
        finally:
            state['finished'] = True


async def run(db, guild_id, bot_user_id, *, services=None):
    store = TeamStore(db, initialize=False)             # the main app migrated the schema; an idle probe must stay cheap
    try:
        due = await asyncio.to_thread(jobs.has_due, store, guild_id)       # this guild only
    except sqlite3.Error:
        due = False                                     # no ledger yet (older schema): nothing to do
    if not due:
        return {'ok': True, 'data': {'idle': True}}
    from .daily_summary import run_one
    if services is not None:
        return {'ok': True, 'data': await run_one(store, services)}
    from .ptc_config import load_runtime_env
    load_runtime_env()
    if not configured():
        return {'ok': True, 'data': {'idle': True, 'code': 'NOT_CONFIGURED'}}     # nothing is claimed: no attempt is burned
    async with live_services(db, guild_id, bot_user_id) as live:
        return {'ok': True, 'data': await run_one(store, live)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--guild-id', required=True)
    parser.add_argument('--bot-user-id', required=True)
    parser.add_argument('--one', action='store_true', required=True, help='process at most one due window, then exit')
    args = parser.parse_args()
    try:
        result = asyncio.run(run(args.db, args.guild_id, args.bot_user_id))
    except Exception as exc:                            # a code only: never provider text, never message text
        result = {'ok': False, 'error_code': type(exc).__name__}
    print('RESULT ' + json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
