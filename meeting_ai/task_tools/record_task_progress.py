"""Preview a task owner's progress report and record the confirmed version."""

from meeting_ai.task_contract import RecordTaskProgressArgs
from meeting_ai.tool_contract import Tool, ToolModule


async def handle(context, args):
    return await context.invoke_service('task_progress_write', args.model_dump(mode='json'))


TOOL = ToolModule(
    'record_task_progress',
    Tool(
        '供現任主責（組長回報自己主責的任務也適用，含完成）在私訊預覽要分享的任務進度，僅在本人確認該版本後記錄；'
        '確認後這筆進度屬於這項任務，本人與現任（及之後接任的）組長可查詢；預覽只列出工作、頻道、期限、狀態和要分享的內容，不再附上這段說明（分享通知在任務提醒中）。'
        '只填入本人願意分享的進度與阻礙，排除私人內容。預估完成時間不會更改正式期限。'
        '保留回報原意，不推測百分比，僅在主責明確表示完成時標為 completed。',
        RecordTaskProgressArgs,
        handle,
        effect='write',
        retry_safe=True,
        requires=(('task_progress_write', 1),),
        modes={'direct'},
        actor_kinds={'user'},
    ),
)
