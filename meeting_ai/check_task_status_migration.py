"""P48 regression: formal tasks have four statuses; migration 003 on a FRESH database and on a REAL v2 database.

Synthetic temp databases only: no network, keys or live data. The v2 database is produced by taking a normal database seeded
through the real store APIs and rolling it back to what v2 looked like (ledger row 3 and the 003 triggers removed, legacy
not_started rows restored), so the real ``migrate`` runs the real 003 against a realistic graph."""
import hashlib
import json
import re
import sqlite3
import sys
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlite_api import SQLiteStore
from team_storage import migrations
from team_storage.common import StorageError
from team_storage.migrations import migrate
from .check_task_resolution_runtime import LEADER, World

OWNER = '31'
DUE = '2099-01-01T00:00:00Z'
APPEND_ONLY = "CREATE TRIGGER progress_updates_append_only BEFORE UPDATE ON progress_updates BEGIN SELECT RAISE(ABORT,'append only'); END;"
DATA = {'shared_text': 'x', 'blockers': None, 'estimated_completion_at': None}
# what migration 004 added, in reverse dependency order (the index references offsets_json, so it goes before the columns)
SCHEDULER_ROLLBACK = ('DROP INDEX scheduler_jobs_due', 'DROP TABLE scheduler_slots', 'DROP TABLE scheduler_occurrences',
                      'DROP TABLE scheduler_prelaunch_tasks', 'DROP TABLE scheduler_launch',
                      *('ALTER TABLE scheduled_jobs DROP COLUMN ' + c for c in ('owner_user_id', 'due_at', 'offsets_json', 'expires_at', 'dispatched_at')))
# what migration 005 added (P25), before 004's rollback: the ledger references scheduled_jobs, so it goes first
# what migration 006 added (P28), before 005's rollback (its table references meetings, nothing references it)
MEETING_SUMMARY_ROLLBACK = ('DROP INDEX meeting_summary_jobs_due', 'DROP TABLE meeting_summary_jobs')
# what migration 007 added (P59), before 006's rollback (its table references task_proposals / meetings, nothing references it)
MEETING_QUESTIONS_ROLLBACK = ('DROP INDEX meeting_questions_by_meeting', 'DROP TABLE meeting_question_evidence', 'DROP TABLE meeting_questions')
# what migration 008 added (P62), before 007's rollback (its tables reference meeting_questions / meetings / deliveries, nothing references them;
# the drafts reference the asks, so they go first; dropping a table drops its triggers)
QUESTION_ASKS_ROLLBACK = ('DROP INDEX question_ask_drafts_by_ask', 'DROP INDEX question_asks_by_anchor', 'DROP TABLE question_ask_dm_changes',
                          'DROP TABLE question_ask_drafts', 'DROP TABLE question_asks')
# what migration 009 added (P30), before 008's rollback (the anchors reference teams / team_settings, nothing references the new tables;
# dropping a table drops its triggers)
RECEIPT_GAPS_ROLLBACK = ('DROP INDEX daily_summary_windows_by_state', 'DROP INDEX daily_summary_windows_by_end', 'DROP TABLE source_receipt_gaps')   # 010, before 009's
DAILY_SUMMARY_ROLLBACK = ('DROP INDEX source_message_receipts_by_time', 'DROP INDEX source_message_receipts_by_channel',
                          'DROP TABLE source_message_receipts', 'DROP TABLE daily_summary_anchors', 'DROP TABLE daily_summary_launch')
# what migration 011 added (P24), before 010's rollback (the ledger references inquiries / deliveries / scheduled_jobs, nothing references it)
FOLLOWUPS_ROLLBACK = ('DROP INDEX deliveries_by_inquiry', 'DROP INDEX task_followups_by_inquiry', 'DROP INDEX task_followups_one_pending',
                      'DROP TABLE task_followups', 'DROP TABLE followup_launch')
LEADER_EVENTS_ROLLBACK = ('DROP INDEX leader_events_progress_at', 'DROP INDEX leader_events_change_at', 'DROP TABLE leader_events',
                          'DROP TABLE leader_epochs', 'DROP TABLE leader_event_launch')


