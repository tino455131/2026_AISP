"""List authorized tasks with status and deadline filters and cursor pagination."""

from meeting_ai.task_contract import ListTasksArgs
from meeting_ai.tool_contract import Tool, ToolModule


async def handle(context, args):
    return await context.invoke_service('task_list_read', args.model_dump(mode='json'))


TOOL = ToolModule(
    'list_tasks',
    Tool(
        '列出有權查看的正式任務。list_scope 預設查本人主責或協作的任務（my_tasks），僅現任組長可查整隊（team_tasks，全隊清單）。'
        '沒有「指派者」篩選：組長問「我指派的任務」時用 team_tasks，不可宣稱已依指派者篩選。'
        '可依狀態及截止時間篩選。第一頁或變更條件時將 cursor 設為 null。'
        '翻頁時保留查詢條件，將上頁的 next_cursor（或指示中給的續頁代碼）原樣填入 cursor；有 next_cursor 就不是全部。'
        '一般清單的逐筆文字由後端產生並交付；後續單筆操作使用結果中的 ref 作為 task_ref。',
        ListTasksArgs,
        handle,
        effect='read',
        retry_safe=False,
        requires=(('task_list_read', 1),),
        modes={'direct', 'ptc'},
        actor_kinds={'user'},
    ),
)
