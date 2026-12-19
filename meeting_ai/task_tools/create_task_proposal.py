"""INTERNAL trusted commit of a proposal create/update: runs only for a backend-saved ``task_nl_v1`` plan (empty arguments, the
original message and the selected proposal are bound server-side). The model-facing ``create_task_proposal`` function (strict
public arguments, ``task_contract.CreateTaskProposalArgs``) is a native backend function; this registry module is never
offered to the model."""

from meeting_ai.task_contract import CreateTaskProposalCommit
from meeting_ai.tool_contract import Tool, ToolModule


async def handle(context, args):
    return await context.invoke_service('task_proposal_write', args.model_dump(mode='json'))


TOOL = ToolModule(
    'create_task_proposal',
    Tool(
        '內部受信任提交步驟：依後端已保存並驗證的原始訊息，建立或補充待確認任務提案；資料齊全後仍為提案，不接受模型提供的內容、來源或識別碼。',
        CreateTaskProposalCommit,
        handle,
        effect='write',
        retry_safe=True,
        requires=(('task_proposal_write', 1),),
        modes={'direct', 'ptc'},
        actor_kinds={'user'},
    ),
)
