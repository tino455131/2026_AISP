"""Injected LLM adapter boundary for TOOL03 (no provider, no network, no SDK in P28-A).

The candidate (``summarize_meeting.analyze(inputs, adapter)``) only ever talks to a ``RecordingAdapter``. It may choose the
``instructions`` text (that is the teammate's model prompt), but ``data`` MUST be exactly ``inputs.model_input()`` and ``schema``
exactly ``ANALYSIS_SCHEMA``: the model input is backend-owned. The wrapper records factual evidence for every call -- adapter
version, input digest, output digest -- so a later phase can show which model input produced which structured output.

The adapter returns an already-decoded STRUCTURED object (a provider's schema-constrained output). The backend never parses
model prose; an adapter that returns anything but a JSON-able dict is refused.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from team_storage.common import canonical, digest
from .contract import (ANALYSIS_SCHEMA, MEMBER_NOTE, ROUTE_NOTE, ROUTED_ANALYSIS_SCHEMA, MeetingAnalysisError, MeetingInputs,
                       _text_ok)

MAX_CALLS = 2                 # one analysis + at most one retry/repair; a candidate cannot loop on the model
MAX_INSTRUCTIONS = 20_000
MAX_VERSION = 64


@runtime_checkable
class AnalysisAdapter(Protocol):
    """What a real adapter (a later phase) and the offline fakes implement."""
    version: str

    async def complete(self, *, instructions: str, data: dict, schema: dict) -> dict:
        """Return the model's structured output for ``schema`` (a decoded JSON object)."""


@dataclass(frozen=True)
class CallRecord:
    adapter_version: str
    input_digest: str
    output_digest: str | None     # None: the adapter raised or returned an unusable value


@dataclass(frozen=True)
class AnalysisReceipt:
    """Factual, side-effect-free evidence of one analysis. Nothing here is persisted by P28-A."""
    snapshot_id: str
    adapter_version: str | None
    calls: tuple
    model_called: bool
    output_digest: str | None     # digest of the structured output the final analysis equals (None when no model call)


def adapter_version_of(adapter):
    version = getattr(adapter, 'version', None)
    if not _text_ok(version, MAX_VERSION) or '\n' in version or not callable(getattr(adapter, 'complete', None)) \
            or not asyncio.iscoroutinefunction(adapter.complete):
        raise MeetingAnalysisError('ADAPTER_INVALID', 'version/complete')
    return version


class RecordingAdapter:
    def __init__(self, inner, inputs: MeetingInputs, *, max_calls=MAX_CALLS, retain_payloads=False, routed=False, members=False):
        self._inner = inner
        self._routed = routed is True
        self._members = members is True
        self.version = adapter_version_of(inner)
        self._data = canonical(inputs.model_input())
        self._schema = canonical(ANALYSIS_SCHEMA)
        # P62: exactly two (data, schema) PAIRS are the trusted request: the v3 pair every earlier candidate uses and the opt-in routed
        # v4 pair. Mixing them (v3 data with the v4 schema or the reverse) is refused like any other altered input.
        self._pairs = ((self._data, self._schema),
                       (canonical(inputs.model_input(routed=True)), canonical(ROUTED_ANALYSIS_SCHEMA)))
        if self._members:
            # Member Context (opt-in, backend-owned): the SAME two requests plus the member fields / verified operations / guidance note.
            # The installed candidate is not edited either: its v3 request is replaced by pair 2 (or 3 when routed), see ``complete``.
            self._pairs += ((canonical(inputs.model_input(members=True)), self._schema),
                            (canonical(inputs.model_input(routed=True, members=True)), canonical(ROUTED_ANALYSIS_SCHEMA)))
        self._max = max_calls
        self.calls = []
        self._outputs = {}                    # output digest -> True (only digests; the output stays with the candidate)
        self.payloads = [] if retain_payloads else None

    async def complete(self, *, instructions, data, schema):
        if len(self.calls) >= self._max:
            raise MeetingAnalysisError('ADAPTER_BUDGET')
        if not _text_ok(instructions, MAX_INSTRUCTIONS):
            raise MeetingAnalysisError('ADAPTER_INVALID', 'instructions')
        try:
            data_text, schema_text = canonical(data), canonical(schema)
        except (TypeError, ValueError):
            raise MeetingAnalysisError('ADAPTER_INVALID', 'data/schema') from None
        if data_text not in {pair[0] for pair in self._pairs}:
            raise MeetingAnalysisError('ADAPTER_INVALID', 'data is not the trusted model input')
        if (data_text, schema_text) not in self._pairs:
            raise MeetingAnalysisError('ADAPTER_INVALID', 'schema is not the analysis schema')
        sent, notes, target = (data_text, schema_text), (), None
        if sent == self._pairs[0] and (self._routed or self._members):
            # P62: the installed (v3) candidate is NOT edited. The backend, which owns the model input, issues the routed v4 request in
            # its place (same data + route note, the routed schema) and appends the route note to the candidate's own instructions.
            # Member Context: likewise the members variant (people names/roles, verified operations) and its guidance, for v3 and v4.
            target = (3 if self._routed else 2) if self._members else 1
            notes = ((ROUTE_NOTE,) if self._routed else ()) + ((MEMBER_NOTE,) if self._members else ())
        elif self._members and sent == self._pairs[1]:
            # a candidate that already asks for the routed v4 request gets the members variant of THAT request (its route note is its own)
            target, notes = 3, (MEMBER_NOTE,)
        if target is not None:
            data_text, schema_text = self._pairs[target]
            for add in notes:
                if _text_ok(instructions + '\n\n' + add, MAX_INSTRUCTIONS):
                    instructions += '\n\n' + add
        input_digest = digest({'instructions': instructions, 'data': json.loads(data_text), 'schema': json.loads(schema_text)})
        index = len(self.calls)
        self.calls.append(CallRecord(self.version, input_digest, None))
        try:
            output = await self._inner.complete(instructions=instructions, data=json.loads(data_text), schema=json.loads(schema_text))
        except (asyncio.CancelledError, MeetingAnalysisError):
            raise
        except Exception:                                    # the type/message of a provider error never enters our result
            raise MeetingAnalysisError('ADAPTER_FAILED') from None
        try:
            text = canonical(output)
            wire = json.loads(text)
        except (TypeError, ValueError):
            raise MeetingAnalysisError('ADAPTER_INVALID', 'output not JSON') from None
        if type(output) is not dict or type(wire) is not dict:
            raise MeetingAnalysisError('ADAPTER_INVALID', 'output not an object')
        output_digest = digest(wire)
        self.calls[index] = CallRecord(self.version, input_digest, output_digest)
        self._outputs[output_digest] = True
        if self.payloads is not None:
            self.payloads.append({'instructions': instructions, 'data': json.loads(data_text), 'output': wire})
        return json.loads(text)

    def produced(self, wire):
        """True when ``wire`` is exactly (canonical-equal to) a structured output this adapter really returned."""
        try:
            return digest(wire) in self._outputs
        except (TypeError, ValueError):
            return False

    def receipt(self, snapshot_id, wire=None):
        return AnalysisReceipt(snapshot_id, self.version, tuple(self.calls), bool(self.calls),
                               digest(wire) if wire is not None else None)


__all__ = ['AnalysisAdapter', 'AnalysisReceipt', 'CallRecord', 'MAX_CALLS', 'RecordingAdapter', 'adapter_version_of']
