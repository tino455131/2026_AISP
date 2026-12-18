"""P47: the plain task list as the BACKEND writes it (concise Traditional Chinese, Discord-safe, no markdown table).

The input is the page the TOOL10 service itself verified (title/status/due/overdue plus owner and channel ids read in the SAME
snapshot), never model text: ordinal = position in the page, titles escaped by ``_inert`` (no mention form survives), owner as
``<@id>`` (the senders disable pings), ``<#channel>`` only for a cross-channel lookup, due time in the team's confirmed zone,
status and overdue as separate facts. No ref, cursor, task id or hidden-row hint ever appears; a page with a next cursor is
never called complete.
"""
from datetime import timezone
from zoneinfo import ZoneInfo

from team_storage import task_ops as ops
from team_storage.task_resolution import SettingsProof, event_instant, parse_instant, read_settings_proof
from .task_services import STATUS_TEXT, _inert

MAX_CHARS = 1900                  # one Discord message; titles are shortened (never rows dropped) until the page fits
TITLE_WIDTHS = (40, 24, 12)


def _clock(store, scope):
    """-> (format(instant), zone label): the team's confirmed zone, else UTC (said so)."""
    try:
        with store.connection() as c:
            proof = read_settings_proof(c, store, scope.team_id, event_instant(scope.event_key), now=parse_instant(store.now()))
        if not isinstance(proof, SettingsProof):
            raise ValueError('zone')
        zone, label = ZoneInfo(proof.timezone), proof.timezone
    except Exception:
        zone, label = timezone.utc, 'UTC（團隊尚未確認時區）'

    def fmt(instant):
        try:
            return parse_instant(instant).astimezone(zone).strftime('%Y-%m-%d %H:%M')
        except Exception:
            return '（未設定）'
    return fmt, label


def _cut(text, width):
    text = ' '.join(str(text or '').split())
    return text if len(text) <= width else text[:width - 1] + '…'


def _line(n, row, width, cross, fmt, multi):
    owner = str(row.get('owner') or '')
    who = '負責 ' + (f'<@{owner}>' if owner.isdecimal() else '（未指定）')
    channels = [c for c in dict.fromkeys(row.get('channels') or ()) if str(c).isdecimal()]
    if cross and channels:
        who += '・' + ' '.join(f'<#{c}>' for c in channels)
    state = '狀態：' + STATUS_TEXT.get(row['status'], str(row['status'])) + ('・已逾期' if row.get('overdue') else '')
    head = f'{n}. 「{_inert(_cut(row["title"], width))}」'
    if multi:                                    # mobile friendly: one fact group per line
        return '\n'.join([head, '　' + who, '　截止 ' + fmt(row['due_at']), '　' + state])
    return head + '・'.join([' ' + who, '截止 ' + fmt(row['due_at']), state])


def render_list(store, scope, listing):
    """-> the reply text of ONE verified list page (``listing`` comes from ``TaskBinder.note``)."""
    fmt, zone = _clock(store, scope)
    rows = list(listing['rows'])
    team = listing['list_scope'] == 'team_tasks'
    head = [f'【{"團隊任務" if team else "我的任務"}｜{"所有可見頻道" if listing["cross"] else "本頻道"}】']
    if listing.get('status'):
        head.append('狀態篩選：' + STATUS_TEXT.get(listing['status'], str(listing['status'])))
    if listing.get('due_before'):
        try:
            head.append('截止早於：' + fmt(ops.rfc3339(listing['due_before'])))
        except Exception:
            pass
    if not rows:
        foot = '目前沒有符合條件的任務。' if listing['first'] else '沒有更多符合條件的任務。'
        return '\n'.join([*head, foot])
    foot = ('這只是其中一頁，還有更多符合條件的任務；傳「下一頁」可繼續。' if listing['more']
            else '以上是此範圍內符合條件的全部任務。' if listing['first'] else '這是最後一頁。')
    text = ''
    for multi, width in [(True, w) for w in TITLE_WIDTHS] + [(False, w) for w in TITLE_WIDTHS]:
        body = [_line(n, row, width, listing['cross'], fmt, multi) for n, row in enumerate(rows, 1)]
        text = '\n'.join([*head, f'時間以 {zone} 顯示', *body, foot])
        if len(text) <= MAX_CHARS:
            break
    return text
