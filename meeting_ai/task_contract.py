"""Stable TOOL04/TOOL05 contract, in two sealed layers.

1. PUBLIC native arguments (``AssignTaskArgs`` / ``CreateTaskProposalArgs``): what the MODEL sends when it calls the native
   ``assign_task`` / ``create_task_proposal`` function. They are the model's structured reading of the message (verbatim spans,
   a normalized local deadline, a semantic ``frame``, the SHOWN pending-draft ref ``frame.relates_to``). The TOOL NAME is the
   operation (assign vs propose); there is no catch-all router and no second model decision. They never carry an actor, team,
   source, message/evidence id, proposal id, version, slot, confirmation or idempotency key: the backend binds all of those.
2. INTERNAL commit arguments (``AssignTaskCommit`` / ``CreateTaskProposalCommit``): EMPTY by design. The registry modules
   ``task_tools/assign_task.py`` / ``create_task_proposal.py`` are the trusted commit step of a backend-saved plan (the original
   message, the selected draft/proposal and the P15 slots are bound server-side). They are never offered to the model.
"""
from typing import Literal

from pydantic import ConfigDict, Field, field_validator

from .tool_contract import ToolArguments

SERVICE_VERSION = 1
TOOL_SERVICES = {'create_task_proposal': 'task_proposal_write', 'assign_task': 'task_assignment_write'}


class TaskFrame(ToolArguments):
    """Strict-schema semantic judgement about the message (UNTRUSTED; every property required)."""
    stance: Literal['directive', 'suggestion', 'question', 'report', 'negation', 'quotation', 'hypothetical', 'other']
    confidence: Literal['clear', 'uncertain']
    deadline_local: str | None
    deadline_deferred: bool
    relates_to: str | None                 # the SHOWN pending-draft ref (f1, f2, ...) this message continues, else null
    # P56 (additive values; the frame keeps the same required keys): ``clarify_new_or_update`` / ``clarify_missing`` OPEN a
    # durable pending clarification BEFORE the model asks (relates_to null); ``choose_new`` / ``choose_existing`` answer one.
    followup: Literal['none', 'answer', 'correction', 'cancel', 'pause', 'resume',
                      'clarify_new_or_update', 'clarify_missing', 'choose_new', 'choose_existing']
    single_action: bool                    # exactly ONE unconditional work item for ONE owner


def _every_property_required(schema, model=None):
    """Strict model wire: EVERY property is required (nullable ones may be null). ``owner_ref`` keeps a Python default so legacy
    callers/fixtures that never knew it still validate, but the schema the model sees demands it (no default keyword on the wire)."""
    properties = schema.get('properties', {})
    for value in properties.values():
        value.pop('default', None)
    schema['required'] = [name for name in properties]


class TaskCallArgs(ToolArguments):
    """Common public arguments of the two native task functions (every property required, nullable text).
    ``title`` / ``owner_reference`` / ``deadline_text`` are verbatim spans of the original message (or null).
    ``owner_ref`` is the model's identity reading as a ref (u1, u2, ...) of the request's Member Context, or null: UNTRUSTED, never
    an id, never evidence on its own (a ref alone can only produce a preview that the leader still confirms)."""
    model_config = ConfigDict(json_schema_extra=_every_property_required)
    title: str | None
    owner_reference: str | None
    owner_ref: str | None = Field(default=None, max_length=16,
                                  description='Member Context ref (u1, u2, ...) of the member the message assigns the work to, or null; never an id')
    deadline_text: str | None
    new_task: bool
    frame: TaskFrame


class AssignTaskArgs(TaskCallArgs):
    """Native ``assign_task``: the speaker directs one member to do work. A non-leader's call is downgraded by the backend to a
    proposal; it can never create a formal task. Follow-ups of a pending draft (frame.followup/relates_to) use the same fields."""


class CreateTaskProposalArgs(TaskCallArgs):
    """Native ``create_task_proposal``: a suggestion / uncertain or conditional assignment. Never an immediate formal task."""


# tool name -> (operation, public arguments). The operation is chosen by the tool NAME only.
NATIVE_TASK_TOOLS = {'assign_task': ('assign', AssignTaskArgs), 'create_task_proposal': ('propose', CreateTaskProposalArgs)}


