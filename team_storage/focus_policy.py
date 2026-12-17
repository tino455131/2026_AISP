"""P42 shared focus policy: PURE (no DB, no model, no clock, no wording list as intent classifier).

ONE reusable interface for every adapter (channel directive/semantic drafts, task-proposal previews, DM settings):

  select:      ``decide(entries, evidence, field=, ref=, reply=)``  -> which ONE live target an event may address
  transition:  ``classify(...)`` + ``transition(paused, kind)``      -> whether focus stays active or becomes paused

Adapters normalise their already-verified targets into ``Entry`` and report TRUSTED event signals (an explicit
Reply, an exact control, a native task tool outcome, a read/tool outcome, a backend-judged switch). Nothing here
reads a sentence to guess intent. Authority never comes from here: writers still re-verify role, ACL, version CAS
and idempotency and re-run ``decide`` inside their own transaction.

Selection rules (verbatim evidence only, nothing is scored):
* an explicit Reply selects exactly the replied-to target or refuses; it never retargets. Title evidence
  (a verbatim mention of any live title, or the model's grounded ``title`` reference) that names a DIFFERENT
  target, or names no live target at all, makes the Reply a conflict;
* without a Reply, evidence naming exactly one live target selects it; ties, a title that is also contained in
  another title, a model ref that disagrees, or an unmatched model title refuse; evidence that names a target that
  is not eligible (edited, hidden by a pause barrier ...) is STALE and never falls back to another target;
* without evidence a short answer needs exactly ONE live target that still misses the answered field.

Transitions: a read/query outcome, a new task or a continuation never changes paused vs active; only an explicit
control or a backend-judged genuine switch pauses; an explicit control, a Reply or a new focus resumes.
"""
import re
from collections import namedtuple

from .task_intent import _DEADLINE_CUE

# key = (kind, id, version); reason: None (default-eligible) | 'edited' | 'barrier' | 'paused' | 'review' | 'age' | ...
Entry = namedtuple('Entry', 'key title missing reason')
Decision = namedtuple('Decision', 'kind entry reason', defaults=(None, None))
# raw message, bot id, model-supplied spans (owner/deadline wording), model-supplied target reference (nullable title)
#   strict: the message is a slot ANSWER/correction, so without title evidence nothing but the supplied slot may remain
#   (a cancel carries its own wording and is not strict)
Evidence = namedtuple('Evidence', 'raw bot strips hint strict', defaults=((), None, True))

QUIET = ('paused', 'review', 'age')      # old behaviour: such targets were simply never default targets
FILLER = frozenset('的了把給請就也都再先')
MIN_EVIDENCE = 2

# Explicit AFFIRMATIVE controls (exact message after the bot mention, like the check-mark token); not an intent classifier.
PAUSE_CONTROLS = frozenset({'先暫停任務', '暫停任務', '先暫停任務處理', '先不處理任務', '先不要處理任務', '先不要處理這些任務',
                            '先不聊任務', '換個話題', '先聊別的', '先聊別的事'})


def control(raw, bot_user_id, *, pause=PAUSE_CONTROLS, resume=frozenset(), exact=False):
    """'pause' / 'resume' when the whole message is an explicit control of the given sets, else None. ``exact``: no
    punctuation tolerance (DM controls are matched exactly)."""
    if not isinstance(raw, str):
        return None
    text = re.sub(r'<@!?' + re.escape(str(bot_user_id)) + r'>', '', raw).strip()
    for token in ((text,) if exact else (text, re.sub(r'[\s。！!，,.]+', '', text))):
        if token in pause:
            return 'pause'
        if token in resume:
            return 'resume'
    return None


def _norm(value):
    return re.sub(r'[\W_]+', '', value or '')


def _piece(a, b):
    """Longest common contiguous piece (>= MIN_EVIDENCE, not just filler) of a and b, else ''."""
    best = end = 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best, end = cur[j], i
        prev = cur
    piece = a[end - best:end]
    return piece if len(piece) >= MIN_EVIDENCE and not set(piece) <= FILLER else ''


def title_hits(text, pairs):
    """Keys whose title is verbatim evidence in ``text``; MORE THAN ONE key means ambiguous (nothing is ranked).
    A title that occurs whole wins only when no other candidate explains the same evidence equally well: a whole
    title that is contained in a longer whole title is subsumed by it, and a rival whose own overlap is at least as long
    as the whole title ties with it (海報 vs 宣傳海報), while a longer whole title outweighs a mere 2-character overlap
    (製作海報 vs 宣傳海報). With no whole title, every candidate sharing a piece is a hit."""
    text = _norm(text)
    if len(text) < MIN_EVIDENCE:
        return []
    clean = [(k, _norm(t)) for k, t in pairs if t and _norm(t)]
    whole = [(k, t) for k, t in clean if len(t) >= MIN_EVIDENCE and t in text]
    kept = [(k, t) for k, t in whole if not any(len(t) < len(o) and t in o for _, o in whole)]
    if len(kept) > 1:
        return [k for k, _ in kept]
    if kept:
        key, title = kept[0]
        subsumed = {k for k, _ in whole} - {key}
        rivals = [k for k, t in clean if k != key and k not in subsumed and len(_piece(text, t)) >= len(title)]
        return [key] + rivals
    return [k for k, t in clean if _piece(text, t)]


