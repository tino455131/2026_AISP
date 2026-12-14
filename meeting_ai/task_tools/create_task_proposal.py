"""Create or clarify a pending task proposal from a channel message."""

from meeting_ai.task_contract import CreateTaskProposalArgs
from meeting_ai.tool_contract import Tool, ToolModule


async def handle(context, args):
    return await context.invoke_service('task_proposal_write', args.model_dump(mode='json'))


TOOL = ToolModule(
    'create_task_proposal',
    Tool(
        '依頻道中的「提案：…」建立待確認任務提案，或在明確回覆提案預覽時補充主責或期限。資料齊全後仍為提案。',
        CreateTaskProposalArgs,
        handle,
        effect='write',
        retry_safe=True,
        requires=(('task_proposal_write', 1),),
        modes={'direct', 'ptc'},
        actor_kinds={'user'},
    ),
)
