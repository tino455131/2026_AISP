"""Deterministic, auditable original-intent checks for natural-language task directives (P38-B).

A model candidate (``Candidate``) is NEVER authority. A leader message may become an explicit
assignment only when the FULL original text (after the one trusted leading bot mention) is a
single imperative clause matching one of the reviewed relation patterns below, AND the model's
title/owner/deadline/new-task values agree with the spans that pattern bound. Every span is
an offset into the untouched original text; nothing is rewritten into the v1 DSL.

Questions, hedges, conditionals, negation, quotes, code and third-party attribution never
authorize. Anything the patterns cannot bind (extra clauses, multiple owners, no separator
between owner and deadline, ...) is ``uncertain`` and must be asked/proposed, never assigned.
Actor/role/source authority is checked elsewhere; this module only reads text.
"""
from dataclasses import dataclass
import re

from .task_commands import FORBIDDEN, MAX_RAW, TITLE_LIMIT, DEADLINE_LIMIT

RULE_VERSION = 'nl-intent-v1'
INTENTS = ('propose', 'assign', 'update', 'cancel', 'clarify', 'non_task')
OWNER_LIMIT = 32

# Not explicit: questions, hedges, conditionals (in addition to the v1 FORBIDDEN list).
NOT_EXPLICIT = FORBIDDEN + ('嗎', '呢', '吧', '誰', '什麼', '怎麼', '如何', '覺得', '認為', '希望', '打算', '大概',
                            '不如', '可以', '能否', '的話', '要是', '萬一', '除非', '想說', '想請')
ATTRIBUTION = re.compile(r'聽說|據說|轉達|轉告|說[:：「，,]|說要|說把|說將|說請|說由|說讓|叫我')
QUOTES = ('「', '」', '『', '』', '"', '“', '”', "'", '`')
TITLE_VERBS = ('指派', '分派', '分配', '交給', '交由', '交辦', '負責', '通知', '然後', '並且', '以及', '完成後', '之後再')
OWNER_BAD = ('今天', '明天', '後天', '週', '周', '星期', '禮拜', '前', '完成', '負責', '任務', '期限', '截止', '上午', '下午',
             '晚上', '早上', '中午', '凌晨', '點', '號', '和', '與', '跟', '及', '還有', '大家', '所有人', '全部', '全員', '通知',
             '然後', '給', '把', '將', '請')
TITLE_SUFFIXES = ('這個任務', '的任務', '任務')
MENTION = r'<@!?[1-9][0-9]{0,19}>'

_SEP = r'(?:\s*[，,、；;]\s*|\s+)'
_OWNER = rf'(?P<owner>{MENTION}|[^\s，,。；;、:：<>@]{{1,{OWNER_LIMIT}}}?)'
_TITLE = rf'(?P<title>[^，,。；;\n<>]{{1,{TITLE_LIMIT + 8}}}?)'
_NEW = r'(?P<new>另一個|另外一個|再一個|新的一個|另一項|再一項)?'
_TAIL = (rf'(?:{_SEP}(?:(?:期限|截止(?:時間|日期)?)\s*(?:是|為|:|：)?\s*(?P<d1>[^，,。；;\n<>]{{1,{DEADLINE_LIMIT}}}?)'
         rf'|(?P<d2>[^，,。；;\n<>]{{1,{DEADLINE_LIMIT - 4}}}?\s*(?:之前|以前|前))\s*(?:完成|交付|交|做完|處理完)?))?')
_GIVE = r'(?:指派|分派|分配|交辦|交)給'
PATTERNS = (
    ('ba_give', re.compile(rf'(?:請\s*)?(?:將|把)\s*{_NEW}{_TITLE}\s*{_GIVE}\s*{_OWNER}{_TAIL}')),
    ('please_owner', re.compile(rf'請\s*{_OWNER}\s*負責\s*{_NEW}{_TITLE}{_TAIL}')),
    ('by_owner', re.compile(rf'(?:由|交由)\s*{_OWNER}\s*負責\s*{_NEW}{_TITLE}{_TAIL}')),
    ('assign_owner', re.compile(rf'指派\s*{_OWNER}\s*負責\s*{_NEW}{_TITLE}{_TAIL}')),
    ('title_give', re.compile(rf'{_NEW}{_TITLE}\s*(?:指派|分派|分配)給\s*{_OWNER}{_TAIL}')),
)


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    text: str

    def check(self, raw):
        return 0 <= self.start < self.end <= len(raw) and raw[self.start:self.end] == self.text


@dataclass(frozen=True)
class Candidate:
    """Untrusted structured model output (or test fixture). Never authority by itself."""
    intent: str
    title: str | None = None
    owner_reference: str | None = None
    deadline_text: str | None = None
    new_task: bool = False


