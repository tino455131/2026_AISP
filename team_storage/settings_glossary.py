"""Canonical, public meaning of every team settings field (data only).

This catalog explains what a preference *means*. It never validates, defaults,
guesses or applies a value; validation stays in team_settings/SettingsPatch and
the immutable preview wording stays in settings_presentation (LABELS/QUESTIONS).

Alias rules (applied by meeting_ai.settings_help):
- Only field-specific phrases are aliases. Generic words such as 「負責人」「多久」
  「通知」「追問」「時段」 never imply a field on their own.
- Longest match wins; a shorter alias inside an already matched span is ignored,
  so 「無法私訊負責人」 resolves to contact_failed_after_minutes only.
- Distinct remaining targets are all explained (comparison), never one guessed.
"""
from .settings_presentation import LABELS, QUESTIONS, EVENTS

EXAMPLE_LABEL = '例如（僅為示範，不是預設值）'
STATUS_NOTE = '以上說明的是偏好設定本身；這是偏好，對應的自動提醒或通知功能目前是否已啟用，需要另外確認。'

FIELDS = {
    'timezone': {
        'aliases': ('時區', 'timezone', '時間區域'),
        'meaning': '團隊共用的時區。截止時間、提醒、固定彙報、每日摘要與可發送時段，都依這個時區的當地時間計算。',
        'contrast': '只決定時間如何解讀；不會從 Discord 地區或伺服器位置猜測。',
        'example': '台北（Asia/Taipei）'},
    'remind_before_minutes': {
        'aliases': ('截止前提醒', '截止前多久提醒', '截止提醒', '到期前提醒', 'remind_before_minutes'),
        'meaning': '工作截止前要提前多久提醒負責人；可設定多個時間點，也可以選擇不提醒。',
        'contrast': '這是截止前的提醒；「追問」是負責人沒有回覆進度詢問後的再次詢問，兩者分開設定。',
        'example': '截止前 1 天和 1 小時各提醒一次'},
    'max_followups': {
        'aliases': ('最多追問次數', '追問次數', '追問幾次', '最多追問', 'max_followups'),
        'meaning': '進度詢問送達後負責人一直沒有回覆時，最多再追問幾次；0 表示不追問。',
        'contrast': '只限制追問次數；每次隔多久由「追問間隔」決定，何時通知組長由「未回覆通知門檻」決定。',
        'example': '最多追問 2 次'},
    'followup_interval_minutes': {
        'aliases': ('追問間隔', '間隔多久追問', '每次追問要間隔', 'followup_interval_minutes'),
        'meaning': '需要追問時，每次追問之間要間隔多久。',
        'contrast': '與「未回覆通知門檻」分開：間隔是多久再問負責人一次，門檻是多久沒回覆要通知組長。不追問時此間隔不啟用。',
        'example': '每 4 小時追問一次'},
    'leader_report_mode': {
        'aliases': ('向組長彙報的方式', '彙報的方式', '彙報方式', '有狀況時彙報', '固定時間彙報', 'leader_report_mode'),
        'meaning': '向組長彙報的方式：有指定情況時才通知、固定時間彙報，或兩者都要。',
        'contrast': '包含事件通知時，需要選「哪些情況要通知組長」；包含固定時間彙報時，需要設定固定彙報時間。',
        'example': '兩者都要'},
    'leader_report_events': {
        'aliases': ('通知組長的情況', '哪些情況要通知組長', '通知情況', '通知事件', '彙報事件', '不依事件通知',
                    '遇到阻礙', '工作逾期', '逾期', '進度更新', 'leader_report_events',
                    'blocked', 'overdue', 'progress_updated'),
        'meaning': '哪些情況要通知組長，可複選或都不選：' + '；'.join([
            '遇到阻礙：負責人回報工作卡住',
            '工作逾期：過了截止時間仍未完成',
            '負責人未回覆：詢問已成功送達，但超過門檻仍沒有回覆',
            '進度更新：負責人回報新進度',
            '無法私訊負責人：正式任務的私訊確定無法送達']) + '。',
        'contrast': '「負責人未回覆」與「無法私訊負責人」是不同情況：前者訊息已送達但沒有回應，後者是訊息確定送不出去；送達狀態不明時兩者都不算。沒有勾選的情況不會自動啟用。',
        'example': '遇到阻礙、工作逾期'},
    'leader_report_schedule': {
        'aliases': ('固定彙報時間', '固定彙報', '定期彙報', '彙報排程', '彙報時間', 'leader_report_schedule'),
        'meaning': '固定時間彙報的頻率：固定間隔、每天幾點，或每週哪幾天的幾點。',
        'contrast': '只在彙報方式包含固定時間彙報時啟用；與依事件通知無關。',
        'example': '每週一 09:00'},
    'no_response_report_after_minutes': {
        'aliases': ('未回覆通知門檻', '負責人未回覆', '未回覆', '沒有回覆', '沒回覆', 'no_response_report_after_minutes', 'no_response'),
        'meaning': '選了「負責人未回覆」時使用：詢問成功送達負責人後，超過這段時間仍沒有回覆，就通知組長。',
        'contrast': '前提是訊息已送達；私訊根本送不出去屬於「無法私訊負責人」。它也不是追問間隔。',
        'example': '4 小時'},
    'contact_failed_after_minutes': {
        'aliases': ('無法私訊通知門檻', '無法私訊負責人', '無法私訊', '私訊失敗', '無法聯繫', '聯繫失敗',
                    'contact_failed_after_minutes', 'contact_failed'),
        'meaning': '選了「無法私訊負責人」時使用：Bot 為正式任務私訊負責人，但確定無法送達（例如對方關閉私訊），而且這個狀況持續超過這段時間，就通知組長。',
        'contrast': '這不是「負責人未回覆」：未回覆是訊息已送達但沒有回應；送達狀態不明也不會被當成未回覆或無法私訊。只用於正式任務，不涉及一般私人提問。',
        'example': '2 小時'},
    'daily_summary_time': {
        'aliases': ('每日摘要時間', '每日摘要', '每天摘要', '摘要時間', '整理摘要', 'daily_summary_time'),
        'meaning': '每天幾點（團隊時區）整理當天有新對話的頻道摘要。',
        'contrast': '只整理當天有新對話的頻道；這個時間必須落在「可發送訊息時段」內。',
        'example': '18:00'},
    'delivery_windows': {
        'aliases': ('可發送訊息時段', '發送訊息時段', '可發訊息時段', '發送時段', '可以發送訊息', 'delivery_windows'),
        'meaning': 'Bot 可以在哪幾天、哪些時段主動發送訊息；時段可以跨午夜。',
        'contrast': '限制主動發訊的時間；每日摘要時間需要包含在這些時段內。',
        'example': '週一至週五 09:00–18:00'},
}

