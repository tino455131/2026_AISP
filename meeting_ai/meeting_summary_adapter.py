"""P28 TOOL03: activation of the live summary path and the OpenAI structured-output adapter (no meeting logic here).

* ``live_activation`` is the ONE decision whether ending a NEW meeting queues a durable summary job: the teammate's installed
  ``summarize_meeting`` file, a configured model key and the bot token must all exist, and ``MEETING_SUMMARY_DISABLED=1`` is a
  kill switch. It looks at presence only (``find_spec``), never imports or runs the candidate, and calls no network. When it is
  false at the END of a meeting no job is written and the reply honestly says nothing was queued: nothing waits in a backlog.
  Offline tests never rely on it: ``MeetingControl(summary=...)`` takes an injected hook (or None).
* ``OpenAIAnalysisAdapter`` implements the injected ``AnalysisAdapter`` protocol over the OpenAI Responses API with the EXISTING
  model configuration (``MEETING_SUMMARY_MODEL``, ``OPENAI_API_KEY``): a strict JSON-schema response, ``store=False``, no retry
  inside the SDK (the job ledger owns retries), a bounded timeout. The schema is the backend's ``ANALYSIS_SCHEMA`` (never modified);
  on the wire ONLY the string-length keywords are dropped (``wire_schema``, provider compatibility) while the strict backend
  validator keeps enforcing every bound. The returned value is the provider's schema-constrained object (decoded, never repaired
  or interpreted here).
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os

CANDIDATE_MODULE = 'meeting_ai.meeting_tools.summarize_meeting'
REQUEST_TIMEOUT = 120.0
MAX_OUTPUT_TOKENS = 16000


def candidate_installed():
    try:
        return importlib.util.find_spec(CANDIDATE_MODULE) is not None
    except (ImportError, ValueError):
        return False


def live_activation(env=None):
    env = os.environ if env is None else env
    return bool(env.get('MEETING_SUMMARY_DISABLED', '').strip() != '1' and env.get('OPENAI_API_KEY', '').strip()
                and env.get('VOICE_BOT_TOKEN', '').strip() and candidate_installed())


WIRE_UNSUPPORTED = ('minLength', 'maxLength')      # string-length keywords some strict structured-output endpoints refuse


def wire_schema(schema):
    """A deep copy of ``schema`` for the provider only, without the string-length keywords. The backend's validator
    (``contract.validate_analysis``: length bounds, exact keys, ids, evidence) is unchanged and still refuses anything out of bounds,
    and the schema the plugin passes (``ANALYSIS_SCHEMA``) is never modified. Only integer-valued keyword entries are dropped, so a
    property that happens to be NAMED like a keyword (its value is a schema object) is kept."""
    if isinstance(schema, dict):
        return {key: wire_schema(value) for key, value in schema.items()
                if not (key in WIRE_UNSUPPORTED and type(value) is int)}
    if isinstance(schema, list):
        return [wire_schema(item) for item in schema]
    return schema


class AdapterError(Exception):
    """A fixed code only (never provider text)."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


class OpenAIAnalysisAdapter:
    def __init__(self, client=None, model=None):
        from .openai import DEFAULT_MODEL
        self._client = client                    # tests inject a fake; production creates it on first use
        self.model = model or os.environ.get('MEETING_SUMMARY_MODEL') or DEFAULT_MODEL
        self.version = ('openai-responses:' + self.model)[:64]

    def _get_client(self):
        if self._client is None:
            if not os.environ.get('OPENAI_API_KEY', '').strip():
                raise AdapterError('MODEL_NOT_CONFIGURED')
            from openai import OpenAI
            self._client = OpenAI(timeout=REQUEST_TIMEOUT, max_retries=0)
        return self._client

    def _call(self, instructions, data, schema):
        response = self._get_client().responses.create(
            model=self.model, max_output_tokens=MAX_OUTPUT_TOKENS, store=False, instructions=instructions,
            input=json.dumps(data, ensure_ascii=False, sort_keys=True),
            text={'format': {'type': 'json_schema', 'name': 'meeting_analysis', 'schema': wire_schema(schema), 'strict': True}})
        if response.status != 'completed':
            raise AdapterError('MODEL_INCOMPLETE')
        for item in response.output:
            if item.type == 'message' and any(block.type == 'refusal' for block in item.content):
                raise AdapterError('MODEL_REFUSED')
        text = response.output_text
        if not isinstance(text, str) or not text.strip():
            raise AdapterError('MODEL_EMPTY')
        try:
            value = json.loads(text)                  # the provider's strict-schema JSON object, not prose
        except ValueError:
            raise AdapterError('MODEL_NOT_JSON') from None
        if type(value) is not dict:
            raise AdapterError('MODEL_NOT_JSON')
        return value

    async def complete(self, *, instructions, data, schema):
        return await asyncio.to_thread(self._call, instructions, data, schema)
