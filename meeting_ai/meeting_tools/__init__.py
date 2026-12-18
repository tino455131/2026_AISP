"""P28-A: shared prerequisites for TOOL03 (``summarize_meeting``) -- NOT a tool registry, NOT a chat capability.

Layout (all backend-owned; the teammate adds exactly ONE file, ``summarize_meeting.py``, exporting
``async def analyze(inputs, adapter)``):

* ``contract``  -- immutable input DTOs, the typed output (``MeetingAnalysis``), the JSON schema and the strict structural
                   validator. Pure: no storage, no network, no clock.
* ``snapshot``  -- builds one trusted, version-pinned snapshot from a P27 ENDED meeting (``meetings.meeting_inputs``) and the
                   P52 task catalog (``task_services.task_catalog``) of exactly one source.
* ``adapter``   -- the injected LLM adapter protocol and the recording wrapper (adapter version, model input, output evidence).
* ``loader``    -- fixed optional import of the single candidate file plus its static guard; fails closed.
* ``runtime``   -- the opt-in orchestration (``MeetingAnalysisRuntime``); writes NOTHING.
* ``acceptance``-- offline acceptance (``python -m meeting_ai.meeting_tools.acceptance [--candidate PATH]``).

This package is intentionally NOT imported by any tool registry, router or chat module, so a user conversation can neither
discover nor invoke it. A trusted controller (P28-C) constructs ``MeetingAnalysisRuntime(store, enabled=True)`` after P27 ended the
meeting and calls ``analyze(scope, authorize, meeting_id, adapter)`` with its async LIVE access provider; authorization is fetched
again after the model call, before anything is returned. Handoff: ``docs/tool03-handoff.md``; wrapper: ``meeting_ai.check_summarize_meeting``.
Language understanding (intent, paraphrase, negation, names, dates, cross-message references) belongs to the model alone; the
backend only checks structure, trusted ids, exact identifiers, versions and scopes.
"""
