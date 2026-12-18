"""Read the latest confirmed progress of one task (current leader, or the task's own owner)."""

from meeting_ai.task_contract import GetTaskProgressArgs
from meeting_ai.tool_contract import Tool, ToolModule


async def handle(context, args):
    return await context.invoke_service('task_progress_read', args.model_dump(mode='json'))


TOOL = ToolModule(
    'get_task_progress',
    Tool(
        '供現任組長（全隊任務）或該任務的主責本人（只限自己的任務）在私訊查詢一筆正式任務的最新已確認共享進度。'
        '使用已授權的 task_ref，同名任務有多筆時先請使用者選擇。'
        '僅在 state=known 時說明進度與阻礙。state=unknown 表示沒有可分享的回報，'
        '與無權查詢分開說明，不推測進度或揭露私人草稿。',
        GetTaskProgressArgs,
        handle,
        effect='read',
        retry_safe=False,
        requires=(('task_progress_read', 1),),
        modes={'direct'},
        actor_kinds={'user'},
    ),
)
