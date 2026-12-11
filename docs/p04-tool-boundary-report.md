# P04 可信工具執行邊界報告

日期：2026-12-09。Phase 1，基於 P03；不新增 schema migration 或正式模型工具。

## 修改

- `meeting_ai/tool_context.py`：不可變 ToolContext，分開模型業務參數與後端 actor／team／事件／來源／確認／job；保留原有唯讀 history 用法。
- `team_storage/tool_operations.py`：DB 綁定確認及有效 scheduler lease，呼叫前重驗；為可信事件的不同邏輯 slot 建立穩定操作 key，拒絕同 slot 改工具／參數／來源。binding 完成不代表業務完成，domain API 保留原有交易與去重責任。
- `meeting_ai/tools.py`：後端工具白名單與 actor／effect 檢查，拒絕偽造授權欄位、重複 key、非有限或溢位數字、過深／過長 JSON。寫入須有可信 slot 及經 review 的 domain 原子去重契約。
- `meeting_ai/ask_channel.py`：從可信 Discord adapter 綁定當前 user scope，忽略附加的授權欄位；既有問答迴圈不提供寫入 slot，不把模型呼叫次序當成操作身分。
- Node `/ask`、mention：對正式資格／來源不可用提供安全提示；spec 釐清確認及排程參照由可信 context 提供。完整介面見 [tool-boundary-contract.md](tool-boundary-contract.md)。

## 驗證

- 完整本機：Python **249 passed、1 skipped**；Node **77 passed**。新增 38 個 P04 Python 案例及 4 個 Node 錯誤提示案例，依既有偏好留本機，不推送。
- 合成案例使用正式 TeamStore 指派交易，驗兩筆操作、DB reopen、併發重播、寫入後 timeout、改內容衝突、偽造參數、跨人隔離、失效確認／來源／job，以及無可信 slot 完全不寫入。
- Git index 隔離發布副本的倉庫原有測試：Python **126 passed、1 skipped**；Node **32 passed**，未依賴本機未推送檔案。
- Claude Code Opus 第一輪指出溢位數字與模型呼叫次序風險；已修正並補驗。第二輪明確同意，沒有剩餘 P04 阻擋問題；測試由 Codex 執行，Claude 僅做靜態 review。

## 限制

只啟用既有 history tool。即時 Discord ACL 共用介面、來源證據、模組 loader、寫入 workflow 的可信邏輯 plan 與 PTC adapter 分別由後續 P05～P09 接入，不宣稱已完成。

寫入重試沿用同一邏輯資源並重新驗權；assign_task 可回傳已異動任務的當前資料，不承諾凍結最初整列結果。bind 與 domain 交易分離，scheduler domain 寫入仍須在自身交易內重驗 job／lease。digest 不是匿名化，也不自動讓任意 handler 具備 exactly-once。

此次沒有發送真實 Discord 測試訊息、呼叫 OpenAI、手動變更正式 DB 或重啟 Bot；新 Node 提示需部署重啟載入。驗收以離線及既有回歸為範圍，不宣稱 CI 或 PTC 實際整合通過。
