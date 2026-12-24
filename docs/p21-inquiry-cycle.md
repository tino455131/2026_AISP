# P21 — 進度詢問週期（inquiry）規格與 P23 介面

範圍：`team_storage/inquiries.py`、`outbox.finish_delivery` 的收據掛鉤、`acknowledge_inquiry` 原生工具、Reply-only 進度回報。
不變更 P22 planner／dispatcher、不新增 migration、不改 `tools.py`、`ai.js`、`ingest.js`、`slash_commands.js`。

## 原則（P50）
- 後端不讀語言：不用關鍵字、正規表示式、模糊比對。「收到／部分資訊／狀態不明」「這句是不是進度」「是哪個任務」全由模型以工具決定。
- 後端只驗證：結構、版本、角色、成員資格、Discord 訊息 id（只認本 bot 實際送出的 `provider_message_id`）、即時來源權限。
- 模型永遠不選 id：`acknowledge_inquiry` 只有 `reply_kind`；`task_progress_report` 不給 `title_query`／`ordinal` 時，後端以 Reply 綁定或「唯一一筆有權限的詢問」決定任務，多筆就回覆請改用 Reply，不猜。

## 資料模型（重用既有欄位）
| 事實 | 欄位 |
|---|---|
| 一個任務最多一筆進行中詢問 | `inquiries` + `one_active_inquiry` |
| no_response 起算點 | `inquiries.sent_at`（只設一次，不重設） |
| 已回覆（停止 no_response） | `state='reply_received'`、`reply_received_at`（首次時間保留）、`reply_event_key` |
| 追問次數 | `followup_count`（跨 offset 保留；P24 起只有追問私訊的 Discord ACK 加一，見 `docs/p24-followups.md`） |
| 提醒與詢問、任務／版本／設定的綁定 | `deliveries.job_id` → `scheduled_jobs`（task／owner／task_version／settings_version／offsets）＋ `deliveries.inquiry_id` |
| Reply 的訊息 id | 請求欄位 `inquiry_reply_message_id`（與設定的 `reply_to_message_id` 分開），對照 `deliveries.provider_message_id`；不落地、不覆寫設定流程的 reply id |

## 週期
1. P23 handler（在 dispatch 交易內）呼叫 `ensure_open_inquiry(c, fire.job, task=fire.task, settings=fire.settings)`。
2. 同一任務與主責的所有 offset（含合併補發 job）共用同一筆開啟中的詢問；`sent_at`／`reply_received_at`／`followup_count` 不被重設。
3. 主責或任務變更（`update_task`）、完成、取消會關閉詢問；已確認的進度（`record_progress`）關閉詢問；下一次提醒才會開新一筆（新週期）。
4. 只有「本 bot 實際送達、DM、purpose=`task_notice`、收件人 = 詢問主責」的 delivery 會在 `finish_delivery` 設定 `sent_at`（`note_inquiry_sent`）。
5. 成員回覆：Discord Reply 到該提醒（`reminder_reply` 驗證 id 與收件人）或自然 DM（`open_candidates`＋即時來源檢查，唯一一筆才自動對應）。`record_reply` 同一交易內再驗角色／版本／狀態。
6. 預覽：`task_progress_report` 為正確任務成功建立預覽後立刻 `record_reply(task_id=…, optional=True)`，早於使用者確認；仍不寫入 `progress_updates`，也不公開分享任何內容。

## P23 介面
```python
from team_storage.inquiries import ensure_open_inquiry

def handler(store, c, fire):                       # scheduler.register_handler('reminder', handler)
    found = ensure_open_inquiry(c, fire.job, task=fire.task, settings=fire.settings)
    inquiry_id = found['inquiry']['id']            # found['created'] 表示新週期；found['binding'] 是此 delivery 所代表的事實
    # 同一個交易內：每個 reminder job 一筆 task_notice artifact（destination=('dm', owner)）與一筆 deliveries：
    #   job_id=fire.job['id'], inquiry_id=inquiry_id, transport_kind='dm'
    # 並附上可信 proof／sources／actor／bot 即時授權（P23 負責）。
```
- 例外：`STALE_JOB`（job 與現況不符；scheduler 會標為 stale，不重試）、`INVALID_ARGUMENT`（不是已規劃的 reminder）。
- 不可在 handler 內自行寫 `inquiries.sent_at`；只有送出收據（`finish_delivery(message_id=…)`）會設定。
- delivery 必須是 DM、`task_notice`、收件人為詢問主責，否則不會啟動 no_response（也不會被 Reply 綁定）。

