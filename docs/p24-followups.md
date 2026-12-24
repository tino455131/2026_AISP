# P24 — 未回覆追問（TOOL09 `request_task_followup`）

規格：`spec.md` 3.4.3「追問規則」、3.7.1 TOOL09、AC14。程式：`team_storage/followups.py`；遷移 `team_storage/011_task_followups.sql`（只新增）。
檢查：`python -m meeting_ai.check_task_followups`、`node --test voice_bot/test/followups_launch.test.js`。

## 邊界
- **只有排程能呼叫。** 唯一操作 `followups.request_task_followup`，只被 worker 的 `schedule` tick（`schedule_tick` → `run_followups`）呼叫；不是模型工具、CLI 指令、DM 或頻道路由（名稱仍保留在 `tool_extensions.BACKEND_TOOL_NAMES`，`tools.py` 不變）。
- **後端不讀語言。** 只用 id、版本、狀態、角色、時間與真實送達收據；追問內容是固定模板（任務名稱＋期限），不含進度或私人內容。

## 啟用（不回溯）
- `followup_launch`：一次性、不可改。遷移**不**寫入；只有 worker 的 `scheduler-launch` 帶 `followups: true`（`voice_bot/src/outbox.js`；`config.followupsInitialLaunch.enabled`，預設開）才寫入，重複呼叫冪等。這個旗標（環境變數 `TASK_FOLLOWUPS_INITIAL_LAUNCH`，設 `0` 只是「這個 worker 不要求初次啟用」）**不是**關閉開關：切點一旦存在，任何 worker 的 `schedule` 輪詢都會執行追問流程；真正的關閉開關是團隊設定 `max_followups = 0`。
- 只有 `inquiries.sent_at >= launched_at` 且該時間等於一筆真實 DM 收據（`provider_message_id` 為數字、`task_notice`、收件人＝主責、job 為 `reminder`）的詢問才合格。升級時已存在的示範詢問永遠不追問；之後同一詢問收到額外 offsets 的提醒也不會復活（`sent_at` 從不重設）。

## 一個邏輯追問
`task_followups`（id 由 inquiry＋seq＋round 推導；job／artifact／delivery id 皆由它推導，重試不可能產生第二個）。
- `seq = followup_count + 1`；`followup_count < max_followups`。同一詢問同時最多一個 `pending`（部分唯一索引）。
- 到期＝最近一次真實 ACK（`sent_at`、提醒或追問）與最近失敗輪結束時間中較晚者＋`followup_interval_minutes`，到期才建立（不預排）。停機後只補一則，下一次從它的 ACK 起算。
- 同一詢問的提醒正在送出或同時到點（含額外 offsets）→ 順延；追問進行中才出現提醒 → `superseded`，不耗輪次。
- 有效期一個間隔；逾時或被判定過期（`expired`／`stale`）的輪次至少再隔一個間隔才重排，同一 seq 最多 `MAX_ROUNDS=3` 輪。
- 每一則真實收據都保留（該輪列 `acked`），但 `followup_count` 對每個邏輯 `(inquiry, seq)` 只加一次：`note_followup_acked`（只由 `finish_delivery` 呼叫）要求同 seq 沒有其他已 ACK 的輪次、且目前計數恰為 `seq - 1`，所以不論舊輪次的晚到收據或新輪次先到都不會重複計數或跳號；同一 seq 仍待送的其他輪次在同一交易內關閉（`closed`，不耗輪次），其 delivery 停止，即使已被領取，內容／開始送出也會重驗而拒絕。晚到的收據會把「下一次追問」順延到最近一則真實 ACK ＋ 間隔。
- 每一輪是獨立的 delivery，`provider_nonce` 因 `UNIQUE(team_id, provider_nonce)` 不能跨輪共用；同一輪的重試沿用同一個 delivery 與 nonce。

## 驗證（領取、讀取內容、開始送出都重做）
`assess` 是唯一的判斷者；`verify`（proof kind `task_followup`，`workflow_delivery.delivery_authority`）重新推導：job 綁定的設定版本為人類確認且不新於現行版本、封存的顯示時區仍是現行確認的時區（時區變了就停止並以 `superseded` 重排，不耗輪次；不影響顯示的設定變更則保留同一個邏輯追問）、啟用、詢問仍為 `awaiting_reply`（已回覆含待釐清／待確認即停）、主責與任務版本、狀態、來源在場、現行設定為人類確認且仍開啟追問、到期、未過期、未與提醒碰撞、固定文字，以及 owner-only 資源與備案的 id／摘要。`outbox._eligible` 對 followup job 只要求 job 仍有效，不看 `delivery_windows`。Discord 端仍即時檢查收件人與機器人的來源權限。

## 回覆
追問是同一詢問的另一則 `task_notice`；`inquiries.reminder_reply` 也接受 job 為 `followup` 且 `inquiry_id` 相同者，所以 Discord Reply 綁定到同一筆詢問，沿用既有 P21 對話與 `record_reply`。
