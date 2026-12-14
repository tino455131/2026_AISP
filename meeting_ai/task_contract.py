"""Stable TOOL04/TOOL05 module contract. Arguments are intentionally EMPTY (settings-style):
the backend binds the original command, selected proposal and P15 slot through the trusted
plan/operation; the model supplies no title/owner/due/proposal/version/slot/evidence."""
from .tool_contract import ToolArguments

SERVICE_VERSION = 1
TOOL_SERVICES = {'create_task_proposal': 'task_proposal_write', 'assign_task': 'task_assignment_write'}


class CreateTaskProposalArgs(ToolArguments):
    """No fields. The service uses the backend-parsed original message only."""


class AssignTaskArgs(ToolArguments):
    """No fields. The service uses the backend-parsed original leader command only."""


ARGUMENTS = {'create_task_proposal': CreateTaskProposalArgs, 'assign_task': AssignTaskArgs}
