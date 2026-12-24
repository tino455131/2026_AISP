"""Ordered, checksummed SQLite upgrades; v1 remains immutable after deployment."""
from pathlib import Path
from datetime import datetime, timezone
import hashlib
import sqlite3
import uuid
import re
from .common import identity

SCHEMA = Path(__file__).with_name('schema.sql')
HISTORY_SCHEMA = Path(__file__).with_name('002_history_memory.sql')
LEGACY_SCHEMA = Path(__file__).with_name('002_legacy_history.sql')
TASK_STATUS_SCHEMA = Path(__file__).with_name('003_no_not_started.sql')
SCHEDULER_SCHEMA = Path(__file__).with_name('004_task_scheduler.sql')
LEADER_EVENTS_SCHEMA = Path(__file__).with_name('005_leader_events.sql')
MEETING_SUMMARY_SCHEMA = Path(__file__).with_name('006_meeting_summary.sql')
MEETING_QUESTIONS_SCHEMA = Path(__file__).with_name('007_meeting_questions.sql')
QUESTION_ASKS_SCHEMA = Path(__file__).with_name('008_question_asks.sql')
DAILY_SUMMARY_SCHEMA = Path(__file__).with_name('009_daily_summary.sql')
RECEIPT_GAPS_SCHEMA = Path(__file__).with_name('010_receipt_gaps.sql')
FOLLOWUPS_SCHEMA = Path(__file__).with_name('011_task_followups.sql')
VERSION = 11

def statements(sql):
    buffer = ''
    for line in sql.splitlines(True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            yield buffer
            buffer = ''
    if buffer.strip(): raise ValueError('Incomplete migration SQL')

def backup(path, directory=None):
    path=Path(path).resolve()
    directory=Path(directory) if directory else path.parent/'backups'
    directory.mkdir(parents=True,exist_ok=True)
    target=directory/f'{path.stem}-{datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")}-{uuid.uuid4().hex[:8]}.sqlite3'
    source=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=30)
    destination=sqlite3.connect(target)
    try:
        source.backup(destination)
        if destination.execute('PRAGMA integrity_check').fetchone()[0]!='ok': raise RuntimeError('Backup integrity check failed')
    finally:
        source.close();destination.close()
    return target