BATCH_TOOL = 'create_tasks_batch'
BATCH_MIN, BATCH_MAX = 2, 8


class BatchItem(ToolArguments):
    """ONE job of a message that holds several (P0-B). The MODEL split the message and bound every field to its own job; all are UNTRUSTED
    readings. ``title`` / ``owner_reference`` / ``deadline_text`` are verbatim fragments of the original (the title is the job's SOURCE
    ANCHOR: it must occur exactly once and may not overlap another job's title); ``owner_ref`` is a Member Context ref (u1, ...) or null;
    ``deadline_local`` is the normalized local time; ``stance`` / ``confidence`` / ``deadline_deferred`` are this job's own semantic
    judgement (only the current leader's clear directive with an explicit owner and a resolved deadline may become a task at once)."""
    model_config = ConfigDict(json_schema_extra=_every_property_required)
    title: str
    owner_reference: str | None
    owner_ref: str | None = Field(default=None, max_length=16,
                                  description='Member Context ref (u1, u2, ...) of the member THIS job is assigned to / volunteered by, or null; never an id')
    deadline_text: str | None
    deadline_local: str | None
    stance: Literal['directive', 'suggestion', 'other']
    confidence: Literal['clear', 'uncertain']
    deadline_deferred: bool


class CreateTasksBatchArgs(ToolArguments):
    """Native ``create_tasks_batch`` (P0-B): ONE message, several independent jobs. Never carries a source, message / evidence id, slot,
    proposal id, version or idempotency key: the backend derives a stable slot per job from its verbatim title anchor."""
    items: list[BatchItem]

    @field_validator('items')
    @classmethod
    def _bounded(cls, value):
        if not BATCH_MIN <= len(value) <= BATCH_MAX:
            raise ValueError('2 to 8 items')
        return value


class AssignTaskCommit(ToolArguments):
    """INTERNAL, empty. The trusted commit uses the backend-saved plan and the original leader command only."""


class CreateTaskProposalCommit(ToolArguments):
    """INTERNAL, empty. The trusted commit uses the backend-saved plan and the original message only."""


ARGUMENTS = {'create_task_proposal': CreateTaskProposalCommit, 'assign_task': AssignTaskCommit}


# --- TOOL06/07/08/10 (round 3 foundation) ----------------------------------------------------------------------------
# A SEPARATE table: TOOL_SERVICES/ARGUMENTS above keep driving the legacy TOOL04/05 loader (task_runtime.task_registry),
# which therefore keeps ignoring these four file names. Only task_services.task_tool_registry reads TOOL_POLICY.
# The model supplies meaning only (``action``, a candidate ``task_ref`` from the P45 state block, plain values). It never
# supplies an actor, team, source, version, operation, confirmation or evidence: the backend binds all of those.

class UpdateTaskArgs(ToolArguments):
    """TOOL06. ``task_ref`` is ONLY a P45 candidate ref the backend showed this actor (never a task id).
    ``complete`` (P55) may be used by the current leader (any authorized task) or the active owner (own task only);
    every other action is leader-only. ``complete`` takes no other value: both optional fields must be null."""
    action: Literal['reassign', 'change_deadline', 'cancel', 'reopen', 'complete']
    task_ref: str = Field(min_length=1, max_length=16)
    new_owner_mention: str | None = Field(description='reassign only: the new owner as <@digits>; null otherwise')
    due_at: str | None = Field(description='change_deadline/reopen: RFC 3339 instant with offset, in the future. '
                                           'reopen always returns the task to in_progress; there is no status argument. '
                                           'null for every other action, including complete')


class ChangeProposalArgs(ToolArguments):
    """P53 ``propose_task_change`` (leader-reviewed proposal). Deliberately its OWN model with the four leader-only actions:
    ``complete`` is a direct TOOL06 action and is never proposable, so it can not leak into the proposal lane or its schema."""
    action: Literal['reassign', 'change_deadline', 'cancel', 'reopen']
    task_ref: str = Field(min_length=1, max_length=16)
    new_owner_mention: str | None = Field(description='reassign only: the new owner as <@digits>')
    due_at: str | None = Field(description='change_deadline/reopen: RFC 3339 instant with offset, in the future. '
                                           'reopen always returns the task to in_progress; there is no status argument')


