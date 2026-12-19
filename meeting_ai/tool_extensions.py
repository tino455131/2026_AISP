"""P44 central policy for one-file ToolModule extensions (reviewed, trusted Python; NOT a sandbox).

Author notes
------------
* Add ONE ``.py`` file to ``meeting_ai/extension_tools/`` that exports ``TOOL = ToolModule(name, Tool(...))``
  (see ``meeting_ai/tool_examples/count_discussion.py``). No prompt, router or entry-point edit is needed.
* A read module is offered by the native tool loop (no extra model call, no classifier) only when the final
  trusted context already allows channel history, has a valid user execution scope, a source verifier, a live ACL
  checker and a provenance tracker. Read data comes from ``context.read_history()`` (scoped, ACL checked, tracked)
  or from a backend-bound read ``Service`` named in ``requires``.
* Services are bound ONLY by the backend ``ExtensionPolicy``; a module never builds or names a new service.
* A write module must be preapproved by name in ``ExtensionPolicy.write_tools``. ``extend_context`` never offers it;
  only a trusted workflow that owns a saved plan may call ``enable_planned_write``. Default: no write exposed.
* Any violation (bad/non-strict schema, unknown or mismatched service version/effect, duplicate or native/local
  name, actor/mode outside policy, unapproved write, over-long description, import error) rejects the WHOLE package
  atomically; the caller keeps the unchanged base registry. Settings/task registries are never altered.
"""
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
import logging

from team_storage.common import StorageError, digest
from team_storage.tool_plan import ToolPlan, _plan_id
from .tool_context import HISTORY_TOOL_NAME, ToolContext
from .task_contract import TASK_SERVICE_NAMES    # TOOL06/07/08/10 services: backend-only, never claimable by an extension
from .tool_contract import Service
from .tool_registry import RegistryError, ToolRegistry, load_registry
from .tools import DEFAULT_REGISTRY

PACKAGE = 'meeting_ai.extension_tools'
MAX_DESCRIPTION = 600
# Backend-authored native functions offered next to registry tools by the channel/DM loop (ask_channel._local_tools).
# The native task functions ``assign_task`` / ``create_task_proposal`` are reserved through BACKEND_TOOL_NAMES below.
LOCAL_TOOL_NAMES = frozenset({'conversation_context', 'capabilities', 'settings_help', 'team_identity'})
# Backend-owned names are reserved ALWAYS: whether or not their workflow/registry is bound, and while P40 stays
# disabled. spec.md TOOL01-TOOL11 (not-yet-enabled tools included) and the services behind TOOL01/02/04/05.
BACKEND_TOOL_NAMES = frozenset({
    HISTORY_TOOL_NAME, 'draft_team_settings', 'apply_team_settings', 'summarize_meeting', 'create_task_proposal',
    'assign_task', 'update_task', 'record_task_progress', 'get_task_progress', 'request_task_followup',
    'list_tasks', 'search_project_history', 'get_team_setting'})   # get_team_setting = P40/TOOL12, never enabled here
BACKEND_SERVICE_NAMES = frozenset({'team_settings_draft', 'team_settings_apply', 'task_proposal_write',
                                   'task_assignment_write', 'team_settings_read'})
IMPLICIT_DM_WORKFLOW = 'team_settings_draft'
ALWAYS_RESERVED = LOCAL_TOOL_NAMES | BACKEND_TOOL_NAMES


@dataclass(frozen=True)
class ExtensionPolicy:
    package: str = PACKAGE
    services: Mapping[str, Service] = field(default_factory=dict)        # backend-bound services (read and write)
    write_tools: frozenset = frozenset()                                  # preapproved write module names
    actor_kinds: frozenset = frozenset({'user'})
    modes: frozenset = frozenset({'direct'})                              # 'ptc' only when explicitly granted
    reserved_names: frozenset = ALWAYS_RESERVED                           # extra names only; ALWAYS_RESERVED is forced in
    private_services: bool = False                                        # service-backed reads in a private DM

    def __post_init__(self):
        services = dict(self.services)
        write_tools = frozenset(self.write_tools)
        if (not isinstance(self.package, str) or not self.package
                or any(not isinstance(n, str) or not isinstance(s, Service) for n, s in services.items())
                or set(services) & (BACKEND_SERVICE_NAMES | TASK_SERVICE_NAMES) or write_tools & ALWAYS_RESERVED
                or not set(self.actor_kinds) <= {'user', 'scheduler'} or not set(self.modes) <= {'direct', 'ptc'}):
            raise ValueError('Invalid extension policy')
        object.__setattr__(self, 'services', MappingProxyType(services))
        for name in ('write_tools', 'actor_kinds', 'modes'):
            object.__setattr__(self, name, frozenset(getattr(self, name)))
        object.__setattr__(self, 'reserved_names', frozenset(self.reserved_names) | ALWAYS_RESERVED)


DEFAULT_POLICY = ExtensionPolicy()


@dataclass(frozen=True)
class ExtensionCatalog:
    base: ToolRegistry
    registry: ToolRegistry
    policy: ExtensionPolicy
    read_tools: frozenset = frozenset()
    write_tools: frozenset = frozenset()   # loaded and preapproved; never offered by extend_context


