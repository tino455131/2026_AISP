# Database 實作決策補充（2026-12-02）

本文件補充 spec v1.2，記錄使用者在本對話確認的後續決定；不表示所有 spec tools 都已實作。

2026-12-03 更新：問答原文改為無自動到期期限，刪除改為保留原文及標記。下方 24 小時「原文清理」與刪除後「清空內容」描述已由 [歷史／記憶政策](history-memory-policy.md) 取代；24 小時現在只作 AI 記憶預設，交付期限另設。

- **1C**：保存必要的原始私人回報摘錄，以 `command_evidence` 隔離。只供本人／受限內部確認流程查核，不放進組長報告或公開摘要的模型上下文。共享進度另存本人確認的版本；保留所有進入該次處理的專案來源限制。
- **2B**：支援 `contact_failed` 設定事件。須由組長確認啟用與門檻，不預設啟用，不當成已送達但未回覆的 `no_response`。
- **第一版發送策略**：沿用同一 delivery、nonce、dedupe key，失敗或結果不明都持續延後重試，直到 Discord 回傳成功及 message ID。接受可能重複訊息；發送窗口、限流、權限、操作版本、任務終止與資料到期仍可暫停／終止該操作。不增加人工解除未知交付的角色權限。
- **對話記憶**：保存 Assistant 的正式問答回覆及其問題／會話關聯。內容只存在 Artifact 一份；Delivery 是發送結果的唯一依據。只按需載入未過期、已送達且重新驗權通過的上下文。Assistant 回覆不作人類原始證據，也不觸發每日摘要。

## 部署參數與相容性

- `CONVERSATION_RETENTION_HOURS`：本機第一版部署預設 24 小時，可設定 1–8760 小時；這是本次新增的保守部署預設，並非 spec 原定天數。新私人證據 API 預設同為 24 小時，可由受信任呼叫端傳入期限。正式部署前應確認保存與備份政策。
- 設定、任務與排程介面使用 UTC 毫秒 RFC 3339；IANA timezone 在設定中保存，Windows 需要 `tzdata`。
- 新資料層為 `team_storage`；`sqlite_api.SQLiteStore` 保留訊息、語音與 demo 介面。舊 demo 紀錄不會自動升格為經來源驗證的正式任務／分享授權。
- `/ask private:true` 的正式 AI 回答使用可重試的 Discord DM；原 ephemeral 訊息只回報交付進度。私訊失敗不公開回答內容。一般 `/ask` 仍更新原本的公開處理訊息；@／reply 回覆原訊息。
- 公開受眾檢查為 deny／unknown 時，@／reply 與 `/ask` 在生成前改綁定私人交付，公開只顯示安全通知；不把原本的公開 Artifact 臨時改收件人。需啟用 Server Members Intent 才能完整查驗受眾。
- 一般對話提問或對應的 Assistant 訊息被刪除時，清空對話內容並停止相關待送回答；正式任務的必要來源證據另依其保存政策處理，不被此操作連帶刪除。
- 現有 Function Calling 工具仍為 `get_current_channel_history`。PTC 以及其餘尚未接上 Discord 入口的 spec tools 不因新增資料表而宣稱已啟用。
- 舊文字／語音資料保留，不對既有完整訊息庫套用新的到期刪除政策。新對話及必要私人證據遵守新增期限；清理會先停止相關待送操作。

## 不變量

1. DB 記錄存在不等於已送出。只有 `sent` 加 provider message ID／時間代表 Discord 已接受，仍不代表已讀。
2. 外部呼叫不能跨 SQLite 寫入交易；claim／finalize 分開提交。每個 connection 開啟 FK 與 busy timeout。
3. 來源 ACL 必須來自受信任 adapter 的當下 Discord 查驗；模型不能自行指定 actor、確認、受眾或授權。
4. migration 只增表，保存 checksum、執行前備份與交易回滾；備份及正式 DB 都保持 `.gitignore` 排除。
