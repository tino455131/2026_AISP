"""Deterministic Chinese presentation; never guesses or changes settings values.

Version 2 text is immutable confirmation evidence. Keep this renderer stable;
future wording changes must introduce another preview format version.
"""
import re

PREVIEW_FORMAT = 2
LABELS = {
    'timezone': '時區', 'remind_before_minutes': '截止前提醒',
    'max_followups': '最多追問次數', 'followup_interval_minutes': '追問間隔',
    'leader_report_mode': '向組長彙報的方式', 'leader_report_events': '通知組長的情況',
    'leader_report_schedule': '固定彙報時間', 'no_response_report_after_minutes': '未回覆通知門檻',
    'contact_failed_after_minutes': '無法私訊通知門檻',
    'daily_summary_time': '每日摘要時間', 'delivery_windows': '可發送訊息時段',
}
QUESTIONS = {
    'timezone': '你們使用哪個時區？例如：台北。',
    'remind_before_minutes': '工作截止前多久提醒負責人？可設定多次，或回答「不提醒」。',
    'max_followups': '如果負責人未回覆，需要追問嗎？若需要，最多追問幾次？',
    'followup_interval_minutes': '每次追問要間隔多久？',
    'leader_report_mode': '要在有狀況時彙報、固定時間彙報，還是兩者都要？',
    'leader_report_events': '哪些情況要通知組長？例如遇到阻礙、逾期；也可回答「不依事件通知」。',
    'leader_report_schedule': '固定彙報要多久一次，或每天／每週幾點？',
    'no_response_report_after_minutes': '負責人多久沒有回覆時，要通知組長？',
    'contact_failed_after_minutes': '持續多久無法私訊負責人時，要通知組長？',
    'daily_summary_time': '有新對話的頻道，每天幾點整理摘要？',
    'delivery_windows': 'Bot 可以在哪幾天、哪些時段發送訊息？請包含每天的摘要時間。',
    'settings': '部分設定無法使用，請重新說明要修改的設定；若要重新開始，可取消這份草稿。',
}
EVENTS = {'blocked': '遇到阻礙', 'overdue': '工作逾期', 'no_response': '負責人未回覆',
          'progress_updated': '進度更新', 'contact_failed': '無法私訊負責人', 'task_completed': '任務完成'}
ISSUES = {'INVALID_FIELD_TYPE': '部分設定的格式無法辨識，請重新說明。',
          'UNSELECTED_EVENT_THRESHOLD': '通知門檻與選取的通知情況不一致，請重新選擇。',
          'SUMMARY_OUTSIDE_DELIVERY_WINDOWS': '每日摘要時間必須在每天允許發送訊息的時段內。',
          'INVALID_SETTINGS': '有設定值或時段無法使用，請重新確認。'}


def clarification_fields(payload):
    """At most two actual questions, pinned in the delivery's authority record."""
    missing = set(payload.get('missing_fields', ()))
    fields = [key for key in QUESTIONS if key in missing]
    return fields[:2]


def _duration(value):
    if type(value) is not int:
        return '需重新提供'
    if value <= 0: return f'{value} 分鐘'
    if value % 1440 == 0: return f'{value // 1440} 天'
    if value % 60 == 0: return f'{value // 60} 小時'
    return f'{value} 分鐘'


def _minute(value, *, end=False):
    # Frozen format-2 syntax, independent of future scheduler/tzdata changes.
    if end and value == '24:00': return 1440
    if not isinstance(value, str) or not re.fullmatch(r'\d{2}:\d{2}', value): raise ValueError('Invalid time')
    hours, minutes = map(int, value.split(':'))
    if not 0 <= hours < 24 or not 0 <= minutes < 60: raise ValueError('Invalid time')
    return hours * 60 + minutes


def _time(value, *, end=False):
    _minute(value, end=end)
    return value


def _days(values):
    if (not isinstance(values,list) or not values or any(type(v) is not int or not 0<=v<=6 for v in values)
            or len(values)!=len(set(values))):raise ValueError('Invalid weekdays')
    days = sorted(values)
    if days == list(range(7)): return '每天'
    if days == list(range(5)): return '週一至週五'
    return '、'.join(('週一', '週二', '週三', '週四', '週五', '週六', '週日')[day] for day in days)


