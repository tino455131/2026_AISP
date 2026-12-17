"""Capability descriptions and deterministic terminal presentation, from live context."""
from .tools import tool_definitions
from .tool_contract import TERMINAL_STATUSES

REFUSAL='我只協助團隊會議、任務分工與進度追蹤。請提供相關問題。'


def capability_text(context):
    definitions=tool_definitions(context)
    text=('本次只能使用以下後端實際提供的工具；清單外能力尚未啟用，不得宣稱已完成。'
          '\n工具可用性仍須在執行時重驗角色、來源、確認及版本。\n')
    text+='\n'.join(d['name']+'：'+d['description'] for d in definitions) or '沒有可用資料工具。'
    if context.team_identity is not None:
        text+='\n另可由後端固定呈現目前正式組長身分，不能改用聊天自稱。'
    if context.execution is None and {d['name'] for d in definitions}<={'get_current_channel_history'}:
        text+='\n本次沒有任務指派／異動／回報、排程、發送私訊或跨頻道讀取工具。'
    text+='\n先判斷職責。問候／職責外拒答不查資料；沒有上下文就不假裝記得先前對話。'
    return text


def local_capability_text(definitions):
    """The backend-native functions offered next to the registry tools (e.g. task_request), for the MODEL's capability
    list: what is offered is exactly what is listed, nothing else may be claimed."""
    lines=[d['name']+'：'+d['description'] for d in definitions]
    return ('\n另外由後端原生提供（同樣只能依其結果回覆）：\n'+'\n'.join(lines)) if lines else ''


def capability_reply(context):
    descriptions=[d['description'] for d in tool_definitions(context)]
    if context.team_identity is not None:descriptions.append('查詢目前正式組長及設定狀態。')
    return ('目前可用功能：\n'+'\n'.join('- '+d for d in descriptions)
            if descriptions else '目前沒有可執行的資料工具；可簡短說明團隊協作功能與限制。')


def terminal_text(status):
    return TERMINAL_TEXT[status]


TERMINAL_TEXT={
        'awaiting_confirmation':'這一步需要本人確認指定草稿版本；目前尚未套用，請依確認流程繼續。',
        'needs_clarification':'目前還有資訊需要釐清，請依流程補充或選擇正確項目；尚未完成操作。',
        'queued':'這一步已排入交付佇列；尚未確認送達，不能視為已送出。',
        'completed':'這一步操作已完成。其他步驟仍須各自驗證後處理。',
    }
assert TERMINAL_STATUSES <= set(TERMINAL_TEXT)|{'error'}


def unsupported_reply(context):
    return '目前沒有可處理這項要求的已啟用功能。\n'+capability_reply(context)