## DM 執行期
- **Node（`voice_bot/src/dm_chat.js`）**：Discord Reply 到本 bot 的訊息時，設定草稿（按鈕 `team-confirm:`）仍送 `reply_to_message_id`；其他 bot 訊息改送**另一個欄位** `inquiry_reply_message_id`（未驗證的候選 id）。Reply 到他人訊息兩者都不送。
- **`ask_dm.answer_dm`**：欄位另行驗證（純數字）；`inquiries.reminder_reply(store, request)` 只用 `inquiry_reply_message_id` 對照本 bot 的送達收據（DM、`task_notice`、收件人＝本人、job↔inquiry 鏈一致）。無論是否驗證成功，該欄位一律在進入設定流程前移除，所以未驗證的 id 絕不當成設定 Reply；驗證成功時只把 `{'inquiry_id','task_id','delivery_id'}` 交給 `TaskBinder(inquiry_reply=…)`。
- **工具**（只在原本的來源自由 DM 提供）：`acknowledge_inquiry(reply_kind)`、`task_progress_report`（沒有指定任務時，以 Reply 綁定或唯一一筆詢問對應）。每次動作前即時檢查任務所有來源（拒絕或未知＝不顯示、不記錄），寫入交易再驗主責、版本、狀態。
- **候選上限**：`open_candidates` 取 `MAX_CANDIDATES+1` 筆；Reply 綁定的 id 在 SQL 的 `LIMIT` 之前過濾；純 DM 超過上限就 fail closed（回覆請改用 Discord Reply），不會因為前 6 筆沒權限而誤判唯一。
- **Reply 綁定的進度回報**：任務固定為被回覆的那一筆；`title_query`／`ordinal` 只能指到同一筆同一版本，否則拒絕（`INQUIRY_CONFLICT`，不建立預覽、不記錄）；綁定失效回 `INQUIRY_STALE`，不會退回問「哪一筆任務」。
- **提示**：`TaskBinder._inquiry_hint` 只讀資料庫（不打 Discord）：Reply 綁定時加入 `INQUIRY_REPLY_GUIDE`；否則本人有已送達且進行中的詢問時加入 `INQUIRY_OPEN_GUIDE`（只表示可用，不含數量、名稱、id 或內容）。沒有詢問時完全不提。

## 測試（`python -m meeting_ai.check_inquiry`、`node --test voice_bot/test/task_dm_reply.test.js`）
- 離線資料層：helper 並行／跨 offset 保留、收據只啟動一次、錯收件人／頻道傳輸不啟動、Reply 解析、回覆不是進度、進度確認關閉週期。
- 經 `answer_dm` 的真實 DM 路徑（腳本模型只選工具與結構化參數）：提示、純 DM「收到」、拒絕權限、無關閒聊、多筆不猜、未驗證 id、Reply-only「80%」預覽＋回覆收據、衝突標題／序號、失效綁定、他人 Reply、超過 6 筆。
- Node：設定 Reply 不變、其他 bot 訊息走 `inquiry_reply_message_id`、他人訊息兩者皆無。

## 已知限制／待 P23
- 離線測試以同一個 `note_inquiry_sent` 模擬送達。P23 已接通：`team_storage/task_reminders.py` 的 handler 呼叫 `ensure_open_inquiry`，並以後端保存的 `task_reminder` 綁定紀錄（SHA-256 摘要比對，非密碼學簽章）建立 task_notice delivery，真實 `finish_delivery` 的收據才開始計時（見 `meeting_ai/check_task_reminders.py`）。
- `no_response` 的通報由後續階段讀 `sent_at` + `state='awaiting_reply'` 判斷；P21 只保證起算點與停止條件。
- 同一次 DM 同時出現「收到」與實際進度時，`first_only` 只執行第一個工具；實際進度走 `task_progress_report`（預覽時一併記錄回覆）。