class RecordTaskProgressArgs(ToolArguments):
    """TOOL07. Preview vs apply is chosen ONLY by the trusted confirmation in the backend scope, never by the model.
    ``shared_text`` must be what the owner wants to SHARE (no private text). ``task_ref`` is a P45 ref (preview only)."""
    task_ref: str = Field(min_length=1, max_length=16)
    progress_status: Literal['in_progress', 'blocked', 'completed']
    shared_text: str = Field(min_length=1, max_length=500)
    blockers: str | None = Field(description='optional shareable blocker text')
    estimated_completion_at: str | None = Field(description='optional RFC 3339 ETA; never changes the due date')


class GetTaskProgressArgs(ToolArguments):
    """TOOL08. ``task_ref`` is a P45 candidate ref."""
    task_ref: str = Field(min_length=1, max_length=16)


class ListTasksArgs(ToolArguments):
    """TOOL10. The strict wire schema requires every field (null = 'not set'); the Python defaults only keep older 5-key callers
    valid. A null ``list_scope`` means my_tasks. The status DEFAULT is open work (in_progress + blocked): closed history only
    through an explicit ``statuses``. The backend never reads the user's words: the model fills these from the message."""
    model_config = ConfigDict(json_schema_extra=_every_property_required)
    list_scope: Literal['my_tasks', 'team_tasks'] | None = Field(description='null = my_tasks; team_tasks is leader-only')
    status: Literal['in_progress', 'blocked', 'completed', 'cancelled'] | None = Field(
        default=None, description='LEGACY single-status alias of statuses; prefer statuses and leave this null')
    statuses: list[Literal['in_progress', 'blocked', 'completed', 'cancelled']] | None = Field(
        default=None, min_length=1, max_length=4,
        description='non-empty status set; null = DEFAULT open work (in_progress + blocked). completed/cancelled only when asked for')
    owner_ref: str | None = Field(default=None, max_length=16,
                                  description='member_context ref (u1, u2, ...) of the owner to filter by, or null; never an id. Only narrows what is already visible. '
                                              'null when continuing a previous_list cursor with owner_scoped=true (the backend keeps that owner)')
    due_after: str | None = Field(default=None, description='RFC 3339; only tasks due at or after this instant (inclusive)')
    due_before: str | None = Field(description='RFC 3339; only tasks due strictly earlier (exclusive)')
    overdue: bool | None = Field(default=None, description='true = open tasks already past due, false = open tasks not yet due, null = no overdue filter; '
                                                           'judged at one fixed instant for all pages')
    sort_by: Literal['due_asc', 'due_desc'] | None = Field(default=None, description='null = due_asc (earliest due first)')
    limit: int = Field(ge=1, le=20)
    cursor: str | None = Field(description='opaque next_cursor from the previous page of the SAME query')


TASK_SERVICE_VERSION = 1
# name -> (arguments, effect, allowed modes, ((service, version), ...)). A module must declare ``requires`` EXACTLY and a
# non-empty subset of the allowed modes that contains 'direct'; list_tasks may also declare 'ptc' (same live ACL checks).
TOOL_POLICY = {
    'update_task': (UpdateTaskArgs, 'write', frozenset({'direct'}), (('task_update_write', 1),)),
    'record_task_progress': (RecordTaskProgressArgs, 'write', frozenset({'direct'}), (('task_progress_write', 1),)),
    'get_task_progress': (GetTaskProgressArgs, 'read', frozenset({'direct'}), (('task_progress_read', 1),)),
    'list_tasks': (ListTasksArgs, 'read', frozenset({'direct', 'ptc'}), (('task_list_read', 1),)),
}
TASK_SERVICE_NAMES = frozenset(name for *_, requires in TOOL_POLICY.values() for name, _ in requires)
TASK_SERVICE_EFFECTS = {name: effect for _, effect, _, requires in TOOL_POLICY.values() for name, _ in requires}
