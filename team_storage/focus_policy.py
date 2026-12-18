"""P42/P50 shared focus policy: PURE (no DB, no model, no clock, no wording list, no free-text search).

ONE reusable interface for every adapter (channel directive/semantic drafts, task-proposal previews, DM settings):

  select:      ``decide(entries, evidence, field=, ref=, reply=)``  -> which ONE live target an event may address
  transition:  ``classify(...)`` + ``transition(paused, kind)``      -> whether focus stays active or becomes paused

Adapters normalise their already-verified targets into ``Entry`` and report TRUSTED event signals (an explicit
Reply, an exact control, a native task tool outcome, a read/tool outcome, a backend-judged switch). Nothing here
reads a sentence to guess a target or an intent: the raw user message is never an input. Authority never comes from
here: writers still re-verify role, ACL, version CAS and idempotency and re-run ``decide`` inside their own transaction.

The ONLY target evidence is structured: a trusted Reply, the model's ``ref`` over the refs it was shown, and the model's
``title`` identifier (already checked by the adapter to occur exactly once in the original message). Selection rules:
* an explicit Reply selects exactly the replied-to target or refuses; it never retargets. A title identifier that names a
  DIFFERENT target, or no live target at all, makes the Reply a conflict;
* without a Reply, a title identifier resolves by exact normalized title, else by a UNIQUE literal substring of one stored
  title (no common-substring/fuzzy search); a fragment touching two live items is ambiguous, an identifier matching nothing
  is a conflict, a model ref that disagrees is a conflict, and a title naming a target that is not eligible (edited, hidden
  by a pause barrier ...) is STALE and never falls back to another target;
* without any identifier a short answer needs exactly ONE live target that still misses the answered field (the adapter
  still decides whether a model ref/route is required before it acts).

Transitions: a read/query outcome, a new task or a continuation never changes paused vs active; only an explicit
control or a model-chosen pause pauses; an explicit control, a Reply or a new focus resumes.
"""
import re
from collections import namedtuple

# key = (kind, id, version); reason: None (default-eligible) | 'edited' | 'barrier' | 'paused' | 'review' | 'age' | ...
Entry = namedtuple('Entry', 'key title missing reason')
Decision = namedtuple('Decision', 'kind entry reason', defaults=(None, None))
# ``title``: the model's structured identifier of the draft it names (nullable). The adapter must have verified it occurs
# exactly once in the original message; nothing else about the message reaches this module.
Evidence = namedtuple('Evidence', 'title', defaults=(None,))

QUIET = ('paused', 'review', 'age')      # such targets are simply never default targets
MIN_EVIDENCE = 2

# P50: NO phrase list of pause/resume wording exists. Pausing/resuming is the MODEL's structured tool choice
# (``conversation_control`` in DM, ``followup=pause|resume`` in a channel), executed and receipted by the backend; the
# trusted signal reaches ``classify(control=...)``.


def _norm(value):
    """Identifier key aligned with task_directive._title_key: whitespace removed, lower-cased. Punctuation is KEPT, so
    'C++', 'C#' and 'C' stay distinct."""
    return re.sub(r'\s+', '', value or '').lower()


def title_hits(title, pairs):
    """Keys of the stored titles a structured title identifier refers to: those whose normalized title EQUALS it (any
    length, even one character), else (only when none does) those whose normalized title literally CONTAINS it, which
    needs at least ``MIN_EVIDENCE`` characters. More than one key means ambiguous (nothing is ranked); none means the
    identifier is unknown."""
    needle = _norm(title)
    if not needle:
        return []
    clean = [(k, _norm(t)) for k, t in pairs if t and _norm(t)]
    exact = [k for k, t in clean if t == needle]
    if exact or len(needle) < MIN_EVIDENCE:
        return exact
    return [k for k, t in clean if needle in t]


def decide(entries, evidence=None, *, field='any', ref=None, reply=None):
    """Which ONE live target may this event address? ``evidence``: ``Evidence`` (or None/'' for none).
    ``ref`` = (kind, id) the model named; ``reply`` = (kind, id) the explicit Reply verifiably selected.
    Returns Decision(kind in target|ambiguous|stale|conflict|wrong_field|none, entry, reason)."""
    if isinstance(evidence, str) and evidence.strip():
        return Decision('conflict')                  # free text is not target evidence any more: refuse, never search it
    title = evidence.title if isinstance(evidence, Evidence) else None
    pairs = [(e.key, e.title) for e in entries if e.title]
    named = {e.key: e for e in entries}
    hits, unmatched = set(), False
    if title is not None:
        hits = set(title_hits(title, pairs))
        unmatched = not hits                         # the model names a draft that is not live (or an unusable identifier)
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
        return Decision('target', entry, 'title')       # reason 'title' = named by the model's grounded identifier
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
