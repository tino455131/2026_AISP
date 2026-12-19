"""INTERNAL trusted commit of an assignment: runs only for a backend-saved ``task_nl_v1`` plan (empty arguments, the original
leader command and the verified draft are bound server-side). The model-facing ``assign_task`` function (strict public
arguments, ``task_contract.AssignTaskArgs``) is a native backend function; this registry module is never offered to the model."""

from meeting_ai.task_contract import AssignTaskCommit
from meeting_ai.tool_contract import Tool, ToolModule


async def handle(context, args):
    return await context.invoke_service('task_assignment_write', args.model_dump(mode='json'))


TOOL = ToolModule(
    'assign_task',
    Tool(
        '內部受信任提交步驟：依後端已保存並驗證的組長本則指派（含工作、主責與期限）建立正式任務；不接受模型提供的內容、來源或識別碼。',
        AssignTaskCommit,
        handle,
        effect='write',
        retry_safe=True,
        requires=(('task_assignment_write', 1),),
        modes={'direct', 'ptc'},
        actor_kinds={'user'},
    ),
)
