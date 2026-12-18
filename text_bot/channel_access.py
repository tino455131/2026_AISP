"""Resolve current Discord channel visibility before reading saved messages."""

import asyncio
import contextvars
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone

import discord
from aiohttp import ClientError

from sqlite_api import SQLiteStore


class AccessUnavailable(RuntimeError):
    """Discord could not confirm current access; no messages may be returned."""


class AccessDenied(PermissionError):
    """The requesting member cannot read the channel's message history."""


class BotSourceDenied(AccessUnavailable):
    """Discord explicitly refuses the bot's source resolution; not a user's no-data result."""


@dataclass(frozen=True)
class VisibleMember:
    id: int
    display_name: str


@dataclass(frozen=True)
class ChannelVisibility:
    guild_id: int
    channel_id: int
    name: str
    kind: str
    parent_channel_id: int | None
    members: tuple[VisibleMember, ...]
    checked_at: datetime


MessageChannel = discord.TextChannel | discord.VoiceChannel | discord.StageChannel | discord.Thread

# One authorization boundary = one ``authorize_sources`` call. Inside it the guild (roles/owner) and the source channel
# (+ thread parent) are fetched once and shared by the bot check and the member check; every MEMBER lookup (bot, user,
# private-thread membership) is still a separate, fresh REST read. The memo lives only for that call (never stored on the
# access object, never shared with another call/task/stage) and failures are never memoized.
_BOUNDARY = contextvars.ContextVar('channel_access_boundary', default=None)


