"""Backend-rendered settings dialogue help (explain / compare / example / clarify).

P50: the MODEL owns all natural-language interpretation. It calls the native ``settings_help`` function with a STRUCTURED
selection (mode + catalog field keys + 1-based draft question numbers); the backend never parses the user's sentence (no
alias/marker/ordinal word lists). The backend still owns the catalog text, validates every key against the canonical
catalog (team_storage.settings_glossary), resolves question numbers only against the backend-verified questions of the
selected preview, and renders the meaning text itself. Help never drafts, applies or rebinds a preview, and it never
narrows what the settings parser may bind.

Outcome contract (reusable by later workflows):
  {'kind': 'settings_help' | 'settings_clarify' | 'settings_overview' | 'settings_current',
   'bound': bool, 'fields': [...], optional 'offer': 'menu' | 'overview' | 'detail'}
``bound`` is set only by the trusted DM hook after it re-verified the exact delivered preview and observed its lineage;
callers never trust runner output. ``offer`` marks a numbered catalog list the backend itself rendered; only the DM ingress
may turn a delivered offer into a follow-up hint (never a write).
"""
from team_storage.settings_glossary import FIELDS, EXAMPLE_LABEL, STATUS_NOTE, SUMMARIES, ORDER
from team_storage.settings_presentation import LABELS, QUESTIONS
from .settings_parser import DURATION_FIELDS  # read-only reuse; help never changes parser binding

MAX_EXPLAINED = 3
MODES = ('fields', 'overview', 'current', 'which')


def selection_schema():
    """Strict parameters of the native ``settings_help`` function (the model's structured choice)."""
    return {'type': 'object',
            'properties': {'mode': {'type': 'string', 'enum': list(MODES)},
                           'fields': {'type': 'array', 'items': {'type': 'string', 'enum': list(ORDER)}},
                           'question_numbers': {'type': 'array', 'items': {'type': 'integer'}}},
            'required': ['mode', 'fields', 'question_numbers'], 'additionalProperties': False}


def catalog_guide():
    """Numbered catalog (backend data) so the model can map a number or a description to a canonical field key."""
    return '；'.join(f'{n}.{key}={LABELS[key]}' for n, key in enumerate(ORDER, 1))


def normalize(selection):
    """Validated selection dict, or None when the model's arguments do not satisfy the strict contract."""
    if not isinstance(selection, dict) or set(selection) != {'mode', 'fields', 'question_numbers'}:
        return None
    mode, fields, numbers = selection['mode'], selection['fields'], selection['question_numbers']
    if mode not in MODES or not isinstance(fields, list) or not isinstance(numbers, list):
        return None
    if any(not isinstance(k, str) or k not in FIELDS for k in fields) or any(type(n) is not int or n < 1 for n in numbers):
        return None
    return {'mode': mode, 'fields': list(dict.fromkeys(fields)), 'question_numbers': list(dict.fromkeys(numbers))}


def resolve(selection, asked):
    """asked: verified clarification fields of the bound preview, or None when unbound.

    Returns (fields, problem). problem is None or one of 'which', 'unbound_reference', 'ordinal_range', 'too_many', or
    'non_field' (then the first item is the original 0-based question position)."""
    fields = list(selection['fields'])
    picked = []  # original question positions, never re-numbered
    for number in selection['question_numbers']:
        if asked is None: return [], 'unbound_reference'
        if number - 1 >= len(asked): return [], 'ordinal_range'
        picked.append(number - 1)
    for index in picked:
        # Backend question categories without a catalog entry (e.g. the 'settings' validation question, or any future
        # category) are clarified, never explained.
        if asked[index] not in FIELDS: return [index], 'non_field'
        if asked[index] not in fields: fields.append(asked[index])
    if not fields: return [], 'which'
    if len(fields) > MAX_EXPLAINED: return [], 'too_many'
    return fields, None


def _entry(key):
    entry = FIELDS[key]
    return '\n'.join([f'**{LABELS[key]}**', entry['meaning'], '差別：' + entry['contrast'], f'{EXAMPLE_LABEL}：{entry["example"]}'])


UNKNOWN_QUESTION = '（這一題無法說明，請直接依草稿內容回覆，或重新說明要修改的設定）'


def _asked_lines(asked):
    return [f'{n}. {QUESTIONS.get(key, UNKNOWN_QUESTION)}' for n, key in enumerate(asked, 1)]


# P40: ``mode=current`` is answered with the stored values ONLY by the formal leader's DM ingress (``ask_dm`` -> settings_query_runtime ->
# the real get_team_setting module). This renderer stays the pure fallback for every context that may not read (channel, non-leader,
# module unavailable): it never reads or guesses a value.
CURRENT_LIMITATION = ('目前無法在這裡查詢團隊已儲存的偏好設定值，所以我不會猜測，也不會用欄位說明代替實際設定。'
                      '想了解各項目的意思，可以請我列出所有設定項目或直接問項目名稱；正式組長與設定版本可以問我組長是誰。')


def _menu_lines():
    return [f'{n}. {LABELS[key]}' for n, key in enumerate(ORDER, 1)]