@dataclass(frozen=True)
class DirectiveMatch:
    rule_id: str
    title: Span
    title_suffix: str
    owner: Span
    deadline: Span | None
    new_task: bool

    def audit(self):
        return {'rule_version': RULE_VERSION, 'rule_id': self.rule_id, 'new_task': self.new_task,
                'title': [self.title.start, self.title.end], 'title_suffix': self.title_suffix,
                'owner': [self.owner.start, self.owner.end],
                'deadline': [self.deadline.start, self.deadline.end] if self.deadline else None}


@dataclass(frozen=True)
class IntentRefusal:
    reason_code: str  # NOT_A_COMMAND | TOO_LONG | UNSUPPORTED_MENTION | NOT_EXPLICIT | UNCERTAIN_PATTERN


@dataclass(frozen=True)
class IntentDecision:
    decision: str          # explicit_assignment | proposal | uncertain | non_task
    reason_code: str
    match: DirectiveMatch | None = None
    rule_version: str = RULE_VERSION


def _bot(bot_user_id):
    bot = str(bot_user_id)
    if not bot.isascii() or not bot.isdecimal() or int(bot) <= 0:
        raise ValueError('trusted bot user id required')
    return bot


def body_bounds(raw, bot_user_id):
    """(start, end) of the text after ONE trusted leading bot mention, trailing punctuation trimmed.
    Returns an IntentRefusal for unusable text."""
    bot = _bot(bot_user_id)
    if not isinstance(raw, str) or not raw.strip():
        return IntentRefusal('NOT_A_COMMAND')
    if len(raw) > MAX_RAW:
        return IntentRefusal('TOO_LONG')
    lead = re.match(r'\s*(?:<@!?' + bot + r'>\s*)?', raw)
    start = lead.end()
    if re.search(r'<@!?' + bot + r'>', raw[start:]):
        return IntentRefusal('UNSUPPORTED_MENTION')
    end = len(raw)
    while end > start and raw[end - 1] in ' \t\r\n。！!．.':
        end -= 1
    if end <= start:
        return IntentRefusal('NOT_A_COMMAND')
    return start, end


def not_explicit(text):
    """True for question/hedge/conditional/negation/quote/code/attribution/broadcast text."""
    return (any(w in text for w in NOT_EXPLICIT) or any(q in text for q in QUOTES) or ATTRIBUTION.search(text) is not None
            or '\n' in text.strip() or any(line.lstrip().startswith('>') for line in text.splitlines()))


def valid_owner_text(text):
    if re.fullmatch(MENTION, text):
        return True
    return (0 < len(text) <= OWNER_LIMIT and not any(b in text for b in OWNER_BAD) and not re.search(r'[0-9０-９]', text)
            and not any(c in text for c in '<>@:：') and not any(w in text for w in NOT_EXPLICIT))


def _title(raw, base, m):
    start, end = base + m.start('title'), base + m.end('title')
    while start < end and raw[start].isspace():
        start += 1
    while end > start and raw[end - 1].isspace():
        end -= 1
    text = raw[start:end]
    if (not text or text[0] in '將把請由' or any(v in text for v in TITLE_VERBS) or '<' in text or '>' in text
            or text.startswith(('另一', '再一', '新的一'))):
        return None
    suffix = ''
    for s in TITLE_SUFFIXES:
        if text.endswith(s) and len(text) > len(s):
            suffix = s
            break
    end -= len(suffix)
    while end > start and raw[end - 1].isspace():
        end -= 1
    if end <= start or end - start > TITLE_LIMIT:
        return None
    return Span(start, end, raw[start:end]), suffix


def match_directive(raw, *, bot_user_id):
    """Bind owner/title/deadline by RELATION in the full original text, or refuse."""
    bounds = body_bounds(raw, bot_user_id)
    if isinstance(bounds, IntentRefusal):
        return bounds
    base, end = bounds
    body = raw[base:end]
    if not_explicit(body):
        return IntentRefusal('NOT_EXPLICIT')
    for rule_id, pattern in PATTERNS:
        m = pattern.fullmatch(body)
        if not m:
            continue
        owner = Span(base + m.start('owner'), base + m.end('owner'), m['owner'])
        title = _title(raw, base, m)
        if title is None or not valid_owner_text(owner.text):
            return IntentRefusal('UNCERTAIN_PATTERN')  # first matching shape is authoritative
        deadline = None
        group = 'd1' if m['d1'] else 'd2' if m['d2'] else None
        if group:
            s, e = base + m.start(group), base + m.end(group)
            while s < e and raw[s].isspace():
                s += 1
            while e > s and raw[e - 1].isspace():
                e -= 1
            if e <= s or e - s > DEADLINE_LIMIT:
                return IntentRefusal('UNCERTAIN_PATTERN')
            deadline = Span(s, e, raw[s:e])
        return DirectiveMatch(rule_id, title[0], title[1], owner, deadline, bool(m['new']))
    return IntentRefusal('UNCERTAIN_PATTERN')


