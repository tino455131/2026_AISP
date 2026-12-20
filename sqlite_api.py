"""Shared SQLite API for Discord text messages, voice transcripts, summaries, and text meetings.

Legacy SQL lives here; formal team data is delegated to team_storage. User-facing reads must go through the
Discord permission readers in channel_access.py or transcript_reader.py.
This module uses only Python's standard library so both virtual environments
can import it through the editable project installation.

Example:
    from sqlite_api import DEFAULT_DB, SQLiteStore

    store = SQLiteStore(DEFAULT_DB)
    store.save_message(message_id, guild_id, channel_id, user_id, text, created_at)

The storage methods do not check a Discord member's permissions. For a
user-facing read, use AuthorizedMessageReader or AuthorizedTranscriptReader.
"""

import json
import logging
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping


PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_DB = PROJECT_ROOT / "data" / "messages.sqlite3"


def resolve_database_path(configured_path: str | None = None) -> Path:
    """Resolve the shared database path from the optional BOT_DB setting.

    Args:
        configured_path: BOT_DB value. Relative paths start at the project
            root. An empty or omitted value selects DEFAULT_DB.

    Returns:
        The absolute path to the SQLite database.
    """
    value = (configured_path or "").strip()
    return PROJECT_ROOT / value if value else DEFAULT_DB


class SessionNotFound(LookupError):
    """Report a missing voice session.
    """


@dataclass(frozen=True)
class VoiceSession:
    """Metadata for one voice recording.

    Attributes:
        session_id: Stable recording ID.
        guild_id: Discord server ID.
        channel_id: Discord channel or thread ID.
        started_at: Start time in ISO 8601 UTC.
        ended_at: End time in ISO 8601 UTC, or None while open.
        started_by: Discord ID of the recording initiator, if known.
    """
    session_id: str
    guild_id: int
    channel_id: int  # the voice channel
    started_at: str  # ISO 8601, UTC, same format as messages.created_at
    ended_at: str | None
    started_by: int | None  # Discord user id of whoever started the recording


@dataclass(frozen=True)
class NewLine:
    """One recognized sentence ready to store.

    Attributes:
        speaker_id: Discord user ID of the speaker.
        started_at: Start time in ISO 8601 UTC.
        ended_at: End time in ISO 8601 UTC.
        text: Cleaned transcript text.
        text_raw: Original transcription output.
        confidence: Recognition confidence between 0 and 1.
        flags: Optional recognition warnings.
    """

    speaker_id: int  # Discord user id (names are looked up when reading)
    started_at: str
    ended_at: str
    text: str  # Taiwan Traditional Chinese, after cleanup
    text_raw: str  # recognizer output, for debugging
    confidence: float  # 0-1
    flags: tuple[str, ...] = ()  # e.g. ("low_confidence",)


@dataclass(frozen=True)
class TranscriptLine:
    """One stored transcript sentence.

    Attributes:
        line_id: SQLite-generated identifier for this sentence.
        session_id: Stable recording ID.
        speaker_id: Discord user ID of the speaker.
        started_at: Start time in ISO 8601 UTC.
        ended_at: End time in ISO 8601 UTC.
        text: Cleaned transcript text.
        confidence: Recognition confidence between 0 and 1.
        flags: Recognition warnings as a tuple.
    """
    line_id: int
    session_id: str
    speaker_id: int
    started_at: str
    ended_at: str
    text: str
    confidence: float
    flags: tuple[str, ...]


@dataclass(frozen=True)
class SessionSummary:
    """The saved summary and its generation metadata.

    Attributes:
        session_id: Stable recording ID.
        content: The stored summary text or serialized JSON.
        model: Name of the summarizer or model.
        prompt_version: Version of the prompt or rules.
        source_line_count: Number of lines at the time of saving.
        created_at: Creation time as an ISO 8601 string in UTC.
    """
    session_id: str
    content: str
    model: str  # which model wrote it
    prompt_version: str  # which prompt wrote it, so old summaries can be redone
    source_line_count: int  # how many lines existed when it was written
    created_at: str


