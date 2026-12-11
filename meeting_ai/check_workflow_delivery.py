"""Offline P10 example: temporary DB only; no Discord, model, keys or production DB."""
from datetime import datetime, timezone
from tempfile import TemporaryDirectory
from pathlib import Path
import json

from team_storage import TeamStore, StorageError
from team_storage.evidence import ProjectSnapshot
from team_storage.tool_operations import user_scope, scheduler_scope


def main():
    with TemporaryDirectory(prefix='team-workflow-') as root:
        s = TeamStore(Path(root)/'example.sqlite3', clock=lambda: datetime(2026, 12, 10, tzinfo=timezone.utc))
        team = s.configure_team('10', '30')
        with s.connection(write=True) as c:
            _, source = s.scope(c, '10', '20')
            s.insert(c, 'team_members', team_id=team, user_id='31', membership_state='active', joined_at=s.now())
            version = c.execute('SELECT history_version FROM sources WHERE id=?', (source,)).fetchone()[0]
        scope = user_scope(s, guild_id='10', actor_id='30', event_key='message:100')
        empty = ProjectSnapshot(team)
        draft = s.draft_action(team, '30', 'announcement', {'shared_text': '請確認你的工作進度。'},
            destinations=[('dm', '31')], evidence={'event_key': 'dm:100', 'excerpt': '這段私人原文不轉送。'})
        preview = s.queue_confirmation_preview(scope, draft['id'], snapshot=empty)
        item = s.claim_delivery(preview['delivery_id'])
        facts = {'private_control': item['delivery_authority'] == 'control' and not item['sources']}
        ce = s.confirm_action(team, draft['id'], '30', 'confirm:101', draft['payload_digest'], 1)
        scope = user_scope(s, guild_id='10', actor_id='30', event_key='interaction:101', confirmation_event_id=ce['id'])
        queued = s.queue_confirmed_announcement(scope, draft['id'], snapshot=empty)
        facts['stable_delivery'] = queued == s.queue_confirmed_announcement(scope, draft['id'], snapshot=empty)
        item = s.claim_delivery(queued[0]['delivery_id'])
        facts['shared_only'] = s.delivery_content(item['id'], item['lease_token']) == '請確認你的工作進度。'
        s.start_delivery_attempt(item['id'], item['lease_token'])
        facts['until_ack'] = s.delivery_status(item['id'])['state'] == 'queued'
        s.finish_delivery(item['id'], item['lease_token'], message_id='500')
        facts['until_ack'] &= s.delivery_status(item['id'])['state'] == 'sent'
        settings = {'timezone': 'UTC', 'remind_before_minutes': [], 'max_followups': 0, 'leader_report_mode': 'event',
            'leader_report_events': [], 'daily_summary_time': '18:00',
            'delivery_windows': [{'weekdays': list(range(7)), 'start': '00:00', 'end': '24:00'}]}
        p = s.draft_action(team, '30', 'team_settings', settings)
        ce = s.confirm_action(team, p['id'], '30', 'settings:102', p['payload_digest'], 1)
        s.apply_settings(team, '30', ce['id'])
        with s.connection(write=True) as c:
            s.insert(c, 'scheduled_jobs', id='example-job', team_id=team, kind='daily_summary', source_id=source,
                settings_version=1, scheduled_at=s.now(), state='running', dedupe_key='example-job',
                lease_token='example-lease', lease_until=s.later(300))
        scope = scheduler_scope(s, job_id='example-job', lease_token='example-lease')
        result = s.queue_source_summary(scope, '合成範例摘要', snapshot=ProjectSnapshot(team, ((source, version),)))
        item = s.claim_delivery(result['delivery_id'])
        facts['service_without_requester'] = item['delivery_authority'] == 'service' and item['requester_user_id'] is None
        with s.connection(write=True) as c:
            c.execute("UPDATE scheduled_jobs SET state='cancelled' WHERE id='example-job'")
        try:
            s.start_delivery_attempt(item['id'], item['lease_token'])
            facts['cancel_blocks_send'] = False
        except StorageError:
            facts['cancel_blocks_send'] = True
    print(json.dumps(facts))
    return 0 if all(facts.values()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