# Event keys are a separate namespace from the 11 field keys; every event's
# meaning is covered by the leader_report_events entry above.
EVENT_FIELDS = {'no_response': 'no_response_report_after_minutes', 'contact_failed': 'contact_failed_after_minutes',
                'blocked': 'leader_report_events', 'overdue': 'leader_report_events', 'progress_updated': 'leader_report_events'}

# Conversational reference forms (data, not per-sentence rules).
HELP_MARKERS = ('是什麼意思', '什麼意思', '是指什麼', '指什麼', '是什麼', '意思', '差在哪裡', '差在哪', '差別', '有什麼不同',
                '哪裡不同', '不一樣', '舉個例子', '舉例', '例子', '範例', '怎麼填', '怎麼回答', '要填什麼', '怎麼設定',
                '解釋', '說明', '看不懂', '不太懂', '不懂')
ORDINALS = {'第一題': 0, '第1題': 0, '第一個問題': 0, '問題一': 0, '題目一': 0,
            '第二題': 1, '第2題': 1, '第二個問題': 1, '問題二': 1, '題目二': 1}
VAGUE = ('上面那題', '這個問題', '那個問題', '這個設定', '這一題', '這題', '那題', '這項', '這個')
FILLER = frozenset('呢吧啊喔哦嗎嘛耶欸的是指個請問想我你妳那就所以還有跟和與及或')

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
    'delivery_windows': 'Bot 可以主動發訊息的日子與時段。',
}
ALL_WORDS = ('全部的', '全部', '所有的', '所有', '全都', '每一項', '每一個', '每項')
# Words that name the settings catalog itself (not one field). Bare 「設定」 is deliberately absent.
CATEGORY_WORDS = ('偏好設定項目', '團隊設定項目', '設定項目', '設定選項', '設定欄位', '偏好設定',
                  '團隊設定', '偏好項目', '所有設定', '全部設定')
# Bare 「設定」 names the catalog only next to an ALL/CURRENT word (「所有的設定」「目前設定」).
GENERIC_WORDS = ('設定',)
# Asking for the team's saved value, not a meaning. Never answered from this catalog.
CURRENT_WORDS = ('目前已儲存', '目前的', '目前', '現在的', '現在', '現行', '已儲存', '已保存', '儲存的',
                 '我們的', '我的', '設了什麼', '設成什麼', '設為什麼', '設定成什麼')
VALUE_WORDS = ('設定的值', '設定值', '設定內容')  # saved value of the catalog: current + category
# Edit/command verbs: a message containing one is never a read-only catalog form.
EDIT_WORDS = ('幫我設定', '要設定', '我要設', '設定成', '設定為', '改成', '改為', '改到', '設成', '設為',
              '修改', '更改', '調整', '變更', '重設', '取消', '套用', '確認', '刪除', '新增')


def _revision():
    import hashlib, json
    data = [(key, LABELS[key], SUMMARIES[key]) for key in FIELDS]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()[:16]


def aliases():
    """(alias, field) pairs, including canonical labels and field keys."""
    pairs = []
    for key, entry in FIELDS.items():
        for alias in (LABELS[key], key, *entry['aliases']):
            pairs.append((alias.lower(), key))
    for event, label in EVENTS.items():
        pairs.append((label.lower(), EVENT_FIELDS[event]))
    seen = {}
    for alias, key in pairs:
        if seen.get(alias, key) != key:
            raise ValueError('Ambiguous settings alias: ' + alias)
        seen[alias] = key
    return sorted(seen.items(), key=lambda item: -len(item[0]))


assert set(FIELDS) == set(LABELS) and set(EVENT_FIELDS) == set(EVENTS) and set(FIELDS) <= set(QUESTIONS)
assert list(SUMMARIES) == list(FIELDS)
ORDER = tuple(FIELDS)  # menu/overview numbering (1-based in text)
CATALOG_REVISION = _revision()  # a changed catalog invalidates any earlier numbered offer