def _validate(policy, base, registry):
    new = {name: tool for name, tool in registry.tools.items() if name not in base.tools}
    for name, tool in new.items():
        if (name in policy.reserved_names or len(tool.description) > MAX_DESCRIPTION
                or not tool.actor_kinds <= policy.actor_kinds or not tool.modes <= policy.modes
                or any(n not in policy.services or policy.services[n].version != v for n, v in tool.requires)):
            raise RegistryError('Extension outside backend policy: ' + name)
        kinds = {policy.services[n].effect for n, _ in tool.requires}
        if tool.effect == 'read':
            if 'write' in kinds:
                raise RegistryError('Read extension requires a write service: ' + name)
        elif name not in policy.write_tools or 'write' not in kinds:
            raise RegistryError('Write extension is not preapproved: ' + name)
    return new


def build_catalog(policy, base):
    """Atomically load the policy package over ``base``; any failure returns an empty catalog over ``base``."""
    empty = ExtensionCatalog(base, base, policy)
    try:
        table = {}
        for tool in base.tools.values():
            for name, version in tool.requires:
                if table.setdefault(name, version) != version:
                    raise RegistryError('Conflicting base service versions')
        for name, service in policy.services.items():
            if name in table:
                raise RegistryError('Policy service collides with a base service')
            table[name] = (service.version, service.effect)
        registry = load_registry(policy.package, base=base, service_versions=table)
        new = _validate(policy, base, registry)
    except Exception:
        logging.warning('[extensions] disabled: invalid module contract')
        return empty
    if not new:
        return empty
    return ExtensionCatalog(base, registry, policy,
                            frozenset(n for n, t in new.items() if t.effect == 'read'),
                            frozenset(n for n, t in new.items() if t.effect == 'write'))


def _implicit_dm_draft(context, requester):
    """Normal leader DM chat on a live channel: ask_dm always saves the draft plan, but nothing is bound to a draft."""
    scope, plan, asked = context.execution, context.plan, requester or {}
    return (isinstance(plan, ToolPlan) and context.planned_step is None and context.operation is None
            and plan.workflow == IMPLICIT_DM_WORKFLOW and {c.tool_name for c in plan.calls} == {'draft_team_settings'}
            and plan.scope_digest == digest(scope.binding()) and plan.id == _plan_id(scope, plan.workflow)
            and context.private_audience is not None and set(context.services) == {'team_settings_draft'}
            and bool(asked.get('source_channel_id')) and asked.get('delivery') == 'private'
            and not any(asked.get(k) for k in ('settings_reply', 'settings_questions', 'task_command')))


def extend_context(context, policy=DEFAULT_POLICY, catalog=None, requester=None):
    """Final-context hook: offer approved READ modules only; every other binding is preserved unchanged."""
    base = context.registry or DEFAULT_REGISTRY
    if catalog is not None and (catalog.policy is not policy or base not in (catalog.base, catalog.registry)):
        raise StorageError('TOOL_NOT_AVAILABLE')       # stale/unrelated catalog: never reuse it
    scope = context.execution
    if (scope is None or scope.actor_kind not in policy.actor_kinds or not scope.source_ids
            or HISTORY_TOOL_NAME not in context.allowed_tools or context.mode not in policy.modes
            or context.check_execution is None or context.authorize_sources is None or context.provenance is None
            # An already bound write workflow keeps its own tools; registered reads (history) stay untouched.
            # Sole exception: the implicit DM draft plan of ordinary leader chat (service-free reads only, below).
            or ((context.plan is not None or context.planned_step is not None or context.operation is not None)
                and not _implicit_dm_draft(context, requester))):
        return context
    catalog = catalog or build_catalog(policy, base)
    names = set(catalog.read_tools)
    if context.plan is not None:
        names = {n for n in names if not catalog.registry.tools[n].requires}
    if context.private_audience is not None and not policy.private_services:
        names = {n for n in names if not catalog.registry.tools[n].requires}
    needed = {s for n in names for s, _ in catalog.registry.tools[n].requires}
    if not names or needed & set(context.services):    # never override or alias a bound service
        return context
    return replace(context, registry=catalog.registry, allowed_tools=context.allowed_tools | names,
                   services={**context.services, **{s: policy.services[s] for s in needed}})


def enable_planned_write(context, catalog, name):
    """For a trusted workflow only: offer one preapproved write module that the workflow has a saved plan for."""
    plan, scope = context.plan, context.execution
    needed = {s for s, _ in catalog.registry.tools[name].requires} if name in catalog.write_tools else set()
    if (name not in catalog.write_tools or not isinstance(plan, ToolPlan) or scope is None
            or context.resolve_operation is None or context.bind_operation is None or context.provenance is None
            or scope.actor_kind not in catalog.policy.actor_kinds or context.mode not in catalog.policy.modes
            or (context.registry or DEFAULT_REGISTRY) not in (catalog.base, catalog.registry)
            # The saved plan must be this scope's own plan and name this exact tool; the executor re-verifies it.
            or plan.scope_digest != digest(scope.binding()) or plan.id != _plan_id(scope, plan.workflow)
            or not any(call.tool_name == name for call in plan.calls)
            or needed & set(context.services)):
        raise StorageError('TOOL_NOT_AVAILABLE')
    return replace(context, registry=catalog.registry, allowed_tools=context.allowed_tools | {name},
                   services={**context.services, **{s: catalog.policy.services[s] for s in needed}})
