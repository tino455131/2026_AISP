"""Copy this one file into an approved tool package after reviewing the contract."""
from meeting_ai.tool_contract import Tool, ToolArguments, ToolModule, ToolResult


async def count_discussion(context, args):
    rows = await context.read_history()  # trusted reader handles live ACL and provenance
    return ToolResult('completed', {'message_count': len(rows)})


TOOL = ToolModule('count_discussion_messages', Tool(
    '計算目前頻道可讀的已保存文字筆數，供團隊討論檢查使用。',
    ToolArguments, count_discussion))