def rows(path, sql, *args):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(sql, args)]
    finally:
        c.close()


def raw(path, *statements):
    c = sqlite3.connect(path, isolation_level=None)
    try:
        for statement in statements:
            c.execute(statement) if isinstance(statement, str) else c.execute(*statement)
    finally:
        c.close()


def refused(store, sql, args=(), needle='retired'):
    try:
        with store.connection(write=True) as c:
            c.execute(sql, args)
    except sqlite3.DatabaseError as exc:
        return needle in str(exc)
    return False


def error_code(call):
    try:
        call()
    except StorageError as exc:
        return exc.error_code
    return None


def assign(world, title):
    task = world.store.assign_task(world.team, LEADER, title, title, OWNER, DUE, source_ids=(world.source,),
                                   assignment_event_key='seed-' + title, owner_source_access='allow')
    return task['id']


def confirm(world, pending_id, actor=OWNER):
    p = rows(world.store.path, 'SELECT payload_digest,version FROM pending_actions WHERE id=?', pending_id)[0]
    return world.store.confirm_action(world.team, pending_id, actor, 'interaction:' + world.snowflake(), p['payload_digest'], p['version'])


def draft(world, task_id, status='in_progress'):
    version = rows(world.store.path, 'SELECT version FROM tasks WHERE id=?', task_id)[0]['version']
    return world.store.draft_action(world.team, OWNER, 'progress_share', {'status': status, **DATA}, sources=(world.source,),
                                    destinations=(('dm', LEADER),), task_id=task_id, base_version=version)


def activity(world, task_id):
    """A queued job, an unsent delivery and an open inquiry bound to the task."""
    row = rows(world.store.path, 'SELECT version FROM tasks WHERE id=?', task_id)[0]
    settings = rows(world.store.path, 'SELECT MAX(version) AS v FROM team_settings')[0]['v']
    tag, now, store = uuid.uuid4().hex[:10], world.store.now(), world.store
    with store.connection(write=True) as c:
        store.insert(c, 'scheduled_jobs', id='job-' + tag, team_id=world.team, kind='reminder', task_id=task_id, settings_version=settings,
                     task_version=row['version'], scheduled_at=DUE, state='queued', dedupe_key='job-' + tag)
        store.insert(c, 'inquiries', id='inq-' + tag, team_id=world.team, task_id=task_id, owner_id=OWNER,
                     task_version=row['version'], state='awaiting_reply')
        store.resource(c, 'art-' + tag, world.team, 'artifact', sources=(world.source,))
        store.insert(c, 'artifacts', id='art-' + tag, team_id=world.team, purpose='task_notice', task_id=task_id, content='synthetic',
                     destination_kind='dm', destination_id=OWNER, content_digest='d' + tag)
        store.insert(c, 'deliveries', id='del-' + tag, team_id=world.team, artifact_id='art-' + tag, job_id='job-' + tag,
                     inquiry_id='inq-' + tag, state='queued', available_at=now, provider_nonce='n' + tag, dedupe_key='del-' + tag,
                     created_at=now, transport_kind='dm')
    return tag


