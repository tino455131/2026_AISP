# P07 工具模組與共用執行框架報告

日期：2026-12-09。基於 P06；沒有 schema migration，也沒有新增正式啟用的任務工具。

## 修改

- `tool_contract.py`／`tool_registry.py`：固定 ToolModule v1 格式，自動掃描核准 package。檢查名稱、schema、保留欄位、巢狀 strict model、service 版本與相容性；重名或載入失敗不發布部分 registry。支援加到共同基線，不修改中央工具名稱清單。
- `tools.py`／`tool_context.py`：沿用 P04–P06 驗權與證據規則。結果使用統一 DTO；write service 強制來源 snapshot，一個具名步驟每次執行只允許一次 service write。resource 結果／重播先驗權並追蹤全部來源；無來源與私人受眾資源拒絕。
- 修正 context 複製後的 tracker／scope 不一致風險：history、capture、結果都使用當次 tracker；跨 context 移植 reader 或換 scope 沿用舊 capability 會拒絕。
- `team_storage/tool_plan.py`：在既有 operation_requests 保存後端具名 plan、語意 digest 與 workflow namespace。重啟恢復原步驟，不用模型 call ID 或次序分配寫入身分。assign_task 的新 semantic replay 參數允許觀測集合不同時回原操作，舊可信 seed 呼叫保持相容。
- `tool_loop.py`：共用序列、多輪、次數與 timeout 邊界，保留 output／call ID，強制 store=False。待釐清、待確認、queued 或 error 立即結束。history 已移為正式模組，原問答 route 與錯誤呈現保留。
- 提供單檔工具範例、離線驗證 CLI 與組員開發說明。範例／合成 write 不在正式允許清單；PTC 預設不啟用。

## 驗證與 review

- 最終本機：Python **365 passed、1 skipped**；Node **86 passed**。P07 針對性 **66 passed**；測試依使用者偏好只留本機，不隨 PR 推送。
- 涵蓋單檔新增且原 history 正常、載入失敗、schema／依賴／權限拒絕、具名 plan 恢復與衝突、寫入後 timeout、缺來源的已提交結果重播、一次寫入 budget、完整來源、context 複製隔離、各種停止狀態、輸出大小／錯誤與時間上限。
- 最終 Git index 隔離發布副本：原有 Python **126 passed、1 skipped**；Node **32 passed**；P06／P07 合成 CLI 各五項 true、exit code 0，不依賴本機未推送測試。
- Claude Code Opus（回報 claude-opus-5-5）四輪靜態 review：先修 tracker／scope、無來源與結果 guard，再收緊 reader、schema 序列化與寫入 budget；最終明確同意無 P07 阻擋問題。Claude 未跑測試，以上結果由 Codex 執行。

## 你可以怎麼驗證

在 repo 根目錄：

```powershell
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_tool_framework
$LASTEXITCODE
```

成功：五項都是 `true`，最後為 `0`。只用臨時合成 DB／假模型，不需 key、網路或 Bot 重啟，不影響正式 DB。詳見 [驗證步驟](p07-tool-framework-verification.md)；分工格式見 [組員開發說明](p07-tool-module-guide.md)。

## 範圍

未重啟正式 Bot，未主動改正式 DB／ACL 或發測試訊息；Python QA 下一次問答會讀目前工作目錄。正式工具仍只有 history。P08 才接自然語言新工具路由、動態能力與 workflow 呈現；P09 才接真正 PTC，P11／P12 才接私人受眾與確認 UI，不以合成案例宣稱這些已完成。handler／service 是經 review 的可信 Python，現有完整 context facade 後續可縮減；不宣稱可 sandbox 任意後端程式。write 回錯誤可能已有提交，須沿用原 plan 重播核對，不能改 key 重送。
