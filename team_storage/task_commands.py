"""Strict, auditable v1 task command grammar, parsed by the BACKEND from the full original
message text. Model flags/arguments never substitute for this parse.

Accepted shapes (full-width or ASCII colon/semicolon; newline also separates segments)::

    指派：<工作>；主責：<@使用者ID>；期限：<期限文字>[；協作者：<@ID> <@ID>]
    提案：<工作>[；主責：<@使用者ID>][；期限：<期限文字>]
    主責：<@使用者ID>[；期限：<期限文字>]      (clarification; only as a reply to a proposal preview)

Fails closed (returns a Refusal) on: text over 2000 chars, quotes, code, questions,
negation/hedging, @everyone/@here/role mentions, a non-leading or repeated bot mention,
unknown/repeated labels, more than one command, non-mention owners. Natural-language
expansion belongs in a later reviewed parser that still yields this same TaskCommand.
"""
from dataclasses import dataclass
import re

MAX_RAW = 2000
TITLE_LIMIT = 200
DEADLINE_LIMIT = 60
MAX_COLLABORATORS = 10
MENTION = r'<@!?([1-9][0-9]{0,19})>'
SEGMENT_SPLIT = re.compile(r'[；;\n]')
LABEL = re.compile(r'^\s*(指派|提案|主責|期限|協作者)\s*[：:]\s*(.*?)\s*$', re.S)
VERBS = ('指派', '提案')
FORBIDDEN = ('?', '？', '`', '@everyone', '@here', '<@&', '不要', '不用', '不必', '別再', '先別', '先不', '暫不', '暫時不',
             '是否', '要不要', '能不能', '可不可以', '會不會', '可能', '或許', '也許', '建議', '好像', '假如', '如果',
             '取消', '不是', '沒有要', '應該')


@dataclass(frozen=True)
class Refusal:
    reason_code: str


@dataclass(frozen=True)
class TaskCommand:
    kind: str                      # 'assign' | 'propose' | 'clarify'
    title: str | None
    owner_user_id: str | None
    deadline_text: str | None
    collaborator_user_ids: tuple[str, ...] = ()

    @property
    def owner_reference(self):
        return '<@' + self.owner_user_id + '>' if self.owner_user_id else ''

    def arguments(self):
        """Normalized semantic values (audit/digest input)."""
        return {'kind': self.kind, 'title': self.title, 'owner_user_id': self.owner_user_id,
                'deadline_text': self.deadline_text, 'collaborator_user_ids': list(self.collaborator_user_ids)}


def _bot(bot_user_id):
    bot = str(bot_user_id)
    if not bot.isascii() or not bot.isdecimal() or int(bot) <= 0:
        raise ValueError('trusted bot user id required')
    return bot


def _parse(raw, bot_user_id, *, clarify):
    bot = _bot(bot_user_id)
    if not isinstance(raw, str) or not raw.strip():
        return Refusal('NOT_A_COMMAND')
    if len(raw) > MAX_RAW:
        return Refusal('TOO_LONG')  # never authorize a truncated excerpt
    text = re.sub(r'^\s*<@!?' + bot + r'>\s*', '', raw, count=1)  # only the trusted leading bot mention
    if re.search(r'<@!?' + bot + r'>', text):
        return Refusal('UNSUPPORTED_MENTION')
    if any(line.lstrip().startswith('>') for line in text.splitlines()):
        return Refusal('QUOTED')
    if any(word in text for word in FORBIDDEN):
        return Refusal('NOT_EXPLICIT')
    segments = [s for s in SEGMENT_SPLIT.split(text) if s.strip()]
    if not segments:
        return Refusal('NOT_A_COMMAND')
    found = {}
    for index, segment in enumerate(segments):
        match = LABEL.match(segment)
        if not match:
            return Refusal('UNLABELED_SEGMENT')
        label, value = match[1], match[2]
        if clarify:
            if label not in ('主責', '期限') or label in found:
                return Refusal('MALFORMED')
        elif label in found or (label in VERBS and index != 0) or (index == 0 and label not in VERBS):
            return Refusal('MALFORMED')  # repeated label / multiple commands / no leading verb
        found[label] = value
    kind = 'clarify' if clarify else 'assign' if '指派' in found else 'propose'
    title = None
    if not clarify:
        title = found.get('指派', found.get('提案', ''))
        if not title or len(title) > TITLE_LIMIT or '<' in title or '>' in title:
            return Refusal('TITLE_INVALID')
    owner = None
    if '主責' in found:
        match = re.fullmatch(MENTION, found['主責'])
        if not match:
            return Refusal('OWNER_NOT_MENTION')
        owner = match[1]
        if owner == bot:
            return Refusal('OWNER_INVALID')
    deadline = found.get('期限')
    if deadline is not None and (not deadline or len(deadline) > DEADLINE_LIMIT or '<' in deadline):
        return Refusal('DEADLINE_INVALID')
    collaborators = ()
    if '協作者' in found:
        if kind != 'assign':
            return Refusal('MALFORMED')
        parts = [p for p in re.split(r'[\s、，,]+', found['協作者']) if p]
        ids = []
        for part in parts:
            match = re.fullmatch(MENTION, part)
            if not match or match[1] in ids or match[1] in (owner, bot):
                return Refusal('COLLABORATOR_INVALID')
            ids.append(match[1])
        if not ids or len(ids) > MAX_COLLABORATORS:
            return Refusal('COLLABORATOR_INVALID')
        collaborators = tuple(sorted(ids, key=int))
    return TaskCommand(kind, title, owner, deadline, collaborators)


def parse_command(raw, *, bot_user_id):
    """Return TaskCommand(assign|propose) or Refusal. ``bot_user_id`` is backend configuration."""
    parsed = _parse(raw, bot_user_id, clarify=False)
    if isinstance(parsed, TaskCommand) and parsed.kind == 'assign' and (parsed.owner_user_id is None or parsed.deadline_text is None):
        return Refusal('ASSIGNMENT_INCOMPLETE')  # incomplete explicit command is not an assignment
    return parsed


def parse_for_routing(raw, *, bot_user_id):
    """Ingress routing: an incomplete explicit assignment becomes a proposal (never a task)."""
    parsed = _parse(raw, bot_user_id, clarify=False)
    if isinstance(parsed, TaskCommand) and parsed.kind == 'assign' and (parsed.owner_user_id is None or parsed.deadline_text is None):
        if parsed.collaborator_user_ids:
            return Refusal('ASSIGNMENT_INCOMPLETE')
        return TaskCommand('propose', parsed.title, parsed.owner_user_id, parsed.deadline_text)
    return parsed


def parse_clarification(raw, *, bot_user_id):
    """Owner/deadline-only reply to an acknowledged proposal preview."""
    return _parse(raw, bot_user_id, clarify=True)
