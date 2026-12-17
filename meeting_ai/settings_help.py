"""Backend-rendered settings dialogue help (explain / compare / example / clarify).

The model may only choose to call the native ``settings_help`` function (no classification call exists); it never
writes the meaning text and never chooses the field. Field references are
resolved from the canonical catalog (team_storage.settings_glossary) plus the
backend-verified questions of the selected preview. Help never drafts, applies
or rebinds a preview, and it never narrows what the settings parser may bind.

Outcome contract (reusable by later workflows):
  {'kind': 'settings_help' | 'settings_clarify' | 'settings_overview' | 'settings_current',
   'bound': bool, 'fields': [...], optional 'offer': 'menu' | 'overview'}
``bound`` is set only by the trusted DM hook after it re-verified the exact
delivered preview and observed its lineage; callers never trust runner output.
``offer`` marks a numbered catalog list the backend itself rendered; only the DM
ingress may turn a delivered offer into a follow-up hint (never a write).
"""
from dataclasses import dataclass
import re

from team_storage.settings_glossary import (FIELDS, EXAMPLE_LABEL, STATUS_NOTE, HELP_MARKERS, ORDINALS, VAGUE, FILLER, aliases,
                                            SUMMARIES, ALL_WORDS, CATEGORY_WORDS, CURRENT_WORDS, ORDER,
                                            GENERIC_WORDS, VALUE_WORDS, EDIT_WORDS)
from team_storage.settings_presentation import LABELS, QUESTIONS
from .settings_parser import DURATION_FIELDS  # read-only reuse; help never changes parser binding

ALIASES = aliases()
CANONICAL = {key: LABELS[key].lower() for key in FIELDS}  # backend question labels; keys are also canonical
_PUNCT = re.compile(r'[\s\W_]+', re.UNICODE)
MAX_EXPLAINED = 3


@dataclass(frozen=True)
class Reference:
    targets: tuple = ()
    ordinals: tuple = ()
    vague: bool = False
    marker: bool = False
    pure: bool = False  # nothing but references, help markers, particles and punctuation
    canonical: bool = True  # every field reference used a canonical label/key (not a value-like alias)
    items: tuple = ()  # 1-based catalog list numbers (「第3項」「第十一項」, or a bare 「3」)
    all: bool = False  # 「全部」「所有」
    category: bool = False  # names the settings catalog itself (「偏好設定」「設定項目」)
    current: bool = False  # asks about saved values (「目前」「我們的」「設定值」)
    edit: bool = False  # an edit/command verb is present: never a read-only catalog form

    @property
    def catalog_word(self):
        return bool(self.items or self.all or self.category or self.current)

    @property
    def help_form(self):
        """A complete help question in a catalog-known form, e.g. 「無法私訊負責人是指什麼意思」."""
        return self.pure and self.marker

    @property
    def bare_reference(self):
        """Unambiguous backend reference answering the backend's own which-question:
        only question numbers or canonical field labels/keys. Value-like aliases such
        as mode/event labels (「有狀況時彙報」「遇到阻礙」) are legitimate answers and
        must reach the router/parser instead."""
        return (self.pure and not self.marker and not self.vague and self.canonical
                and bool(self.targets or self.ordinals) and not self.catalog_word)

    @property
    def current_query(self):
        """Asks for this team's saved value of a field/the catalog: never a meaning or overview."""
        return self.current and not self.edit and bool(self.targets or self.category)

    @property
    def current_form(self):
        return self.pure and self.current_query

    @property
    def overview_form(self):
        """Explicit standalone request for the whole catalog, e.g. 「所有設定項目」「偏好設定呢」."""
        return (self.pure and self.category and not self.current and not self.vague
                and not (self.targets or self.ordinals or self.items))

    @property
    def menu_reply(self):
        """A pure reply that can only be read against a numbered list the backend just offered:
        「全部」, list numbers, or canonical field names. Value-like aliases never qualify."""
        return (self.pure and self.canonical and not self.vague and not self.current and not self.ordinals
                and bool(self.all or self.items or self.targets))


_CN = {'一': 1, '二': 2, '兩': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}
_ITEM = re.compile(r'第\s*([0-9]{1,2}|[一二兩三四五六七八九十]{1,3})\s*(?:項|個|條)?')
_BARE_NUMBER = re.compile(r'^\s*([0-9]{1,2})\s*[.。]?\s*$')


def _number(text):
    if text.isdigit(): return int(text)
    if text == '十': return 10
    if len(text) == 1: return _CN.get(text)
    if len(text) == 2 and text[0] == '十': return 10 + _CN.get(text[1], 99)
    if len(text) == 2 and text[1] == '十': return _CN.get(text[0], 99) * 10
    if len(text) == 3 and text[1] == '十': return _CN.get(text[0], 99) * 10 + _CN.get(text[2], 99)
    return None


