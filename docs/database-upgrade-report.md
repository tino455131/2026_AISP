# Database 升級報告

這是 2026-12-02 首次升級的紀錄。2026-12-03 的歷史保存／soft delete 更新見 [後續報告](history-memory-update-report.md)，目前規則以 [歷史／記憶政策](history-memory-policy.md) 為準。

2026-12-02｜branch：`claire`｜依據：spec v1.2 與本次確認的 1C、2B、until-ACK 決策。已修改本機 code、升級實際 DB 並啟動 Bot；未 commit、未 push。

## 修改內容

| 位置 | 實際修改 |
|---|---|
| `team_storage/schema.sql`、`migrations.py`、`upgrade.py` | 新增 30 張正式表及 1 張 migration ledger，保留原有 11 張表。加入同 team 的 composite FK、版本／確認／去重限制、checksum、交易及一致性備份。 |
| `team_storage/store.py`、`tasks.py` | 建立來源證據、私人摘錄、設定草稿／確認、任務異動與共享進度的內部 API；角色、版本、確認內容由後端檢查。 |
| `team_storage/conversations.py`、`meeting_ai/ask_channel.py` | 正式問答先存入 DB；依使用者、來源、私密模式隔離記憶。Assistant 回答只存一份 Artifact，已送達、未過期且重新驗權後才載入。刪除提問會清空相關記憶及停止待送回答。 |
| `team_storage/outbox.py`、`voice_bot/src/outbox.js` | 交付先排入 outbox，送出前即時驗權，收到 Discord message ID 才記 `sent`。明確失敗／結果不明沿用原 delivery、nonce 延後重試，權限、版本及到期條件仍可暫停或停止。 |
| `mention_chat.js`、`channel_ask.js`、`replies.js`、`index.js` | @Bot、回覆與 `/ask` 對接持久化交付；公開受眾無法確認安全時，在生成前改綁定 DM，公開只放安全通知。啟動定期 worker。 |
| `sqlite_api.py`、`pyproject.toml` | 保留原訊息／語音／demo API；文字會議同步正式資料層，更新或刪除時同步處理衍生摘要。補齊套件及 Windows timezone 依賴。 |

正式 schema、六組 ER diagram 及欄位可在 [架構 HTML](database-design.html) 查看，由實際 DDL 產生；細節見 [實作決策](database-implementation-decisions.md)。

## 驗證結果

- 先在 DB 副本演練，再升級 `data/messages.sqlite3`。升級前後逐表比較筆數及完整列內容的 SHA-256，原有 **11 張表一致**。
- 正式 DB 共 **42 張表**；`integrity_check=ok`、FK violations **0**、未對應舊會議 **0**；重複升級不再變更 schema。
- 本機備份：`data/backups/messages-20261201T213443-e1669794.sqlite3`。檔名使用 UTC；備份、DB 與私有驗證紀錄均未納入 Git。
- Python：**159 passed、1 skipped**；Node：**60 passed**。包含舊功能回歸，以及確認／版本、權限撤銷、晚到 ACK、重試、刪除、記憶隔離與 migration 回滾案例。略過的是未安裝選用 `opencc` 的轉換測試。
- 從非 repo 工作目錄驗證安裝後可匯入 `sqlite_api`、`team_storage` 及 schema 資源。完整測試需允許 Windows asyncio 建立本機 socketpair；沙箱限制曾使測試等待，移至允許的環境後通過。
- 依使用者要求實際呼叫 Claude Code **3 輪**審查；模型回報 `claude-opus-5-5`，首輪 high、後兩輪 medium。修正打包、備份鎖定、交付狀態、受眾處理、刪除及晚到 ACK 等問題後，第三輪同意已審查範圍內無已知待修缺陷。Claude 是靜態審查，測試由 Codex 另外執行。
- Bot 的 Node 與文字 logger 均已登入；Node → Python storage bridge 檢查通過。啟動檢查未見 traceback 或 outbox error，自動錄音維持關閉。

## 使用差異與驗證範圍

- `/ask private:true` 的回答改由可重試 DM 交付，ephemeral 只顯示狀態。DM 接收關閉時會重試，不會將內容公開。
- 新對話預設保存 **24 小時**，可用 `CONVERSATION_RETENTION_HOURS` 設定 1–8760 小時。舊完整訊息庫及備份不自動套用此清理政策；備份／WAL 的保存須另行管理。
- 目前註冊的模型 tool 仍只有 `get_current_channel_history`。正式任務／設定 API 已建立；完整 spec tools、持久化提醒工作產生器及 PTC 尚未接上。既有 `demo_*` 保留為測試流程。
- 記錄的是正式 AI 問答，並非每則操作提示。Assistant 回答不是人類事實來源，也不計入每日人類活動。
- 未發送真實 Discord 測試訊息、呼叫付費 OpenAI 生成或執行 GPU／ASR 驗收。刪除事件的端到端驗證需實際 Discord 操作，現有文字 logger 已連接刪除 handler 並運作中。自動化測試與靜態審查不能保證所有情境皆無錯；until-ACK 策略仍可能重複發送，`sent` 也不等於已讀。