class ChannelAccess:
    """Compute access from current Discord state; never cache a viewer list."""

    def __init__(self, client: discord.Client, guild_id: int, fresh: bool = False) -> None:
        self.client = client
        self.guild_id = guild_id
        # Formal AI adapters pass True: REST guild roles/owner, member, source and parent.
        # False preserves the legacy boolean/viewer API used by standalone readers.
        self.fresh = fresh

    @contextmanager
    def boundary(self):
        """Share guild/channel lookups for the checks of ONE authorization call (fresh adapters only)."""
        memo = {'access': self, 'channels': {}} if self.fresh else None
        token = _BOUNDARY.set(memo)
        try:
            yield
        finally:
            _BOUNDARY.reset(token)

    def _memo(self):
        memo = _BOUNDARY.get()
        return memo if memo is not None and memo['access'] is self and self.fresh else None

    async def visible_members(self, channel_id: int) -> ChannelVisibility:
        """List human members who can currently view this channel or thread."""
        guild, channel, permission_channel = await self._resolve_channel(channel_id)
        private_members = await self._private_thread_members(channel)
        visible: list[VisibleMember] = []
        try:
            async for member in guild.fetch_members(limit=None):
                if not member.bot and self._can_view(
                    permission_channel, member, private_members
                ):
                    visible.append(VisibleMember(member.id, member.display_name))
        except (discord.HTTPException, discord.ClientException,ClientError,OSError,asyncio.TimeoutError) as exc:
            raise AccessUnavailable("Could not retrieve the complete guild member list") from exc

        return ChannelVisibility(
            guild_id=self.guild_id,
            channel_id=channel.id,
            name=channel.name,
            kind=channel.type.name,
            parent_channel_id=channel.parent_id if isinstance(channel, discord.Thread) else None,
            members=tuple(sorted(visible, key=lambda item: item.id)),
            checked_at=datetime.now(timezone.utc),
        )

    async def can_read_history(self, member_id: int, channel_id: int) -> bool:
        """Check one person's current right to read stored channel history."""
        return await self._member_can_read_history(member_id, channel_id, is_bot=False)

    async def can_read_bot_history(self, channel_id: int) -> bool:
        """Check the connected bot's own current right to read the source."""
        if self.client.user is None:
            raise AccessUnavailable("Could not confirm bot identity")
        try:
            return await self._member_can_read_history(self.client.user.id, channel_id, is_bot=True)
        except BotSourceDenied:
            return False

    async def _member_can_read_history(self, member_id: int, channel_id: int, *, is_bot: bool) -> bool:
        guild, channel, permission_channel = await self._resolve_channel(channel_id)
        try:
            member = await guild.fetch_member(member_id)
        except discord.NotFound as exc:
            if exc.code == 10007: return False
            raise AccessUnavailable("Could not confirm guild membership") from exc
        except (discord.HTTPException, discord.ClientException,ClientError,OSError,asyncio.TimeoutError) as exc:
            raise AccessUnavailable("Could not confirm guild membership") from exc

        if member.bot != is_bot:
            return False
        if self.fresh and (member.id != member_id or member.guild.id != self.guild_id):
            raise AccessUnavailable("Member response is outside the requested identity")
        private_members = None if self.fresh else await self._private_thread_members(channel)
        try:
            permissions = permission_channel.permissions_for(member)
        except discord.ClientException as exc:
            raise AccessUnavailable("Could not resolve member channel permissions") from exc
        allowed = (
            permissions.view_channel
            and permissions.read_message_history
            and (private_members is None or permissions.manage_threads or member.id in private_members)
        )
        if not allowed: return False
        if self.fresh and isinstance(channel,discord.Thread) and channel.is_private() and not permissions.manage_threads:
            try:
                joined = await channel.fetch_member(member_id)
                return joined.id == member_id
            except discord.NotFound as exc:
                if exc.code == 10007: return False
                raise AccessUnavailable("Could not confirm private thread membership") from exc
            except (discord.DiscordException,ClientError,OSError,asyncio.TimeoutError) as exc:
                raise AccessUnavailable("Could not confirm private thread membership") from exc
        return True

    async def _resolve_channel(
        self, channel_id: int
    ) -> tuple[discord.Guild, MessageChannel, discord.abc.GuildChannel]:
        memo = self._memo()
        if memo is not None and channel_id in memo['channels']:
            return memo['channels'][channel_id]
        resolved = await self._fetch_channel(channel_id, memo)
        if memo is not None:
            memo['channels'][channel_id] = resolved
        return resolved

    async def _fetch_channel(
        self, channel_id: int, memo
    ) -> tuple[discord.Guild, MessageChannel, discord.abc.GuildChannel]:
        try:
            if memo is not None and 'guild' in memo:
                guild = memo['guild']
            else:
                guild = await self.client.fetch_guild(self.guild_id) if self.fresh else self.client.get_guild(self.guild_id)
        except (discord.Forbidden,discord.NotFound) as exc:
            raise BotSourceDenied("Bot cannot access the configured guild") from exc
        except (discord.DiscordException,ClientError,OSError,asyncio.TimeoutError) as exc:
            raise AccessUnavailable("Could not confirm guild roles and owner") from exc
        if guild is None or guild.id != self.guild_id:
            raise AccessUnavailable("Configured guild is unavailable")
        if memo is not None:
            memo['guild'] = guild                   # validated; shared only inside this authorization call
        try:
            channel = await guild.fetch_channel(channel_id) if self.fresh else await self.client.fetch_channel(channel_id)
        except (discord.Forbidden,discord.NotFound) as exc:
            raise BotSourceDenied("Bot cannot resolve source") from exc
        except (discord.HTTPException, discord.ClientException,ClientError,OSError,asyncio.TimeoutError) as exc:
            raise AccessUnavailable("Could not confirm current channel access") from exc

        if not isinstance(
            channel, (discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.Thread)
        ) or channel.guild.id != self.guild_id or channel.id != channel_id:
            raise AccessUnavailable("Channel is outside the configured guild or cannot hold messages")

        if isinstance(channel, discord.Thread):
            try:
                parent = await guild.fetch_channel(channel.parent_id) if self.fresh else await self.client.fetch_channel(channel.parent_id)
            except (discord.Forbidden,discord.NotFound) as exc:
                raise BotSourceDenied("Bot cannot resolve thread parent") from exc
            except (discord.HTTPException, discord.ClientException,ClientError,OSError,asyncio.TimeoutError) as exc:
                raise AccessUnavailable("Could not confirm thread parent permissions") from exc
            if not isinstance(parent, (discord.TextChannel, discord.ForumChannel)) or parent.guild.id != self.guild_id or parent.id != channel.parent_id:
                raise AccessUnavailable("Thread parent is unavailable")
            return guild, channel, parent
        return guild, channel, channel

    async def _private_thread_members(self, channel: MessageChannel) -> set[int] | None:
        if not isinstance(channel, discord.Thread) or not channel.is_private():
            return None
        try:
            return {member.id for member in await channel.fetch_members()}
        except (discord.HTTPException, discord.ClientException) as exc:
            raise AccessUnavailable("Could not confirm private thread membership") from exc

    @staticmethod
    def _can_view(
        channel: discord.abc.GuildChannel,
        member: discord.Member,
        private_members: set[int] | None,
    ) -> bool:
        try:
            permissions = channel.permissions_for(member)
        except discord.ClientException as exc:
            raise AccessUnavailable("Could not resolve member channel permissions") from exc
        return permissions.view_channel and (
            private_members is None or permissions.manage_threads or member.id in private_members
        )


class AuthorizedMessageReader:
    """Legacy user-only gate; formal AI uses source_access.authorized_messages."""

    def __init__(self, access: ChannelAccess, store: SQLiteStore) -> None:
        self.access = access
        self.store = store

    async def recent_messages_for(
        self, member_id: int, channel_id: int, limit: int = 100
    ) -> list[sqlite3.Row]:
        if not await self.access.can_read_history(member_id, channel_id):
            raise AccessDenied("Member cannot read this channel's message history")
        return await asyncio.to_thread(self.store.get_channel_message_list, self.access.guild_id, channel_id, limit)
