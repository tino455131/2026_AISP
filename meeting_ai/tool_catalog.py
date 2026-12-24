"""ONE Available Tools catalog per request (P50 / TOOL04-05).

The model-facing capability prompt, the user-facing ``capabilities`` answer, the unsupported-request answer, the P45 state's
capability names and the exact function list handed to the tool loop are all derived from ONE frozen snapshot, built once per
request AFTER every removal/registration is final, from:

* the registry tools really allowed by the final trusted context (``tool_definitions(context)``), and
* the backend-authored native functions of that request (``ask_channel._local_tools``).

The model sees ONE flat list (name：description); where a function comes from is an implementation detail. Nothing is claimed that
is not in the snapshot, and nothing offered is missing from it. The snapshot is immutable (deep-copied definitions, read-only
mapping), so a later change of the source dict or of a definition can never make two views disagree. The text is built from
names/descriptions/effects only; no wording of any user message is read.

The user-facing answer is a short summary per tool (Discord messages are limited to 2000 characters): ``LOCAL_SUMMARIES`` /
``REGISTRY_SUMMARIES`` for the known tools, a bounded cut of the description for an unknown one. It is capped at
``REPLY_LIMIT``; when a (future, much larger) tool set would not fit it says explicitly that more exist instead of dropping
them silently.
"""
from copy import deepcopy
from dataclasses import replace
from types import MappingProxyType

from .tool_context import HISTORY_TOOL_NAME
from .tools import tool_definitions, tool_effect

REPLY_LIMIT = 1900                  # Discord caps a message at 2000; leave room for the header and the omission note
UNKNOWN_SUMMARY_LIMIT = 120         # bounded cut of an unknown tool's description (structural, not language-aware)
# User-facing one-line summaries of the native functions (the model-facing description stays on the function definition).
# A native function without an entry is offered to the model but not enumerated to users (meta functions such as
# ``capabilities`` or ``conversation_context``).
LOCAL_SUMMARIES = {
    'team_identity': '查詢目前正式組長及設定狀態。',
    'assign_task': '在專案頻道，組長可直接交辦工作（工作、主責、期限）：資料齊全會立即建立正式任務並由後端回報實際內容，資料不全不猜，會先請你補充；非組長的交辦只會成為待確認提案。',
    'create_task_proposal': '提議由某位成員負責某項工作，或補充、修正、取消尚未確認的任務草稿／提案；只會產生待確認的提案或草稿，不會直接建立正式任務。',
    'create_tasks_batch': '同一則訊息有兩件以上獨立工作時，逐項處理：組長明確且資料齊全的指示會直接建立任務，其餘各自成為待確認提案，並逐項回報實際結果。',
    'start_text_meeting': '現任組長可以在這個頻道或討論串請我開始文字會議。',
    'end_text_meeting': '現任組長可以請我結束文字會議；若有排入背景整理，摘要與任務候選的審核會稍後由背景流程在同一來源發布。',
    'settings_help': '說明團隊設定項目與設定草稿問題的意思、差別與例子；只有現任組長在私訊可以查詢團隊已儲存的設定值，其他情況無法查詢團隊已儲存的設定值。',
    'conversation_control': '暫停、繼續或列出尚未生效的設定草稿。',
    'reference_existing_task': '指稱或查詢某個已存在的任務（只回報後端核對過的事實，不新增、不修改）。',
    'propose_task_change': '提議變更既有任務，由現任組長在預覽上決定是否生效。',
    'list_proposals': '列出待確認的提案（會議整理與直接提出的都算）：來源、標題、主責、期限、還缺什麼與是否有未解決的問題；只列出，不修改。',
    'manage_proposals': '現任組長可用自然語言確認或駁回提案（一次最多 5 項，各自獨立回報）；提案者或組長可補充提案的標題、主責與期限。確認會建立正式任務，並由後端逐項回報實際結果。',
}
REGISTRY_SUMMARIES = {
    HISTORY_TOOL_NAME: '讀取這個頻道你有權限看的歷史訊息來回答問題。',
    'draft_team_settings': '依組長的偏好建立團隊設定草稿；確認前不會啟用。',
    'apply_team_settings': '組長確認指定版本的設定草稿後才套用設定。',
    'list_tasks': '列出任務（成員看自己的，組長可看全隊）。',
    'update_task': '現任組長改派、改期限、取消或重新開啟既有任務；負責人可把自己的任務標記完成。',
    'record_task_progress': '任務負責人在私訊建立進度回報預覽，確認後才分享給組長。',
    'get_task_progress': '現任組長或任務負責人在私訊查看已確認的任務進度。',
}


