"""Immutable backend capabilities. Python adapters are trusted; models never build these."""
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
import asyncio
from types import MappingProxyType
from typing import Any

from team_storage.tool_operations import BoundOperation, ExecutionScope
from team_storage.access_policy import SourceAccessResult
from team_storage.evidence import ProvenanceTracker, ProjectSnapshot
from team_storage.common import StorageError
from team_storage.tool_plan import ToolPlan
from .tool_contract import Service, ToolResult
from .tool_registry import ToolRegistry
from .task_resolution_runtime import BoundTaskResolver

HISTORY_TOOL_NAME = 'get_current_channel_history'
ReadHistory = Callable[[], Awaitable[Sequence[Mapping[str, Any]]]]
OperationBinder = Callable[[ExecutionScope, int, str, dict], BoundOperation]


@dataclass(frozen=True)
class WriteInvocation:
    execution: ExecutionScope
    operation: BoundOperation
    provenance: ProjectSnapshot


@dataclass
class WriteBudget:
    used: bool = False


@dataclass(frozen=True)
class PrivateAudience:
    execution: ExecutionScope
    provenance: ProvenanceTracker = field(repr=False,compare=False)

    def __post_init__(self):
        if (not isinstance(self.execution,ExecutionScope) or self.execution.actor_kind!='user'
                or not isinstance(self.provenance,ProvenanceTracker) or self.provenance.team_id!=self.execution.team_id):
            raise ValueError('Private audience requires a trusted human execution')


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
    capture_message: Callable[..., Awaitable[Any]] | None = field(default=None,repr=False)
    registry: ToolRegistry | None = None
    mode: str = 'direct'
    services: Mapping[str, Service] = field(default_factory=dict, repr=False)
    service_names: frozenset[str] = frozenset()
    observe_resources: Callable[..., Awaitable[None]] | None = None
    plan: ToolPlan | None = None
    planned_step: str | None = None
    resolve_operation: Callable[..., int] | None = None
    execution_lock: Any = field(default_factory=asyncio.Lock, repr=False, compare=False)
    capability_scope: ExecutionScope | None = field(default=None,repr=False)
    capability_provenance: Any = field(default=None,repr=False,compare=False)
    scoped_history: Callable[..., Awaitable[Any]] | None = field(default=None,repr=False)
    _history_reader: Any = field(default=None,repr=False,compare=False)
    _write_budget: WriteBudget | None = field(default=None,repr=False,compare=False)
    _reader_lineage: Any = field(default_factory=object,repr=False,compare=False)
    core_prompt: str | None = field(default=None,repr=False)
    load_conversation: Callable[..., Awaitable[Any]] | None = field(default=None,repr=False)
    # Trusted-ingress opt-in only (production DM/channel Q&A): the same scoped reader, called at
    # most once before the first route. Standalone tools/tests leave it None (lazy behavior).
    preload_conversation: Callable[..., Awaitable[Any]] | None = field(default=None,repr=False,compare=False)
    private_audience: PrivateAudience | None = field(default=None,repr=False)
    # P15 trusted-Python capability only; not a registry service or model tool.
    task_resolver: BoundTaskResolver | None = field(default=None,repr=False,compare=False)
    # Trusted backend dialogue hook (not a model tool): question -> {'text','outcome'}.
    # It renders catalog help and binds it to a verified workflow only inside the DM ingress.
    # P50: it receives the model's STRUCTURED selection (mode/fields/question_numbers), never the user's sentence.
    settings_help: Callable[[Mapping[str, Any]], Awaitable[Mapping[str, Any]]] | None = field(default=None,repr=False,compare=False)
    # P50 trusted DM-ingress hook behind the native ``conversation_control`` tool: action ('pause'|'resume') -> backend text.
    # The ingress validates the model's choice against verified focus state; never offered outside the DM ingress.
    conversation_control: Callable[[str], Awaitable[str]] | None = field(default=None,repr=False,compare=False)
    # P27 trusted public-channel hook behind the native ``start_text_meeting`` / ``end_text_meeting`` tools (meeting_runtime):
    # action ('start'|'end') -> backend-authored reply text. Bound to ONE verified message event/source; never a model argument.
    meeting_control: Callable[[str], Awaitable[str]] | None = field(default=None,repr=False,compare=False)
    # P45 trusted backend opt-in (never a model tool): provenance -> rows of AUTHORIZED task candidates for this actor/scope.
    # Called at most once per request, only after a fresh live source grant; None (default) means no candidates exist.
    load_task_candidates: Callable[..., Awaitable[Any]] | None = field(default=None,repr=False,compare=False)
    # Optional request-scoped collector (conversation_context.CandidatePins) the SAME opt-in supplies: it receives the backend-only
    # pins of the shown state block (never the prompt) and re-verifies scope + live grant when a trusted consumer resolves a ref.
    task_candidate_pins: Any = field(default=None,repr=False,compare=False)
    # P60 trusted ingress opt-in (never a model tool; public same-source mention/reply only): (tracker, live grant) -> the read-only facts
    # of the published meeting posts / open proposals / pending meeting questions of THIS source (team_storage.work_context). Called at most
    # once per request, inside ``_task_state`` after its fresh grant. ``work_item_pins`` (conversation_context.WorkPins) is the SEPARATE
    # request-local backend-only holder of the refs it shows, so the task pins are never touched. None (default) = no work context.
    load_work_context: Callable[..., Awaitable[Any]] | None = field(default=None,repr=False,compare=False)
    work_item_pins: Any = field(default=None,repr=False,compare=False)
    # Trusted ingress hook (never a model tool): task_services.TaskBinder. ask_channel.run calls it AFTER the P44 extension step to
    # offer TOOL06/07/08/10 for an unbound request; it also keeps the request-local previews/refs/cursors. None = no task tools.
    task_binder: Any = field(default=None,repr=False,compare=False)
    # Shared per-request Member Context (meeting_ai.member_context). ``load_member_context`` is a trusted ingress opt-in (never a model
    # tool): ``async (extra_ids) -> MemberContext | None``, called at most once per request after the task state. The context it returns
    # lists ONLY bounded authorized humans for the model; ``member_pins`` is the request-local, backend-only holder of the exact
    # ref -> user id mapping (never shown, redeemed only for this scope). None (default) = no member context (legacy behaviour).
    load_member_context: Callable[..., Awaitable[Any]] | None = field(default=None,repr=False,compare=False)
    member_pins: Any = field(default=None,repr=False,compare=False)

    def require_capabilities(self):
        if self.execution!=self.capability_scope:
            raise StorageError('INVALID_EVIDENCE')
        if self.private_audience is not None and (self.private_audience.execution!=self.execution
                or self.private_audience.provenance is not self.provenance):
            raise StorageError('INVALID_EVIDENCE')
        if (self.capability_provenance is not None and self.capability_provenance.snapshot().private_owner_ids
                and self.provenance is not self.capability_provenance):
            raise StorageError('INVALID_EVIDENCE')
        if self.provenance is not None and self.execution is not None and self.provenance.team_id!=self.execution.team_id:
            raise StorageError('INVALID_EVIDENCE')

    async def capture_evidence(self,source_id,message_id,**kwargs):
        self.require_capabilities()
        if self.capture_message is None or self.execution is None or self.provenance is None or self.authorize_sources is None:
            raise StorageError('TOOL_NOT_AVAILABLE')
        return await self.capture_message(self.execution,self.provenance,self.authorize_sources,source_id,message_id,**kwargs)

    async def resolve_task_fields(self,owner_reference,deadline_text,*,slot):
        """Returns a view, never write authority; the resolver asserts its bound scope/tracker/ACL."""
        self.require_capabilities()
        if self.task_resolver is None or self.execution is None or self.provenance is None:
            raise StorageError('TOOL_NOT_AVAILABLE')
        return await self.task_resolver.resolve(self.execution,self.provenance,self.authorize_sources,
                                                owner_reference,deadline_text,slot=slot)

    async def track_result(self, result):
        self.require_capabilities()
        if not isinstance(result, ToolResult):
            raise ValueError('Service must return ToolResult')
        if result.resource_ids:
            if self.observe_resources is None or self.provenance is None or self.execution is None or self.authorize_sources is None:
                raise StorageError('INVALID_EVIDENCE')
            await self.observe_resources(self.execution,self.provenance,self.authorize_sources,result.resource_ids,
                                         audience=self.private_audience)
        result.to_wire()
        return result

    async def invoke_service(self, name, payload):
        self.require_capabilities()
        if name not in self.service_names or name not in self.services:
            raise StorageError('TOOL_NOT_AVAILABLE')
        service = self.services[name]
        if service.effect == 'write':
            if self.operation is None or self.execution is None or self.provenance is None:
                raise StorageError('INVALID_EVIDENCE')
            snapshot = self.provenance.snapshot()
            if snapshot.team_id != self.execution.team_id:
                raise StorageError('INVALID_EVIDENCE')
            if snapshot.private_owner_ids and not service.private_control:
                raise StorageError('INVALID_EVIDENCE')
            if self._write_budget is None or self._write_budget.used:
                raise StorageError('TOOL_NOT_AVAILABLE')
            self._write_budget.used=True
            invocation = WriteInvocation(self.execution, self.operation, snapshot)
        else:
            invocation = self
        # A service sees backend scope and immutable snapshot separately from payload.
        result = await service.handler(invocation, payload)
        if not isinstance(result,ToolResult) or (service.resource_results and result.status!='error' and not result.resource_ids):
            raise StorageError('INVALID_EVIDENCE')
        return await self.track_result(result)

    def __post_init__(self):
        reader_lineage=getattr(self.read_history,'__dict__',{}).get('_tool_context_lineage')
        if ((self._history_reader is None and reader_lineage is not None)
                or (self._history_reader is not None and reader_lineage is not self._reader_lineage)):
            raise ValueError('Rebuild the context or replace scoped_history; read_history replacement is unsupported')
        if self.registry is not None and not isinstance(self.registry,ToolRegistry):
            raise ValueError('A validated ToolRegistry is required')
        if self.task_resolver is not None and not isinstance(self.task_resolver,BoundTaskResolver):
            raise ValueError('task_resolver must come from TaskResolutionRuntime.bind()')
        if self.capability_scope is None:object.__setattr__(self,'capability_scope',self.execution)
        if self.capability_provenance is None:object.__setattr__(self,'capability_provenance',self.provenance)
        if self._history_reader is None:object.__setattr__(self,'_history_reader',self.read_history)
        async def read():
            self.require_capabilities()
            if self.scoped_history is not None:return await self.scoped_history(self.provenance)
            if self.provenance is not self.capability_provenance:raise StorageError('INVALID_EVIDENCE')
            return await self._history_reader()
        read._tool_context_lineage=self._reader_lineage
        object.__setattr__(self,'read_history',read)
        if isinstance(self.allowed_tools, (str,bytes)):
            raise ValueError('allowed_tools must be a collection of tool names')
        object.__setattr__(self, 'allowed_tools', frozenset(self.allowed_tools))
        object.__setattr__(self, 'services', MappingProxyType(dict(self.services)))
        object.__setattr__(self, 'service_names', frozenset(self.service_names))
        if self.mode not in ('direct', 'ptc') or any(not isinstance(s, Service) for s in self.services.values()):
            raise ValueError('Invalid backend mode or services')
        if self.team_identity is not None:
            # Current identity metadata consists only of scalar state/id/version values.
            if any(not isinstance(value, (str,int,bool,type(None))) for value in self.team_identity.values()):
                raise ValueError('Team identity metadata must contain only scalars')
            object.__setattr__(self, 'team_identity', MappingProxyType(dict(self.team_identity)))
