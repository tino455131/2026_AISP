"""Opt-in, read-only runtime that runs the TOOL03 candidate over ONE trusted meeting snapshot (P28-A).

Not a tool, not in any registry, never reachable from user chat: a trusted controller (P28-C, later) constructs
``MeetingAnalysisRuntime(store, enabled=True)`` AFTER P27 ended the meeting and calls ``analyze(scope, authorize, meeting_id,
adapter)``. The caller (not a model argument) picks scope and meeting id; ``authorize`` is the request's async LIVE access
provider (``async def authorize(source_ids) -> SourceAccessResult``, e.g. ``ToolContext.authorize_sources``). This module writes
nothing (no DB row, no artifact, no delivery, no task) and calls no model API itself: the model is the injected adapter.

Pipeline: live authorization -> build snapshot (fail closed on ACL / not ended / truncated / stale) -> candidate
``analyze(inputs, recording_adapter)`` -> the returned value must be canonical-equal to a structured output the adapter REALLY
returned (the candidate cannot invent tasks) -> strict structural validation against the snapshot -> a SECOND live authorization
(a fresh ``authorize`` call, never the first grant) and a rebuild that must equal the snapshot, BEFORE anything is returned. A
revoked or unverifiable grant, a lost actor/bot permission or any change of the source in flight rejects the result. The empty
(no-model-call) meeting goes through the same final check.
"""
from __future__ import annotations

import asyncio
import inspect
import json
from dataclasses import dataclass

from team_storage import meetings
from team_storage.access_policy import SourceAccessResult
from team_storage.common import canonical
from .adapter import AnalysisReceipt, RecordingAdapter
from .contract import MeetingAnalysis, MeetingAnalysisError, TrustedSnapshot, validate_analysis
from .loader import Candidate, load_fixed
from .snapshot import build_snapshot, require_current

DEFAULT_TIMEOUT = 180.0


@dataclass(frozen=True)
class AnalysisResult:
    analysis: MeetingAnalysis
    receipt: AnalysisReceipt
    snapshot: TrustedSnapshot       # backend-held: trusted ids / pins for a later phase to revalidate LIVE before any write


class MeetingAnalysisRuntime:
    READ_ONLY = True

    def __init__(self, store, *, enabled=False, loader=load_fixed, timeout=DEFAULT_TIMEOUT, bot_user_ids=(),
                 limit=meetings.INPUT_LIMIT, retain_payloads=False, routed=False):
        self._store, self._enabled, self._loader = store, enabled is True, loader
        self._routed = routed is True                                # P62: the backend issues the routed (v4) request for the candidate
        self._timeout, self._bots, self._limit, self._retain = timeout, tuple(bot_user_ids), limit, retain_payloads

    async def _grant(self, authorize, scope):
        """ONE fresh live authorization for exactly the scope's sources; any error/unknown result fails closed."""
        try:
            pending = authorize(tuple(scope.source_ids))
            if not inspect.isawaitable(pending):
                raise TypeError('authorize must be async')
            grant = await asyncio.wait_for(pending, self._timeout)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise MeetingAnalysisError('ACCESS_UNVERIFIED') from None
        if type(grant) is not SourceAccessResult:
            raise MeetingAnalysisError('ACCESS_UNVERIFIED')
        return grant

    async def analyze(self, scope, authorize, meeting_id, adapter, *, candidate=None):
        if not self._enabled:
            raise MeetingAnalysisError('NOT_ENABLED')
        if not callable(authorize):
            raise MeetingAnalysisError('ACCESS_UNVERIFIED')
        candidate = candidate or self._loader()                      # fail closed: CANDIDATE_MISSING / CANDIDATE_INVALID
        if not isinstance(candidate, Candidate):
            raise MeetingAnalysisError('CANDIDATE_INVALID', 'loader result')
        grant = await self._grant(authorize, scope)
        snapshot = await asyncio.to_thread(build_snapshot, self._store, scope, grant, meeting_id,
                                           bot_user_ids=self._bots, limit=self._limit)
        inputs = snapshot.inputs
        if not inputs.lines:                                         # nothing was said: no model call, nothing to interpret
            outcome = AnalysisResult(MeetingAnalysis(snapshot.snapshot_id, '', (), ()),
                                     AnalysisReceipt(snapshot.snapshot_id, None, (), False, None), snapshot)
        else:
            recording = RecordingAdapter(adapter, inputs, retain_payloads=self._retain, routed=self._routed)
            try:
                returned = await asyncio.wait_for(candidate.analyze(inputs, recording), self._timeout)
            except MeetingAnalysisError:
                raise
            except asyncio.TimeoutError:
                raise MeetingAnalysisError('TIMED_OUT') from None
            except Exception as exc:
                raise MeetingAnalysisError('CANDIDATE_FAILED', type(exc).__name__) from None
            wire = self._wire(returned)
            if not recording.produced(wire):
                raise MeetingAnalysisError('OUTPUT_NOT_FROM_MODEL')
            outcome = AnalysisResult(validate_analysis(wire, snapshot), recording.receipt(snapshot.snapshot_id, wire), snapshot)
        # Authorization is re-fetched AFTER the (possibly long) model call and BEFORE returning: never the first grant.
        fresh = await self._grant(authorize, scope)
        await asyncio.to_thread(require_current, self._store, scope, fresh, snapshot, bot_user_ids=self._bots, limit=self._limit)
        return outcome

    @staticmethod
    def _wire(returned):
        if isinstance(returned, MeetingAnalysis):
            returned = returned.to_wire()
        if type(returned) is not dict:
            raise MeetingAnalysisError('OUTPUT_INVALID', '$')
        try:
            return json.loads(canonical(returned))
        except (TypeError, ValueError):
            raise MeetingAnalysisError('OUTPUT_INVALID', '$') from None
