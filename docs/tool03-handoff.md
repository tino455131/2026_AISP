# TOOL03 `summarize_meeting` 交接（P28-A）

## 你要交付

只新增 **一個檔案**：`meeting_ai/meeting_tools/summarize_meeting.py`，匯出 `async def analyze(inputs, adapter)`。
不要改核心、測試、schema、設定；不要在本 PR 以外安裝或註冊它。契約、輸出 schema、範例與規則見
`meeting_ai/meeting_tools/reference.py`（指南）與 `contract.py`（`ANALYSIS_SCHEMA`、`EXAMPLE_WIRE`）。

重點：

- 只需呼叫 `adapter.complete(...)` **一次**，原樣回傳它的結構化結果；重試是選用，驗收不要求。
- `data` 必須是 `inputs.model_input()`、`schema` 必須是 `ANALYSIS_SCHEMA`；語意（含否定）全由模型判斷，不得用 regex／關鍵字解析。
- 不碰 DB、Discord、檔案、網路、SDK；不指派、不建立任務。

- `deadline_local` 只能是 `"YYYY-MM-DD HH:MM"` 字串（與 `task_semantic` 相同，團隊時區）或 `null`；沒有明確日期與時間就用 `null`
  並輸出 `propose_task`（被否定則 `dismissed`），不可輸出 `assign`，也不要補 00:00。舊的 `{date,time}` 物件、只有日期、帶秒／時區的字串都會被拒絕。

## 驗收（離線，無金鑰；在儲存庫根目錄執行，使用專案的 Python）

```
# 1) 只驗共用底座（內建參考候選；檔案不存在時的正常狀態）
python -m meeting_ai.check_summarize_meeting
# 2) 驗你的檔案（含靜態守衛、簽章、同一組情境）
python -m meeting_ai.check_summarize_meeting --candidate meeting_ai/meeting_tools/summarize_meeting.py
```

預期：每行 `PASS`，最後一行 JSON `"passed": true`，結束碼為 `0`。
檔案放在固定路徑與不存在時，兩種狀態驗收都應通過（固定載入器：不存在 → `CANDIDATE_MISSING`；存在 → 通過靜態守衛並載入）。

## 後續階段（不在本範圍）

P28-C 以 `MeetingAnalysisRuntime(store, enabled=True).analyze(scope, authorize, meeting_id, adapter)` 呼叫；`authorize` 是非同步的即時權限提供者，
模型呼叫後會重新取得授權並重驗快照才回傳。指派、任務異動、權限事件與 outbox 由 P28-C/D 處理。
