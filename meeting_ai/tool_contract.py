"""Versioned contracts for trusted Python tool modules, never model authority."""
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal
import json
import inspect

from pydantic import BaseModel, ConfigDict

from team_storage.common import ErrorCode

CONTRACT_VERSION = 1
MAX_RESULT_CHARS = 64_000
TERMINAL_STATUSES = frozenset({'awaiting_confirmation', 'needs_clarification', 'queued', 'error'})


class ToolArguments(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)


class InvalidToolCall(ValueError):
    def __init__(self, message, error_code=ErrorCode.INVALID_ARGUMENT):
        self.error_code = str(error_code)
        super().__init__(message)


@dataclass(frozen=True)
class ToolResult:
    status: Literal['completed', 'awaiting_confirmation', 'needs_clarification', 'queued', 'error']
    data: dict = field(default_factory=dict)
    error_code: str | None = None
    resource_ids: tuple[str, ...] = field(default=(), repr=False)

    def __post_init__(self):
        if self.status not in {'completed'} | TERMINAL_STATUSES or not isinstance(self.data, dict):
            raise ValueError('Invalid tool result')
        if self.status == 'error':
            if self.data or self.resource_ids or self.error_code not in {str(c) for c in ErrorCode} | {'UPSTREAM_UNAVAILABLE', 'TIMED_OUT'}:
                raise ValueError('Invalid error result')
        elif self.error_code is not None:
            raise ValueError('Unexpected error code')
        if isinstance(self.resource_ids, str) or any(not isinstance(r, str) or not r for r in self.resource_ids):
            raise ValueError('Invalid result resource reference')
        object.__setattr__(self, 'resource_ids', tuple(sorted(set(self.resource_ids))))
        # Check serializability and size now; no repr, exceptions or provider objects in results.
        self.to_wire()

    def to_wire(self):
        wire = {'status': self.status, 'data': self.data, 'error_code': self.error_code}
        encoded = json.dumps(wire, ensure_ascii=False, allow_nan=False)
        if len(encoded) > MAX_RESULT_CHARS:
            raise ValueError('Tool result size exceeded')
        return json.loads(encoded)


@dataclass(frozen=True)
class Tool:
    description: str
    arguments: type[ToolArguments]
    handler: Callable[[Any, Any], Awaitable[ToolResult]]
    effect: str = 'read'
    retry_safe: bool = False
    actor_kinds: frozenset[str] = frozenset({'user'})
    requires: tuple[tuple[str, int], ...] = ()
    modes: frozenset[str] = frozenset({'direct'})
    contract_version: int = 0  # Compatibility only; the package loader always sets v1.

    def __post_init__(self):
        object.__setattr__(self, 'actor_kinds', frozenset(self.actor_kinds))
        object.__setattr__(self, 'modes', frozenset(self.modes))
        object.__setattr__(self, 'requires', tuple((name, version) for name, version in self.requires))
        if (self.effect not in ('read', 'write') or not self.actor_kinds
                or self.actor_kinds - {'user', 'scheduler'} or not isinstance(self.retry_safe, bool)
                or not self.modes or self.modes - {'direct', 'ptc'}):
            raise ValueError('Invalid backend tool policy')

    def definition(self, name):
        return {'type': 'function', 'name': name, 'description': self.description,
                'parameters': self.arguments.model_json_schema(), 'strict': True}


@dataclass(frozen=True)
class ToolModule:
    name: str
    tool: Tool
    contract_version: int = CONTRACT_VERSION


@dataclass(frozen=True)
class Service:
    version: int
    effect: Literal['read', 'write']
    handler: Callable[..., Awaitable[ToolResult]]
    resource_results: bool = True
    private_control: bool = False  # Trusted fixed-preview/draft service only; never a model argument.

    def __post_init__(self):
        if (type(self.version) is not int or self.version < 1 or self.effect not in ('read', 'write')
                or not inspect.iscoroutinefunction(self.handler) or type(self.resource_results) is not bool
                or type(self.private_control) is not bool
                or (self.private_control and (self.effect!='write' or not self.resource_results))):
            raise ValueError('Invalid trusted service')