def residual(evidence, titles=()):
    """Message text left after removing mentions, date cues and the model's owner/deadline spans. A model span that
    itself carries title evidence is NEVER removed (an arbitrary model string cannot erase a title reference)."""
    pairs = [(i, t) for i, t in enumerate(titles) if t]
    text = re.sub(r'<@[!&]?\d+>', ' ', evidence.raw or '')
    for part in sorted({s for s in evidence.strips if isinstance(s, str) and s.strip()}, key=len, reverse=True):
        if not title_hits(part, pairs):
            text = text.replace(part, ' ')
    return _norm(_DEADLINE_CUE.sub(' ', text))


def decide(entries, evidence='', *, field='any', ref=None, reply=None):
    """Which ONE live target may this event address? ``evidence``: Evidence or an already-reduced string.
    ``ref`` = (kind, id) the model named; ``reply`` = (kind, id) the explicit Reply verifiably selected.
    Returns Decision(kind in target|ambiguous|stale|conflict|wrong_field|none, entry, reason)."""
    pairs = [(e.key, e.title) for e in entries if e.title]
    named = {e.key: e for e in entries}
    text, hint = (evidence, None) if isinstance(evidence, str) else (residual(evidence, [t for _, t in pairs]), evidence.hint)
    hits = set(title_hits(text, pairs))
    unmatched = False
    if isinstance(hint, str) and len(_norm(hint)) >= MIN_EVIDENCE:
        by_hint = set(title_hits(hint, pairs))
        hits |= by_hint
        unmatched = not by_hint                      # the model names a draft that is not live
    if reply is not None:
        # The Reply was verified by its adapter; its target may be outside the actor's own default scope (e.g. a member's
        # preview the leader replies to), in which case it is still the target but has no title of its own to compare.
        entry = next((e for e in entries if e.key[:2] == tuple(reply)[:2]), Entry(tuple(reply)[:2] + (0,), None, (), None))
        if unmatched or {k[:2] for k in hits} - {entry.key[:2]}:
            return Decision('conflict', entry)
        return Decision('target', entry, 'reply')
    if unmatched:
        return Decision('conflict')
    if hits:
        if len(hits) > 1:
            return Decision('ambiguous')
        entry = named[next(iter(hits))]
        if entry.reason:
            return Decision('stale', entry, entry.reason)
        if ref is not None and tuple(ref) != entry.key[:2]:
            return Decision('conflict', entry)
        if field != 'any' and field not in entry.missing:
            return Decision('wrong_field', entry)
        return Decision('target', entry, 'title')       # reason 'title' = named by verbatim title evidence
    if isinstance(evidence, Evidence) and evidence.strict and text:
        # No title evidence, yet substantive wording remains beyond the supplied slot fields and mentions: a bare slot
        # answer may fall back to the unique target, but unbound text (e.g. a different subject) never updates one.
        return Decision('unbound')
    live = [e for e in entries if e.reason not in QUIET and (field == 'any' or field in e.missing)]
    if not live:
        return Decision('none')
    if len(live) > 1:
        return Decision('ambiguous')
    entry = live[0]
    if entry.reason:
        return Decision('stale', entry, entry.reason)
    if ref is not None and tuple(ref) != entry.key[:2]:
        return Decision('conflict', entry)
    return Decision('target', entry)


def classify(*, control=None, reply=False, task=False, read=False, switch=False):
    """Event kind from TRUSTED signals only (precedence: control > reply > task > read > switch > other).
    ``task``: a native task/workflow tool handled or continued the focus; ``read``: a read/identity/history/help
    outcome; ``switch``: the adapter's verified genuine topic switch."""
    if control:
        return 'control_' + control
    return 'reply' if reply else 'task' if task else 'read' if read else 'switch' if switch else 'other'


def transition(paused, kind):
    """New paused flag. read/other never change it; only controls, a Reply, a task turn or a genuine switch do."""
    return {'control_pause': True, 'control_resume': False, 'reply': False, 'task': False, 'switch': True}.get(kind, bool(paused))


def after(event_key, barrier_event_key):
    """True when ``event_key`` (a Discord snowflake event) is newer than the pause barrier. Fails closed."""
    if barrier_event_key is None:
        return True
    try:
        return int(str(event_key).split(':', 1)[1]) > int(str(barrier_event_key).split(':', 1)[1])
    except (IndexError, ValueError):
        return False