def parse(question):
    text = str(question or '').strip().lower()
    taken = [False] * len(text)
    found = []  # (position, kind, value, matched token)

    def claim(token, kind, value):
        start = 0
        while True:
            index = text.find(token, start)
            if index < 0: return
            end = index + len(token)
            if not any(taken[index:end]):
                for i in range(index, end): taken[i] = True
                found.append((index, kind, value, token))
            start = index + 1

    # Longest tokens first across all kinds, so specificity is global.
    tokens = ([(a, 'field', k) for a, k in ALIASES] + [(o.lower(), 'ordinal', i) for o, i in ORDINALS.items()]
              + [(v, 'vague', None) for v in VAGUE] + [(m, 'marker', None) for m in HELP_MARKERS]
              + [(w, 'category', None) for w in CATEGORY_WORDS] + [(w, 'current', None) for w in CURRENT_WORDS]
              + [(w, 'all', None) for w in ALL_WORDS] + [(w, 'generic', None) for w in GENERIC_WORDS]
              + [(w, 'value', None) for w in VALUE_WORDS] + [(w, 'edit', None) for w in EDIT_WORDS])
    for token, kind, value in sorted(tokens, key=lambda item: -len(item[0])):
        claim(token, kind, value)
    # Catalog list numbers: only spans not already claimed (「第一題」 stays a draft ordinal).
    numbered = [(m.start(), m.end(), m.group(1)) for m in _ITEM.finditer(text)]
    if not numbered and (bare := _BARE_NUMBER.match(text)):
        numbered = [(bare.start(1), bare.end(1), bare.group(1))]
    for start, end, number in numbered:
        if not any(taken[start:end]) and _number(number) is not None:
            for i in range(start, end): taken[i] = True
            found.append((start, 'item', _number(number), text[start:end]))
    residue = ''.join(ch for ch, used in zip(text, taken) if not used)
    residue = ''.join(ch for ch in _PUNCT.sub('', residue) if ch not in FILLER)
    found.sort()
    targets = tuple(dict.fromkeys(v for _, kind, v, _ in found if kind == 'field'))
    ordinals = tuple(dict.fromkeys(v for _, kind, v, _ in found if kind == 'ordinal'))
    canonical = all(token in (CANONICAL[v], v) for _, kind, v, token in found if kind == 'field')
    kinds = {f[1] for f in found}
    current = bool(kinds & {'current', 'value'})
    category = bool('category' in kinds or 'value' in kinds or ('generic' in kinds and (current or 'all' in kinds)))
    edit = 'edit' in kinds
    return Reference(targets, ordinals, 'vague' in kinds, 'marker' in kinds, bool(found) and not residue and not edit, canonical,
                     tuple(dict.fromkeys(v for _, kind, v, _ in found if kind == 'item')),
                     'all' in kinds, category, current, edit)


def resolve(reference, asked, *, menu=False):
    """asked: verified clarification fields of the bound preview, or None when unbound.
    menu: a verified, delivered numbered catalog list is the immediate context (DM only).

    Returns (fields, problem). problem is None or one of 'which', 'unbound_reference', 'ordinal_range',
    'too_many', 'no_menu', 'item_range', or 'non_field' (then the first item is the original
    0-based question position).
    """
    fields = list(reference.targets)
    if reference.items:
        # List numbers refer only to the backend's own numbered catalog list, never a draft question.
        if not menu: return [], 'no_menu'
        if any(not 1 <= n <= len(ORDER) for n in reference.items): return [], 'item_range'
        fields += [ORDER[n - 1] for n in reference.items if ORDER[n - 1] not in fields]
    picked = []  # original question positions, never re-numbered
    for index in reference.ordinals:
        if asked is None: return [], 'unbound_reference'
        if index >= len(asked): return [], 'ordinal_range'
        picked.append(index)
    # 「這題」/「什麼意思」 point at the bound question only when it is unique and the
    # message has no unknown term; an unknown term is never mapped to a question.
    if not fields and not picked and reference.pure and (reference.vague or reference.marker):
        if asked is None: return [], 'unbound_reference'
        if len(asked) == 1: picked = [0]
    for index in picked:
        # Backend question categories without a catalog entry (e.g. the 'settings'
        # validation question, or any future category) are clarified, never explained.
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


CURRENT_LIMITATION = ('目前無法在這裡查詢團隊已儲存的偏好設定值，所以我不會猜測，也不會用欄位說明代替實際設定。'
                      '想了解各項目的意思，可以傳「所有設定項目」或直接問項目名稱；正式組長與設定版本可以問「組長是誰」。')
NO_MENU = '目前沒有可對應編號的設定清單，無法判斷你指哪一項。可以傳「所有設定項目」查看編號清單，或直接說出項目名稱。'
DRAFT_NUMBER = ('你目前另有尚未完成的設定草稿，編號可能被誤認為草稿題目，所以這裡不依編號判斷。'
                '請直接說出設定項目名稱；要接續草稿請傳「回到設定」。沒有修改任何設定。')


