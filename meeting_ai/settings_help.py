"""Backend-rendered settings dialogue help (explain / compare / example / clarify).

The model may only classify a message's dialogue act (AskRoute.dialogue_act); it never
writes the meaning text and never chooses the field. Field references are
resolved from the canonical catalog (team_storage.settings_glossary) plus the
backend-verified questions of the selected preview. Help never drafts, applies
or rebinds a preview, and it never narrows what the settings parser may bind.

Outcome contract (reusable by later workflows):
  {'kind': 'settings_help' | 'settings_clarify', 'bound': bool, 'fields': [...]}
``bound`` is set only by the trusted DM hook after it re-verified the exact
delivered preview and observed its lineage; callers never trust runner output.
"""
from dataclasses import dataclass
import re

from team_storage.settings_glossary import (FIELDS, EXAMPLE_LABEL, STATUS_NOTE, HELP_MARKERS, ORDINALS, VAGUE, FILLER, aliases)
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
                and bool(self.targets or self.ordinals))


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
              + [(v, 'vague', None) for v in VAGUE] + [(m, 'marker', None) for m in HELP_MARKERS])
    for token, kind, value in sorted(tokens, key=lambda item: -len(item[0])):
        claim(token, kind, value)
    residue = ''.join(ch for ch, used in zip(text, taken) if not used)
    residue = ''.join(ch for ch in _PUNCT.sub('', residue) if ch not in FILLER)
    found.sort()
    targets = tuple(dict.fromkeys(v for _, kind, v, _ in found if kind == 'field'))
    ordinals = tuple(dict.fromkeys(v for _, kind, v, _ in found if kind == 'ordinal'))
    canonical = all(token in (CANONICAL[v], v) for _, kind, v, token in found if kind == 'field')
    return Reference(targets, ordinals, any(f[1] == 'vague' for f in found), any(f[1] == 'marker' for f in found),
                     bool(found) and not residue, canonical)


def resolve(reference, asked):
    """asked: verified clarification fields of the bound preview, or None when unbound.

    Returns (fields, problem). problem is None or one of 'which', 'unbound_reference', 'ordinal_range',
    'too_many', or 'non_field' (then the first item is the original 0-based question position).
    """
    fields = list(reference.targets)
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


def render(question, *, asked=None):
    """asked=None means unbound: public field meanings only, no private draft context."""
    reference = parse(question)
    fields, problem = resolve(reference, asked)
    if problem is None:
        lines = [_entry(key) for key in fields]
        lines.append(STATUS_NOTE)
        if asked is not None:
            lines.append('這只是說明，沒有修改草稿。草稿目前的問題：\n' + '\n'.join(_asked_lines(asked))
                         + ('\n這兩題都以時長回答；只回時長（例如「2小時」）無法判斷是哪一題，請一併說明項目。'
                            if len(set(asked) & DURATION_FIELDS) > 1 else ''))
        else:
            lines.append('這是一般欄位說明，沒有讀取或修改任何草稿。')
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
    else:
        text = '我不確定你想了解哪一項設定。可說明的項目有：' + '、'.join(LABELS.values()) + '。請直接說出項目名稱。'
    return text, {'kind': 'settings_clarify', 'bound': asked is not None, 'fields': []}
