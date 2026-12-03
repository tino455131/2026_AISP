"""Discord bot with slash commands and guild text message logging."""

import asyncio
import logging
import os
from datetime import datetime, timezone

import discord
from discord import app_commands
from dotenv import load_dotenv

from channel_access import AuthorizedMessageReader, ChannelAccess
from sqlite_api import PROJECT_ROOT, SQLiteStore, resolve_database_path
from transcript_reader import AuthorizedTranscriptReader


def _is_human_message(message: discord.Message) -> bool:
    return not message.author.bot and message.webhook_id is None


class BotClient(discord.Client):
    def __init__(self, guild_id: int, store: SQLiteStore) -> None:
        intents = discord.Intents.default()
        intents.guild_messages = True
        intents.message_content = True
        intents.members = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.guild_id = guild_id
        self.store = store
        self.channel_access = ChannelAccess(self, guild_id)
        self.message_reader = AuthorizedMessageReader(self.channel_access, store)
        # Voice transcripts (F6) live in the same database file as messages.
        self.transcript_reader = AuthorizedTranscriptReader(self.channel_access, store)
        self._user_names_lock = asyncio.Lock()
        self._backfill_started = False
        self._backfill_task: asyncio.Task[None] | None = None

    async def setup_hook(self) -> None:
        guild = discord.Object(id=self.guild_id)
        self.tree.copy_global_to(guild=guild)
        commands = await self.tree.sync(guild=guild)
        logging.info("Synced %d command(s) to guild %d", len(commands), self.guild_id)

    async def on_ready(self) -> None:
        logging.info("Logged in as %s; logging guild %d", self.user, self.guild_id)
        if not self._backfill_started:
            self._backfill_started = True
            self._backfill_task = asyncio.create_task(self.backfill_history())
        await self._sync_user_names()

    async def _sync_user_names(self) -> None:
        """Refresh usernames from the configured guild before applying queued updates."""
        guild = self.get_guild(self.guild_id)
        if guild is None:
            return
        async with self._user_names_lock:
            try:
                users = [(member.id, member.name) async for member in guild.fetch_members(limit=None)]
            except discord.HTTPException:
                logging.exception("Could not sync usernames in guild %d", self.guild_id)
                return
            await asyncio.to_thread(self.store.save_user_names, users)
        logging.info("Synced %d username(s) for guild %d", len(users), self.guild_id)

    async def on_member_join(self, member: discord.Member) -> None:
        if member.guild.id == self.guild_id:
            async with self._user_names_lock:
                await asyncio.to_thread(self.store.save_user_names, [(member.id, member.name)])

    async def on_user_update(self, before: discord.User, after: discord.User) -> None:
        if before.name == after.name:
            return
        guild = self.get_guild(self.guild_id)
        if guild is not None and guild.get_member(after.id) is not None:
            async with self._user_names_lock:
                await asyncio.to_thread(self.store.save_user_names, [(after.id, after.name)])

    async def backfill_history(self) -> None:
        """Import accessible text channel and thread history on startup."""
        guild = self.get_guild(self.guild_id)
        if guild is None:
            logging.error("Guild %d is unavailable; history import skipped", self.guild_id)
            return

        try:
            channels = await guild.fetch_channels()
        except discord.HTTPException:
            logging.exception("Could not list channels for guild %d", self.guild_id)
            return

        message_channels = [
            channel for channel in channels
            if isinstance(channel, (discord.TextChannel, discord.VoiceChannel, discord.StageChannel))
        ]
        # Only fresh REST observations may revive deleted source metadata after a rejoin.
        await asyncio.to_thread(self.store.restore_live_sources,self.guild_id,
            [{'id':c.id,'kind':'text_channel'} for c in message_channels])
        try:
            threads = {thread.id: thread for thread in await guild.active_threads()}
        except discord.HTTPException:
            threads = {}
            logging.warning("Could not list active threads for guild %d",self.guild_id)
        for channel in channels:
            if not isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
                continue
            try:
                async for thread in channel.archived_threads(limit=None):
                    threads[thread.id] = thread
            except discord.HTTPException:
                logging.warning("Could not list archived threads in channel %d", channel.id)
            if isinstance(channel, discord.TextChannel):
                for joined in (False, True):
                    try:
                        async for thread in channel.archived_threads(
                            private=True, joined=joined, limit=None
                        ):
                            threads[thread.id] = thread
                    except discord.HTTPException:
                        logging.warning(
                            "Could not list private archived threads in channel %d", channel.id
                        )

        await asyncio.to_thread(self.store.restore_live_sources,self.guild_id,
            [self._source_metadata(thread) for thread in threads.values()])
        for channel in [*message_channels, *threads.values()]:
            try:
                await self._backfill_channel(channel)
            except discord.HTTPException:
                logging.warning("Could not read history in channel/thread %d", channel.id)
            except Exception:
                logging.exception("History import failed in channel/thread %d", channel.id)
        logging.info("History import pass finished for guild %d", self.guild_id)

    async def _backfill_channel(
        self,
        channel: discord.TextChannel | discord.VoiceChannel | discord.StageChannel | discord.Thread,
    ) -> None:
        last_id = await asyncio.to_thread(
            self.store.get_last_backfilled_message_id, self.guild_id, channel.id
        )
        after = discord.Object(id=last_id) if last_id else None
        count = 0
        async for message in channel.history(limit=None, after=after, oldest_first=True):
            await asyncio.to_thread(
                self.store.save_historical_message,
                message.id,
                self.guild_id,
                channel.id,
                message.author.id,
                message.content if _is_human_message(message) else "",
                message.created_at.isoformat(),
                message.edited_at.isoformat() if message.edited_at else None,
            )
            count += 1
            if count % 500 == 0:
                logging.info("Imported %d historical event(s) from channel/thread %d so far", count, channel.id)
        logging.info("Imported %d historical event(s) from channel/thread %d", count, channel.id)

    @staticmethod
    def _source_metadata(channel):
        thread=isinstance(channel,discord.Thread)
        return {'id':channel.id,'kind':('private_thread' if channel.type==discord.ChannelType.private_thread else 'public_thread') if thread else 'text_channel',
                'parent_channel_id':channel.parent_id if thread else None}

    async def on_guild_join(self,guild: discord.Guild) -> None:
        if guild.id==self.guild_id:
            if self._backfill_task and not self._backfill_task.done(): self._backfill_task.cancel()
            self._backfill_started=True
            self._backfill_task=asyncio.create_task(self.backfill_history())

    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.guild.id != self.guild_id or not message.content or not _is_human_message(message):
            return
        await asyncio.to_thread(self.store.restore_live_sources,self.guild_id,[self._source_metadata(message.channel)])
        await asyncio.to_thread(
            self.store.save_message,
            message.id,
            message.guild.id,
            message.channel.id,
            message.author.id,
            message.content,
            message.created_at.isoformat(),
        )

        logging.info("New message [channel=%d, user=%d]: %r", message.channel.id, message.author.id, message.content)

    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        if payload.guild_id != self.guild_id:
            return
        content = payload.data.get("content")
        if not isinstance(content, str):
            return  # Other edits, such as embed updates, contain no new text.
        if payload.data.get("webhook_id") or (payload.data.get("author") or {}).get("bot"):
            return
        try:
            message = payload.cached_message or payload.message
            if message is None or getattr(message, "author", None) is None:
                channel = self.get_channel(payload.channel_id)
                if channel is None:
                    channel = await self.fetch_channel(payload.channel_id)
                message = await channel.fetch_message(payload.message_id)
        except discord.HTTPException:
            logging.warning("Could not verify author of edited message %d", payload.message_id)
            return
        if message.guild is None or message.guild.id != self.guild_id or not _is_human_message(message):
            return

        edited_at = payload.data.get("edited_timestamp") or datetime.now(timezone.utc).isoformat()
        updated = await asyncio.to_thread(
            self.store.update_message, payload.message_id, self.guild_id, content, edited_at
        )
        if not updated and (content or payload.data.get("edited_timestamp")):
            await asyncio.to_thread(
                self.store.save_message,
                payload.message_id,
                self.guild_id,
                payload.channel_id,
                message.author.id,
                content,
                message.created_at.isoformat(),
                edited_at=edited_at,
            )

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if payload.guild_id == self.guild_id:
            await asyncio.to_thread(self.store.delete_message, payload.message_id, self.guild_id, channel_id=getattr(payload,'channel_id',None))

    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        if payload.guild_id == self.guild_id:
            await asyncio.to_thread(self.store.delete_messages, payload.message_ids, self.guild_id, channel_id=getattr(payload,'channel_id',None))

    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        if channel.guild.id == self.guild_id:
            await asyncio.to_thread(self.store.delete_channel, self.guild_id, channel.id)

    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        if payload.guild_id == self.guild_id:
            await asyncio.to_thread(self.store.delete_channel, self.guild_id, payload.thread_id)

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        if guild.id == self.guild_id:
            if self._backfill_task and not self._backfill_task.done(): self._backfill_task.cancel()
            self._backfill_started=False
            await asyncio.to_thread(self.store.delete_guild, self.guild_id)
            logging.warning("Removed from guild %d; archived its text history as deleted", self.guild_id)


def main() -> None:
    load_dotenv(PROJECT_ROOT / ".env", interpolate=False)
    token = os.getenv("TEXT_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Missing TEXT_BOT_TOKEN. Fill in the project root .env.")

    guild_id_text = os.getenv("DISCORD_GUILD_ID", "").strip()
    if not guild_id_text.isdecimal() or int(guild_id_text) == 0:
        raise SystemExit("DISCORD_GUILD_ID must be a positive server ID in .env.")
    guild_id = int(guild_id_text)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    store = SQLiteStore(resolve_database_path(os.getenv("BOT_DB")))
    client = BotClient(guild_id, store)

    # Standalone slash commands are temporarily paused. Keep guild sync to remove
    # an existing /ping registration when this bot restarts.
    # @client.tree.command(name="ping", description="Check whether the bot is online")
    # async def ping(interaction: discord.Interaction) -> None:
    #     await interaction.response.send_message("Pong! 🏓")

    client.run(token)


if __name__ == "__main__":
    main()
