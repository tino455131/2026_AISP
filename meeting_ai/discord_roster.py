"""REST-only guild member reads for trusted Python adapters.

Never a model tool, never a DB writer and never a gateway connection. A roster is
either complete for one bounded walk or discarded; partial lists are never returned.
Error objects carry only a fixed reason code, never SDK exception text.

SDK coupling (documented, probed before use): discord.py 2.x
``HTTPClient.get_members(guild_id, limit, after)`` and
``HTTPClient.get_member(guild_id, member_id)``. A mismatch yields ROSTER_UNAVAILABLE.
"""
import asyncio
import contextvars
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import inspect
import re

from .task_resolution import Member

ROSTER_REASONS = frozenset({'ROSTER_UNAVAILABLE', 'ROSTER_TOO_LARGE', 'ROSTER_INCONSISTENT',
                            'ROSTER_FORBIDDEN', 'ROSTER_TIMEOUT'})
MAX_MEMBERS = 10_000
PAGE_SIZE = 1000
ROSTER_DEADLINE_S = 20.0
MEMBER_DEADLINE_S = 5.0
LOGIN_DEADLINE_S = 10.0
UNKNOWN_MEMBER_CODE = 10007

# (guild_id, after, limit) -> raw member rows; (guild_id, user_id) -> raw row or None for 404.
PageFetcher = Callable[[str, int, int], Awaitable[list]]
MemberFetcher = Callable[[str, str], Awaitable[Mapping | None]]


class RosterUnavailable(Exception):
    """Fixed reason code only; the message never contains upstream text."""

    def __init__(self, reason_code='ROSTER_UNAVAILABLE'):
        if reason_code not in ROSTER_REASONS:
            reason_code = 'ROSTER_UNAVAILABLE'
        self.reason_code = reason_code
        super().__init__(reason_code)


@dataclass(frozen=True)
class RosterSnapshot:
    """Internal request-local observation; never a tool argument or a write authority."""
    guild_id: str
    members: tuple[Member, ...]
    fetched_at: datetime
    pages: int

    @property
    def humans(self):
        return tuple(m for m in self.members if not m.is_bot)


def _snowflake(value):
    if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', value):
        raise RosterUnavailable('ROSTER_INCONSISTENT')
    return value


def parse_member(row) -> Member:
    """One Discord guild member object (with nested user) to a resolver Member."""
    if not isinstance(row, Mapping):
        raise RosterUnavailable('ROSTER_INCONSISTENT')
    user = row.get('user')
    if not isinstance(user, Mapping):
        raise RosterUnavailable('ROSTER_INCONSISTENT')
    user_id, username = user.get('id'), user.get('username')
    global_name, nick = user.get('global_name'), row.get('nick')
    if (not isinstance(user_id, str) or not isinstance(username, str)
            or (global_name is not None and not isinstance(global_name, str))
            or (nick is not None and not isinstance(nick, str))):
        raise RosterUnavailable('ROSTER_INCONSISTENT')
    _snowflake(user_id)
    # Absent flags default to False (Discord omits them); a PRESENT flag must be a real bool.
    # 'true', 1, null or objects are malformed responses and fail closed, never "human".
    flags = []
    for name in ('bot', 'system'):
        if name in user:
            if type(user[name]) is not bool:
                raise RosterUnavailable('ROSTER_INCONSISTENT')
            flags.append(user[name])
    is_bot = any(flags)
    try:
        return Member(user_id, username, global_name or username, nick or None, 'active', is_bot)
    except ValueError:
        raise RosterUnavailable('ROSTER_INCONSISTENT') from None


async def fetch_guild_roster(fetch_page: PageFetcher, guild_id: str, *, max_members=MAX_MEMBERS,
                             page_size=PAGE_SIZE, deadline_s=ROSTER_DEADLINE_S) -> RosterSnapshot:
    """Walk ascending ``after`` pages; any gap, duplicate, error or overrun discards everything."""
    guild = _snowflake(guild_id)
    if (type(page_size) is not int or not 1 <= page_size <= PAGE_SIZE
            or type(max_members) is not int or not 1 <= max_members <= MAX_MEMBERS):
        raise ValueError('INVALID_ARGUMENT')
    max_pages = max_members // page_size + 1
    members, seen, after, pages = [], set(), 0, 0
    try:
        async with asyncio.timeout(deadline_s):
            while True:
                if pages >= max_pages:
                    raise RosterUnavailable('ROSTER_TOO_LARGE')
                rows = await fetch_page(guild, after, page_size)
                pages += 1
                if not isinstance(rows, (list, tuple)) or len(rows) > page_size:
                    raise RosterUnavailable('ROSTER_INCONSISTENT')
                parsed = [parse_member(row) for row in rows]
                for member in parsed:
                    if int(member.user_id) <= after or member.user_id in seen:
                        raise RosterUnavailable('ROSTER_INCONSISTENT')
                    seen.add(member.user_id)
                members.extend(parsed)
                if len(members) > max_members:
                    raise RosterUnavailable('ROSTER_TOO_LARGE')
                if len(rows) < page_size:
                    break
                after = max(int(m.user_id) for m in parsed)
    except RosterUnavailable:
        raise
    except TimeoutError:
        raise RosterUnavailable('ROSTER_TIMEOUT') from None
    except Exception:
        raise RosterUnavailable('ROSTER_UNAVAILABLE') from None
    return RosterSnapshot(guild, tuple(members), datetime.now(timezone.utc), pages)


