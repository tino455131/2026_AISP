"""The daily summary receipt ledger (P30) follows the REAL Discord ingestion handlers: only human, non-empty messages get one stable receipt."""

import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from bot import BotClient
from sqlite_api import SQLiteStore

NOW = datetime(2026, 10, 28, tzinfo=timezone.utc)


def message(message_id: int, *, bot: bool = False, webhook_id=None, content: str = "hello"):
    return SimpleNamespace(
        id=message_id,
        guild=SimpleNamespace(id=10),
        channel=SimpleNamespace(id=100),
        author=SimpleNamespace(id=7, bot=bot),
        webhook_id=webhook_id,
        content=content,
        created_at=NOW,
        edited_at=None,
    )


class DailyReceiptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temp_dir.cleanup)
        self.path = Path(self.temp_dir.name) / "messages.sqlite3"
        self.store = SQLiteStore(self.path)
        self.client = BotClient(10, self.store)

    def receipts(self) -> list[tuple]:
        connection = sqlite3.connect(self.path)
        try:
            return connection.execute(
                "SELECT message_id,channel_id,author_id,created_at,first_received_at,origin FROM source_message_receipts ORDER BY message_id"
            ).fetchall()
        finally:
            connection.close()

    async def test_live_receipts_skip_bot_webhook_and_empty_messages_and_survive_edit_and_delete(self) -> None:
        with self.assertLogs(level="INFO"):
            for item in (message(1), message(2, bot=True), message(3, webhook_id=99), message(4, content="")):
                await self.client.on_message(item)
        first = self.receipts()
        self.assertEqual([row[:4] + row[5:] for row in first], [(1, 100, 7, "2026-10-28T00:00:00.000Z", "live")])
        self.assertTrue(first[0][4].endswith("Z"))

        await self.client.on_raw_message_edit(
            SimpleNamespace(guild_id=10, message_id=1, cached_message=message(1), data={"content": "updated"})
        )
        self.assertEqual(self.receipts(), first)  # the first receipt never moves
        await self.client.on_raw_message_delete(SimpleNamespace(guild_id=10, message_id=1))
        self.assertEqual(self.receipts(), first)  # the ledger is append-only; the deletion lives on the message
        self.assertEqual(self.store.get_channel_message_list(10, 100), [])

    async def test_live_message_registers_its_source_only_for_an_existing_active_team(self) -> None:
        def sources() -> list[tuple]:
            connection = sqlite3.connect(self.path)
            try:
                return connection.execute("SELECT channel_id,kind,parent_channel_id,availability FROM sources").fetchall()
            finally:
                connection.close()

        with self.assertLogs(level="INFO"):
            await self.client.on_message(message(1))
        self.assertEqual(sources(), [])  # no team yet: nothing is invented, the receipt still exists
        self.assertEqual([row[0] for row in self.receipts()], [1])
        self.store.team.configure_team("10", "30")
        with self.assertLogs(level="INFO"):
            await self.client.on_message(message(2))
        self.assertEqual(sources(), [("100", "text_channel", None, "present")])

    async def test_backfill_receipts_are_human_only_idempotent_and_marked_as_backfill(self) -> None:
        items = [message(5), message(6, bot=True), message(7, webhook_id=99)]

        class FakeChannel:
            id = 100

            async def history(self, *, limit, after, oldest_first):
                for item in items:
                    if after is None or item.id > after.id:
                        yield item

        channel = FakeChannel()
        await self.client._backfill_channel(channel)
        first = self.receipts()
        self.assertEqual([(row[0], row[5]) for row in first], [(5, "backfill")])
        await self.client._backfill_channel(channel)
        self.assertEqual(self.receipts(), first)
        self.assertEqual(self.store.get_last_backfilled_message_id(10, 100), 7)


if __name__ == "__main__":
    unittest.main()
