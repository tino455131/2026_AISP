# P06 可信證據與完整來源追蹤報告

日期：2026-12-09。Phase 1，基於 P05；沒有 schema migration，也沒有新增模型可呼叫的任務工具。

## 修改

- `team_storage/evidence.py`：同一讀交易取得原始訊息與來源版本；每個請求獨立保存 read receipt。必要摘錄從原始 DB 擷取，寫入前重驗作者、內容 digest、來源版本及有效狀態，不接受模型編造的 ID／作者，也不以刪除前的歷史摘錄補成一般原文。
- `meeting_ai/evidence.py`：證據 capability 綁定可信 scope、當次 tracker 與即時授權。當次訊息的 fallback 必須符合事件 ID 與作者；team 不符、成員離開、權限不明或原文未入庫時拒絕。
- `ask_channel.py`、`source_access.py`、`conversations.py`：正式問答接入 tracker；讀過 A+B，即使回答只引用 A，保存時仍保留 A+B。載入記憶也保留完整來源，來源版本改變時拒絕保存。
- `store.py`、`tasks.py`：回答、新任務與草稿在原寫交易內驗證 snapshot，保存 `resource_sources`／`resource_evidence`。新指派的 primary proof 必須本次重新 capture，記憶帶入的 ref 不能直接當新命令；已成立操作可沿用原結果，刪除原訊息不撤銷既有任務證據。
- 私人必要摘錄使用獨立 `command_evidence` 與本人綁定的 opaque ref，不複製到專案 snapshot 或組長可共享內容。私人 TTL 與長期歷史／任務證據分開，未更動既定政策。
- 增加可推送的合成示範、介面契約與使用者驗證說明；spec／README 同步目前接入範圍。

## 驗證與 review

- 最終本機：Python **299 passed、1 skipped**；Node **86 passed**。其中 P06 **24 項**針對性測試，依使用者偏好只留本機，不隨 PR 推送。
- 涵蓋完整來源聯集、假 ID／作者、讀取／capture／保存間編輯刪除、現有任務證據保留、舊記憶不能充當新指派、跨請求隔離、private ref 跨本人拒絕、私人 TTL 分離、正式問答接線與模型偽造 metadata 拒絕。既有 v1→v2 升級、checksum 與失敗回滾測試也包含在回歸內。
- Git index 隔離發布副本原有測試：Python **126 passed、1 skipped**；Node **32 passed**；合成 CLI 五項均為 `true`、exit code 0，不依賴本機未推送測試。
- Claude Code Opus（實際回報 `claude-opus-5-5`）三輪靜態 review：首輪同意接入路徑並提出收緊項目，修正後第二輪無阻擋問題；最後作者檢查修正經第三輪明確同意。Claude 未執行測試，以上執行結果由 Codex 驗證。

## 你可以怎麼驗證

在 repo 根目錄執行：

```powershell
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_provenance
$LASTEXITCODE
```

成功：五項均為 `true`，最後為 `0`。這只使用臨時合成 DB，不讀金鑰、不連 Discord／OpenAI、不影響正式 DB，也不需重啟。各項意義及本機測試命令見 [P06 驗證說明](p06-evidence-verification.md)。

## 範圍與後續

未重啟正式 Bot，沒有主動修改正式 DB／ACL 或發送 Discord 測試訊息。Python worker 會在下一次問答載入工作目錄程式，並非凍結於目前 Node 啟動版本。

自然語言任務、一般 DM 與確認 UI 尚未接通；既有 `update_task` 的來源擴增、工具結果追蹤、跨請求重播 fingerprint、未關聯 SourceRef 清理與私人受眾追蹤仍須在相關 handler 啟用前完成，詳見 [P06 契約的後續條件](p06-evidence-contract.md#後續工具啟用前的必要條件)。不以本機示範宣稱 Discord 完整流程或 AC24 已全部通過。下一步為 P07 模組格式、loader／registry 與 executor。
