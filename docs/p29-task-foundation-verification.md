# P29／P16 任務共用底座驗證

> **重要：這是共用前置作業，不是 P29／P16 完成，也不是 Phase 2 驗收。** 正式 `meeting_ai/task_tools/` 目前是空的；沒有安裝 TOOL04／TOOL05 前，Bot 行為不變。

## 第一版限制（先讀）

1. 只處理**頻道訊息**，主責只接受 `@提及`，指令格式固定（見作者指南）。
2. 提案補充只接受**明確回覆**已送達（ACK）的提案預覽；不猜「最新提案」，不支援一般短答接續。
3. 私訊（DM）不會寫入專案提案或任務；私訊專案寫入需要日後的分享確認設計。
4. 沒有排程、提醒、風險私訊。主責權限不足時任務設為 `awaiting_leader_decision`，細節只能由組長讀取（`leader_risk_status`），公開回覆不提權限。
5. 修訂紀錄使用 DB 旁金鑰的 HMAC 封印；可發現資料被單獨改動，但**無法防止**同時能改 DB 與金鑰的人。DB 管理權限視為受信任。
6. 沒有 schema 變更；direct／PTC 設定不變；hosted PTC 未實測。

## 驗證步驟（依序）

以下在 PowerShell 執行，不需要啟用 venv。

1. 離線走查（暫存 DB、假 Discord REST、fixture 工具模組；不連網）：
   ```powershell
   Set-Location 'C:\Users\96013\Desktop\1151\AI\2026_AISP'
   .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_task_foundation
   $LASTEXITCODE
   ```
   預期：`"offline": true`、`"network": false`、`"ack": "simulated outbox receipt, not real Discord"`、全部 check `passed: true`、`"all_passed": true`、`$LASTEXITCODE` 為 `0`。
   作者模組：加上 `--module meeting_ai\task_tools\assign_task.py`（或 `create_task_proposal.py`）。

2. 走查涵蓋的 check 名稱：
   - `absent_modules_are_noop`、`one_or_both_modules_independent`
   - `proposal_preview_needs_clarification_no_task`、`reply_to_unsent_preview_has_no_focus`
   - `explicit_reply_updates_ready_still_no_task`、`stale_preview_reply_refused`
   - `cross_owner_reply_refused`、`cross_source_reply_refused`、`private_context_refused`
   - `leader_explicit_assign_promotes_single_task`、`assignment_retry_idempotent`、`assigned_proposal_not_reopened`
   - `denied_owner_paused_no_public_risk_text`、`no_auto_jobs_or_task_deliveries`、`ambiguous_reply_blocks_all_task_writes`

3. 既有 P15 走查仍通過：
   ```powershell
   .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_task_resolution_runtime
   $LASTEXITCODE
   ```

## 實際驗證紀錄（由審查者 Codex 執行）

- 任務提案／指派／runtime／審查者探測／真實入口邊界測試：80 通過（這些測試只在本機，未隨 PR 發布）。
- 核心 Python（`pytest --ignore=voice_bot/voice_stt`）：1001 通過＋1 個與本變更無關的 Git 子程序環境失敗（缺 `GIT_CONFIG_VALUE_0`）；只清除測試程序中注入的 `GIT_CONFIG*` 變數後重跑該案例：通過。未修改程式或測試。
- Voice STT 自有設定：29 通過、1 略過。Node：162 通過。
- 乾淨發布快照（僅 14 個預定原始碼／文件檔，無本機測試、金鑰或正式 DB）：原核心 Python 97 通過；公開任務 CLI 15/15、P15 CLI 16/16。
- `--module` 交接路徑：以 fixture 產生的單檔模組分別測試，15/15 通過（是 fixture，不是未來組員的實作）。
- 舊指派交易主體 AST 完全不變；未開正式 DB、未呼叫 Discord／API、未重啟 Bot；正式 `task_tools` 為空；hosted PTC 未實測。
- **假與真的差別**：ACK 為模擬 outbox 收據、Discord REST 與權限為假物件；真實 Discord 端到端尚未驗證。

## 程式位置（審查用）

| 功能 | 檔案 |
|---|---|
| 版本化提案、修訂封印、提升 | `team_storage/task_proposals.py` |
| 嚴格指令文法 | `team_storage/task_commands.py` |
| 原子指派、主責權限暫停、組長風險讀取 | `team_storage/task_assignment.py` |
| P15 寫入前封印檢查 | `team_storage/task_resolution.py`（`verify_for_write`、`verify_partial_for_write`） |
| 預覽綁定、回覆焦點 | `team_storage/task_focus.py` |
| 合約、載入器、頻道 runtime | `meeting_ai/task_contract.py`、`meeting_ai/task_runtime.py` |
| 頻道入口接線 | `meeting_ai/ask_channel.py` |
| fixture 模組原始碼（僅測試／走查） | `meeting_ai/task_fixtures.py` |
