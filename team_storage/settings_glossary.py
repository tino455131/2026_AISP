"""Canonical, public meaning of every team settings field (data only).

This catalog explains what a preference *means*. It never validates, defaults,
guesses or applies a value; validation stays in team_settings/SettingsPatch and
the immutable preview wording stays in settings_presentation (LABELS/QUESTIONS).

No wording lists live here. The model maps what the user says to the canonical
field keys through the structured settings_help tool, and the backend only
validates those keys against this catalog (FIELDS, EVENT_FIELDS).
"""
from .settings_presentation import LABELS, QUESTIONS, EVENTS

EXAMPLE_LABEL = '例如（僅為示範，不是預設值）'
STATUS_NOTE = '這是設定說明，不代表已發送通知。'

FIELDS = {
    'timezone': {
        'meaning': '團隊共用的時區。截止時間、提醒、固定彙報、每日摘要與可發送時段，都依這個時區的當地時間計算。',
        'contrast': '只決定時間如何解讀；不會從 Discord 地區或伺服器位置猜測。',
        'example': '台北（Asia/Taipei）'},
    'remind_before_minutes': {
        'meaning': '可設定一個或多個提醒時間，也可以不提醒。符合條件的任務會在截止前私訊主責，一併詢問進度。',
        'contrast': '這是截止前的提醒；「追問」是負責人沒有回覆進度詢問後的再次詢問，兩者分開設定。',
        'example': '截止前 1 天和 1 小時各提醒一次'},
    'max_followups': {
        'meaning': '進度詢問送達後負責人一直沒有回覆時，最多再追問幾次；0 表示不追問。',
        'contrast': '只限制追問次數；每次隔多久由「追問間隔」決定，何時通知組長由「未回覆通知門檻」決定。',
        'example': '最多追問 2 次'},
    'followup_interval_minutes': {
        'meaning': '需要追問時，每次追問之間要間隔多久。',
        'contrast': '與「未回覆通知門檻」分開：間隔是多久再問負責人一次，門檻是多久沒回覆要通知組長。不追問時此間隔不啟用。',
        'example': '每 4 小時追問一次'},
    'leader_report_mode': {
        'meaning': '向組長彙報的方式：有指定情況時才通知、固定時間彙報，或兩者都要。',
        'contrast': '包含事件通知時，需要選「哪些情況要通知組長」；包含固定時間彙報時，需要設定固定彙報時間。',
        'example': '兩者都要'},
    'leader_report_events': {
        'meaning': '哪些情況要通知組長，可複選或都不選：' + '；'.join([
            '遇到阻礙：負責人回報工作卡住',
            '工作逾期：過了截止時間仍未完成',
            '負責人未回覆：詢問已成功送達，但超過門檻仍沒有回覆',
            '進度更新：負責人回報新進度',
            '無法私訊負責人：正式任務的私訊確定無法送達',
            '任務完成：負責人完成任務，或負責人確認的進度回報為已完成']) + '。',
        'contrast': '「負責人未回覆」與「無法私訊負責人」是不同情況：前者訊息已送達但沒有回應，後者是訊息確定送不出去；送達狀態不明時兩者都不算。沒有勾選的情況不會自動啟用（包含「任務完成」；既有設定不會自動加入）。',
        'example': '遇到阻礙、工作逾期'},
    'leader_report_schedule': {
        'meaning': '固定時間彙報的頻率：固定間隔、每天幾點，或每週哪幾天的幾點。',
        'contrast': '只在彙報方式包含固定時間彙報時啟用；與依事件通知無關。',
        'example': '每週一 09:00'},
    'no_response_report_after_minutes': {
        'meaning': '選了「負責人未回覆」時使用：詢問成功送達負責人後，超過這段時間仍沒有回覆，就通知組長。',
        'contrast': '前提是訊息已送達；私訊根本送不出去屬於「無法私訊負責人」。它也不是追問間隔。',
        'example': '4 小時'},
    'contact_failed_after_minutes': {
        'meaning': '選了「無法私訊負責人」時使用：Bot 為正式任務私訊負責人，但確定無法送達（例如對方關閉私訊），而且這個狀況持續超過這段時間，就通知組長。',
        'contrast': '這不是「負責人未回覆」：未回覆是訊息已送達但沒有回應；送達狀態不明也不會被當成未回覆或無法私訊。只用於正式任務，不涉及一般私人提問。',
        'example': '2 小時'},
    'daily_summary_time': {
        'meaning': '每天幾點（團隊時區）整理當天有新對話的頻道摘要。',
        'contrast': '只整理當天有新對話的頻道；這個時間必須落在「可發送訊息時段」內。',
        'example': '18:00'},
    'delivery_windows': {
        'meaning': 'Bot 可以在哪幾天、哪些時段主動發送訊息；時段可以跨午夜。',
        'contrast': '限制一般主動發訊的時間；截止前的任務提醒（含合併的進度詢問）與已驗證的組長事件通知不受這些時段限制，但每日摘要時間需要包含在這些時段內。',
        'example': '週一至週五 09:00–18:00'},
}

# Event keys are a separate namespace from the 11 field keys; every event's
# meaning is covered by the leader_report_events entry above.
EVENT_FIELDS = {'no_response': 'no_response_report_after_minutes', 'contact_failed': 'contact_failed_after_minutes',
                'blocked': 'leader_report_events', 'overdue': 'leader_report_events', 'progress_updated': 'leader_report_events',
                'task_completed': 'leader_report_events'}

# P50: the conversational reference word lists (help markers, ordinals, vague/filler words) were removed. The MODEL maps what
# the user says to the canonical keys below through the structured ``settings_help`` tool; the backend only validates keys.

# Read-only catalog dialogue (overview / numbered menu). Data only; never values or defaults.
# One-line public meaning per field, in catalog order (the order numbers refer to).
SUMMARIES = {
    'timezone': '團隊共用時區，所有時間都依它計算。',
    'remind_before_minutes': '工作截止前要提前多久提醒負責人。',
    'max_followups': '負責人沒回覆進度詢問時，最多再追問幾次。',
    'followup_interval_minutes': '每次追問之間要間隔多久。',
    'leader_report_mode': '向組長彙報的方式：依情況通知、固定時間，或兩者。',
    'leader_report_events': '哪些情況要通知組長（如遇到阻礙、工作逾期）。',
    'leader_report_schedule': '固定時間彙報的頻率與時間。',
    'no_response_report_after_minutes': '詢問已送達但多久沒回覆就通知組長。',
    'contact_failed_after_minutes': '私訊負責人確定送不到持續多久就通知組長。',
    'daily_summary_time': '每天幾點整理當天有新對話的頻道摘要。',
    'delivery_windows': '一般主動訊息的發送時段，任務提醒不受限制。',
}


def _revision():
    import hashlib, json
    data = [(key, LABELS[key], SUMMARIES[key]) for key in FIELDS]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()[:16]


assert set(FIELDS) == set(LABELS) and set(EVENT_FIELDS) == set(EVENTS) and set(FIELDS) <= set(QUESTIONS)
assert list(SUMMARIES) == list(FIELDS)
ORDER = tuple(FIELDS)  # menu/overview numbering (1-based in text)
CATALOG_REVISION = _revision()  # a changed catalog invalidates any earlier numbered offer
