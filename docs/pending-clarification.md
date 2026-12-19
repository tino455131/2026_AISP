# P56 Pending Clarification（跨回合待釐清）

目標：模型要追問「另外新增，還是調整既有任務」或「缺主責／期限」之前，先把已知內容存成持久、可驗證的狀態，使用者下一句只補差異，不會遺失已知的主責與期限。第一個 adapter 只有「現任組長在頻道的任務」；組員流程不變（其呼叫無任何效果、不升級、不寫入）。其他工具可註冊同一份描述子擴充。

## 原則
- 語意（新增或更新、保留或替換哪些事實、暫停／繼續／取消）全由模型決定；後端不讀使用者或助理文字（無 regex、關鍵字、措辭規則），只驗證結構、身分、權限、來源、版本與時效。
- 不新增權威、資料表、migration 或意圖路由：延伸既有 sealed、append-only 的 `task_directive` flow 版本日誌。舊紀錄沒有描述子，行為不變。
- 正式寫入仍只走既有 `assign_task` writer（`auto_commit_ok`／`_evaluate`／live ACL／冪等）與 P53 `propose_task_change`／`update_task`。

## 描述子（`team_storage/pending_clarification.py`，純函式）
`{'v':1,'adapter':'task','kind':'new_or_update'|'missing_fields','epoch':<teams.version>,'choice':null|'new'|'existing'}`，存於 `record['semantic']['clarify']`。
- 每個值先檢查型別；格式不合（含錯誤型別）一律視為無效並 fail closed。`register(adapter, kinds)` 為擴充點。
- `choose` 只能從未回答轉為回答；未知、重複、外來的選項拒絕。
- `blocks_write`：未回答、選 `existing` 或格式不合時，任何寫入（含 ✅）都被拒絕。
- `epoch` 是可信領導 epoch。開啟時必須等於模型呼叫前讀到的 `context.team_identity.version` 且仍是目前值；之後在 `_live_head`（offer／answer／commit／guard）、`_question_delivery`、`bind_question`、`event_replay` 都比對。A→B→A 視為過期。

## 模型動作（`frame.followup` 新增值，不新增必填欄位）
- `clarify_new_or_update`／`clarify_missing`：提問前先呼叫 `create_task_proposal` 開啟。後端存下逐字 grounded 的 title／owner／deadline（P15 receipt）與描述子，送出固定問句；開啟本身永不寫入。
- `choose_new`／`choose_existing`（`relates_to`＝顯示過的 ref，或 Reply 該問句）：
  - `existing`：只關閉這次釐清，不建立、不修改、不改指向；調整既有任務走既有流程。
  - `new`：延續待處理項。可附新工作名稱（`title_receipt`，root 不可變）。
  - 選擇一律封存 `choice_receipt`（本訊息的證據，即使沒有新名稱）。它與 `title_receipt` 在讀取、預覽、擷取、寫入時都要求仍是目前、同作者、同 scope 的訊息；被編輯或刪除即失效（`sem_edited`），不能再補答或 ✅。
  - 已封存的 `new` 選擇即明確的「另一項任務」：writer 不再因同名未結案任務而重複追問（不改 root 的 `new_task`；其他流程與重播的重複檢查不變）。
  - 同時給新主責／期限：與選擇在同一次修訂合併，全有或全無；任一值無法確認則不寫入、不保存選擇，原問句仍是有效的 Reply 目標。
  - 不確定、問句、否定的選擇不寫入，並提示回覆原問句。
- 未回答時的部分補充（`answer`／`correction` 的 owner／deadline）只更新值並重新顯示同一問句，不回答選擇；無法確認的值同樣不寫入（不沿用舊值）。
- `pause`／`resume`／`cancel` 沿用既有轉換；無關問答不影響待釐清；逾時（24h）、編輯／刪除、舊 epoch、版本衝突都 fail closed。

## 直接建立（不經 ✅，唯一例外）
`_clarify_auto_ok` 全部成立才算；handler 只能「請求」，storage 在寫入該修訂時以同一判斷封存 `clarify_auto`，writer 重驗：
- `assign_task`（非提案）、`stance=directive`、`confidence=clear`、`single_action=true` 的 `choose_new` 或 `answer`；
- 明確 Reply 到目前已送達（ACKed）的問句，距該問句的發出事件 10 分鐘內，且在該修訂之上；
- 選擇已是 `new`（或 `missing_fields`）、一次補齊全部缺漏；
- 已提供的值與新工作名稱以外一律不變（任何修正需預覽＋✅）；新值來自本事件且是模型的正規化期限（不用後端補的上午／下午）。
其餘（建議、否定、不確定、修正、提案、普通訊息、舊問句）一律預覽＋✅ 或不寫入。

## 顯示給模型
`task_context.pending_flows[]` 的 clarify 項目含 `clarify{kind,choice,choices,pending}`、目前已驗證的 `owner`／`deadline` 與 `missing`。

## 期限
裸「上午／下午」時刻：模型可在今天該時刻仍是未來且唯一時解析為今天，否則填 null 追問，絕不順延到明天；後端只檢查格式、時區、未來。

## 其他 adapter：會議問題（P59）
`adapter='meeting'`、`kind='question'`，選項 `resolved`／`dismissed` 都只關閉問題（不建立或改動任務）；描述子不含任何人。儲存、過期（epoch／證據）與存取規則見 `docs/p28-meeting-summary.md` 第 13 點。

## 限制
- 只有組長的頻道任務；`choose_new` 不能改寫 root 的 `new_task`。
