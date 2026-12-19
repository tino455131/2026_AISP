"""TOOL03 隊友指南（P28-A 共用底座）與離線驗收用的「直通」參考候選。

你只新增**一個檔案**：``meeting_ai/meeting_tools/summarize_meeting.py``，匯出
``async def analyze(inputs, adapter)``（參數名稱與順序固定）。不要改核心、測試、schema、設定或其他檔案。

你做什麼
--------
1. 寫模型指示（instructions）：教模型如何從 ``inputs.lines`` 判讀決議、任務、否定與跨訊息指稱。
2. 呼叫 ``await adapter.complete(instructions=..., data=inputs.model_input(), schema=ANALYSIS_SCHEMA)``：
   ``data`` 與 ``schema`` 必須原樣傳入（包裝器會拒絕任何改動）。**只呼叫一次即可**；一次分析最多 2 次呼叫。
3. （選用）可用 ``precheck(inputs, output)`` 自檢；回傳 ``None`` 才是結構有效。需要時最多重試一次，把結構路徑（不含會議內容）告訴模型。
   驗收不要求重試。
4. **回傳 adapter 實際回傳的那個結構化物件**（dict）。回傳自行捏造或修改過的內容會被拒絕（OUTPUT_NOT_FROM_MODEL）。

你不做什麼（後端／後續階段負責）
----------------------------------
- 不判讀語言：不得用 regex、關鍵字、標點、句型、相似度解析會議文字或模型的文字輸出；語意（含否定、同義、人名、日期）全由模型判斷。
- 不碰資料庫、Discord、檔案、網路、模型 SDK、環境變數；不新增 provider；不即時呼叫 API。
- 不指派、不建立／修改任務、不排程、不寫 outbox：``assign`` 只是「明確指派的候選」，不是已確認指派（P28-C 之後才會即時重驗並落地）。
- 不推斷角色（誰是組長）、不捏造作者：``author_ref`` 必須是該行真正的作者。

輸出重點（完整 schema：``contract.ANALYSIS_SCHEMA``；範例：``contract.EXAMPLE_WIRE``）
- ``items[].kind``：``assign``（組長明確指派候選：title、owner_ref、requested_by_ref、deadline_local 都要有）、
  ``propose_task``（可能的新任務）、``reference_existing``（與既有任務同一件事：只放 task_ref，不重複建立）、
  ``change_existing_review``（要改派／改期限／取消／重開既有任務：task_ref + change，之後由組長審查；
  change.action：reassign 只放 owner_ref，change_deadline 與 reopen 只放 deadline_local（重開需新日期），cancel 都不放）、
  ``dismissed``（被否決／明確不做／否定：不得產生任何提案，只留 note 與依據）。
- 契約 v2（P57）：``summary_parts`` 與 ``decisions[].parts`` 是片段陣列 ``{text, person_ref}``（恰有一個非 null）。提到成員只能用
  ``person_ref`` 片段（值取自 ``inputs.people`` 的 ref），後端印出 ``<@id>``；任何 ``text`` 都不得寫 u1／u2 代號、``<@…>`` 或數字 ID。
  v2 沒有純文字的 ``summary``／``text`` 欄位；格式錯誤的 v2 整份拒絕，不會當成 v1。
- 契約 v3（P58）再加：``items[].commitment``（assign／propose_task 必填 explicit｜volunteer｜tentative｜unclear，其餘 null；只有
  explicit 的 assign 可能成為任務）、``decisions[].status``（decided｜tentative，後者顯示為討論中）、``open_questions[]``
  （parts＋candidates＋evidence＋item_index；候選時間只是候選，沒有收件人欄位）。
- 所有 ``evidence`` 都是 ``{line, author_ref}``：line 是 ``inputs.lines`` 的編號，author_ref 是該行的 ``author_ref``。
- ``owner_ref`` 必須是 ``inputs.people`` 的 ref，且是被引用行的作者或被 ``<@id>`` 提及者；``task_ref`` 只能用 ``inputs.tasks`` 的 ref。
- ``deadline_local`` 是 ``"YYYY-MM-DD HH:MM"`` 字串（與 task_semantic 相同，以 ``inputs.timezone`` 為準）或 null。
  沒有明確日期**與**時間就用 null、改用 ``propose_task``（被否定則 ``dismissed``），不可用 ``assign``；不要自行補 00:00，後端也不解析原文。

離線驗收（在儲存庫根目錄執行，使用專案的 Python；不需金鑰或網路）
---------------------------------------------------------------
    python -m meeting_ai.meeting_tools.acceptance
    python -m meeting_ai.meeting_tools.acceptance --candidate meeting_ai/meeting_tools/summarize_meeting.py

預期：每行 ``PASS ...``，最後一行 JSON 的 ``"passed": true``，結束碼為 ``0``。
不帶 ``--candidate`` 時用下方 ``REFERENCE_SOURCE``（只驗證底座）；帶入時用你的單一檔案跑同一組情境（含靜態守衛與簽章檢查）。
"""

# A pass-through candidate: NOT a real extraction (its instructions are a stub). It only demonstrates the contract and lets the
# acceptance harness prove the shared base without any teammate file present.
REFERENCE_SOURCE = '''\
from __future__ import annotations

from meeting_ai.meeting_tools.contract import ANALYSIS_SCHEMA

INSTRUCTIONS = "（參考樁：非正式模型指示）依 schema 回傳結構化結果；語意判斷全由模型負責。"


async def analyze(inputs, adapter):
    # ONE adapter call; a retry/repair is optional (see precheck) and never required by the acceptance.
    return await adapter.complete(instructions=INSTRUCTIONS, data=inputs.model_input(), schema=ANALYSIS_SCHEMA)
'''