def _schedule(value):
    if not isinstance(value, dict): return '需重新提供'
    def clock(raw):
        try: return _time(raw)
        except ValueError: return literal(raw)
    def literal(raw):
        if raw is None:return '未提供'
        text=str(raw).replace('`','ˋ').replace('\r','\\r').replace('\n','\\n')
        return f'`{text}`'
    def days(raw):
        try:return _days(raw)
        except ValueError:return '保留的星期值：' + (('、'.join(str(v) for v in raw) or '空白') if isinstance(raw,list) else '未提供')
    kind = value.get('kind')
    if kind == 'interval': text = '未提供間隔' if value.get('interval_minutes') is None else '每隔 ' + _duration(value['interval_minutes'])
    elif kind == 'daily': text = '每天 ' + clock(value.get('time'))
    elif kind == 'weekly': text = days(value.get('weekdays')) + ' ' + clock(value.get('time'))
    else: return '需重新提供'
    # Existing DTOs permit unused schedule members. Show them as retained, not
    # silently hidden or active; this changes no validated/stored preference.
    unused = []
    if kind != 'interval' and value.get('interval_minutes') is not None:
        unused.append(f'間隔 {value["interval_minutes"]} 分鐘')
    if kind == 'interval' and value.get('time') is not None:
        unused.append('時間 ' + literal(value['time']))
    if kind != 'weekly' and value.get('weekdays') is not None:
        unused.append(days(value['weekdays']))
    if unused: text += '（保留但未啟用：' + '；'.join(unused) + '）'
    return text


def _value(key, value):
    try:
        if key == 'timezone':
            if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_+./-]{1,200}',value): return '需重新提供'
            return {'Asia/Taipei': '台北時間', 'UTC': 'UTC（世界標準時間）'}.get(value, value)
        if key == 'remind_before_minutes':
            if not isinstance(value, list): return '需重新提供'
            return '、'.join('截止當下' if type(v) is int and v == 0 else _duration(v)
                            for v in sorted(value, reverse=True)) if value else '不提醒'
        if key == 'max_followups':
            return ('不追問' if value == 0 else f'{value} 次') if type(value) is int and value >= 0 else '需重新提供'
        if key in ('followup_interval_minutes', 'no_response_report_after_minutes', 'contact_failed_after_minutes'):
            return _duration(value)
        if key == 'leader_report_mode':
            return {'event': '有指定事件時通知', 'scheduled': '固定時間彙報', 'both': '指定事件通知與固定時間彙報'}.get(value, '需重新選擇')
        if key == 'leader_report_events':
            if not isinstance(value, list): return '需重新選擇'
            return '、'.join(EVENTS.get(v, '需重新選擇') for v in value) if value else '不依事件通知'
        if key == 'leader_report_schedule': return _schedule(value)
        if key == 'daily_summary_time': return _time(value) + '（僅整理當天有新對話的頻道）'
        if key == 'delivery_windows':
            if not isinstance(value, list) or not value: return '需重新提供'
            windows = []
            for window in value:
                days = _days(window['weekdays'])
                start, end = _time(window['start']), _time(window['end'], end=True)
                overnight = '翌日 ' if _minute(start) > _minute(end, end=True) else ''
                windows.append(f'{days} {start}–{overnight}{end}')
            return '；'.join(windows)
    except (ValueError, TypeError, KeyError, AttributeError):
        return '需重新提供'
    return '需重新提供'


def render_settings_preview(row, payload):
    data = payload['data']
    incomplete = row['state'] == 'needs_clarification'
    title = '**設定團隊助理偏好｜待補充**' if incomplete else '**請確認團隊助理設定**'
    lines = [title, '這些偏好會套用到整個團隊，目前尚未生效。', '']
    present = [(key, data[key]) for key in LABELS if key in data and data[key] is not None]
    if present:
        lines.append('**目前已填入**' if incomplete else '**本次設定**')
        for key, value in present:
            text = _value(key, value)
            if key == 'followup_interval_minutes' and data.get('max_followups') == 0:
                text += '（目前不追問，此間隔不啟用）'
            if key == 'leader_report_schedule' and data.get('leader_report_mode') == 'event':
                text += '（目前僅依事件通知，此排程不啟用）'
            if key in ('leader_report_events','no_response_report_after_minutes','contact_failed_after_minutes') and data.get('leader_report_mode') == 'scheduled':
                text += '（彙報方式目前為固定時間彙報）'
            lines.append(f'• {LABELS[key]}：{text}')
    else:
        lines.append('目前還沒有填入設定。')
    issues = payload.get('validation_issues', ())
    if issues:
        lines.extend(['', '**需要修正**'])
        lines.extend('• ' + ISSUES.get(code, '設定需重新確認。') for code in issues)
    if incomplete:
        fields = clarification_fields(payload)
        lines.extend(['', '**先回答這幾題**'])
        lines.extend(f'{number}. {QUESTIONS[key]}' for number, key in enumerate(fields, 1))
        remaining = len(set(payload.get('missing_fields', ())) - set(fields))
        if remaining: lines.append(f'其餘 {remaining} 項會接著詢問，也可以一次提供。')
        lines.extend(['', '請用 Discord 的「回覆」功能回覆這則草稿；我會保留已填內容，再產生新版草稿。',
                      '資訊補齊後，才會提供「確認此版本」按鈕。'])
    else:
        lines.extend(['', '請核對以上內容，再按這則草稿的「確認此版本」。',
                      '如要修改，請用 Discord 的「回覆」功能回覆這則草稿；舊草稿不會自動生效。'])
    lines.extend(['', f'草稿版本：{row["version"]}｜尚未生效'])
    return '\n'.join(lines)
