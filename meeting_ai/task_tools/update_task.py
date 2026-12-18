"""Update one existing task from the team leader's channel message."""

from meeting_ai.task_contract import UpdateTaskArgs
from meeting_ai.tool_contract import Tool, ToolModule


async def handle(context, args):
    return await context.invoke_service('task_update_write', args.model_dump(mode='json'))


TOOL = ToolModule(
    'update_task',
    Tool(
        '供現任組長在伺服器頻道改派、改期、取消或重開一筆正式任務。'
        '使用已授權的 task_ref，目標不明時先釐清。每次只做一項異動，未使用的欄位填 null。'
        '改派時照抄原訊息中指定新主責的 <@ID>。重開時須有組長明確給的新期限（未來時間），任務一律回到 in_progress，不要詢問或指定狀態。',
        UpdateTaskArgs,
        handle,
        effect='write',
        retry_safe=True,
        requires=(('task_update_write', 1),),
        modes={'direct'},
        actor_kinds={'user'},
    ),
)