def _legacy_pending(c,sql):
    pending=[]
    names={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for statement in statements(sql):
        match=re.search(r'ALTER TABLE (\w+) ADD COLUMN (\w+)',statement)
        if not match: raise RuntimeError('Unexpected legacy migration statement')
        table,column=match.groups()
        if table in names and column not in {r[1] for r in c.execute(f'PRAGMA table_info({table})')}:
            pending.append(statement)
    return pending

def _validate(c,checksums):
    exists=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'").fetchone()
    rows=list(c.execute('SELECT version,checksum FROM schema_migrations ORDER BY version')) if exists else []
    if [r[0] for r in rows]!=list(range(1,len(rows)+1)) or any(v not in checksums or checksums[v]!=h for v,h in rows):
        raise RuntimeError('Schema version/checksum mismatch; use a new migration, do not overwrite applied SQL')
    return len(rows)

def _backfill_invalidations(c,now,tables):
    """v1 tombstones must invalidate old derived content before any normal reader opens v2."""
    if 'deleted_messages' not in tables: return
    if 'text_meetings' in tables:
        columns={r[1] for r in c.execute('PRAGMA table_info(text_meetings)')}
        if {'guild_id','source_message_ids'}.issubset(columns):
            c.execute('''UPDATE text_meetings SET invalidated_at=COALESCE(invalidated_at,?) WHERE EXISTS(
                SELECT 1 FROM json_each(CASE WHEN json_valid(source_message_ids) THEN source_message_ids ELSE '{}' END) j
                JOIN deleted_messages d ON d.guild_id=text_meetings.guild_id AND d.message_id=CAST(j.value AS INTEGER))''',(now,))
            for mid,guild in c.execute('SELECT meeting_id,guild_id FROM text_meetings WHERE invalidated_at IS NOT NULL').fetchall():
                rid=identity(identity('guild',str(guild)),'legacy-text-meeting',mid)
                c.execute("UPDATE artifacts SET invalidated_at=COALESCE(invalidated_at,?),invalidation_reason=COALESCE(invalidation_reason,'v1_deleted_input') WHERE meeting_id=?",(now,rid))
    # v1 erased message bodies and did not retain their channel. We cannot reconstruct exact provenance.
    # Conservatively invalidate preexisting general answers in affected guilds, retaining every body.
    c.execute('''UPDATE artifacts SET invalidated_at=COALESCE(invalidated_at,?),invalidation_reason=COALESCE(invalidation_reason,'v1_tombstone')
        WHERE purpose='query_answer' AND team_id IN (SELECT t.id FROM teams t JOIN deleted_messages d ON t.guild_id=CAST(d.guild_id AS TEXT))''',(now,))
    c.execute("UPDATE deliveries SET processing_state='stopped',hold_reason='stale' WHERE state<>'sent' AND artifact_id IN (SELECT id FROM artifacts WHERE invalidated_at IS NOT NULL)")

def migrate(path, *, make_backup=True):
    path=Path(path).resolve();path.parent.mkdir(parents=True,exist_ok=True)
    scripts={1:SCHEMA.read_text(encoding='utf-8'),2:HISTORY_SCHEMA.read_text(encoding='utf-8'),3:TASK_STATUS_SCHEMA.read_text(encoding='utf-8'),
             4:SCHEDULER_SCHEMA.read_text(encoding='utf-8'),5:LEADER_EVENTS_SCHEMA.read_text(encoding='utf-8'),
             6:MEETING_SUMMARY_SCHEMA.read_text(encoding='utf-8'),7:MEETING_QUESTIONS_SCHEMA.read_text(encoding='utf-8'),
             8:QUESTION_ASKS_SCHEMA.read_text(encoding='utf-8'),9:DAILY_SUMMARY_SCHEMA.read_text(encoding='utf-8'),
             10:RECEIPT_GAPS_SCHEMA.read_text(encoding='utf-8'),11:FOLLOWUPS_SCHEMA.read_text(encoding='utf-8')}
    legacy=LEGACY_SCHEMA.read_text(encoding='utf-8')
    checksums={v:hashlib.sha256((sql+('\n'+legacy if v==2 else '')).encode()).hexdigest() for v,sql in scripts.items()}
    c=sqlite3.connect(path,timeout=30,isolation_level=None)
    c.execute('PRAGMA foreign_keys=ON');c.execute('PRAGMA busy_timeout=30000')
    try:
        current=_validate(c,checksums)
        if current==VERSION and not _legacy_pending(c,legacy): return {'version':VERSION,'changed':False,'backup':None}
        c.execute('PRAGMA journal_mode=WAL');c.execute('BEGIN IMMEDIATE')
        current=_validate(c,checksums)
        pending=_legacy_pending(c,legacy)
        if current==VERSION and not pending:
            c.commit();return {'version':VERSION,'changed':False,'backup':None}
        names={r[0] for r in c.execute('SELECT name FROM sqlite_master')}
        if current==0:
            intended=set(re.findall(r'CREATE\s+(?:UNIQUE\s+)?(?:TABLE|INDEX|TRIGGER)\s+(\w+)',scripts[1],re.I))
            collisions=sorted(intended & names)
            if collisions: raise RuntimeError('Formal schema name collision; no changes applied: '+', '.join(collisions))
        snapshot=backup(path) if names and make_backup else None
        c.execute('CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, checksum TEXT NOT NULL, applied_at TEXT NOT NULL)')
        for version in range(current+1,VERSION+1):
            for statement in statements(scripts[version]): c.execute(statement)
            c.execute('INSERT INTO schema_migrations VALUES (?,?,?)',(version,checksums[version],datetime.now(timezone.utc).isoformat()))
        for statement in pending: c.execute(statement)
        # Old tombstones lack the original deletion time; this is the upgrade observation time. The v1->v2 backfill only runs
        # when v2 (or a legacy column) is introduced now: a v2->v3 upgrade must not re-invalidate unrelated v2 history.
        if current<2 or pending:
            tables={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            now=datetime.now(timezone.utc).isoformat()
            if 'deleted_messages' in tables:
                c.execute('UPDATE deleted_messages SET deleted_at=? WHERE deleted_at IS NULL',(now,))
                if 'messages' in tables:
                    c.execute('''UPDATE messages SET deleted_at=COALESCE(deleted_at,(SELECT deleted_at FROM deleted_messages d
                        WHERE d.message_id=messages.message_id AND d.guild_id=messages.guild_id))
                        WHERE EXISTS(SELECT 1 FROM deleted_messages d WHERE d.message_id=messages.message_id AND d.guild_id=messages.guild_id)''')
            _backfill_invalidations(c,now,tables)
        if c.execute('PRAGMA foreign_key_check').fetchone(): raise RuntimeError('Foreign key check failed')
        c.commit()
        return {'version':VERSION,'changed':True,'backup':str(snapshot) if snapshot else None}
    except BaseException:
        c.rollback();raise
    finally: c.close()