async def fetch_member(fetch_one: MemberFetcher, guild_id: str, user_id: str, *,
                       deadline_s=MEMBER_DEADLINE_S) -> Member | None:
    """Fresh single-member observation. None means Discord says the user is not a member."""
    guild, user = _snowflake(guild_id), _snowflake(user_id)
    try:
        async with asyncio.timeout(deadline_s):
            row = await fetch_one(guild, user)
    except RosterUnavailable:
        raise
    except TimeoutError:
        raise RosterUnavailable('ROSTER_TIMEOUT') from None
    except Exception:
        raise RosterUnavailable('ROSTER_UNAVAILABLE') from None
    if row is None:
        return None
    member = parse_member(row)
    if member.user_id != user:
        raise RosterUnavailable('ROSTER_INCONSISTENT')
    return member


def probe_http(http):
    """Fail closed if the internal discord.py HTTP route signatures are not the verified ones."""
    try:
        import discord
        version = getattr(discord, '__version__', '')
        many = list(inspect.signature(http.get_members).parameters)
        one = list(inspect.signature(http.get_member).parameters)
    except Exception:
        raise RosterUnavailable('ROSTER_UNAVAILABLE') from None
    if not version.startswith('2.') or many[:3] != ['guild_id', 'limit', 'after'] or one[:2] != ['guild_id', 'member_id']:
        raise RosterUnavailable('ROSTER_UNAVAILABLE')


# The ONE lazily logged-in REST client of the current Discord request (``ask_channel.answer_request`` owns it and closes
# it). While set, ``discord_rest_fetchers`` reads through it instead of logging in again for every resolver session and
# every member check; each read is still a fresh REST call. Unset (every other caller, every test) = the old behaviour.
_REQUEST_CLIENT = contextvars.ContextVar('request_rest_client', default=None)


@contextmanager
def request_rest_client(provider):
    """``provider()`` -> the request's shared client (awaitable). Scoped to the calling task tree, reset on exit."""
    marker = _REQUEST_CLIENT.set(provider)
    try:
        yield
    finally:
        _REQUEST_CLIENT.reset(marker)


def _client_fetchers(client):
    import discord

    async def page(guild, after, limit):
        try:
            return await client.http.get_members(guild, limit, str(after) if after else None)
        except discord.Forbidden:
            raise RosterUnavailable('ROSTER_FORBIDDEN') from None
        except Exception:
            raise RosterUnavailable('ROSTER_UNAVAILABLE') from None

    async def one(guild, user):
        try:
            return await client.http.get_member(guild, user)
        except discord.NotFound as exc:
            if getattr(exc, 'code', None) == UNKNOWN_MEMBER_CODE:
                return None
            raise RosterUnavailable('ROSTER_UNAVAILABLE') from None
        except discord.Forbidden:
            raise RosterUnavailable('ROSTER_FORBIDDEN') from None
        except Exception:
            raise RosterUnavailable('ROSTER_UNAVAILABLE') from None
    return page, one


@asynccontextmanager
async def discord_rest_fetchers(token):
    """REST login without connect/IDENTIFY (or the request's shared client); yields (page fetcher, member fetcher)."""
    if not isinstance(token, str) or not token.strip():
        raise RosterUnavailable('ROSTER_UNAVAILABLE')
    shared = _REQUEST_CLIENT.get()
    if shared is not None:
        try:
            async with asyncio.timeout(LOGIN_DEADLINE_S):
                client = await shared()
            probe_http(client.http)
        except RosterUnavailable:
            raise
        except Exception:
            raise RosterUnavailable('ROSTER_UNAVAILABLE') from None
        yield _client_fetchers(client)
        return
    from .discord_session import rest_discord_client
    async with AsyncExitStack() as stack:
        try:
            async with asyncio.timeout(LOGIN_DEADLINE_S):
                client = await stack.enter_async_context(rest_discord_client(token.strip()))
            probe_http(client.http)
        except RosterUnavailable:
            raise
        except Exception:
            raise RosterUnavailable('ROSTER_UNAVAILABLE') from None
        yield _client_fetchers(client)
