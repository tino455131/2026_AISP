"""P49-E: the one-time DM that tells a NEW leader which team preferences are currently applied.

It rides the existing durable outbox as a ``leader_report`` DM artifact (``owner_only`` to the new leader, source-free) whose
signed ``workflow_delivery_v1`` proof has kind ``leader_handover``. Nothing is trusted from the queueing moment: at claim, content
and begin ``verify`` re-derives everything from the database - the recipient is STILL the active leader in the SAME epoch, and the
text is byte-for-byte what the CURRENT natively proven applied settings render to (so an old/changed preference is never sent;
the delivery just stops). The renderer reads structured settings columns only: no draft, no private evidence, no raw payload.
Settings that were confirmed through source-restricted context are not listed (a generic invitation is sent instead).
Nothing here changes any setting: changing them needs the leader's own normal DM and an explicit human confirmation.
"""
import json

from .common import StorageError
from .settings_presentation import LABELS, _value

PURPOSE = 'leader_report'
KIND = 'leader_handover'
INVITE = ('如果想調整這些偏好，直接在這個私訊用一般文字告訴我要改什麼；我會先整理成設定預覽，由你確認後才會生效，'
          '沒有你的確認不會有任何變更。')


def applied_settings(c, store, team):
    """-> (team_settings row | None, lineage source ids) of the CURRENT, natively proven applied settings; (None, ()) when there
    is none, a transition is pending, or the proof does not verify."""
    from .task_resolution import parse_instant, read_settings_proof
    now = parse_instant(store.now())
    proof = read_settings_proof(c, store, team, now, now=now)
    if isinstance(proof, str):
        return None, ()
    row = c.execute('SELECT * FROM team_settings WHERE team_id=? AND version=?', (team, proof.version)).fetchone()
    return row, tuple(proof.lineage_source_ids)


def _data(row):
    def load(key):
        return json.loads(row[key]) if row[key] is not None else None
    return {'timezone': row['timezone'], 'remind_before_minutes': load('remind_before_minutes'),
            'followup_interval_minutes': row['followup_interval_minutes'], 'max_followups': row['max_followups'],
            'leader_report_mode': row['leader_report_mode'], 'leader_report_events': load('leader_report_events'),
            'leader_report_schedule': load('leader_report_schedule'),
            'no_response_report_after_minutes': row['no_response_report_after_minutes'],
            'contact_failed_after_minutes': row['contact_failed_after_minutes'],
            'daily_summary_time': row['daily_summary_time'], 'delivery_windows': load('delivery_windows')}


def render(c, store, team):
    """-> (text, settings_version). settings_version 0 = nothing applied. Pure function of the applied settings."""
    row, lineage = applied_settings(c, store, team)
    lines = ['你現在是本團隊的正式組長。']
    version = 0
    existing = c.execute('SELECT MAX(version) FROM team_settings WHERE team_id=?', (team,)).fetchone()[0]
    if row is None and existing:
        # settings rows exist but none is provable right now (unverified proof, pending transition): never claim "none applied"
        version = existing
        lines.append('團隊已有套用過的偏好，但目前無法在這裡確認並列出內容。')
    elif row is None:
        lines.append('目前還沒有已套用的團隊偏好。')
    elif lineage:
        version = row['version']
        lines.append('目前已有已套用的團隊偏好，但它是在特定頻道的對話中確認的，這裡不列出內容。')
    else:
        version = row['version']
        data = _data(row)
        lines.append(f'目前已套用的團隊偏好（版本 {version}）：')
        for key in LABELS:
            if data.get(key) is None:
                continue
            text = _value(key, data[key])
            if key == 'followup_interval_minutes' and data.get('max_followups') == 0:
                text += '（目前不追問，此間隔不啟用）'
            if key == 'leader_report_schedule' and data.get('leader_report_mode') == 'event':
                text += '（目前僅依事件通知，此排程不啟用）'
            if key in ('leader_report_events', 'no_response_report_after_minutes', 'contact_failed_after_minutes') \
                    and data.get('leader_report_mode') == 'scheduled':
                text += '（彙報方式目前為固定時間彙報）'
            lines.append(f'• {LABELS[key]}：{text}')
    lines.extend(['', INVITE])
    return '\n'.join(lines), version


def verify(store, c, a, fixed, sources):
    """delivery_authority for kind 'leader_handover' -> the transport class ('control': a private, source-free, owner-only DM).
    Raises StorageError (the outbox then stops the delivery) unless every fact still holds."""
    from .authority import require_leader
    team = a['team_id']
    leader, epoch = fixed.get('leader'), fixed.get('epoch')
    if (set(fixed) != {'kind', 'leader', 'epoch', 'settings_version'} or sources or a['purpose'] != PURPOSE
            or a['task_id'] or a['meeting_id'] or a['pending_action_id'] or a['confirmation_event_id']
            or a['destination_kind'] != 'dm' or a['destination_id'] != leader or type(epoch) is not int):
        raise StorageError('INVALID_EVIDENCE')
    team_row = c.execute("SELECT leader_user_id,version FROM teams WHERE id=? AND state='active'", (team,)).fetchone()
    if not team_row or team_row['leader_user_id'] != leader or team_row['version'] != epoch:
        raise StorageError('STALE_JOB')                       # leadership moved on: the invitation is not for this person
    require_leader(c, team, leader)
    r = c.execute('SELECT visibility,private_owner_user_id FROM resources WHERE id=? AND team_id=?', (a['id'], team)).fetchone()
    if not r or r['visibility'] != 'owner_only' or r['private_owner_user_id'] != leader:
        raise StorageError('INVALID_EVIDENCE')
    text, version = render(c, store, team)
    if version != fixed['settings_version'] or text != a['content']:
        raise StorageError('STALE_JOB')                       # preferences changed since queueing: never send stale ones
    return 'control'