BY_NAME = '想看某一項的詳細說明和例子，請直接說出項目名稱（例如問「時區是什麼意思」）。'
BY_NUMBER = '想看某一項的詳細說明和例子，可以回編號（例如「第3項」）或項目名稱。'
BACK_TO_LIST = '要重看完整清單可以請我列出全部，或回其他編號、項目名稱再看另一項。'


def overview_text(*, asked=None, numbers=False):
    """numbers: only when a numbered follow-up can really be resolved (unbound DM, no draft)."""
    lines = [f'團隊偏好設定共有 {len(ORDER)} 項（以下是各項的意思，不是貴團隊目前已儲存的值）：']
    lines += [f'{n}. {LABELS[key]}：{SUMMARIES[key]}' for n, key in enumerate(ORDER, 1)]
    tail = ('這只是說明，沒有修改草稿。草稿目前的問題：\n' + '\n'.join(_asked_lines(asked)) if asked
            else '這只是說明，沒有修改草稿。' if asked is not None else '這是一般欄位說明，沒有讀取或修改任何草稿或設定。')
    return '\n\n'.join(['\n'.join(lines), BY_NUMBER if numbers else BY_NAME, STATUS_NOTE, tail])


def render(selection, *, asked=None, offer=None, draft_pending=False, followup=False):
    """selection: the model's structured choice (see ``selection_schema``); an invalid one renders the clarification.
    asked=None means unbound: public field meanings only, no private draft context.
    offer: 'menu'/'overview' only when the DM ingress verified its own delivered numbered list.
    draft_pending: some unselected draft exists, so list numbers are not trusted.
    followup: the caller (DM ingress) can resolve a numbered reply next turn; otherwise
    the text never invites numbers and no offer is emitted (channel, bound draft)."""
    selection = normalize(selection) or {'mode': 'which', 'fields': [], 'question_numbers': []}
    menu = bool(offer) and asked is None
    numbers = followup and asked is None and not draft_pending
    offered = {'offer': 'overview'} if numbers else {}
    if selection['mode'] == 'current':
        return CURRENT_LIMITATION, {'kind': 'settings_current', 'bound': asked is not None, 'fields': []}
    if selection['mode'] == 'overview':
        return overview_text(asked=asked, numbers=numbers), {'kind': 'settings_overview', 'bound': asked is not None,
                                                             'fields': [], **offered}
    fields, problem = resolve(selection, asked)
    if problem is None:
        lines = [_entry(key) for key in fields]
        lines.append(STATUS_NOTE)
        if asked is not None:
            lines.append('這只是說明，沒有修改草稿。草稿目前的問題：\n' + '\n'.join(_asked_lines(asked))
                         + ('\n這兩題都以時長回答；只回時長（例如「2小時」）無法判斷是哪一題，請一併說明項目。'
                            if len(set(asked) & DURATION_FIELDS) > 1 else ''))
        else:
            lines.append('這是一般欄位說明，沒有讀取或修改任何草稿或設定。')
        if menu and numbers:
            # Detail reached from the backend's own delivered list: a fresh explicit offer to go back.
            lines.append(BACK_TO_LIST)
            return '\n\n'.join(lines), {'kind': 'settings_help', 'bound': False, 'fields': fields, 'offer': 'detail'}
        return '\n\n'.join(lines), {'kind': 'settings_help', 'bound': asked is not None, 'fields': fields}
    if problem == 'non_field':
        index = fields[0]
        text = (f'第{index + 1}題不是單一設定項目，而是：{QUESTIONS.get(asked[index], UNKNOWN_QUESTION)}\n'
                '請依這一題重新說明；若想了解某個設定項目，請直接說出項目名稱。草稿目前的問題：\n' + '\n'.join(_asked_lines(asked)))
        return text, {'kind': 'settings_clarify', 'bound': True, 'fields': []}
    if problem == 'unbound_reference':
        text = '目前沒有已選定、可對應題號的設定草稿，所以無法判斷你指哪一題。要接續草稿，請用 Discord 的「回覆」功能回覆該草稿；也可以直接說出設定項目名稱。'
    elif problem == 'too_many':
        text = '一次提到的設定項目較多，請一次指定最多三項，我再逐一說明。'
    elif asked:
        text = ('我不確定你想了解哪一項。草稿目前的問題：\n' + '\n'.join(_asked_lines(asked))
                + '\n可以回「第一題」、「第二題」，或直接說設定項目名稱。')
        if problem == 'ordinal_range':text = '草稿目前沒有這個題號。\n' + text
    else:
        # A numbered menu the backend renders itself; a verified delivered copy may be followed up.
        text = ('我不確定你想了解哪一項設定。可說明的項目：\n' + '\n'.join(_menu_lines()) + '\n'
                + ('可以請我列出全部看每一項的一句說明，或回編號、項目名稱看詳細說明。' if numbers else
                   '請直接說出項目名稱；想看每一項的一句說明，可以請我列出所有設定項目。'))
        return text, {'kind': 'settings_clarify', 'bound': False, 'fields': [], **({'offer': 'menu'} if numbers else {})}
    return text, {'kind': 'settings_clarify', 'bound': asked is not None, 'fields': []}
