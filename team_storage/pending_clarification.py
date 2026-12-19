"""Reusable typed descriptor + pure transitions of a PENDING CLARIFICATION (P56). No DB, no model, no clock, no wording.

A clarification is NOT a new authority and NOT a new store: it is a small sealed descriptor that rides inside an existing
append-only ledger record (for tasks: ``task_directive`` flow revisions, ``record['semantic']['clarify']``). Records written
before it existed simply have no descriptor and behave exactly as before.

    descriptor = {'v': 1, 'adapter': 'task', 'kind': 'new_or_update', 'epoch': <teams.version>, 'choice': None}

* ``adapter``/``kind`` come from the registry below (an extension point: another tool registers its own kinds + choices);
* ``epoch`` pins the TRUSTED leadership epoch (``teams.version``) the question was opened under. The adapter compares it with
  the current value on every offer / answer / commit, so A -> B -> A can never revive an old question;
* ``choice`` is None while the question is unanswered; it only moves once, through ``choose`` (a model-decided, backend-verified
  structured action; the backend never reads wording).

``effect`` of a choice: ``continue`` keeps the pending item alive (it may then be completed through the adapter's own writer
and its own checks); ``close`` ends only the clarification (nothing is created, changed or retargeted by it).
An unanswered choice, or a ``close`` choice, never authorizes a write (``blocks_write``).
"""
VERSION = 1
CONTINUE, CLOSE = 'continue', 'close'

# adapter -> kind -> {choice: effect}. A kind with no choices is a plain "missing fields" question.
_ADAPTERS: dict = {}


def register(adapter, kinds):
    """Register an adapter once. ``kinds``: {kind: {choice: 'continue'|'close'}}. Re-registration is refused (no override)."""
    if not isinstance(adapter, str) or not adapter.isidentifier() or adapter in _ADAPTERS:
        raise ValueError('adapter')
    clean = {}
    for kind, choices in kinds.items():
        if not isinstance(kind, str) or not kind.isidentifier() or any(e not in (CONTINUE, CLOSE) for e in choices.values()):
            raise ValueError('kind')
        clean[kind] = dict(choices)
    _ADAPTERS[adapter] = clean


register('task', {'new_or_update': {'new': CONTINUE, 'existing': CLOSE}, 'missing_fields': {}})
# P59: an open question of one meeting (``meeting_questions``). Either answer only CLOSES the question: it never creates or changes
# a task, and the descriptor names no person (the question belongs to the meeting, not to an addressee).
register('meeting', {'question': {'resolved': CLOSE, 'dismissed': CLOSE}})

_KEYS = {'v', 'adapter', 'kind', 'epoch', 'choice'}


def new(adapter, kind, epoch):
    """A fresh unanswered descriptor. ``epoch``: the trusted current ``teams.version`` (positive int)."""
    if kind not in _ADAPTERS.get(adapter, {}) or type(epoch) is not int or epoch < 1:
        raise ValueError('descriptor')
    return {'v': VERSION, 'adapter': adapter, 'kind': kind, 'epoch': epoch, 'choice': None}


def valid(d):
    """Strict structural validity (exact keys, registered adapter/kind, positive int epoch, known choice or None)."""
    # Every value is type-checked BEFORE any lookup: a sealed-but-malformed descriptor (list / dict / bool / float ...) is simply
    # invalid (never an exception that could be mistaken for "absent"), and ``True``/``1.0`` never pass for ``1``.
    if not isinstance(d, dict) or not all(isinstance(k, str) for k in d) or set(d) != _KEYS:
        return False
    if type(d['v']) is not int or d['v'] != VERSION or type(d['epoch']) is not int or d['epoch'] < 1:
        return False
    if type(d['adapter']) is not str or type(d['kind']) is not str or not (d['choice'] is None or type(d['choice']) is str):
        return False
    kinds = _ADAPTERS.get(d['adapter'])
    if kinds is None or d['kind'] not in kinds:
        return False
    return d['choice'] is None or d['choice'] in kinds[d['kind']]


def choices(d):
    """The valid choices of a valid descriptor (empty for a kind without a choice)."""
    return tuple(_ADAPTERS[d['adapter']][d['kind']]) if valid(d) else ()


def pending(d):
    """True while the descriptor still waits for its choice."""
    return valid(d) and bool(choices(d)) and d['choice'] is None


def effect(d):
    """None (unanswered / no choice), 'continue' or 'close'."""
    return _ADAPTERS[d['adapter']][d['kind']].get(d['choice']) if valid(d) and d['choice'] is not None else None


def blocks_write(d):
    """No formal write may ever rest on this descriptor: invalid, still unanswered, or the choice closed it."""
    return not valid(d) or pending(d) or effect(d) == CLOSE


def choose(d, choice):
    """Pure transition: unanswered -> answered. Unknown / repeated / foreign choices raise ValueError (no silent change)."""
    if not pending(d) or choice not in choices(d):
        raise ValueError('choice')
    return {**d, 'choice': choice}


def stale(d, epoch):
    """True when the descriptor was opened under another leadership epoch than ``epoch`` (any difference, including A->B->A)."""
    return not valid(d) or d['epoch'] != epoch


def public(d):
    """What the model / actor may be shown about a descriptor (no epoch)."""
    return {'kind': d['kind'], 'choice': d['choice'], 'choices': list(choices(d)), 'pending': pending(d)}
