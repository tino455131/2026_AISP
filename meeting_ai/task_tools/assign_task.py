"""Create a formal task from the team leader's natural-language assignment in the channel."""

from meeting_ai.task_contract import AssignTaskArgs
from meeting_ai.tool_contract import Tool, ToolModule


async def handle(context, args):
    return await context.invoke_service('task_assignment_write', args.model_dump(mode='json'))


TOOL = ToolModule(
    'assign_task',
    Tool(
        '依現任正式組長在頻道以自然語言對 Bot 說的本則指派（含工作、主責與期限）建立正式任務，不需要固定標籤或格式。若回覆有效的提案預覽，則將該提案升格為正式任務。',
        AssignTaskArgs,
        handle,
        effect='write',
        retry_safe=True,
        requires=(('task_assignment_write', 1),),
        modes={'direct', 'ptc'},
        actor_kinds={'user'},
    ),
)
