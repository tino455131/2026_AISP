# P28 TOOL03：會議結束後的背景整理

## 範圍與界線

- 對應 spec 3.3、AC01／AC02。模型**只**透過隊友的 `meeting_ai/meeting_tools/summarize_meeting.py`（PR #102，另案安裝，本 PR 不複製、不修改）詮釋會議；後端不讀任何語言內容，只驗證結構、證據 ID、作者、版本、角色與即時權限（P50）。
- 沒有任何公開的模型工具可以呼叫整理；整理只由持久工作觸發。

## 流程

1. **排入。** P27 結束會議時，若 Node 設定 `meetingSummary.enabled`（請求旗標 `meeting_summary`）且 `live_activation()` 成立（已安裝整理檔、`OPENAI_API_KEY`、`VOICE_BOT_TOKEN`、未設 `MEETING_SUMMARY_DISABLED=1`），`meetings.summarizing` 的 hook 在**結束會議的同一筆交易**（SAVEPOINT 內）寫入 `meeting_summary_jobs`。回覆只有此時才說「已排入背景整理」（封存在會議紀錄中，重放同樣誠實）。否則不排入，回覆維持「只記錄開始與結束」。**沒有任何掃描歷史會議的程式**，重啟、升級或啟用都不會補整理舊會議。
2. **驅動。** `voice_bot/src/meeting_summary.js` 在既有 `startOutboxWorker` 迴圈每 3 個 tick 啟動一次 `python -m meeting_ai.meeting_summary_worker --one`：不被 tick 等待、同時只跑一個、逾時終止（租約較長，會自動恢復）。閒置時只做一次索引查詢。
3. **租約與重試。** `claim` 取得租約並計一次嘗試；失敗退避 60 s／300 s，最多 3 次；租約過期的工作可被重新領取，最後一次過期則標為 `failed`。永久錯誤（整理檔不存在或無效、會議過長）立即 `failed`。`failed` 時私訊組長（代碼，無會議內容）。
4. **處理。** `MeetingAnalysisRuntime`（兩次即時授權、重建快照、結構驗證）→ 規劃（純結構）→ 即時查證（主責是否為真人成員、主責的來源權限、組長與機器人授權）→ 以可信讀取路徑擷取被引用訊息為證據 → **一筆交易**：驗租約、重建並比對整個快照、確認組長與任期、逐項寫入、排入公開貼文與私訊、完成工作。交易內沒有任何網路 I/O。
5. **逐項規則。**
   - `assign`：請求者＝目前組長（同一任期）、依據訊息由該組長撰寫且在任期開始之後、主責為真人成員、期限在已確認時區解析為未來時刻、一則訊息一個候選 → `task_origin.commit_assignment`（共用任務服務）。主責來源權限不是 `allow` → 任務暫停（`awaiting_leader_decision`），**只**私訊組長。不符任一條件 → 待確認提案。
   - `propose_task`：`task_proposals.commit_proposal`（版本化、含出處，動作者＝主要依據訊息的作者）。
   - `reference_existing`：只列出，不重複建立；同一來源訊息已有任務（含已結案）或提案：不重複、不修改。
   - `change_existing_review`：只列出供組長審核，**不會自動修改**；組長可直接在頻道明確指示。
   - `dismissed`：不建立、不列出。
   - 同一則訊息含多個候選：全部不寫入，列為需要釐清。
6. **貼文。** `queue_source_summary_in_transaction`（outbox 服務身分，每場會議一則，≤ 15000 字；超過 2000 字由 outbox 以附件送出）。所有項目附訊息連結；被引用的訊息都擷取為證據並綁在貼文上。貼文的 proof 同時封存來源的 `history_version`（編輯或刪除會使其遞增，一般新增訊息不會）：outbox 在領取、讀取內容與送出前（`delivery_authority`）要求來源版本仍相同，且每則被引用的訊息仍是未編輯、未刪除的當前訊息，否則停止送出。因此**來源中任何訊息（含未被引用、邊界以外的）被編輯或刪除**，尚未送出的摘要就會停止，不會公開過期內容；已完成的工作不會自動重新整理。只有整理工作產生的貼文會封存版本，其他會議貼文的檢查與先前完全相同。
7. **進度只在帳本。** `meeting_summary_jobs` 是唯一的進度權威；`meetings` 列在結束後完全不動（狀態維持 `ended`，版本不變：分析快照釘住該版本，`schema.sql` 的 `meetings_version_bump` 也不允許無版本遞增的更新）。
8. **私訊通知。** 主責無來源權限而暫停的任務、以及整理最終失敗，只私訊目前組長（`purpose='leader_report'` 的 DM，**沒有** `meeting_id`——每場會議一則公開摘要的唯一索引 `one_meeting_summary` 專屬於公開貼文；proof 綁定工作、會議、組長任期與來源版本）。組長異動會使未送出的通知失效；來源被編輯／刪除也一樣。公開貼文對暫停的任務與一般提案使用同一種中性的「待組長確認」說法，不含任何權限、風險、暫停或提醒的線索，也不承諾提醒。失敗代碼只接受固定格式的識別字，其餘一律顯示為 `ERROR`；公開貼文從不顯示代碼。
9. **提交時再檢查期限。** 期限在查證時解析為未來時刻，交易提交時若已過期，`assign` 降為待確認提案（期限留空），不會建立已逾期的任務。已存在的提案（同一來源訊息）依其真實內容回報，不會被模型的新說法覆寫；已處理過的提案只列在「已有的任務」，不會復活。

## 設定

| 項目 | 說明 |
|---|---|
| `MEETING_SUMMARY_WORKER=0` | 關閉 Node 驅動與排入（預設開啟）。 |
| `MEETING_SUMMARY_DISABLED=1` | Python 端停用開關。 |
| `MEETING_SUMMARY_MODEL`、`OPENAI_API_KEY` | 沿用既有模型設定；Responses API、strict JSON schema、`store=False`。 |
| `DISCORD_GUILD_ID` | 只處理設定的伺服器。 |

## Migration

`team_storage/006_meeting_summary.sql`（只新增、有 checksum）：`meeting_summary_jobs`（不可刪除、身分不可改、結束後不可變）。`migrations.VERSION=6`。

## 已知限制

- 待確認提案的澄清目前列在貼文並說明組長可直接在頻道指示，尚未提供單筆可回覆的預覽。
- 對既有任務的異動只列出，尚未接 P53 核准按鈕。
- 為了最大的供應商相容性，傳給 OpenAI 的 schema 只拿掉 `minLength`／`maxLength`（`wire_schema`，只在線路上）；插件使用的 `ANALYSIS_SCHEMA` 原物件不變，後端 `validate_analysis` 仍嚴格驗證所有長度與結構。其餘關鍵字是否被接受仍需實際呼叫確認；不接受時工作會誠實失敗並私訊組長。
- 來源版本一旦因任何編輯／刪除改變，尚未送出的摘要會停止且不會自動重做；組長需要時請在頻道重新說明（本 PR 不新增重新整理指令）。