def _norm(value):
    return re.sub(r'\s+', '', value or '')


def _strip_before(value):
    return re.sub(r'(?:之前|以前|前)$', '', _norm(value))


def ground(raw, value):
    """Span of a model value that occurs EXACTLY ONCE verbatim in raw; else None (never guessed)."""
    if not isinstance(value, str) or not value.strip() or not isinstance(raw, str):
        return None
    value = value.strip()
    first = raw.find(value)
    if first < 0 or raw.find(value, first + 1) >= 0:
        return None
    return Span(first, first + len(value), value)


def _agrees(match, candidate):
    titles = {_norm(match.title.text), _norm(match.title.text + match.title_suffix)}
    if _norm(candidate.title) not in titles:
        return False
    if _norm(candidate.owner_reference).lstrip('@') != _norm(match.owner.text).lstrip('@'):
        return False
    if (candidate.deadline_text is None) != (match.deadline is None):
        return False
    if match.deadline is not None and _strip_before(candidate.deadline_text) != _strip_before(match.deadline.text):
        return False
    return bool(candidate.new_task) == match.new_task


def decide(raw, candidate, *, bot_user_id):
    """Original-text intent decision. ``explicit_assignment`` additionally requires the caller to
    verify that the author is the current leader; a non-leader is always at most a proposal."""
    if not isinstance(candidate, Candidate) or candidate.intent not in INTENTS:
        return IntentDecision('non_task', 'INVALID_CANDIDATE')
    if candidate.intent in ('non_task', 'cancel', 'update', 'clarify'):
        return IntentDecision('non_task', 'NOT_A_NEW_TASK')
    bounds = body_bounds(raw, bot_user_id)
    if isinstance(bounds, IntentRefusal):
        return IntentDecision('non_task', bounds.reason_code)
    if candidate.intent == 'propose':
        return IntentDecision('proposal', 'PROPOSAL_INTENT')
    found = match_directive(raw, bot_user_id=bot_user_id)
    if isinstance(found, IntentRefusal):
        if found.reason_code == 'NOT_EXPLICIT':
            return IntentDecision('proposal', 'NOT_EXPLICIT')
        return IntentDecision('uncertain', found.reason_code)
    if not _agrees(found, candidate):
        return IntentDecision('uncertain', 'CANDIDATE_MISMATCH', found)
    return IntentDecision('explicit_assignment', 'EXPLICIT', found)


DEICTIC_TITLES = frozenset({'這個提案', '該提案', '此提案', '這提案', '這項提案', '這個', '這項', '這件事', '這個工作', '這項工作',
                            '這個任務', '這項任務', '它', '這個建議'})
_RESUME = re.compile(r'(?:請)?(?:回到|繼續|恢復)(?:剛剛|剛才|之前|先前|原本)?的?(?:任務|指派|那個任務|那個指派)(?:吧)?')


def is_deictic(title):
    """A title that only points at something (e.g. 這個提案) can be grounded ONLY by a selected proposal."""
    return _norm(title) in DEICTIC_TITLES


def is_resume(raw, *, bot_user_id):
    bounds = body_bounds(raw, bot_user_id)
    if isinstance(bounds, IntentRefusal):
        return False
    return _RESUME.fullmatch(_norm(raw[bounds[0]:bounds[1]])) is not None


# ---------------------------------------------------------------- follow-ups to a bound question

_CANCEL = re.compile(r'(?:那|那就|就)?(?:先|暫時)?(?:取消(?:這個|這次|剛才的?)?(?:指派|任務)?(?:了|吧)?|不用(?:了|指派了?)?'
                     r'|算了(?:吧)?|不要(?:了|指派了?)?|不指派了?|(?:先)?不(?:要|用)(?:這個|這次)?(?:指派|任務)?了?'
                     r'|別(?:指派)?了|停止(?:指派)?|撤回(?:指派)?)')
GREETINGS = frozenset({'你好', '您好', '嗨', '哈囉', 'hi', 'hello', '早安', '午安', '晚安', '謝謝', '感謝', '收到', '好', '好的', 'ok'})
# Requests/pronouns that make a short text a new message rather than a bare owner name.
BARE_NAME_BAD = ('我', '你', '幫', '整理', '查', '看', '做', '會議', '紀錄', '摘要', '一下', '問', '說', '要', '想', '能')
_NUMS = r'[0-9０-９零〇一二兩两三四五六七八九十]'
_DATE_TOKENS = re.compile(r'大後天|後天|明天|今天|今晚|明早|明晚|下下週|下下周|下週|下周|這週|這周|本週|本周|'
                          r'(?:週|周|星期|禮拜)[一二三四五六日天]|上午|下午|晚上|中午|凌晨|早上|傍晚|之前|以前|前|'
                          + _NUMS + r'|[年月號日點半分整的:：/／\-\s]')
