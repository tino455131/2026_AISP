# Database 實作決策補充（2026-12-02）

本文件補充 [spec v1.3](../spec.md)，記錄已確認決策；未完成的規範不代表已啟用的能力。更新：2026-12-09（規格與部署政策同步）。

現行保存規則以 [spec 2.6](../spec.md#26-概念資料模型) 為規格依據；[歷史／記憶政策](history-memory-policy.md) 說明部署與 v2 相容性。歷史原文不自動到期清除，刪除採標記；記憶與交付有效期分開。

- **1C**：保存必要的原始私人回報摘錄，以 `command_evidence` 隔離。只供本人／受限內部確認流程查核，不放進組長報告或公開摘要的模型上下文。共享進度另存本人確認的版本；保留所有進入該次處理的專案來源限制。
- **2B**：支援 `contact_failed` 設定事件。須由組長確認啟用與門檻，不預設啟用，不當成已送達但未回覆的 `no_response`。
- **第一版發送策略**：沿用同一 delivery、nonce、dedupe key，失敗或結果不明都持續延後重試，直到 Discord 回傳成功及 message ID。接受可能重複訊息；發送窗口、限流、權限、操作版本、任務終止與資料到期仍可暫停／終止該操作。不增加人工解除未知交付的角色權限。
- **對話記憶**：保存 Assistant 的正式問答回覆及其問題／會話關聯。內容只存在 Artifact 一份；Delivery 是發送結果的唯一依據。只按需載入未過期、已送達且重新驗權通過的上下文。Assistant 回覆不作人類原始證據，也不觸發每日摘要。

## 部署參數與相容性

- `CONVERSATION_MEMORY_HOURS` 只管 AI 記憶，部署預設 24 小時（1–8760）；`QUERY_DELIVERY_TTL_HOURS` 獨立控制 QA 待送有效期，預設同為 24 小時。兩者到期均不清空歷史原文。舊 `CONVERSATION_RETENTION_HOURS` 只作記憶期限的相容 fallback。私人指令摘錄與確認草稿保留獨立 TTL，現有 API 預設見下一點。
- 現有 API 預設：私人指令摘錄 `command_evidence` 24 小時（`_private_evidence(ttl_seconds=86400)`）、確認草稿 1 小時（`draft_action(ttl_seconds=3600)`），均可由受信任呼叫端指定 TTL；正式部署值仍需確認。P38-C 起，草稿 `expires_at` 只代表**確認權限**期限；仍符合資格的未完成 `team_settings` 草稿（同一位現任組長且組長 epoch 未變、正式設定版本與來源歷史未變、預覽確實送達、未取消／取代／輸入失效）其結構化設定值在 `cleanup_expired()` 中暫不遮蔽，沒有額外計時器，資格一失效即照原規則遮蔽。其他種類、私人摘錄、candidate ledger、歷史與 AI 記憶規則不變；沒有 schema／migration。保留只用於本人明確「回到設定」建立新版草稿，不代表舊草稿可再確認；上線前已遮蔽或無組長 epoch 的舊草稿不可恢復，原始對話不重新解析（見 [P38-C 恢復驗證](p38c-settings-recovery-verification.md)）。這些暫存的私人原文與任務來源證據 `SourceRef` 是不同資料，不連帶清理已成立任務的來源依據。
- 設定、任務與排程介面使用 UTC 毫秒 RFC 3339；IANA timezone 在設定中保存，Windows 需要 `tzdata`。
- 新資料層為 `team_storage`；`sqlite_api.SQLiteStore` 保留訊息、語音與 demo 介面。舊 demo 紀錄不會自動升格為經來源驗證的正式任務／分享授權。
- `/ask private:true` 的正式 AI 回答使用可重試的 Discord DM；原 ephemeral 訊息只回報交付進度。私訊失敗不公開回答內容。一般 `/ask` 仍更新原本的公開處理訊息；@／reply 回覆原訊息。
- 公開受眾檢查為 deny／unknown 時，@／reply 與 `/ask` 在生成前改綁定私人交付，公開只顯示安全通知；不把原本的公開 Artifact 臨時改收件人。需啟用 Server Members Intent 才能完整查驗受眾。
- 一般對話提問或對應的 Assistant 訊息被刪除時，保留原文並標記刪除／失效，停止相關待送回答且排除一般讀取與 AI 記憶；正式任務的必要來源證據另依其保存政策處理，不被此操作連帶刪除。
- 現有 Function Calling 工具仍為 `get_current_channel_history`。PTC 以及其餘尚未接上 Discord 入口的 spec tools 不因新增資料表而宣稱已啟用。
- 人類文字、正式 AI 問答與文字會議摘要原文無自動清除期限；既有語音撤回／移除維持實際刪除。草稿／必要私人摘錄依獨立 TTL 清理，交付到期只停止待送，不抹除歷史。

## 不變量

1. DB 記錄存在不等於已送出。只有 `sent` 加 provider message ID／時間代表 Discord 已接受，仍不代表已讀。
2. 外部呼叫不能跨 SQLite 寫入交易；claim／finalize 分開提交。每個 connection 開啟 FK 與 busy timeout。
3. 來源 ACL 必須來自受信任 adapter 的當下 Discord 查驗；模型不能自行指定 actor、確認、受眾或授權。
4. schema 變更以新版本的增量 migration 處理（可新增表或欄位），不改寫已套用 SQL／checksum；保存執行前備份與交易回滾；備份及正式 DB 都保持 `.gitignore` 排除。