class SQLiteStore:
    """Provide one storage interface for text, transcripts, and summaries.

    Args:
        path: Location of the existing or new SQLite database file.

    Note:
        The caller must check Discord permissions before returning stored
        content to a user. This class only manages persistence.
    """

    def __init__(self, path: str | Path, *, read_only: bool = False, clock=None) -> None:
        """Open or initialize the shared database without changing existing rows.

        Args:
            path: SQLite file path shared by the text bot and voice pipeline.
            read_only: Open an existing database without initializing its schema.
            clock: Optional callable returning an aware datetime (tests); stamps the first receipt of a message and the
                formal ``team`` store. Defaults to the system clock.

        Raises:
            OSError: The parent directory could not be created.
            sqlite3.Error: SQLite could not open or initialize the database.
        """
        self.path = Path(path)
        self.read_only = read_only
        self._clock = clock
        if read_only:
            if not self.path.is_file():
                raise FileNotFoundError(self.path)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS messages (
                    message_id INTEGER PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    edited_at TEXT
                )"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS messages_by_channel "
                "ON messages (guild_id, channel_id, created_at)"
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS backfill_state (
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    last_message_id INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, channel_id)
                )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS deleted_messages (
                    message_id INTEGER NOT NULL,
                    guild_id INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, message_id)
                )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS voice_sessions (
                    session_id TEXT PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    started_by INTEGER
                )"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS voice_sessions_by_channel "
                "ON voice_sessions (guild_id, channel_id, started_at)"
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS voice_lines (
                    line_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    speaker_id INTEGER NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT NOT NULL,
                    text TEXT NOT NULL,
                    text_raw TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    flags TEXT NOT NULL DEFAULT '[]'
                )"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS voice_lines_by_session "
                "ON voice_lines (session_id, started_at)"
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS voice_session_summaries (
                    session_id TEXT PRIMARY KEY,
                    content TEXT NOT NULL,
                    model TEXT NOT NULL,
                    prompt_version TEXT NOT NULL,
                    source_line_count INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS text_meetings (
                    meeting_id TEXT PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    started_by INTEGER NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT NOT NULL,
                    start_message_id INTEGER NOT NULL,
                    end_message_id INTEGER NOT NULL,
                    message_count INTEGER NOT NULL,
                    summary TEXT NOT NULL,
                    source_message_ids TEXT NOT NULL,
                    speakers TEXT NOT NULL,
                    model TEXT NOT NULL,
                    prompt_version TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS text_meetings_by_channel "
                "ON text_meetings (guild_id, channel_id, started_at)"
            )

            connection.executescript(_DEMO_TRACKING_SCHEMA)

            # Serialize the schema check and rename across bot processes sharing this file.
            connection.execute("BEGIN IMMEDIATE")
            if self._message_user_column(connection) == "author_id":
                connection.execute("ALTER TABLE messages RENAME COLUMN author_id TO user_id")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    user_name TEXT NOT NULL
                )"""
            )

        from team_storage.migrations import migrate
        migrate(self.path)

    @property
    def team(self):
        """Formal storage; legacy message/transcript/demo APIs remain compatible."""
        if self.read_only:
            raise sqlite3.OperationalError('A read-only legacy store cannot expose a writable team store')
        from team_storage import TeamStore
        return TeamStore(self.path, initialize=False, **({'clock': self._clock} if self._clock else {}))

    def _now(self) -> str:
        from team_storage.common import utc
        return utc(self._clock() if self._clock else None)

    def _record_receipt(self, connection: sqlite3.Connection, guild_id: int, channel_id: int, message_id: int, origin: str) -> None:
        """Daily-summary ledger (P30): the first receipt of this stored message, in the SAME transaction as the message itself.

        A database without the ledger (legacy-only) is skipped by ``record_receipt``. A receipt that cannot be written leaves a retry
        marker (``source_receipt_gaps``, same transaction, stable ``noted_at``) that the planner repairs before it reads any window; the
        message is kept. If even the marker cannot be written the error propagates and the whole message transaction aborts: never silent."""
        from team_storage.daily_summary import mark_gap, record_receipt
        now = self._now()
        connection.execute("SAVEPOINT message_receipt")
        try:
            record_receipt(connection, guild_id=guild_id, message_id=message_id, origin=origin, now=now)
        except sqlite3.Error as exc:
            connection.execute("ROLLBACK TO message_receipt")
            try:
                mark_gap(connection, guild_id=guild_id, message_id=message_id, channel_id=channel_id, origin=origin, noted_at=now)
            except sqlite3.Error:
                connection.execute("ROLLBACK TO message_receipt")
                connection.execute("RELEASE message_receipt")
                raise
            logging.getLogger(__name__).error("Message receipt deferred to a repair marker (%s)", type(exc).__name__)
        connection.execute("RELEASE message_receipt")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        target = f"{self.path.resolve().as_uri()}?mode=ro" if self.read_only else self.path
        connection = sqlite3.connect(target, timeout=30, uri=self.read_only)
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA secure_delete=ON")
        connection.execute("PRAGMA busy_timeout=30000")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _message_user_column(connection: sqlite3.Connection) -> str:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(messages)")}
        return "author_id" if "author_id" in columns and "user_id" not in columns else "user_id"

    def save_user_names(self, users: Iterable[tuple[int, str]]) -> None:
        """Insert or update Discord usernames in one transaction.

        Args:
            users: Pairs of Discord user IDs and their current account usernames.

        Raises:
            sqlite3.Error: SQLite could not complete the operation.
        """
        with self._connection() as connection:
            connection.executemany(
                "INSERT INTO users (user_id, user_name) VALUES (?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET user_name = excluded.user_name",
                users,
            )

    def get_user_name(self, user_id: int) -> str:
        """Look up a stored Discord account username.

        Args:
            user_id: The Discord account ID.

        Returns:
            The last synced username or an empty string if it is unknown.

        Raises:
            sqlite3.Error: SQLite could not complete the lookup.
        """
        with self._connection() as connection:
            if self.read_only and "users" not in self._table_names(connection):
                return ""
            row = connection.execute("SELECT user_name FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return row[0] if row is not None else ""

    # Text message operations.

    def save_message(
        self,
        message_id: int,
        guild_id: int,
        channel_id: int,
        user_id: int,
        content: str,
        created_at: str,
        *,
        edited_at: str | None = None,
    ) -> None:
        """Insert live text, or apply a newer edit to an existing message.

        Args:
            message_id: Discord message ID.
            guild_id: Discord server ID.
            channel_id: Discord channel or thread ID.
            user_id: Discord user ID of the author.
            content: Text from the Discord message.
            created_at: Creation time as an ISO 8601 string in UTC.
            edited_at: Edit time in ISO 8601 UTC, when saving a text edit.

        Raises:
            sqlite3.Error: SQLite could not complete the operation.
        """
        if not content and edited_at is None:
            return
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")  # P30: the receipt is stamped inside the write lock, in the message's own transaction
            previous=connection.execute('SELECT content FROM messages WHERE message_id=? AND guild_id=?',(message_id,guild_id)).fetchone()
            changed=connection.execute(
                "INSERT INTO messages "
                "(message_id, guild_id, channel_id, user_id, content, created_at, edited_at) "
                "SELECT ?, ?, ?, ?, ?, ?, ? WHERE NOT EXISTS "
                "(SELECT 1 FROM deleted_messages WHERE message_id = ? AND guild_id = ?) "
                "ON CONFLICT(message_id) DO UPDATE SET "
                "content = excluded.content, edited_at = excluded.edited_at "
                "WHERE messages.guild_id = excluded.guild_id AND excluded.edited_at IS NOT NULL "
                "AND (messages.edited_at IS NULL "
                "OR julianday(excluded.edited_at) >= julianday(messages.edited_at))",
                (message_id, guild_id, channel_id, user_id, content, created_at, edited_at, message_id, guild_id),
            )

            if changed.rowcount and edited_at is not None and (previous is None or previous[0]!=content):
                self._invalidate_text_edit(connection,guild_id,channel_id)
            self._record_receipt(connection,guild_id,channel_id,message_id,'live')

    def update_message(self, message_id: int, guild_id: int, content: str, edited_at: str) -> bool:
        """Apply an edit to a stored message unless a newer edit is already saved.

        Args:
            message_id: Discord message ID.
            guild_id: Discord server ID.
            content: Updated text. Blank text is hidden from recent queries.
            edited_at: Edit time as an ISO 8601 string in UTC.

        Returns:
            True if a stored message matched the server and ID.

        Raises:
            sqlite3.Error: SQLite could not complete the operation.
        """
        with self._connection() as connection:
            previous=connection.execute('SELECT content,channel_id FROM messages WHERE message_id=? AND guild_id=?',(message_id,guild_id)).fetchone()
            result = connection.execute(
                "UPDATE messages SET content = ?, edited_at = ? "
                "WHERE message_id = ? AND guild_id = ? "
                "AND deleted_at IS NULL AND (messages.edited_at IS NULL OR julianday(?) >= julianday(messages.edited_at))",
                (content, edited_at, message_id, guild_id, edited_at),
            )
            if result.rowcount:
                if previous and previous[0]!=content: self._invalidate_text_edit(connection,guild_id,previous[1])
                return True
            return connection.execute(
                "SELECT 1 FROM messages WHERE message_id = ? AND guild_id = ?",
                (message_id, guild_id),
            ).fetchone() is not None

    def save_historical_message(
        self,
        message_id: int,
        guild_id: int,
        channel_id: int,
        user_id: int,
        content: str,
        created_at: str,
        edited_at: str | None,
    ) -> None:
        """Store a historical message and advance the resume point atomically.

        Args:
            message_id: Discord message ID.
            guild_id: Discord server ID.
            channel_id: Discord channel or thread ID.
            user_id: Discord user ID of the author.
            content: Message text. Empty text only advances the resume point.
            created_at: Creation time as an ISO 8601 string in UTC.
            edited_at: Edit time as an ISO 8601 string in UTC. Use None for an unedited message.

        Raises:
            sqlite3.Error: SQLite could not complete the operation.
        """
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")  # P30: see save_message
            if content:
                connection.execute(
                    "INSERT OR IGNORE INTO messages "
                    "(message_id, guild_id, channel_id, user_id, content, created_at, edited_at) "
                    "SELECT ?, ?, ?, ?, ?, ?, ? WHERE NOT EXISTS "
                    "(SELECT 1 FROM deleted_messages WHERE message_id = ? AND guild_id = ?)",
                    (
                        message_id, guild_id, channel_id, user_id, content, created_at, edited_at,
                        message_id, guild_id,
                    ),
                )
                self._record_receipt(connection, guild_id, channel_id, message_id, "backfill")
            connection.execute(
                "INSERT INTO backfill_state (guild_id, channel_id, last_message_id) VALUES (?, ?, ?) "
                "ON CONFLICT (guild_id, channel_id) DO UPDATE SET "
                "last_message_id = MAX(last_message_id, excluded.last_message_id)",
                (guild_id, channel_id, message_id),
            )

    def get_last_backfilled_message_id(self, guild_id: int, channel_id: int) -> int | None:
        """Read the highest Discord message ID processed during backfill.

        Args:
            guild_id: Discord server ID.
            channel_id: Discord channel or thread ID.

        Returns:
            The stored resume ID, or None before the first import.

        Raises:
            sqlite3.Error: SQLite could not complete the operation.
        """
        with self._connection() as connection:
            row = connection.execute(
                "SELECT last_message_id FROM backfill_state WHERE guild_id = ? AND channel_id = ?",
                (guild_id, channel_id),
            ).fetchone()
            return row[0] if row else None

    def _soft_delete_messages(self,connection,message_ids,guild_id,channel_id=None):
        from bisect import bisect_right
        from team_storage.common import identity
        now=self.team.now();by_channel={}
        for message_id in message_ids:
            inserted=connection.execute(
                'INSERT OR IGNORE INTO deleted_messages (message_id,guild_id,deleted_at) VALUES (?,?,?)',
                (message_id,guild_id,now)).rowcount
            row=connection.execute('SELECT channel_id FROM messages WHERE message_id=? AND guild_id=?',(message_id,guild_id)).fetchone()
            connection.execute('UPDATE messages SET deleted_at=COALESCE(deleted_at,?) WHERE message_id=? AND guild_id=?',(now,message_id,guild_id))
            self.team.redact_deleted_message(connection,guild_id,message_id)
            source_channel=(row[0] if row else channel_id) if inserted else None
            if source_channel is not None: by_channel.setdefault(source_channel,[]).append(message_id)
        team=identity('guild',str(guild_id))
        for source_channel,deleted in by_channel.items():
            source=identity(team,'channel',str(source_channel))
            if connection.execute('SELECT 1 FROM sources WHERE id=?',(source,)).fetchone():
                self.team.invalidate_source_answers(connection,source)
            deleted.sort()
            meetings=connection.execute('''SELECT meeting_id,start_message_id,end_message_id FROM text_meetings
                WHERE guild_id=? AND channel_id=? AND deleted_at IS NULL''',(guild_id,source_channel)).fetchall()
            for mid,start,end in meetings:
                i=bisect_right(deleted,start)
                if i>=len(deleted) or deleted[i]>=end: continue
                rid=identity(team,'legacy-text-meeting',mid)
                connection.execute('UPDATE text_meetings SET invalidated_at=COALESCE(invalidated_at,?) WHERE meeting_id=?',(now,mid))
                connection.execute("UPDATE artifacts SET invalidated_at=COALESCE(invalidated_at,?),invalidation_reason=COALESCE(invalidation_reason,'source_message_deleted') WHERE meeting_id=?",(now,rid))
                connection.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE state<>'sent' AND artifact_id IN (SELECT id FROM artifacts WHERE meeting_id=?)",(rid,))

    def _invalidate_text_edit(self,connection,guild_id,channel_id):
        from team_storage.common import identity
        source=identity(identity('guild',str(guild_id)),'channel',str(channel_id))
        if connection.execute('SELECT 1 FROM sources WHERE id=?',(source,)).fetchone():
            self.team.invalidate_source_answers(connection,source,reason='source_message_edited')

    def delete_message(self,message_id: int,guild_id: int,*,channel_id: int | None=None) -> None:
        """Soft-delete an event and retain its original text; backfill cannot resurrect it."""
        with self._connection() as connection:
            self._soft_delete_messages(connection,[message_id],guild_id,channel_id)

    def delete_messages(self,message_ids: set[int],guild_id: int,*,channel_id: int | None=None) -> None:
        """Soft-delete a batch atomically; never erase archived message bodies."""
        if not message_ids: return
        with self._connection() as connection:
            self._soft_delete_messages(connection,message_ids,guild_id,channel_id)

    @staticmethod
    def _not_deleted(connection,table):
        # Read-only callers may open old databases that predate v2.
        columns={r[1] for r in connection.execute(f'PRAGMA table_info({table})')}
        return ''.join(' AND '+name+' IS NULL ' for name in ('deleted_at','invalidated_at') if name in columns)

    def restore_live_sources(self,guild_id,channels):
        """Trusted Discord adapter only: restore observed sources, never archived bodies or grants.

        P30: a source that is MISSING for an existing ACTIVE team is registered from the same trusted metadata (``id``, ``kind`` and, for a
        thread, its ``parent_channel_id``: all supplied by the Discord adapter, never inferred from a raw channel id). A registered source
        grants nothing (access is always checked live); it only lets the daily summary planner see the channel. Metadata that is not
        decimal / a known kind / a thread without its parent is skipped, and no team or source is ever invented for an unknown team."""
        from team_storage.common import identity
        team=identity('guild',str(guild_id))
        now=self._now()
        with self._connection() as connection:
            for channel in channels:
                source=identity(team,'channel',str(channel['id']))
                connection.execute('''UPDATE sources SET availability='present',
                    history_version=history_version+CASE WHEN availability='present' THEN 0 ELSE 1 END,
                    kind=?,parent_channel_id=? WHERE id=? AND team_id=?''',
                    (channel['kind'],str(channel['parent_channel_id']) if channel.get('parent_channel_id') else None,source,team))
                kind,parent=channel.get('kind'),channel.get('parent_channel_id')
                if (kind not in ('text_channel','public_thread','private_thread') or not str(channel['id']).isdecimal()
                        or (kind=='text_channel')!=(not parent) or (parent and (not str(parent).isdecimal() or str(parent)==str(channel['id'])))):
                    continue
                connection.execute('''INSERT OR IGNORE INTO sources(id,team_id,channel_id,parent_channel_id,kind,availability,created_at)
                    SELECT ?,?,?,?,?,'present',? WHERE EXISTS(SELECT 1 FROM teams WHERE id=? AND state='active')''',
                    (source,team,str(channel['id']),str(parent) if parent else None,kind,now,team))

    def get_channel_message_list(self, guild_id: int, channel_id: int, limit: int = 100) -> list[sqlite3.Row]:
        """Read the latest saved nonempty messages in chronological order.

        Args:
            guild_id: Discord server ID.
            channel_id: Discord channel or thread ID.
            limit: Maximum number of rows, from 1 to 1000.

        Returns:
            The latest matching SQLite rows, oldest first by creation time then message ID.

        Raises:
            ValueError: limit is outside the allowed range.
            sqlite3.Error: SQLite could not complete the operation.
        """
        if limit < 1 or limit > 1000:
            raise ValueError("limit must be between 1 and 1000")
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            if self.read_only:
                connection.execute("BEGIN")
                user_column = self._message_user_column(connection)
            else:
                user_column = "user_id"
            return connection.execute(
                "SELECT * FROM ("
                f"SELECT message_id, guild_id, channel_id, {user_column} AS user_id, content, created_at, edited_at "
                "FROM messages WHERE guild_id = ? AND channel_id = ? AND content <> '' "
                + self._not_deleted(connection,"messages") +
                "ORDER BY created_at DESC, message_id DESC LIMIT ?"
                ") ORDER BY created_at ASC, message_id ASC",
                (guild_id, channel_id, limit),
            ).fetchall()

    # Voice transcript and summary operations.

    def create_voice_session(
        self,
        session_id: str,
        guild_id: int,
        channel_id: int,
        started_at: str,
        started_by: int | None = None,
    ) -> None:
        """Create a voice session with an optional initiator.

        Args:
            session_id: Stable recording ID.
            guild_id: Discord server ID.
            channel_id: Discord channel or thread ID.
            started_at: Start time in ISO 8601 UTC.
            started_by: Discord user ID of the initiator, if known.

        Raises:
            sqlite3.IntegrityError: The session ID already exists.
            sqlite3.Error: SQLite could not complete the operation.
        """
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO voice_sessions "
                "(session_id, guild_id, channel_id, started_at, started_by) VALUES (?, ?, ?, ?, ?)",
                (session_id, guild_id, channel_id, started_at, started_by),
            )

    def add_transcript_lines(self, session_id: str, lines: Iterable[NewLine]) -> int:
        """Append a batch of transcript lines to one voice session.

        Args:
            session_id: Stable recording ID.
            lines: Sentences to add.

        Returns:
            The number of sentences inserted.

        Raises:
            SessionNotFound: No session has the provided ID.
            sqlite3.Error: SQLite could not complete the operation.
        """
        with self._connection() as connection:
            session = self._session_row(connection, session_id)
            rows = [
                (
                    session_id, session[1], session[2], line.speaker_id, line.started_at,
                    line.ended_at, line.text, line.text_raw, line.confidence,
                    json.dumps(list(line.flags)),
                )
                for line in lines
            ]
            connection.executemany(
                "INSERT INTO voice_lines (session_id, guild_id, channel_id, speaker_id, started_at, "
                "ended_at, text, text_raw, confidence, flags) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            return len(rows)

    def end_voice_session(self, session_id: str, ended_at: str) -> None:
        """Set the end timestamp for an existing voice session.

        Args:
            session_id: Stable recording ID.
            ended_at: End time in ISO 8601 UTC.

        Raises:
            SessionNotFound: No session has the provided ID.
            sqlite3.Error: SQLite could not complete the operation.
        """
        with self._connection() as connection:
            self._session_row(connection, session_id)
            connection.execute(
                "UPDATE voice_sessions SET ended_at = ? WHERE session_id = ?", (ended_at, session_id)
            )

    def save_session_summary(
        self, session_id: str, content: str, model: str, prompt_version: str, created_at: str
    ) -> None:
        """Save or replace a summary and record its current source line count.

        Args:
            session_id: Stable recording ID.
            content: Summary text or serialized JSON.
            model: Name of the summarizer or model.
            prompt_version: Version of the prompt or rules.
            created_at: Creation time as an ISO 8601 string in UTC.

        Raises:
            SessionNotFound: No session has the provided ID.
            sqlite3.Error: SQLite could not complete the operation.
        """
        with self._connection() as connection:
            self._session_row(connection, session_id)
            count = self._line_count(connection, session_id)
            connection.execute(
                "INSERT INTO voice_session_summaries "
                "(session_id, content, model, prompt_version, source_line_count, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (session_id) DO UPDATE SET "
                "content = excluded.content, model = excluded.model, "
                "prompt_version = excluded.prompt_version, "
                "source_line_count = excluded.source_line_count, created_at = excluded.created_at",
                (session_id, content, model, prompt_version, count, created_at),
            )

    def delete_speaker_transcript(self, session_id: str, speaker_id: int) -> None:
        """Remove a speaker's lines and invalidate the saved summary.

        Args:
            session_id: Stable recording ID.
            speaker_id: Discord user ID of the speaker.

        Raises:
            sqlite3.Error: SQLite could not complete the operation.
        """
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM voice_lines WHERE session_id = ? AND speaker_id = ?",
                (session_id, speaker_id),
            )
            connection.execute("DELETE FROM voice_session_summaries WHERE session_id = ?", (session_id,))

    def delete_voice_session(self, session_id: str) -> None:
        """Remove a voice session, all of its lines, and its summary.

        Args:
            session_id: Stable recording ID.

        Raises:
            sqlite3.Error: SQLite could not complete the operation.
        """
        with self._connection() as connection:
            self._delete_sessions(connection, "session_id = ?", (session_id,))

    def delete_channel(self, guild_id: int, channel_id: int) -> None:
        """Soft-delete text history and remove voice data and the resume point for one channel.

        Args:
            guild_id: Discord server ID.
            channel_id: Discord channel or thread ID.

        Raises:
            sqlite3.Error: SQLite could not complete the operation.
        """
        with self._connection() as connection:
            ids=[r[0] for r in connection.execute('SELECT message_id FROM messages WHERE guild_id=? AND channel_id=?',(guild_id,channel_id))]
            self._soft_delete_messages(connection,ids,guild_id,channel_id)
            connection.execute(
                "DELETE FROM backfill_state WHERE guild_id = ? AND channel_id = ?",
                (guild_id, channel_id),
            )
            self._delete_sessions(connection, "guild_id = ? AND channel_id = ?", (guild_id, channel_id))
            connection.execute(
                "UPDATE text_meetings SET deleted_at=COALESCE(deleted_at,?) WHERE guild_id = ? AND channel_id = ?",
                (self.team.now(),guild_id, channel_id),
            )
            self.team.redact_deleted_source(connection, guild_id, channel_id)

    def delete_guild(self, guild_id: int) -> None:
        """Soft-delete server text history; retain tombstones and remove voice data/import markers.

        Args:
            guild_id: Discord server ID.

        Raises:
            sqlite3.Error: SQLite could not complete the operation.
        """
        with self._connection() as connection:
            ids=[r[0] for r in connection.execute('SELECT message_id FROM messages WHERE guild_id=?',(guild_id,))]
            self._soft_delete_messages(connection,ids,guild_id)
            connection.execute("DELETE FROM backfill_state WHERE guild_id = ?", (guild_id,))
            self._delete_sessions(connection, "guild_id = ?", (guild_id,))
            connection.execute('UPDATE text_meetings SET deleted_at=COALESCE(deleted_at,?) WHERE guild_id=?',(self.team.now(),guild_id))
            self.team.redact_deleted_source(connection, guild_id)

    # Text meeting records (/meeting end).

    @staticmethod
    def _assert_active_text_sources(connection,guild_id,channel_id,message_ids):
        from team_storage import StorageError
        source=connection.execute('''SELECT s.availability FROM sources s JOIN teams t ON t.id=s.team_id
            WHERE t.guild_id=? AND s.channel_id=?''',(str(guild_id),str(channel_id))).fetchone()
        if source and source[0]!='present': raise StorageError('STALE_JOB','Meeting channel was deleted')
        for message_id in message_ids:
            if connection.execute('SELECT 1 FROM deleted_messages WHERE guild_id=? AND message_id=?',(guild_id,int(message_id))).fetchone():
                raise StorageError('STALE_JOB','Meeting input was deleted')

    def validate_text_sources(self,guild_id,channel_id,message_ids):
        """Trusted adapter guard before model input; save checks again under its transaction."""
        with self._connection() as connection:
            self._assert_active_text_sources(connection,guild_id,channel_id,message_ids)

    def save_text_meeting(self, record: Mapping[str, Any]) -> None:
        """Insert or replace one text meeting record.

        Only the meeting's range, its summary, and the message IDs each summary item
        cites are kept, not the messages themselves (spec: ordinary chat is not kept
        long term). Readers must be able to see the channel (spec R15).

        Args:
            record: Every column of text_meetings. `summary` is a dict or JSON text,
                `source_message_ids` maps a line number to a message ID, and `speakers`
                maps a label such as "S1" to an author ID.

        Raises:
            KeyError: A column is missing from `record`.
            sqlite3.Error: SQLite could not complete the operation.
        """
        row = {column: record[column] for column in _TEXT_MEETING_COLUMNS}
        if not isinstance(row["summary"], str):
            row["summary"] = json.dumps(row["summary"], ensure_ascii=False)
        row["source_message_ids"] = json.dumps(row["source_message_ids"])
        row["speakers"] = json.dumps(row["speakers"])
        columns = ", ".join(_TEXT_MEETING_COLUMNS)
        marks = ", ".join(f":{column}" for column in _TEXT_MEETING_COLUMNS)
        with self._connection() as connection:
            self._assert_active_text_sources(connection,record['guild_id'],record['channel_id'],record['source_message_ids'].values())
            if connection.execute('SELECT 1 FROM text_meetings WHERE meeting_id=? AND deleted_at IS NOT NULL',(row['meeting_id'],)).fetchone():
                from team_storage import StorageError
                raise StorageError('STALE_JOB','Meeting source was deleted')
            connection.execute(f"INSERT OR REPLACE INTO text_meetings ({columns}) VALUES ({marks})", row)
            self.team.mirror_text_meeting(connection, record)

    def get_text_meeting(self, meeting_id: str) -> dict | None:
        """Read one text meeting record.

        Args:
            meeting_id: ID such as "mtg-<channel>-<start message>".

        Returns:
            The record with `summary`, `source_message_ids` (int keys), and `speakers`
            decoded from JSON, or None when no meeting has this ID.

        Raises:
            sqlite3.Error: SQLite could not complete the operation.
        """
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            return self._text_meeting_row(connection, meeting_id)

    @staticmethod
    def _text_meeting_row(connection: sqlite3.Connection, meeting_id: str) -> dict | None:
        row = connection.execute("SELECT * FROM text_meetings WHERE meeting_id = ?"+SQLiteStore._not_deleted(connection,"text_meetings"), (meeting_id,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out.pop("deleted_at",None)
        out.pop("invalidated_at",None)
        out["summary"] = json.loads(out["summary"])
        out["source_message_ids"] = {int(k): v for k, v in json.loads(out["source_message_ids"]).items()}
        out["speakers"] = json.loads(out["speakers"])
        return out

    def list_meeting_overviews(self) -> list[dict]:
        """List stored voice and text meeting metadata, newest start time first."""
        meetings = []
        with self._connection() as connection:
            connection.execute("BEGIN")
            connection.row_factory = sqlite3.Row
            tables = self._table_names(connection)
            if "voice_sessions" in tables:
                rows = connection.execute(
                    """SELECT s.session_id AS meeting_id, s.channel_id, s.started_at,
                              (SELECT COUNT(*) FROM voice_lines WHERE session_id = s.session_id) AS line_count,
                              EXISTS (SELECT 1 FROM voice_session_summaries WHERE session_id = s.session_id) AS has_summary
                       FROM voice_sessions s"""
                )
                meetings.extend({**dict(row), "kind": "voice", "has_summary": bool(row["has_summary"])} for row in rows)
            if "text_meetings" in tables:
                rows = connection.execute(
                    """SELECT meeting_id, channel_id, started_at, message_count AS line_count,
                              start_message_id, end_message_id FROM text_meetings WHERE 1=1"""+self._not_deleted(connection,"text_meetings")
                )
                meetings.extend({**dict(row), "kind": "text", "has_summary": True} for row in rows)
        return sorted(meetings, key=lambda row: row["started_at"], reverse=True)

    def get_text_meeting_data(
        self, meeting_id: str, *, include_saved_messages: bool = False
    ) -> tuple[dict, list[sqlite3.Row]] | None:
        """Read meeting metadata and optionally its saved, in-range messages in one snapshot.

        The saved messages are confined to the meeting's server, channel and exclusive
        start and end IDs. Missing meeting records return None.
        """
        with self._connection() as connection:
            connection.execute("BEGIN")
            connection.row_factory = sqlite3.Row
            tables = self._table_names(connection)
            record = self._text_meeting_row(connection, meeting_id) if "text_meetings" in tables else None
            if record is None:
                return None
            rows = []
            if include_saved_messages and "messages" in tables:
                user_column = self._message_user_column(connection) if self.read_only else "user_id"
                rows = connection.execute(
                    f"""SELECT message_id, {user_column} AS user_id, created_at, content FROM messages
                       WHERE guild_id = ? AND channel_id = ? AND message_id > ? AND message_id < ?
                       """+self._not_deleted(connection,"messages")+" ORDER BY message_id",
                    (record["guild_id"], record["channel_id"], record["start_message_id"], record["end_message_id"]),
                ).fetchall()
            return record, rows

    def get_voice_meeting_data(self, session_id: str) -> tuple[VoiceSession, list[TranscriptLine], SessionSummary | None] | None:
        """Read a voice meeting and its lines and summary in one snapshot."""
        with self._connection() as connection:
            connection.execute("BEGIN")
            if "voice_sessions" not in self._table_names(connection):
                return None
            try:
                session = VoiceSession(*self._session_row(connection, session_id))
            except SessionNotFound:
                return None
            return session, self._transcript_lines(connection, session_id), self._session_summary(connection, session_id)

    @staticmethod
    def _table_names(connection: sqlite3.Connection) -> set[str]:
        return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}

    # Voice transcript and summary reads and helpers.

    def get_voice_session(self, session_id: str) -> VoiceSession:
        """Read metadata for one voice session.

        Args:
            session_id: Stable recording ID.

        Returns:
            Metadata for the requested recording.

        Raises:
            SessionNotFound: No session has the provided ID.
            sqlite3.Error: SQLite could not complete the operation.
        """
        with self._connection() as connection:
            return VoiceSession(*self._session_row(connection, session_id))

    def list_recent_voice_sessions(self, guild_id: int, channel_id: int, limit: int = 20) -> list[VoiceSession]:
        """List voice sessions from one server and channel.

        Args:
            guild_id: Discord server ID.
            channel_id: Discord channel or thread ID.
            limit: Maximum number of sessions, from 1 to 200.

        Returns:
            Sessions ordered by start time, newest first.

        Raises:
            ValueError: limit is outside the allowed range.
            sqlite3.Error: SQLite could not complete the operation.
        """
        if limit < 1 or limit > 200:
            raise ValueError("limit must be between 1 and 200")
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT session_id, guild_id, channel_id, started_at, ended_at, started_by "
                "FROM voice_sessions WHERE guild_id = ? AND channel_id = ? "
                "ORDER BY started_at DESC LIMIT ?",
                (guild_id, channel_id, limit),
            ).fetchall()
        return [VoiceSession(*row) for row in rows]

    def list_transcript_lines(self, session_id: str) -> list[TranscriptLine]:
        """Read the saved sentences for one voice session.

        Args:
            session_id: Stable recording ID.

        Returns:
            Lines ordered by start time and line ID. Empty if no lines exist.

        Raises:
            sqlite3.Error: SQLite could not complete the operation.
        """
        with self._connection() as connection:
            return self._transcript_lines(connection, session_id)

    @staticmethod
    def _transcript_lines(connection: sqlite3.Connection, session_id: str) -> list[TranscriptLine]:
        rows = connection.execute(
            "SELECT line_id, session_id, speaker_id, started_at, ended_at, text, confidence, flags "
            "FROM voice_lines WHERE session_id = ? ORDER BY started_at, line_id",
            (session_id,),
        ).fetchall()
        return [TranscriptLine(*row[:7], flags=tuple(json.loads(row[7] or "[]"))) for row in rows]

    def get_session_summary(self, session_id: str) -> SessionSummary | None:
        """Read the saved summary for a voice session.

        Args:
            session_id: Stable recording ID.

        Returns:
            The summary and its metadata, or None if unavailable.

        Raises:
            sqlite3.Error: SQLite could not complete the operation.
        """
        with self._connection() as connection:
            return self._session_summary(connection, session_id)

    @staticmethod
    def _session_summary(connection: sqlite3.Connection, session_id: str) -> SessionSummary | None:
        row = connection.execute(
            "SELECT session_id, content, model, prompt_version, source_line_count, created_at "
            "FROM voice_session_summaries WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return SessionSummary(*row) if row else None

    def count_transcript_lines(self, session_id: str) -> int:
        """Count saved sentences for one voice session.

        Args:
            session_id: Stable recording ID.

        Returns:
            The number of lines, or zero if no lines exist.

        Raises:
            sqlite3.Error: SQLite could not complete the operation.
        """
        with self._connection() as connection:
            return self._line_count(connection, session_id)

    def create_demo_tasks(self, confirmation: dict) -> list[dict]:
        """The leader confirmed exactly these tasks. Running it again returns the same tasks."""
        created = _tracking_now()
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            for number, task in enumerate(confirmation["tasks"], start=1):
                connection.execute(
                    """INSERT OR IGNORE INTO demo_tasks VALUES
                       (:task_id, :confirmation_id, :meeting_id, :guild_id, :channel_id, :title, :description,
                        :owner_user_id, :collaborators, :due_at, 'not_started', :activation_state, :source_refs,
                        :created_by, :created_at, 1)""",
                    {
                        "task_id": f"task-{confirmation['confirmation_id']}-{number}",
                        "confirmation_id": confirmation["confirmation_id"],
                        "meeting_id": confirmation["meeting_id"],
                        "guild_id": int(confirmation["guild_id"]),
                        "channel_id": int(confirmation["channel_id"]),
                        "title": task["title"],
                        "description": task.get("description", ""),
                        "owner_user_id": int(task["owner_user_id"]),
                        "collaborators": json.dumps([str(c) for c in task.get("collaborators", [])]),
                        "due_at": task["due_at"],
                        "activation_state": task.get("activation_state", "active"),
                        "source_refs": json.dumps(task.get("source_refs", []), ensure_ascii=False),
                        "created_by": int(confirmation["created_by"]),
                        "created_at": created,
                    },
                )
            rows = connection.execute(
                "SELECT * FROM demo_tasks WHERE confirmation_id = ? ORDER BY task_id", (confirmation["confirmation_id"],)
            ).fetchall()
        return [self._demo_task(row) for row in rows]

    def record_demo_inquiry(self, task_id: str, owner_id: int, delivery_state: str, message_id: str | None) -> int:
        """Save one inquiry delivery attempt and return its generated ID."""
        state = "awaiting_reply" if delivery_state == "sent" else "closed"  # never sent: not "no reply"
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.execute(
                """INSERT INTO demo_inquiries (task_id, owner_id, delivery_state, provider_message_id, sent_at, state)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (task_id, int(owner_id), delivery_state, message_id, _tracking_now(), state),
            )
            return cursor.lastrowid

    def record_demo_progress(self, task_id: str, user_id: int, status: str) -> dict:
        """Only the task's owner can report, and not after completing it; ends any open inquiry for it."""
        if status not in _DEMO_OWNER_STATUSES:
            raise TrackingError("INVALID_ARGUMENT", f"負責人不能把狀態改成 {status}")
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM demo_tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise TrackingError("NOT_FOUND", "沒有找到符合條件的資料。")
            if row["owner_user_id"] != int(user_id):
                raise TrackingError("ROLE_REQUIRED", "只有這項任務的負責人可以回報進度。")
            if row["status"] == "cancelled":
                raise TrackingError("INVALID_ARGUMENT", "這項任務已經取消了。")
            if row["status"] == "completed":  # terminal: only the leader may reopen it (spec)
                raise TrackingError("INVALID_ARGUMENT", "這項任務已經回報完成；要重新開啟請找組長。")
            inquiry = connection.execute(
                "SELECT inquiry_id FROM demo_inquiries WHERE task_id = ? AND state = 'awaiting_reply' ORDER BY inquiry_id DESC",
                (task_id,),
            ).fetchone()
            now = _tracking_now()
            if inquiry:  # a button press is already the confirmed, shared report: the inquiry is done
                connection.execute(
                    "UPDATE demo_inquiries SET state = 'closed', reply_received_at = ? WHERE inquiry_id = ?",
                    (now, inquiry[0]),
                )
            connection.execute(
                "INSERT INTO demo_progress_updates (task_id, owner_id, status, confirmed_at, inquiry_id) VALUES (?, ?, ?, ?, ?)",
                (task_id, int(user_id), status, now, inquiry[0] if inquiry else None),
            )
            connection.execute(
                "UPDATE demo_tasks SET status = ?, version = version + 1 WHERE task_id = ?", (status, task_id)
            )
            row = connection.execute("SELECT * FROM demo_tasks WHERE task_id = ?", (task_id,)).fetchone()
        return self._demo_task(row)

    def list_demo_tasks(self, guild_id: int) -> list[dict]:
        """List the server's demo tasks, most recently created first."""
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT * FROM demo_tasks WHERE guild_id = ? ORDER BY created_at DESC, task_id", (int(guild_id),)
            ).fetchall()
        return [self._demo_task(row) for row in rows]

    def list_demo_inquiries(self, task_id: str) -> list[dict]:
        """List delivery and reply details for one task, oldest inquiry first."""
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT * FROM demo_inquiries WHERE task_id = ? ORDER BY inquiry_id", (task_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _demo_task(row: sqlite3.Row) -> dict:
        task = dict(row)
        task["collaborators"] = json.loads(task["collaborators"])
        task["source_refs"] = json.loads(task["source_refs"])
        return task

    @staticmethod
    def _session_row(connection: sqlite3.Connection, session_id: str) -> tuple:
        row = connection.execute(
            "SELECT session_id, guild_id, channel_id, started_at, ended_at, started_by "
            "FROM voice_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            raise SessionNotFound(session_id)
        return row

    @staticmethod
    def _line_count(connection: sqlite3.Connection, session_id: str) -> int:
        return connection.execute(
            "SELECT COUNT(*) FROM voice_lines WHERE session_id = ?", (session_id,)
        ).fetchone()[0]

    @staticmethod
    def _delete_sessions(connection: sqlite3.Connection, where: str, params: tuple) -> None:
        ids = [row[0] for row in connection.execute(f"SELECT session_id FROM voice_sessions WHERE {where}", params)]
        for table in ("voice_lines", "voice_session_summaries", "voice_sessions"):
            connection.executemany(f"DELETE FROM {table} WHERE session_id = ?", ((i,) for i in ids))


_DEMO_TRACKING_SCHEMA = """
CREATE TABLE IF NOT EXISTS demo_tasks (
    task_id TEXT PRIMARY KEY,
    confirmation_id TEXT NOT NULL,
    meeting_id TEXT NOT NULL,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    owner_user_id INTEGER NOT NULL,
    collaborators TEXT NOT NULL,
    due_at TEXT NOT NULL,
    status TEXT NOT NULL,
    activation_state TEXT NOT NULL,
    source_refs TEXT NOT NULL,
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS demo_inquiries (
    inquiry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    delivery_state TEXT NOT NULL,
    provider_message_id TEXT,
    sent_at TEXT NOT NULL,
    reply_received_at TEXT,
    state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS demo_progress_updates (
    update_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    confirmed_at TEXT NOT NULL,
    inquiry_id INTEGER
);
"""

_DEMO_OWNER_STATUSES = {"not_started", "in_progress", "blocked", "completed"}  # cancelled is the leader's


class TrackingError(ValueError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code


def _tracking_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


_TEXT_MEETING_COLUMNS = (
    "meeting_id", "guild_id", "channel_id", "started_by", "started_at", "ended_at",
    "start_message_id", "end_message_id", "message_count", "summary", "source_message_ids",
    "speakers", "model", "prompt_version", "created_at",
)

__all__ = [
    "PROJECT_ROOT", "DEFAULT_DB", "resolve_database_path", "SQLiteStore", "SessionNotFound", "VoiceSession",
    "NewLine", "TranscriptLine", "SessionSummary", "TrackingError",
]
