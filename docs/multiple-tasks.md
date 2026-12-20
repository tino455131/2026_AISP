# 一則訊息 → 多項任務（P0-B）

一則訊息可以拆成多項各自獨立的任務／提案，頻道（原生函式 `create_tasks_batch`）與會議整理（TOOL03）共用同一套 per-origin 群組服務；沒有新增資料表。

## 誰決定什麼
- **模型**：決定要不要拆、怎麼拆，並把每一項的欄位（`title`、`owner_reference`／`owner_ref`、`deadline_text`／`deadline_local`、`stance`／`confidence`／`deadline_deferred`）綁在那一項上。
- **後端**：只驗證結構、身分、權限、版本與證據；不讀字詞、不比對標題相似度、不依標題去重。

## 身分（與措辭無關）
- 一則來源訊息仍只有一個 origin root（`task_proposals.command_key`）。拆開後每一項是它的**子根** `<root>:b<start>-<end>`，`start/end` 是該項 `title` 在儲存原文中**唯一出現、逐字**的片段偏移（來源錨點）。各項錨點必須相異且不重疊。
- 子根決定 `candidate_key`、`directive:<root>:<slot>`、任務 id（`assignment_task_id`）：頻道、會議、P61 核准都找到同一列。
- **凍結清單（manifest）**：第一次群組寫入在同一交易內封存一列 `operation_requests`（`task_batch_manifest_v1`，私鑰簽章），內含 slot 集合與原文 `content_digest`。之後同一則訊息的群組必須完全相同，否則 `VERSION_CONFLICT`（不新增、不取代）；只能寫清單內的 slot（`require_slot`）；單一與批次不混用（已有單一任務／提案不能凍結；已凍結後單一寫入端拒絕純 root，`task_origin` 回 `conflict`）。原文被編輯則證據檢查本來就失敗。

## 路徑
- **頻道**：`create_tasks_batch`（嚴格 schema，2～8 項，`task_contract.CreateTasksBatchArgs`）→ `task_batch_flow.run`：每項 title 必須是唯一逐字片段、互不重疊（否則只回報該項／該組，不猜）；每項各自走 P15 resolver（每項一個 slot）；只有**現任組長**的 `directive`＋`clear`、明確主責（`<@id>` 或唯一名字）、已解析的未來期限、擁有者在場且為真人成員，才經 `task_origin.commit_assignment(slot=)` 直接成為任務；其餘（成員、自願、建議、缺欄位）各自是 `task_proposals.commit_proposal(slot=)` 的待確認提案。全部在一個交易、每項一個 SAVEPOINT（`task_batch.commit_group`）。
- **會議**：`meeting_summary._plan` 只在同一則來源訊息下的**每一項 `Item.title` 都在該行原文唯一逐字出現且互不重疊**時，才不再視為 `collision`（其中任一項沒有錨點就整組維持 `collision`，不猜第一項）。`_freeze_groups` 封存／驗證清單，`_write` 用同樣的 slot 寫入。
- **核准**：`task_origin.proposal_origin` 接受 `<root>` 或 `<root>:<slot>`（slot 必須在已封存清單內）；同一則訊息的同主責同期限兄弟各自是獨立任務。P61 以各自的 `wp` ref 逐項處理；批次回覆不是任何提案預覽，不會變成單一 Reply 目標。

## 回覆與重送
- 回覆由**已儲存的列**產生（實際標題、主責、期限、狀態），沒有錨點的項目只列「第 N 項」與原因，不顯示模型的改寫。
- 同一則訊息所有凍結 slot 都已有子列時，重送在**模型呼叫前**由 `task_batch_flow.replay`（DB＋新的來源授權）回覆；尚未齊全時才交給模型，在同一份凍結 slot 內補齊。

## 補充規則（審查修正）
- **`stance=other`**：模型判讀為否定、詢問、引述或假設的候選，後端只回報「沒有建立」，不寫提案、不進清單（與單一工具相同）。指示模型把每個獨立候選都列入 items（含不確定與無法錨定的），不自行省略；無錨點的項目由後端明確回報。
- **重複的期限片語**：`deadline_text` 可以逐字重複（取第一個不碰機器人提及、不與該項 title 重疊的出現位置）；`<@id>` 提及同理；一般名字仍須唯一。日期的值只來自模型的 `deadline_local`，後端不比較日期語意。
- **三個階段**：提交前的拒絕＝確定沒寫；提交本身在 binder 標記 `proposal_inflight`，成功後 `proposal_committed`（逾時或回覆準備失敗時外層回 `TASK_CHANGE_UNCONFIRMED`，不說「沒有建立」）；提交後讀回失敗回「無法完整讀回，可能已建立」並仍封存回報。
- **回報回覆的綁定**：回報訊息送出後以 `task_batch.bind_receipt` 封存「該 delivery ↔ 該來源訊息的凍結清單」（`task_batch_receipt_v1`）。對它的 Discord Reply 在入口以結構判斷（封存、已送達、同頻道、清單仍在）直接回固定文字 `reply_batch`（請另外發新訊息寫出工作名稱與動作），不呼叫模型與工具、不含任何項目內容；一般回覆、會議貼文與單一提案預覽不受影響。
- **封存失敗也不放行**：若 `bind_receipt` 失敗，`reply_binding_in` 仍以結構判斷（該 delivery 為本頻道 `query_answer` 的 reply、其 `reply_to_message_id` 的來源訊息 root 已有凍結清單）把對它的 Reply 視為 `unverified`，回固定的 `reply_blocked`；沒有清單的一般回覆不變。
- **綁定單一提案的 Reply** 不提供 `create_tasks_batch`；回覆待補的草稿／問題時（`semantic_pending` 非空）批次呼叫也被拒絕。
- **會議端指示**：`summarize_meeting` 的 INSTRUCTIONS 要求同一行裡各自獨立的多件新工作各輸出一個 item，title 逐字複製該行只出現一次、互不重疊、不含提及的片段；找不到時仍各自列出並說明，後端把該組列為待釐清。

## 限制
- 一般姓名若在原文重複出現，主責可能需要再確認。建議直接 @ 成員。多項任務可以使用相同的期限。
- 會議沒有新增「錨點」欄位；`Item.title` 不是原文逐字時維持原本的 `collision`。
- 不支援 DM；回覆某則提案預覽時不可使用（`reply_scope`）。
- 直接建立的任務不經單一流程的草稿／✅，也不套用單一流程的「同名未結案任務」規則（後端不比對標題）。
- 檢查：`python -m meeting_ai.check_multi_tasks`。
