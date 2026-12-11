"""Apply team settings after backend-verified confirmation."""

from meeting_ai.settings_contract import ApplyTeamSettingsArgs
from meeting_ai.tool_contract import Tool, ToolModule


async def handle(context, args):
    return await context.invoke_service('team_settings_apply', args.model_dump(mode='json'))


TOOL = ToolModule(
    'apply_team_settings',
    Tool(
        '在後端驗證現任組長本人已確認指定草稿版本後套用團隊設定。只有成功套用時才回傳生效版本與時間。',
        ApplyTeamSettingsArgs,
        handle,
        effect='write',
        retry_safe=True,
        requires=(('team_settings_apply', 1),),
        modes={'direct', 'ptc'},
        actor_kinds={'user'},
    ),
)
