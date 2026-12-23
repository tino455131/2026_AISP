"""P47: the plain task list as the BACKEND writes it (concise Traditional Chinese, Discord-safe, no markdown table).

The input is the page the TOOL10 service itself verified (title/status/due/overdue plus owner and channel ids read in the SAME
snapshot), never model text: ordinal = position in the page, titles escaped by ``_inert`` (no mention form survives), owner as
``<@id>`` (the senders disable pings), ``<#channel>`` only for a cross-channel lookup, due time in the team's confirmed zone,
status and overdue as separate facts. No ref, cursor, task id or hidden-row hint ever appears; a page with a next cursor is
never called complete.
"""
from team_storage import task_ops as ops
from team_storage.time_display import clock_for
from .task_services import STATUS_TEXT, _inert

MAX_CHARS = 1900                  # one Discord message; titles are shortened (never rows dropped) until the page fits
TITLE_WIDTHS = (40, 24, 12)


def _clock(store, scope):
    """-> (format(instant), notice): P51 shared display formatter. '2026/12/19 17:00' in the confirmed team zone (notice ''),
    else '... UTC' with a header notice saying the zone is unconfirmed. Display only; the raw instants stay untouched."""
    clock = clock_for(store, scope)
    return clock.format, clock.notice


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
    fmt, notice = _clock(store, scope)
    rows = list(listing['rows'])
    query = listing.get('query') or ops.ListQuery(listing.get('list_scope') or 'my_tasks',
                                                  (listing['status'],) if listing.get('status') else None)
    team = query.list_scope == 'team_tasks'
    head = [f'【{"團隊任務" if team else "我的任務"}｜{"所有可見頻道" if listing["cross"] else "本頻道"}】']
    if query.statuses:                       # always disclosed: the DEFAULT leaves out completed/cancelled history
        names = '、'.join(STATUS_TEXT.get(s, str(s)) for s in ops.STATUSES if s in query.statuses)
        head.append('狀態：' + names + ('（未含已完成與已取消）' if set(query.statuses) <= set(ops.OPEN) else ''))
    if query.owner:                          # named only when a shown (verified) row is theirs; never on an empty/unverified page
        head.append(f'負責人：<@{query.owner}>' if any(str(r.get('owner') or '') == query.owner for r in rows) else '負責人：已依指定負責人篩選')
    if query.overdue is not None:
        head.append('逾期條件：' + ('僅已逾期' if query.overdue else '僅尚未逾期') + '（以 ' + fmt(query.snapshot) + ' 為準）')
    for label, value in (('截止不早於：', query.due_after), ('截止早於：', query.due_before)):
        if value:
            try:
                head.append(label + fmt(value))
            except Exception:
                pass
    if query.sort == 'due_desc':
        head.append('排序：截止時間由晚到早')
    if not rows:
        foot = '目前沒有符合條件的任務。' if listing['first'] else '沒有更多符合條件的任務。'
        return '\n'.join([*head, foot])
    foot = ('這只是其中一頁，還有更多符合條件的任務；傳「下一頁」可繼續。' if listing['more']
            else '以上是此範圍內符合條件的全部任務。' if listing['first'] else '這是最後一頁。')
    text = ''
    for multi, width in [(True, w) for w in TITLE_WIDTHS] + [(False, w) for w in TITLE_WIDTHS]:
        body = [_line(n, row, width, listing['cross'], fmt, multi) for n, row in enumerate(rows, 1)]
        text = '\n'.join([*head, *([notice] if notice else []), *body, foot])
        if len(text) <= MAX_CHARS:
            break
    return text
