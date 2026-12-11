"""Draft team settings for the team leader to confirm."""

from meeting_ai.tool_contract import Tool, ToolArguments, ToolModule


async def handle(context, args):
    return await context.invoke_service('team_settings_draft', args.model_dump(mode='json'))


TOOL = ToolModule(
    'draft_team_settings',
    Tool(
        '根據現任組長本次私訊建立團隊設定草稿。缺少必要資料時請組長補充，完整草稿仍須本人確認才可套用。',
        ToolArguments,
        handle,
        effect='write',
        retry_safe=True,
        requires=(('team_settings_draft', 1),),
        modes={'direct', 'ptc'},
        actor_kinds={'user'},
    ),
)
