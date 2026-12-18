"""Update one existing task from a channel message: the leader's edits, plus completion by the leader or the task's owner."""

from meeting_ai.task_contract import UpdateTaskArgs
from meeting_ai.tool_contract import Tool, ToolModule


async def handle(context, args):
    return await context.invoke_service('task_update_write', args.model_dump(mode='json'))


TOOL = ToolModule(
    'update_task',
    Tool(
        '在伺服器頻道異動一筆既有正式任務。改派、改期、取消或重開只有現任組長可用；'
        'action=complete（標記完成）現任組長可用於任何已授權任務，任務目前的負責人只能用於自己的任務。'
        '使用已授權的 task_ref，目標不明時先釐清。每次只做一項異動，未使用的欄位填 null。'
        '改派時照抄原訊息中指定新主責的 <@ID>。重開時須有組長明確給的新期限（未來時間），任務一律回到 in_progress，不要詢問或指定狀態。'
        '標記完成（action=complete）只在使用者明確直接宣告該既有任務已完成，或明確、無歧義地要求把該既有任務標記為完成（例如「請把影片拍攝標記為完成」），且對應唯一時使用；'
        'task_ref 必須是後端提供、你選定的可信 ref，只有 new_owner_mention 與 due_at 填 null；'
        '要求某人之後去做、提問、否定、引用、假設或指稱不明時不要呼叫。只適用進行中或受阻的任務，不是進度回報。',
        UpdateTaskArgs,
        handle,
        effect='write',
        retry_safe=True,
        requires=(('task_update_write', 1),),
        modes={'direct'},
        actor_kinds={'user'},
    ),
)