def fresh_checks(root):
    world = World(Path(root) / 'fresh')
    store, path, facts = world.store, world.store.path, {}
    ledger = rows(path, 'SELECT version,checksum FROM schema_migrations ORDER BY version')
    facts['fresh_has_eleven_ledger_rows'] = [r['version'] for r in ledger] == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]
    facts['fresh_leadership_epoch_is_logged_with_the_change'] = rows(path, 'SELECT leader_user_id FROM leader_epochs WHERE team_id=? AND version=(SELECT version FROM teams WHERE id=?)',
                                                                      world.team, world.team) == [{'leader_user_id': LEADER}]
    task = assign(world, 'T')
    row = rows(path, 'SELECT status,version FROM tasks WHERE id=?', task)[0]
    facts['assignment_defaults_to_in_progress_without_fake_progress'] = (
        row == {'status': 'in_progress', 'version': 1} and not rows(path, 'SELECT 1 FROM progress_updates')
        and not rows(path, 'SELECT 1 FROM task_changes WHERE task_id=? AND reason<>?', task, 'assignment'))
    facts['triggers_refuse_not_started_everywhere'] = all((
        refused(store, 'UPDATE tasks SET status=?,version=version+1 WHERE id=?', ('not_started', task)),
        refused(store, "INSERT INTO tasks(id,team_id,title,description,owner_user_id,due_at,status,activation_state,assigned_by,assigned_at,"
                       "assignment_event_key) VALUES('x',?,'t','d',?,?,?,'active',?,?,'e')",
                (world.team, OWNER, DUE, 'not_started', LEADER, DUE)),
        refused(store, "INSERT INTO progress_updates(id,team_id,task_id,owner_id,task_version,status,shared_text,confirmation_event_id,confirmed_at) "
                       "VALUES('p',?,?,?,1,'not_started','x','e','2026-01-01T00:00:00.000Z')", (world.team, task, OWNER)),
        _draft_refused(world, task)))
    # leader cancels, then reopening: only in_progress with an explicit deadline; any other target is refused
    store.update_task(world.team, task, LEADER, 1, {'status': 'cancelled'}, event_key='c1', reason='cancel')
    blocked = error_code(lambda: store.update_task(world.team, task, LEADER, 2, {'status': 'blocked', 'due_at': DUE}, event_key='r1', reason='reopen'))
    legacy = error_code(lambda: store.update_task(world.team, task, LEADER, 2, {'status': 'not_started', 'due_at': DUE}, event_key='r2', reason='reopen'))
    nodue = error_code(lambda: store.update_task(world.team, task, LEADER, 2, {'status': 'in_progress'}, event_key='r3', reason='reopen'))
    trigger = refused(store, "UPDATE tasks SET status='blocked',version=version+1 WHERE id=?", (task,), needle='in_progress only')
    store.update_task(world.team, task, LEADER, 2, {'status': 'in_progress', 'due_at': DUE}, event_key='r4', reason='reopen')
    facts['reopen_goes_to_in_progress_only'] = (blocked == legacy == nodue == 'INVALID_ARGUMENT' and trigger
                                                 and rows(path, 'SELECT status,cancelled_at FROM tasks WHERE id=?', task)[0] == {'status': 'in_progress', 'cancelled_at': None})
    return facts


def _draft_refused(world, task):
    try:
        draft(world, task, 'not_started')
    except (sqlite3.DatabaseError, StorageError) as exc:
        return 'retired' in str(exc)
    return False


