"""The existing authorized channel history tool, packaged under contract v1."""
from ..tool_contract import Tool, ToolArguments, ToolModule, ToolResult
from ..tool_context import ToolContext, HISTORY_TOOL_NAME

HISTORY_LIMIT = 100
HISTORY_CHAR_LIMIT = 12_000

async def get_current_channel_history(context: ToolContext, _args: ToolArguments) -> dict:
    """Return the latest authorized messages, ordered oldest first for the model."""
    rows = await context.read_history()
    messages = []
    remaining = HISTORY_CHAR_LIMIT
    truncated = False
    for row in reversed(rows[-HISTORY_LIMIT:]):
        content = row["content"].strip()
        if not content:
            continue
        if not remaining:
            truncated = True
            break
        messages.append({
            "message_id": str(row["message_id"]),
            "user_id": str(row["user_id"]),
            "created_at": row["created_at"],
            "content": content[:remaining],
        })
        truncated |= len(content) > remaining
        remaining -= len(messages[-1]["content"])
    return ToolResult("completed", {"messages": messages[::-1], "truncated": truncated})


TOOL = ToolModule(HISTORY_TOOL_NAME, Tool(
    "讀取目前 Discord 頻道最近保存的歷史文字，可用來回答討論內容、決定或頻道摘要。",
    ToolArguments, get_current_channel_history,modes={'direct','ptc'}))
