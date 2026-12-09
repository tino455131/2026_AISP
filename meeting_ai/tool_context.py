"""Immutable backend capabilities. Python adapters are trusted; models never build these."""
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from team_storage.tool_operations import BoundOperation, ExecutionScope
from team_storage.access_policy import SourceAccessResult
from team_storage.evidence import ProvenanceTracker

HISTORY_TOOL_NAME = 'get_current_channel_history'
ReadHistory = Callable[[], Awaitable[Sequence[Mapping[str, Any]]]]
OperationBinder = Callable[[ExecutionScope, int, str, dict], BoundOperation]


@dataclass(frozen=True)
class ToolContext:
    read_history: ReadHistory
    team_identity: Mapping[str, Any] | None = None
    execution: ExecutionScope | None = None
    allowed_tools: frozenset[str] = frozenset({HISTORY_TOOL_NAME})
    bind_operation: OperationBinder | None = None
    operation: BoundOperation | None = None
    check_execution: Callable[[ExecutionScope], None] | None = None
    authorize_sources: Callable[[tuple[str,...]], Awaitable[SourceAccessResult]] | None = None
    provenance: ProvenanceTracker | None = None
    capture_evidence: Callable[..., Awaitable[Any]] | None = None

    def __post_init__(self):
        if isinstance(self.allowed_tools, (str,bytes)):
            raise ValueError('allowed_tools must be a collection of tool names')
        object.__setattr__(self, 'allowed_tools', frozenset(self.allowed_tools))
        if self.team_identity is not None:
            # Current identity metadata consists only of scalar state/id/version values.
            if any(not isinstance(value, (str,int,bool,type(None))) for value in self.team_identity.values()):
                raise ValueError('Team identity metadata must contain only scalars')
            object.__setattr__(self, 'team_identity', MappingProxyType(dict(self.team_identity)))
