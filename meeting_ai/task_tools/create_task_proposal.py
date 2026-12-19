"""Create or clarify a pending task proposal from a channel message."""

from meeting_ai.task_contract import CreateTaskProposalArgs
from meeting_ai.tool_contract import Tool, ToolModule


async def handle(context, args):
    return await context.invoke_service('task_proposal_write', args.model_dump(mode='json'))


TOOL = ToolModule(
    'create_task_proposal',
    Tool(
        '依使用者在頻道中以自然語言提出的工作，建立待確認任務提案，或在回覆提案預覽時補充主責或期限。不需要固定標籤或格式，資料齊全後仍為提案。',
        CreateTaskProposalArgs,
        handle,
        effect='write',
        retry_safe=True,
        requires=(('task_proposal_write', 1),),
        modes={'direct', 'ptc'},
        actor_kinds={'user'},
    ),
)