def _menu_lines():
    return [f'{n}. {LABELS[key]}' for n, key in enumerate(ORDER, 1)]


BY_NAME = '想看某一項的詳細說明和例子，請直接說出項目名稱（例如「時區是什麼意思」）。'
BY_NUMBER = '想看某一項的詳細說明和例子，可以回編號（例如「第3項」）或項目名稱。'
BACK_TO_LIST = '要重看完整清單可以回「全部」，或回其他編號、項目名稱再看另一項。'


def overview_text(*, asked=None, numbers=False):
    """numbers: only when a numbered follow-up can really be resolved (unbound DM, no draft)."""
    lines = [f'團隊偏好設定共有 {len(ORDER)} 項（以下是各項的意思，不是貴團隊目前已儲存的值）：']
    lines += [f'{n}. {LABELS[key]}：{SUMMARIES[key]}' for n, key in enumerate(ORDER, 1)]
    tail = ('這只是說明，沒有修改草稿。草稿目前的問題：\n' + '\n'.join(_asked_lines(asked)) if asked
            else '這只是說明，沒有修改草稿。' if asked is not None else '這是一般欄位說明，沒有讀取或修改任何草稿或設定。')
    return '\n\n'.join(['\n'.join(lines), BY_NUMBER if numbers else BY_NAME, STATUS_NOTE, tail])


def render(question, *, asked=None, offer=None, draft_pending=False, followup=False):
    """asked=None means unbound: public field meanings only, no private draft context.
    offer: 'menu'/'overview' only when the DM ingress verified its own delivered numbered list.
    draft_pending: some unselected draft exists, so list numbers are not trusted.
    followup: the caller (DM ingress) can resolve a numbered reply next turn; otherwise
    the text never invites numbers and no offer is emitted (channel, bound draft)."""
    reference = parse(question)
    menu = bool(offer) and asked is None
    numbers = followup and asked is None and not draft_pending
    offered = {'offer': 'overview'} if numbers else {}
    if reference.current_query:
        return CURRENT_LIMITATION, {'kind': 'settings_current', 'bound': asked is not None, 'fields': []}
    if reference.overview_form or (menu and reference.menu_reply and reference.all
                                   and not reference.items and not reference.targets):
        return overview_text(asked=asked, numbers=numbers), {'kind': 'settings_overview', 'bound': asked is not None,
                                                             'fields': [], **offered}
    if reference.items and menu and draft_pending:
        return DRAFT_NUMBER, {'kind': 'settings_clarify', 'bound': False, 'fields': []}
    fields, problem = resolve(reference, asked, menu=menu)
    if problem is None:
        lines = [_entry(key) for key in fields]
        lines.append(STATUS_NOTE)
        if asked is not None:
            lines.append('這只是說明，沒有修改草稿。草稿目前的問題：\n' + '\n'.join(_asked_lines(asked))
                         + ('\n這兩題都以時長回答；只回時長（例如「2小時」）無法判斷是哪一題，請一併說明項目。'
                            if len(set(asked) & DURATION_FIELDS) > 1 else ''))
        else:
            lines.append('這是一般欄位說明，沒有讀取或修改任何草稿。')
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
        text = '目前沒有已選定、可對應題號的設定草稿，所以無法判斷你指哪一題。要接續草稿，請用 Discord 的「回覆」功能回覆該草稿，或傳「回到設定」；也可以直接說出設定項目名稱。'
    elif problem == 'too_many':
        text = '一次提到的設定項目較多，請一次指定最多三項，我再逐一說明。'
    elif asked:
        text = ('我不確定你想了解哪一項。草稿目前的問題：\n' + '\n'.join(_asked_lines(asked))
                + '\n可以回「第一題」、「第二題」，或直接說設定項目名稱。')
        if problem == 'ordinal_range':text = '草稿目前沒有這個題號。\n' + text
    elif problem == 'no_menu':
        text = NO_MENU
    else:
        # A numbered menu the backend renders itself; a verified delivered copy may be followed up.
        text = ('我不確定你想了解哪一項設定。可說明的項目：\n' + '\n'.join(_menu_lines()) + '\n'
                + ('可以回「全部」看每一項的一句說明，或回編號、項目名稱看詳細說明。' if numbers else
                   '請直接說出項目名稱；想看每一項的一句說明，可以傳「所有設定項目」。'))
        if problem == 'item_range': text = '清單沒有這個編號。\n' + text
        return text, {'kind': 'settings_clarify', 'bound': False, 'fields': [], **({'offer': 'menu'} if numbers else {})}
    return text, {'kind': 'settings_clarify', 'bound': asked is not None, 'fields': []}
