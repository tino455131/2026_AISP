"""Create a formal task from the team leader's explicit channel command."""

from meeting_ai.task_contract import AssignTaskArgs
from meeting_ai.tool_contract import Tool, ToolModule


async def handle(context, args):
    return await context.invoke_service('task_assignment_write', args.model_dump(mode='json'))


TOOL = ToolModule(
    'assign_task',
    Tool(
        '依現任正式組長在頻道發出的本則原始「指派：…」指令建立正式任務。若明確回覆有效的提案預覽，則將該提案升格為正式任務。',
        AssignTaskArgs,
        handle,
        effect='write',
        retry_safe=True,
        requires=(('task_assignment_write', 1),),
        modes={'direct', 'ptc'},
        actor_kinds={'user'},
    ),
)