_DEADLINE_PREFIX = re.compile(r'(?:(?:期限|截止(?:時間|日期)?)\s*(?:是|為|:|：)?\s*)?')
_OWNER_PREFIX = re.compile(r'(?:(?:主責|負責人)\s*(?:是|為|:|：)?\s*|(?:給|由|交給)\s*)?')
_CORRECT_OWNER = (
    re.compile(rf'(?:不對\s*[，,]?\s*)?不是\s*(?P<old>[^\s，,。；;]{{1,{OWNER_LIMIT}}}?)\s*[，,]?\s*(?:是|改成|改為|換成|改由)\s*'
               rf'(?P<owner>{MENTION}|[^\s，,。；;]{{1,{OWNER_LIMIT}}}?)(?:\s*負責)?'),
    re.compile(rf'(?:主責|負責人)?\s*(?:改成|改為|換成|改由|換)\s*(?P<owner>{MENTION}|[^\s，,。；;]{{1,{OWNER_LIMIT}}}?)(?:\s*負責)?'),
)
_CORRECT_DEADLINE = re.compile(r'(?:期限|截止(?:時間|日期)?)\s*(?:改成|改為|改到|延到|換成)\s*(?P<d>[^，,。；;\n<>]{1,60})')


@dataclass(frozen=True)
class FollowUp:
    kind: str                  # cancel | owner | deadline | unrelated
    span: Span | None = None
    correction: bool = False   # explicit correction wording (field may already be filled)
    explicit_reply_required: bool = False  # bare-name owner answers need a real reply-to-question


def _is_deadline_text(text):
    # A bare number (e.g. a candidate choice "1") is never a deadline: require a date/time anchor.
    return bool(text) and len(text) <= DEADLINE_LIMIT and re.search(r'天|週|周|星期|禮拜|點|[:：/／]|月|號|日|午|晚|早|凌晨', text) \
        is not None and _DATE_TOKENS.sub('', text) == ''


def classify_followup(raw, *, bot_user_id, missing_fields):
    """Classify a short follow-up for an ALREADY selected flow (selection is the caller's job).
    Off-topic text, greetings and identity questions are ``unrelated`` and fill nothing."""
    bounds = body_bounds(raw, bot_user_id)
    if isinstance(bounds, IntentRefusal):
        return FollowUp('unrelated')
    base, end = bounds
    body = raw[base:end]
    if _CANCEL.fullmatch(_norm(body)):
        return FollowUp('cancel')
    if _norm(body).lower() in GREETINGS or any(q in body for q in QUOTES) or '\n' in body.strip():
        return FollowUp('unrelated')
    for pattern in _CORRECT_OWNER:
        m = pattern.fullmatch(body)
        if m and 'old' not in m.groupdict() and _is_deadline_text(m['owner']):
            # "改成明天下午三點": a correction whose new value is only a deadline.
            return FollowUp('deadline', Span(base + m.start('owner'), base + m.end('owner'), m['owner']), correction=True)
        if m and valid_owner_text(m['owner']) and ('old' not in m.groupdict() or valid_owner_text(m['old'])):
            span = Span(base + m.start('owner'), base + m.end('owner'), m['owner'])
            return FollowUp('owner', span, correction=True)
    m = _CORRECT_DEADLINE.fullmatch(body)
    if m and _is_deadline_text(m['d'].strip()) and not not_explicit(m['d']):
        s = base + m.start('d')
        text = m['d'].strip()
        s += m['d'].index(text)
        return FollowUp('deadline', Span(s, s + len(text), text), correction=True)
    if not_explicit(body):
        return FollowUp('unrelated')  # questions/hedges/negations never fill a field
    if 'deadline' in missing_fields:
        p = _DEADLINE_PREFIX.match(body)
        text = body[p.end():]
        if _is_deadline_text(text):
            s = base + p.end()
            return FollowUp('deadline', Span(s, s + len(text), text))
    if 'owner' in missing_fields:
        p = _OWNER_PREFIX.match(body)
        text = body[p.end():]
        if re.fullmatch(MENTION, text):
            return FollowUp('owner', Span(base + p.end(), end, text))
        if (valid_owner_text(text) and len(text) <= 12 and not _is_deadline_text(text)
                and not any(w in text for w in BARE_NAME_BAD)):
            return FollowUp('owner', Span(base + p.end(), end, text), explicit_reply_required=True)
    return FollowUp('unrelated')
