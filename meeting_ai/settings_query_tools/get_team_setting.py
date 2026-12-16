"""Query the team's currently effective settings for the team leader."""

from meeting_ai.tool_contract import Tool, ToolArguments, ToolModule


async def handle(context, args):
    return await context.invoke_service('team_settings_read', args.model_dump(mode='json'))


TOOL = ToolModule(
    'get_team_setting',
    Tool(
        '供現任組長在私訊查詢團隊目前生效的偏好設定，可查全部或指定項目。只讀取正式值，不會建立、修改或套用草稿。',
        ToolArguments,
        handle,
        effect='read',
        retry_safe=True,
        requires=(('team_settings_read', 1),),
        modes={'direct', 'ptc'},
        actor_kinds={'user'},
    ),
)