def v2_checks(root):
    world = World(Path(root) / 'v2')
    store, path, facts = world.store, world.store.path, {}
    archive = SQLiteStore(path)                       # legacy compatibility tables + a v1-style tombstone for the same guild
    archive.save_message(1, 10, 20, 30, 'old', '2026-12-09T00:00:00Z')
    archive.delete_message(1, 10, channel_id=20)
    migrate(path)                                     # settle legacy columns BEFORE the v2 snapshot is taken
    legacy, queued, confirmed, control, forged = (assign(world, name) for name in ('A', 'B', 'C', 'D', 'E'))
    world.clock.advance(minutes=1)
    applied = draft(world, legacy)
    event = confirm(world, applied['id'])
    progress = store.record_progress(world.team, legacy, OWNER, event['id'])
    tags = {legacy: activity(world, legacy), control: activity(world, control)}
    open_draft = draft(world, queued)
    unapplied = draft(world, confirmed)
    unapplied_event = confirm(world, unapplied['id'])
    control_draft = draft(world, control)
    with store.connection(write=True) as c:           # an unrelated v2 artifact that a v1 tombstone pass would wrongly invalidate
        store.resource(c, 'qa-1', world.team, 'artifact', sources=(world.source,))
        store.insert(c, 'artifacts', id='qa-1', team_id=world.team, purpose='query_answer', content='kept', destination_kind='dm',
                     destination_id=OWNER, content_digest='dqa', expires_at='2030-01-01T00:00:00.000Z')
    v1v2 = rows(path, 'SELECT version,checksum FROM schema_migrations WHERE version<3 ORDER BY version')
    names = re.findall(r'CREATE TRIGGER (\w+)', Path(migrations.TASK_STATUS_SCHEMA).read_text(encoding='utf-8'))
    # roll back to a v2 database: no ledger rows 3/4, no 003 triggers, no 004 scheduler objects, legacy not_started rows
    raw(path, 'DELETE FROM schema_migrations WHERE version>=3', *FOLLOWUPS_ROLLBACK, *RECEIPT_GAPS_ROLLBACK, *DAILY_SUMMARY_ROLLBACK, *QUESTION_ASKS_ROLLBACK, *MEETING_QUESTIONS_ROLLBACK, *MEETING_SUMMARY_ROLLBACK, *LEADER_EVENTS_ROLLBACK, *SCHEDULER_ROLLBACK, *('DROP TRIGGER ' + n for n in names),
        'DROP TRIGGER progress_updates_append_only', ('UPDATE progress_updates SET status=? WHERE id=?', ('not_started', progress['id'])), APPEND_ONLY,
        *(('UPDATE tasks SET status=?,version=version+1 WHERE id=?', ('not_started', t)) for t in (legacy, queued, confirmed)))
    forged_draft = draft(world, forged, 'not_started')            # a legacy draft whose payload would record not_started
    before = {t: rows(path, 'SELECT * FROM tasks WHERE id=?', t)[0] for t in (legacy, queued, confirmed, control, forged)}
    sources = {t: rows(path, 'SELECT source_id FROM resource_sources WHERE resource_id=? ORDER BY 1', t) for t in before}
    counts = {t: rows(path, f'SELECT count(*) AS n FROM {t}')[0]['n'] for t in ('progress_updates', 'confirmation_events', 'command_evidence')}
    facts['v2_snapshot_really_is_v2'] = ([r['version'] for r in rows(path, 'SELECT version FROM schema_migrations ORDER BY version')] == [1, 2]
                                         and not rows(path, "SELECT 1 FROM sqlite_master WHERE name=?", names[0]))

    result = migrate(path)
    after = {t: rows(path, 'SELECT * FROM tasks WHERE id=?', t)[0] for t in before}
    facts['v3_to_v11_applied_once_with_backup'] = (result['changed'] and result['version'] == 11 and result['backup'] and Path(result['backup']).exists()
                                                   and [r['version'] for r in rows(path, 'SELECT version FROM schema_migrations ORDER BY version')] == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11])
    facts['v11_adds_the_empty_followup_ledger_and_never_launches_it'] = (
        rows(path, 'SELECT count(*) AS n FROM followup_launch') == [{'n': 0}] and rows(path, 'SELECT count(*) AS n FROM task_followups') == [{'n': 0}]
        and not rows(path, "SELECT 1 FROM scheduled_jobs WHERE kind='followup'")
        and rows(path, 'SELECT checksum FROM schema_migrations WHERE version=11')[0]['checksum']
        == hashlib.sha256(Path(migrations.FOLLOWUPS_SCHEMA).read_text(encoding='utf-8').encode()).hexdigest())
    facts['v9_adds_the_empty_daily_summary_ledger_and_plans_nothing'] = (
        all(rows(path, 'SELECT count(*) AS n FROM ' + t) == [{'n': 0}] for t in ('source_message_receipts', 'daily_summary_launch', 'daily_summary_anchors', 'daily_summary_windows'))
        and not rows(path, "SELECT 1 FROM scheduled_jobs WHERE kind='daily_summary'")
        and rows(path, 'SELECT checksum FROM schema_migrations WHERE version=9')[0]['checksum']
        == hashlib.sha256(Path(migrations.DAILY_SUMMARY_SCHEMA).read_text(encoding='utf-8').encode()).hexdigest())
    facts['v10_adds_the_empty_receipt_gap_markers_and_indexes_only'] = (
        rows(path, 'SELECT count(*) AS n FROM source_receipt_gaps') == [{'n': 0}]
        and {'daily_summary_windows_by_end', 'daily_summary_windows_by_state'} <= {r['name'] for r in rows(path, "SELECT name FROM sqlite_master WHERE type='index'")}
        and rows(path, 'SELECT checksum FROM schema_migrations WHERE version=10')[0]['checksum']
        == hashlib.sha256(Path(migrations.RECEIPT_GAPS_SCHEMA).read_text(encoding='utf-8').encode()).hexdigest())
    facts['v8_adds_the_empty_question_ask_tables_and_asks_nobody'] = (
        all(rows(path, 'SELECT count(*) AS n FROM ' + t) == [{'n': 0}] for t in ('question_asks', 'question_ask_drafts', 'question_ask_dm_changes'))
        and rows(path, 'SELECT checksum FROM schema_migrations WHERE version=8')[0]['checksum']
        == hashlib.sha256(Path(migrations.QUESTION_ASKS_SCHEMA).read_text(encoding='utf-8').encode()).hexdigest())
    facts['v7_adds_the_empty_meeting_question_tables_and_backfills_nothing'] = (
        rows(path, 'SELECT count(*) AS n FROM meeting_questions') == [{'n': 0}] and rows(path, 'SELECT count(*) AS n FROM meeting_question_evidence') == [{'n': 0}]
        and rows(path, 'SELECT checksum FROM schema_migrations WHERE version=7')[0]['checksum']
        == hashlib.sha256(Path(migrations.MEETING_QUESTIONS_SCHEMA).read_text(encoding='utf-8').encode()).hexdigest())
    facts['v6_adds_the_empty_meeting_summary_ledger_and_queues_nothing'] = (
        rows(path, 'SELECT count(*) AS n FROM meeting_summary_jobs') == [{'n': 0}]
        and rows(path, 'SELECT checksum FROM schema_migrations WHERE version=6')[0]['checksum']
        == hashlib.sha256(Path(migrations.MEETING_SUMMARY_SCHEMA).read_text(encoding='utf-8').encode()).hexdigest())
    facts['v5_adds_the_leader_events_without_launching_or_queuing_anything'] = (
        not rows(path, 'SELECT 1 FROM leader_event_launch') and not rows(path, 'SELECT 1 FROM leader_events')
        and rows(path, 'SELECT team_id,version,leader_user_id FROM leader_epochs') == [{'team_id': world.team, 'leader_user_id': LEADER,
            'version': rows(path, 'SELECT version FROM teams WHERE id=?', world.team)[0]['version']}]
        and not rows(path, "SELECT 1 FROM scheduled_jobs WHERE kind='leader_report'"))
    facts['v4_adds_the_scheduler_without_launching_or_planning_anything'] = (
        not rows(path, 'SELECT 1 FROM scheduler_launch') and not rows(path, 'SELECT 1 FROM scheduler_prelaunch_tasks')
        and not rows(path, 'SELECT 1 FROM scheduler_slots') and not rows(path, 'SELECT 1 FROM scheduler_occurrences')
        and not rows(path, 'SELECT 1 FROM scheduled_jobs WHERE offsets_json IS NOT NULL')
        and {'owner_user_id', 'due_at', 'offsets_json', 'expires_at', 'dispatched_at'} <= {r['name'] for r in rows(path, 'PRAGMA table_info(scheduled_jobs)')})
    facts['deployed_checksums_untouched'] = rows(path, 'SELECT version,checksum FROM schema_migrations WHERE version<3 ORDER BY version') == v1v2
    facts['legacy_tasks_become_in_progress_with_version_bump_and_identity'] = all(
        after[t]['status'] == 'in_progress' and after[t]['version'] == before[t]['version'] + 1
        and all(after[t][k] == before[t][k] for k in ('id', 'owner_user_id', 'due_at', 'title', 'assigned_by', 'assignment_event_key', 'activation_state'))
        for t in (legacy, queued, confirmed))
    facts['other_tasks_untouched'] = all(after[t] == before[t] for t in (control, forged))
    facts['history_and_sources_preserved'] = (
        all(rows(path, 'SELECT source_id FROM resource_sources WHERE resource_id=? ORDER BY 1', t) == sources[t] for t in before)
        and all(rows(path, f'SELECT count(*) AS n FROM {t}')[0]['n'] == n for t, n in counts.items())
        and rows(path, 'SELECT status,task_version FROM progress_updates WHERE id=?', progress['id']) == [{'status': 'not_started', 'task_version': progress['task_version']}])
    changes = rows(path, "SELECT task_id,old_version,new_version,before_json,after_json FROM task_changes WHERE reason='migration_003_default_in_progress'")
    facts['one_audit_row_per_migrated_task'] = (
        {c['task_id'] for c in changes} == {legacy, queued, confirmed} and len(changes) == 3
        and all(c['new_version'] == before[c['task_id']]['version'] + 1 and json.loads(c['before_json'])['status'] == 'not_started'
                and json.loads(c['after_json'])['status'] == 'in_progress' for c in changes)
        and all(rows(path, 'SELECT source_id FROM resource_sources WHERE resource_id=? ORDER BY 1', 'migration-003:%s:%d' % (c['task_id'], c['new_version']))
                == sources[c['task_id']] for c in changes))
    state = lambda pending: rows(path, 'SELECT state FROM pending_actions WHERE id=?', pending)[0]['state']
    facts['stale_drafts_superseded_current_one_kept'] = (state(open_draft['id']) == 'superseded' and state(unapplied['id']) == 'superseded'
                                                         and state(forged_draft['id']) == 'superseded'
                                                         and state(control_draft['id']) == 'awaiting_confirmation' and state(applied['id']) == 'confirmed')
    facts['stale_jobs_deliveries_inquiries_fail_safe'] = (
        rows(path, 'SELECT state FROM scheduled_jobs WHERE id=?', 'job-' + tags[legacy])[0]['state'] == 'stale'
        and rows(path, 'SELECT processing_state,hold_reason FROM deliveries WHERE id=?', 'del-' + tags[legacy]) == [{'processing_state': 'stopped', 'hold_reason': 'stale'}]
        and rows(path, 'SELECT state FROM inquiries WHERE id=?', 'inq-' + tags[legacy])[0]['state'] == 'closed'
        and rows(path, 'SELECT state FROM scheduled_jobs WHERE id=?', 'job-' + tags[control])[0]['state'] == 'queued'
        and rows(path, 'SELECT state FROM inquiries WHERE id=?', 'inq-' + tags[control])[0]['state'] == 'awaiting_reply')
    facts['stale_confirmation_and_old_version_cannot_apply'] = (
        error_code(lambda: store.record_progress(world.team, confirmed, OWNER, unapplied_event['id'])) in ('VERSION_CONFLICT', 'CONFIRMATION_REQUIRED')
        and error_code(lambda: store.update_task(world.team, queued, LEADER, before[queued]['version'], {'title': 'late'}, event_key='late', reason='x')) == 'VERSION_CONFLICT'
        and rows(path, 'SELECT count(*) AS n FROM progress_updates')[0]['n'] == counts['progress_updates'])
    replay = store.record_progress(world.team, legacy, OWNER, event['id'])
    facts['existing_proof_replay_returns_the_immutable_record'] = replay['id'] == progress['id'] and replay['status'] == 'not_started'
    facts['guards_active_after_upgrade'] = (refused(store, 'UPDATE tasks SET status=?,version=version+1 WHERE id=?', ('not_started', legacy))
                                            and _draft_refused(world, control))
    facts['v1_tombstone_pass_not_rerun_on_v2_history'] = rows(path, "SELECT invalidated_at FROM artifacts WHERE id='qa-1'")[0]['invalidated_at'] is None
    again = migrate(path)
    facts['second_migrate_is_a_noop'] = (again['changed'] is False and rows(path, "SELECT count(*) AS n FROM task_changes WHERE reason='migration_003_default_in_progress'")[0]['n'] == 3)
    return facts


def main():
    with TemporaryDirectory(prefix='aisp-p48-') as directory:
        facts = {**fresh_checks(directory), **v2_checks(directory)}
    print(json.dumps(facts, ensure_ascii=True, indent=2))
    return 0 if all(facts.values()) else 1


if __name__ == '__main__':
    sys.exit(main())
