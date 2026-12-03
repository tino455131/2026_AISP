# 歷史保存／AI 記憶更新報告

2026-12-03｜`claire`｜已套用本機正式 DB，未 commit、未 push。

## 已完成

- 人類文字訊息及正式 AI 問答原文不再自動到期清除。Discord 刪除改填 `deleted_at`，保留原文與 tombstone，阻擋晚到編輯及 backfill 復活。
- AI 記憶使用 `memory_expires_at`，預設 24 小時；`CONVERSATION_MEMORY_HOURS` 與待送回答的 `QUERY_DELIVERY_TTL_HOURS` 分開。到期停止記憶／交付，不抹除歷史。
- 一般讀取排除已刪除／失效內容。衍生回答保留原文並標記 `invalidated_at`；來源刪除或編輯時使同來源一般回答失效。生成前後檢查來源版本，變動時提示重新提問。
- 文字會議保存前檢查輸入刪除標記，舊摘要也在 migration 時補查 v1 tombstone。批次刪除改成每個頻道一次失效處理，加入來源與交付查詢索引。
- Bot 重新加入 server 時，依新鮮 Discord 頻道列表或即時訊息恢復已確認存在的來源；舊刪除內容、失效回答與停止的交付不恢復。

主要程式：`team_storage/migrations.py`、兩份 `002_*.sql`、`conversations.py`、`outbox.py`、`tasks.py`、`sqlite_api.py`、`meeting_ai/ask_channel.py`／`summarize_text_meeting.py`、`text_bot/bot.py` 與 Node 問答／outbox 入口。設定範例、SQL API 說明與 [架構 HTML](database-design.html) 已同步更新。

## 驗證

- Python **179 passed、1 skipped**；Node **62 passed**。略過項目為選用 `opencc`。新增涵蓋 v1→v2／回滾、保存與記憶／交付期限分離、刪除／編輯／晚到 ACK、來源變動提示、批次處理與重新加入 server。
- 實際呼叫 Claude Code **3 輪**：Opus（CLI 回報 `claude-opus-5-5`），high／medium／medium。依審查修正舊摘要回填、交付提示、批次掃描、thread metadata、空值設定、編輯後記憶及重新加入問題；第三輪同意靜態審查結案，無已知待修問題。測試由 Codex 執行，Claude 沒有執行 DB／Discord 測試。
- 先用正式 DB 副本演練，再套用 v2。v1 SQL／checksum 未覆寫；正式 DB 維持 **42 張表**。對 **41 張既有內容表**的原有欄位及完整列內容做 hash 比對，一致；`integrity_check=ok`、FK violations **0**、未對應會議 **0**，重複升級無變更。
- 升級備份：`data/backups/messages-20261203T071959-43a59f28.sqlite3`（UTC 檔名，Git 忽略）。DB、備份及私有驗證紀錄未納入版本控制。安裝後從非 repo 工作目錄驗證兩份 v2 SQL 資源可讀。
- Bot 已啟動，Node 與文字 logger 均登入，Node→Python storage bridge 通過；啟動檢查未見 traceback／outbox error，自動錄音維持關閉。
- 發 PR 時依作者要求排除本機測試檔，另外從 Git index 匯出完整待提交內容的隔離副本，僅執行倉庫原有測試：Python **126 passed、1 skipped**；Node **32 passed**，均通過。上方 179／62 為包含本機新增測試的完整結果，兩組範圍不同，未宣稱 CI 已通過。

## 使用範圍

未新增讀取已刪除原文的 Discord／模型工具；來源權限仍須逐次查驗。舊版已清空的內容未從備份還原。私人確認草稿／必要摘錄的獨立 TTL，以及語音撤回的實際刪除流程保持原有行為。完整規則與 downgrade 限制見 [保存政策](history-memory-policy.md)。

重新加入的來源恢復依賴合併啟動中的文字 logger；若只跑 Node 元件不會自動恢復。來源尚未恢復時，首則提問可能需重送。取消背景工作也無法中斷已進入執行緒的短暫 DB 寫入，交付仍以即時 Discord 驗權為準。

本次未發送真實 Discord 測試訊息、呼叫付費 OpenAI 生成或做 GPU／ASR 驗收。自動測試與靜態審查不代表所有外部情境皆已驗證。
