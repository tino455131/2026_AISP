"""Strict structural validation of the model's task candidate.

The model owns ALL natural-language interpretation (intent, fields, follow-ups, time). This module only checks
the SHAPE of its output against the schema (exact keys, types, length limits, no control newline) and returns an
UNTRUSTED ``Candidate``. It never reads wording: no phrase matching, no word lists, no sentence templates, and no
model call of its own (the single routing call lives in ``meeting_ai.intent_router``).

A candidate is never authority. Actor, source, owner/task resolution, authorization, freshness and idempotency are
decided by the backend (``team_storage.task_directive`` and the writers), never by this module.
"""
import json

from team_storage.common import StorageError
from team_storage.task_commands import DEADLINE_LIMIT, TITLE_LIMIT
from team_storage.task_intent import INTENTS, OWNER_LIMIT, Candidate

_NULLABLE = lambda limit: {'type': ['string', 'null'], 'maxLength': limit}  # noqa: E731
SCHEMA = {
    'type': 'object', 'additionalProperties': False,
    'required': ['intent', 'title', 'owner_reference', 'deadline_text', 'new_task'],
    'properties': {
        'intent': {'type': 'string', 'enum': list(INTENTS)},
        'title': _NULLABLE(TITLE_LIMIT + 8),
        'owner_reference': _NULLABLE(OWNER_LIMIT),
        'deadline_text': _NULLABLE(DEADLINE_LIMIT),
        'new_task': {'type': 'boolean'},
        'owner_ref': _NULLABLE(16),            # optional on the internal wire (legacy payloads omit it); required on the model wire
    },
}
REF_LIMIT = 16


def _text(value, limit):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit or not value.strip() or '\n' in value:
        raise StorageError('INVALID_ARGUMENT')
    return value.strip()


def parse_candidate(payload):
    """Strictly validate model JSON (str or dict) into a Candidate; any deviation refuses."""
    try:
        data = json.loads(payload) if isinstance(payload, str) else payload
    except ValueError:
        raise StorageError('INVALID_ARGUMENT') from None
    required = set(SCHEMA['required'])
    if not isinstance(data, dict) or not required <= set(data) <= required | {'owner_ref'}:
        raise StorageError('INVALID_ARGUMENT')
    if data['intent'] not in INTENTS or type(data['new_task']) is not bool:
        raise StorageError('INVALID_ARGUMENT')
    return Candidate(data['intent'], _text(data['title'], TITLE_LIMIT + 8), _text(data['owner_reference'], OWNER_LIMIT),
                     _text(data['deadline_text'], DEADLINE_LIMIT), data['new_task'], _text(data.get('owner_ref'), REF_LIMIT))
