"""Capability descriptions and deterministic terminal presentation, from live context.

The capability prompt and answers are produced by ONE per-request ``ToolCatalog`` (registry tools + the request's native
functions); these helpers are thin entry points to it, so no second list can disagree."""
from .tool_catalog import ToolCatalog
from .tool_contract import TERMINAL_STATUSES

REFUSAL='我只協助團隊會議、任務分工與進度追蹤。請提供相關問題。'


def capability_text(context,local=None):
    return ToolCatalog(context,local).prompt_text()


def capability_reply(context,local=None):
    return ToolCatalog(context,local).reply_text()


def terminal_text(status):
    return TERMINAL_TEXT[status]


TERMINAL_TEXT={
        'awaiting_confirmation':'這一步需要本人確認指定草稿版本；目前尚未套用，請依確認流程繼續。',
        'needs_clarification':'目前還有資訊需要釐清，請依流程補充或選擇正確項目；尚未完成操作。',
        'queued':'這一步已排入交付佇列；尚未確認送達，不能視為已送出。',
        'completed':'這一步操作已完成。其他步驟仍須各自驗證後處理。',
    }
assert TERMINAL_STATUSES <= set(TERMINAL_TEXT)|{'error'}


def unsupported_reply(context,local=None):
    return '我目前無法在這裡執行這項操作。\n'+capability_reply(context,local)
