"""Typed values and structural constants shared by the natural-language task path.

The model owns ALL natural-language interpretation (intent, owner/title/deadline, follow-ups, time). The backend owns
schema, identity/resource resolution, provenance, authorization, versions, freshness, idempotency, human consent and
execution. This module therefore contains NO language rule: no phrase patterns, word lists, sentence templates or
quote/punctuation/ambiguity checks. It only defines:

* ``INTENTS`` / ``OWNER_LIMIT``: the candidate schema vocabulary and bound;
* ``Candidate``: untrusted structured model output (never authority by itself);
* ``Span``: an offset range into the untouched original text, verifiable against it;
* ``MENTION``: the structural Discord user-mention token (``<@id>`` / ``<@!id>``);
* ``ground``: a structural exact-once verbatim lookup of a model value in the original text.
"""
from dataclasses import dataclass

INTENTS = ('propose', 'assign', 'update', 'cancel', 'clarify', 'non_task')
OWNER_LIMIT = 32
MENTION = r'<@!?[1-9][0-9]{0,19}>'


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
    # The model's identity reading as a Member Context ref (u1, u2, ...): UNTRUSTED, never an id and never evidence by itself. The
    # backend redeems it only from the ONE context it built for this request (``meeting_ai.member_context``); legacy callers omit it.
    owner_ref: str | None = None


def ground(raw, value):
    """Span of a model value that occurs EXACTLY ONCE verbatim in raw; else None (never guessed)."""
    if not isinstance(value, str) or not value.strip() or not isinstance(raw, str):
        return None
    value = value.strip()
    first = raw.find(value)
    if first < 0 or raw.find(value, first + 1) >= 0:
        return None
    return Span(first, first + len(value), value)
