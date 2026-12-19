# P25：組長事件私訊

只做事件私訊；定期彙報（P26）與其他後續項目不在此範圍。後端只看結構（編號、版本、角色、狀態、送達回執、Discord 錯誤碼與已確認設定），不讀任何語言內容，也不呼叫模型。

## 事件與去重

| 事件 | 依據（精確識別） | 去重鍵 |
|---|---|---|
| `progress_updated` | 主責已確認的 `progress_updates.id` | `progress:<id>` |
| `blocked` | 同一筆進度回報 `status=blocked`（同時屬 `progress_updated`） | 同上 |
| `task_completed` | TOOL07 `completed` 進度回報（同時屬 `progress_updated`），或主責本人的 TOOL06 完成（`task_changes`，只屬 `task_completed`） | `progress:<id>`／`completion:<id>` |
| `overdue` | 任務 `due_at` 已過且仍為進行中／受阻 | `overdue:<task>:<owner>:<due>`（不含版本，之後的進度不會產生第二則） |
| `no_response` | 已 ACK 的私訊（有 Discord 訊息 ID）、仍在等待回覆的詢問，滿 `no_response_report_after_minutes`；與追問次數無關 | `no_response:<inquiry>` |
| `contact_failed` | 正式任務通知最近連續的 Discord 明確拒絕（`DISCORD_REJECTED_50007`），首次拒絕起持續滿 `contact_failed_after_minutes`；該通知從未有 unknown／未完成嘗試、仍在進行（未暫停／停止）、同一詢問沒有任何 ACK | `contact_failed:<inquiry>` |

- 每個實際變更只發一則私訊；勾選只決定這一則列出哪些原因。
- 組長本人的進度回報、組長本人或組長觸發的完成、組長自己任務上的動作都略過；計時事件不屬動作，不略過。
- `unknown`、429 與其他未確認結果不算明確拒絕，且會中斷「持續」計算；一般私人查詢不會通知組長。
- 只在 `leader_report_mode` 為 `event`／`both` 且設定已由組長確認時生效。`task_completed` 為獨立選項，既有設定不會自動加入。

## 只報告目前版本

進度回報須滿足 `progress_updates.task_version + 1 == tasks.version`，TOOL06 完成須滿足 `task_changes.new_version == tasks.version`，且任務狀態與回報狀態一致；偵測時與每次送出前都檢查。因此「受阻 A → 進行中 B → 受阻 C」在輪詢前只報 C，「完成 → 重開 → 完成」只報最後一次，已排入但被取代的事件在送出前停止。`overdue` 不以版本去重（鍵為任務＋主責＋期限），之後的進度不會產生第二則，也不會取消它。

## 偵測方式

偵測在 SQL 內完整過濾（目前版本、精確時間下限／上限、尚未寫入帳本），以 `fetchmany` 分批讀完所有相關列，沒有先截斷再過濾的 `LIMIT`；判斷在唯讀交易內完成，只有真的要送的報告才開寫入交易（每次輪詢最多 `MAX_QUEUE_PER_TICK` 則，上限只計有效報告，其餘下次輪詢接續）。閒置時不產生寫入交易。

## 偵測失敗

單筆或單一團隊的錯誤只計入 `errors`（回傳 `{'launched','queued','errors'}`），整體失敗回傳 `{'error': 錯誤碼}`；啟用失敗時 `scheduler-launch` 回傳 `leader_events: false` 與 `leader_events_error`（只有碼）。worker 對相同警示只記一行，內容不含任何訊息文字，下次輪詢重試，提醒不受影響。

## 不回溯

事件必須晚於 `since` = 啟用時間、目前設定版本生效時間、目前組長任期開始時間三者的最晚者，且發生未滿 24 小時（成品與其私訊在此時限到期）。因此部署、改設定、換組長都不會補發歷史事件；舊任務（P22 凍結）只計啟用後新確認的變更與之後才到期的逾期。

## 資料與版本

遷移 `005_leader_events.sql`（只新增）：`leader_event_launch`（一次性、不可改）、`leader_epochs`（組長任期開始時間，由 `change_leader` 同交易寫入；既有團隊以遷移時間補一筆）、`leader_events`（去重帳本，僅可新增）。啟用只由 worker 的 `scheduler-launch` 指令完成。

## 送出與重驗

由既有 worker 的 `schedule` 輪詢（約 5 秒）偵測，與提醒各自隔離，任一失敗不阻擋另一個。每則是只給目前組長、含全部任務／證據來源的 owner-only 私訊，附 `leader_event` 證明（固定事實加 SHA-256 摘要）。領取、讀取內容、送出前重新驗證：組長與任期、整份設定版本與勾選、門檻、主責與任務狀態、證據、送達回執與有效期限、文字；Discord 端另行即時檢查組長與 Bot 的來源權限。任一不符就停止，不補發。這類私訊不套用 `delivery_windows`，其他工作不變。沒有證明的舊式 `leader_report` 一律拒絕。

## 限制

- `contact_failed` 需要在門檻之後還有一次明確拒絕的嘗試紀錄；若私訊因其他原因暫停而沒有再嘗試，就不會通知。
- 進度回報組長沒有閱讀權限（`progress_visible`）時整則略過，不洩漏內容或數量。