class ToolCatalog:
    """Immutable snapshot of what THIS request offers: registry definitions + native (local) functions."""

    def __init__(self, context, local=None):
        self.context = context
        self.registry = tuple(deepcopy(d) for d in tool_definitions(context))
        copies = {name: replace(lt, definition=deepcopy(lt.definition)) for name, lt in dict(local or {}).items()}
        self.local = MappingProxyType(copies)
        registry_names = [d['name'] for d in self.registry]
        local_names = [lt.definition['name'] for lt in self.local.values()]
        if (len(set(registry_names)) != len(registry_names) or set(local_names) != set(self.local)
                or set(registry_names) & set(self.local)):
            raise ValueError('Tool catalog name conflict')      # same rule as the tool loop: never two tools under one name
        self.registry_names = frozenset(registry_names)
        self.local_names = frozenset(self.local)
        self.names = self.registry_names | self.local_names
        # ONE flat ordered list (registry first, then native); the source of a tool is not part of what anyone is told.
        self.entries = tuple((d['name'], d['description']) for d in (*self.registry, *(lt.definition for lt in self.local.values())))

    def local_tools(self):
        """The native functions exactly as handed to the tool loop (fresh dict of the frozen copies)."""
        return dict(self.local)

    def registry_definitions(self):
        """The registry definitions exactly as handed to the tool loop (the SAME snapshot the prompt was written from)."""
        return [deepcopy(d) for d in self.registry]

    def _offers_no_operation(self):
        """True when nothing that acts (write / unknown effect) and nothing but plain history is offered."""
        return not (self.registry_names - {HISTORY_TOOL_NAME}) and all(lt.effect == 'read' for lt in self.local.values())

    def prompt_text(self):
        """Model-facing Available Tools description of exactly this request: one flat list."""
        text = ('這次請求只能使用以下後端提供的工具（Available Tools）；未列出的能力在這次請求中不得宣稱已完成。'
                '\n工具可用性仍須在執行時重驗角色、來源、確認及版本。\n')
        text += '\n'.join(name + '：' + description for name, description in self.entries) if self.entries else '沒有可用資料工具。'
        if self.context.execution is None and self._offers_no_operation():
            text += '\n本次沒有任務指派／異動／回報、排程、發送私訊或跨頻道讀取工具。'
        text += '\n先判斷職責。問候／職責外拒答不查資料；沒有上下文就不假裝記得先前對話。'
        return text

    def summaries(self):
        """User-facing one-line summaries of the offered tools, in catalog order (meta functions are not enumerated)."""
        out = []
        for name, description in self.entries:
            if name in self.local:
                summary = LOCAL_SUMMARIES.get(name)
            else:
                summary = REGISTRY_SUMMARIES.get(name) or description[:UNKNOWN_SUMMARY_LIMIT]
            if summary:
                out.append(summary)
        return out

    def reply_text(self):
        """User-facing answer to "what can you do here": never wider than the catalog, never longer than ``REPLY_LIMIT``."""
        items = self.summaries()
        if not items:
            return '目前沒有可用的資料工具。'
        header, shown, size = '這裡可用的功能包括：', [], len('這裡可用的功能包括：')
        for item in items:
            line = '\n- ' + item
            if size + len(line) > REPLY_LIMIT:
                break
            shown.append(line)
            size += len(line)
        omitted = len(items) - len(shown)
        return header + ''.join(shown) + (f'\n另有 {omitted} 項功能因篇幅沒有列在這裡；可以直接問我某項功能能不能做。' if omitted else '')

    def offered(self, name):
        return name in self.names

    def effect(self, name):
        if name in self.local:
            return self.local[name].effect
        return tool_effect(self.context, name) if name in self.registry_names else None


__all__ = ['LOCAL_SUMMARIES', 'REGISTRY_SUMMARIES', 'REPLY_LIMIT', 'ToolCatalog']
