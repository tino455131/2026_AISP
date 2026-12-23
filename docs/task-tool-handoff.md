# TOOL06 / TOOL07 / TOOL08 / TOOL10 交接指南

本指南對應目前程式碼。後端（契約、載入器、服務、儲存交易、離線檢查）已完成，四個正式模組已在 `meeting_ai/task_tools/`；
要替換或新增某個工具，只需寫**一個檔案**放進該目錄，不需要改 `main`、prompt、`tools.py`、路由或其他檔案。
Phase 3 起即時 Discord 入口（頻道提及／回覆與私訊，僅未綁定請求）已透過 `TaskBinder` 接上，有效的正式模組會在那裡啟用（見第 8 節）；不涉及排程（P22）。

## 0. 每位同學只需要看這張表

| 工具 | 你**唯一**要 push 的檔案（完整路徑） | Args 類別（`meeting_ai.task_contract`） | 服務名稱（`invoke_service`） | 單檔測試指令（repo 根目錄） |
|---|---|---|---|---|
| TOOL06 `update_task` | `meeting_ai/task_tools/update_task.py` | `UpdateTaskArgs` | `task_update_write` | `./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_task_services --module meeting_ai/task_tools/update_task.py` |
| TOOL07 `record_task_progress` | `meeting_ai/task_tools/record_task_progress.py` | `RecordTaskProgressArgs` | `task_progress_write` | `./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_task_services --module meeting_ai/task_tools/record_task_progress.py` |
| TOOL08 `get_task_progress` | `meeting_ai/task_tools/get_task_progress.py` | `GetTaskProgressArgs` | `task_progress_read` | `./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_task_services --module meeting_ai/task_tools/get_task_progress.py` |
| TOOL10 `list_tasks` | `meeting_ai/task_tools/list_tasks.py` | `ListTasksArgs` | `task_list_read` | `./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_task_services --module meeting_ai/task_tools/list_tasks.py` |

- 檔案內容固定：`async def handle(context, args)` 只回傳 `await context.invoke_service('<服務名稱>', args.model_dump(mode='json'))`，並匯出 `TOOL = ToolModule('<工具名>', Tool(...))`（完整範本見第 2 節）。檔名必須等於工具名。
- **預期結果**：結束碼 `0`、輸出 JSON 的 `all_passed` 為 `true`、`module_under_test` 為 `["<你的工具名>"]`，且沒有任何 `"passed": false`。
- **只 push 上表那一個檔案。** 不要 push 測試範本（fixture）、`check_task_services.py` 或任何共用／後端檔案，也不要包含憑證、金鑰、資料庫、資料檔、log 或本機暫存／測試產物。
- 不需要其他同學的檔案：每個工具都能單獨測試。

## 1. 誰負責什麼

| 項目 | 負責人 | 檔案 |
|---|---|---|
| 契約：參數類別、`effect`、`modes`、`requires`（`TOOL_POLICY`） | 後端（已完成） | `meeting_ai/task_contract.py` |
| 載入器、四個服務、`task_capabilities` 進入點、P45 候選載入器 | 後端（已完成） | `meeting_ai/task_services.py` |
| 儲存交易（更新、進度、列表、金鑰化 ref／游標） | 後端（已完成） | `team_storage/task_ops.py`、`team_storage/tasks.py` |
| 單一檔案的工具模組（`TOOL = ToolModule(...)`） | **同學** | `meeting_ai/task_tools/<工具名>.py` |
| 把 `task_capabilities(...)` 接到真實請求入口（Phase 3：`TaskBinder`，見第 8 節） | 後端（已完成） | `meeting_ai/task_services.py`、`ask_channel.py`、`ask_dm.py`、`apply_settings.py`、`voice_bot/src/confirmation.js` |
| 測試用的範本模組與暫時套件（`module_source`、`write_package`） | 測試工具 | `meeting_ai/check_task_services.py`（不在正式服務內） |

舊的 TOOL04/05 載入器（`task_runtime.task_registry`、`TOOL_SERVICES`）完全不變，且會忽略這四個檔名；
新載入器 `task_tool_registry` 只認這四個名字，其他檔案一律略過，單一檔案無效只停用該檔案。

接線時（日後）入口必須先建好可信 context：`execution`（綁定使用者、團隊、事件、來源）、`provenance`、
`authorize_sources`（即時授權）、`check_execution`、`bind_operation`、`observe_resources`；TOOL06 另需 `capture_message`；
TOOL07/08 需 DM 的 `private_audience`。然後呼叫 `task_capabilities(store, context, enabled=True, owner_checker=...)`，
它回傳綁好服務的 context 與「實際提供」的工具名稱（預設 `enabled=False` 什麼都不提供）。

## 2. 共同規則

- 所有時間欄位（`due_at`、`due_before`、`estimated_completion_at`）一律是嚴格 RFC 3339：`YYYY-MM-DDTHH:MM:SS[.小數]` 加 `Z` 或 `±HH:MM`。時 00–23、分秒 00–59（不接受閏秒）；時區偏移的小時 00–23、分鐘 00–59，正負號都一樣（例如 `+08:75`、`-24:00` 一律拒絕，不會被正規化成別的偏移）；換算成 UTC 後超出可表示範圍（如 `0001-01-01T00:00:00+23:59`）也拒絕。空白或其他分隔符號、週日期、基本格式（無連字號）、缺少時區、全形數字、前後空白或換行都回 `INVALID_ARGUMENT`，不會寫入。
- **精度契約：毫秒。** 資料庫以毫秒儲存，所以小數最多 3 位（`.5`＝`.500`）；更細的精度（`.0005`、`.000001`）直接拒絕，不會被四捨五入或截斷。因此 `due_before` 的「嚴格早於」在毫秒解析度下精確：剛好等於該毫秒的任務不列入，晚 1 毫秒才列入。
- `task_capabilities(...).installed` 只包含**這次呼叫新提供**的工具名稱；context 原本就允許的名稱不算。
- 檔名＝工具名＝`ToolModule` 名稱，只輸出 `TOOL`。`handle` 只呼叫對應服務，內容與範本相同，只有給模型看的說明文字可改（不超過 600 字）。
- 模型只給語意：`action`、候選代號 `task_ref`、一般欄位值。**不要**加 `actor`、`team`、`source_ids`、`version`、`operation`、`confirmation`、`evidence` 等欄位（保留字，載入會失敗）。
- Schema 為嚴格模式：每個欄位都必填，沒有的值填 `null`；多餘欄位被拒絕。回傳狀態只有 `completed`、`awaiting_confirmation`、`needs_clarification`、`queued`、`error`，錯誤只回代碼、不含資料。
- 範本（`check_task_services.module_source('<tool_name>')` 產生）：

```python
from meeting_ai.task_contract import UpdateTaskArgs            # 依工具換成對應的 Args
from meeting_ai.tool_contract import Tool, ToolModule


async def handle(context, args):
    return await context.invoke_service('task_update_write', args.model_dump(mode='json'))


TOOL = ToolModule('update_task', Tool('（給模型看的用途說明）', UpdateTaskArgs, handle, effect='write', retry_safe=True,
                                      requires=(('task_update_write', 1),), modes={'direct'}, actor_kinds={'user'}))
```

## 3. 候選代號 `task_ref`（P45）與範圍

- `task_ref` 是後端核發的**金鑰化短代號**（`t` + 12 位十六進位，HMAC 綁定「使用者＋團隊＋任務＋版本」）。沒有伺服器金鑰就難以產生有效代號（不是絕對保證，只是由後端驗證、不信任模型輸入）、
  他人不能使用、任務一有變動就失效。模型不能自創任務 ID、名稱或文法捷徑。
- 來源一：P45 狀態區塊（`ask_channel._task_state` 呼叫 `candidate_loader` 後綁定到本次請求），**最多 25 筆**（P52；超過、掃描被截斷或查詢失敗時 `complete: false`）；組長看團隊任務、成員看自己的任務，並附後端核對過的 `owner`、`due`（團隊當地時間）。
- 來源二：`list_tasks` 的每筆結果多一個 `ref` 欄位（規格欄位之外的新增欄位）。任何已授權的既有任務——包含已取消／已完成、
  或超過 5 筆的任務——都可先列出再用該 `ref`。實際流程是「先列出，下一輪再異動」（模型迴圈禁止同一輪 讀→寫）；`ref` 跨輪有效，直到任務變動。
- 兌換 `ref` 時一律重新驗證：本次請求每個來源的即時授權、任務屬於此使用者可操作範圍（組長＝團隊，成員＝自己）、
  任務**所有來源**都在本次請求範圍內、版本仍是核發時的版本。範圍外、過期、他人或偽造的 `ref` 一律當作「不明」，回 `needs_clarification`（TOOL07 回 `INVALID_ARGUMENT`）。
- 範圍：候選、列表、進度讀取都只看**本次請求的來源**（頻道 或 DM 明確選定的來源）；任務有任何來源在範圍外就不可見、不計數、不揭露。

## 4. 各工具

### TOOL06 `update_task`（組長異動既有任務，並可由組長或任務主責標記完成；只限伺服器頻道指令）

| 項目 | 內容 |
|---|---|
| 檔案／服務 | `meeting_ai/task_tools/update_task.py`／`task_update_write`（write，`modes={'direct'}`，`retry_safe=True`） |
| P55 `complete` | `action=complete`（`task_ref` 為後端提供的可信 ref，只有 `new_owner_mention` 與 `due_at` 填 `null`）：**現任組長**可完成任何已授權任務，**現任且啟用的主責**只能完成自己的任務；其他四個動作維持只有現任組長。使用者在頻道中明確、直接宣告既有工作已完成（例如「@bot 目前影片已完成」）且指稱唯一時由模型呼叫；提問、否定、引用、假設、指稱不明時由模型追問或不呼叫（後端不讀字句，只驗證 ref、身分、版本、來源與證據）。後端在 `update_task_checked` 同一交易內以專用的 `_apply_complete` 處理：現任成員＋（現任組長｜該任務現任主責），ref／版本 CAS，僅 `in_progress`／`blocked`（已逾期仍可）→ `completed`，只改 `status`／`completed_at`／`version`，不改主責、期限、啟用狀態或來源；主責只能完成**啟用中**的指派（暫停中的任務只有組長可結案，且不會因此恢復啟用）。**不擴張來源**：任務來源必須已涵蓋指令來源與本次實際觀察到的所有專案來源，否則 `ACCESS_DENIED_USER` 且不寫入；仍需即時授權、封存且未被編輯／刪除的**本人**指令。同交易：變更紀錄（`reason=tool_update:complete:leader|owner`、真實 actor、`command_event_key`）、`operation_requests`（`result_json` 記錄 action／role／證據 id／版本）、取消排程中工作、停止未送出通知、關閉詢問（**不當作主責已回覆**）、作廢待確認進度草稿；不建立進度更新、不冒名。重送重新驗證目前角色、成員身分與即時授權（換任務／動作／角色回 `VERSION_CONFLICT`）。P53 的提案介面（`ChangeProposalArgs`）與會議流程仍只有四個動作，不提供 `complete`；舊提案因任務版本改變而失效。私訊 TOOL07 流程不變。回條：`已將任務「標題」標記為完成。` ＋ 負責人、狀態、截止時間、`結案者：<@id>（組長｜負責人）；完成時間：…`（團隊當地時間，無暫停提示）。檢查：`meeting_ai.check_task_complete`。 |
| Args | `action`（`reassign`／`change_deadline`／`cancel`／`reopen`／`complete`）、`task_ref`、`new_owner_mention`（`<@數字>`，僅 reassign）、`due_at`（RFC 3339 含時區、**必須在未來**，沒有其他上限；change_deadline／reopen）。`reopen` 一律回到 `in_progress`，沒有 status 欄位（舊的 `reopen_status` 已移除），只需明確的新期限。不用的欄位填 `null`。 |
| 證據（P06） | 事件必須是 `message:<id>`，且是**本人**在本次請求來源已封存的那則指令；後端經可信讀取器擷取，交易內再驗證（未被編輯／刪除、作者、事件、來源版本）。沒有證據就不改任何資料。reassign 的新主責必須逐字出現在該指令的 `<@id>` 中。 |
| 授權 | 現任組長（`complete` 另允許該任務現任啟用主責，見上列 P55）；依據來源＝任務現有來源 ∪ 指令所在來源 ∪ 本次請求**實際觀察到**的專案來源（P45 區塊、先前工具結果等寫入 provenance 的來源）；只在範圍內被授權、但從未被觀察的來源**不會**加入。組長的最終授權、新主責（reassign）的即時來源檢查、資料庫快照、以及持久化的任務／變更紀錄，全部針對這個**完整聯集**。只要依據來源因此變多，非 reassign 的動作也會改查**現任主責**：看不到就暫停（`awaiting_leader_decision`），不會留在啟用狀態。授權等待之後若又觀察到聯集以外的來源，或來源版本改變，整筆拒絕且不寫入（對外錯誤碼 `UPSTREAM_UNAVAILABLE`）。 |
| 同交易效果 | 版本檢查、變更紀錄（含版本與引用證據）、讓排程中工作失效、停止未送出通知、關閉相關詢問、作廢主責待確認草稿。**不建立新任務、不重排／補排。** |
| 重送 | 同一事件＋同任務＋同內容：回傳先前結果、不再寫入（仍重新取得即時授權）。同一事件換任務或換內容：`VERSION_CONFLICT`。舊版本的 `ref` 不能套用到已變動的任務。 |

### TOOL07 `record_task_progress`（主責回報進度；只限本人 DM）

| 項目 | 內容 |
|---|---|
| 檔案／服務 | `record_task_progress.py`／`task_progress_write`（write，單一服務，`private_control`） |
| Args | `task_ref`、`progress_status`、`shared_text`（要分享的文字，≤500 字，不可含私人內容）、`blockers`（≤500 字或 `null`）、`estimated_completion_at`（RFC 3339 或 `null`，**不會改變截止時間**）。 |
| 預覽 | 沒有可信確認時才預覽；僅該任務現任主責、任務進行中且啟用，**組長回報自己主責的任務也可（含完成）**。建立**一份**草稿，並寫入服務自己的草稿證明——證明帶有政策標記 `audience_policy=task_current_leader_v1` 與當下的組長世代 `leader_epoch`（P49）；草稿不指定任何人當受眾（`destinations=[]`）。預覽採格式 5，明說「這筆進度屬於這項任務，你本人與目前組長可查詢，之後接任的組長也可以（仍需任務來源權限）」；P49 之前已發出的預覽維持格式 4 原文與「目前組長」受眾。草稿身分＝團隊＋使用者＋事件：同一事件重送只有在那份草稿**仍是有效的待確認提案**時才回 `awaiting_confirmation`——仍待確認、未過期、任務版本與內容未變、組長世代未變且仍有現任組長、任務仍啟用；已被較新草稿取代（`VERSION_CONFLICT`）、已確認／拒絕／過期、世代已變（`CONFIRMATION_REQUIRED`）或任務已變動（`VERSION_CONFLICT`）都不會再宣稱待確認。換任務或換內容回 `VERSION_CONFLICT`；較舊草稿自動作廢。 |
| 套用 | 只在真人確認事件（`progress_share`）綁入後執行。任務、主責、基準版本取自已確認的草稿；確認的 ID／版本／摘要、草稿證明、僅有四個分享欄位的內容、**組長世代／（舊式草稿）受眾**、啟用狀態、期限都在同一交易檢查。**組長異動會作廢所有未完成、或已確認但尚未記錄的進度草稿（新舊都是）**，所以 A→B→A 也救不回舊同意（`CONFIRMATION_REQUIRED`，需重新回報）；低階 `TeamStore.record_progress` 同樣檢查。非本服務建立的草稿（舊式）、被竄改或多出欄位的內容一律拒絕。**成功記錄後清除草稿的 `immutable_payload`（改為已遮蔽）**——確認事件、摘要、草稿證明與已記錄的更新都保留；重送時以已記錄的更新核對內容（內容不同回 `VERSION_CONFLICT`），仍回傳已記錄的更新。 |

### TOOL08 `get_task_progress`（現任組長或該任務主責本人，DM 查進度）

| 項目 | 內容 |
|---|---|
| 檔案／服務 | `get_task_progress.py`／`task_progress_read`（read，`modes={'direct'}`） |
| Args | `task_ref`。 |
| 規則 | 只限 DM；讀者必須是**現任組長（全隊任務）或該任務目前的主責本人（只限自己的任務）**（`authority.task_reader`；其他成員一律 `ROLE_REQUIRED`，不洩漏任務是否存在）。任務與「最新一筆已確認進度」的來源都必須在 DM 已選來源內並通過即時授權，任一不行就拒絕（不退回較舊版本）；讀取當下版本必須仍是 `ref` 核發的版本。 |
| 受眾與主責政策 | 最新一筆已確認進度只有在 `authority.progress_visible` 允許時才會回傳文字：(1) 該筆作者仍是任務的**現任主責**——換主責後不會把舊主責的文字當成新主責的；(2) **新政策（P49，草稿證明帶 `task_current_leader_v1`）**：讀者是該主責，或**當下**的組長（含組長自己回報自己的任務）——換組長後由新組長讀取，舊組長不再能讀；(3) **舊式同意（沒有政策標記）維持原受眾**：確認草稿的明確目的地恰為「DM 給目前提出請求的組長」且作者不是組長；作者本人可讀自己的報告；不擴大給新組長。任一不成立就回 `state: unknown`、`progress: null`，**不會退回較舊的進度**。組長改回原人選後，原本確認給他的舊式進度再次可見。 |

### TOOL10 `list_tasks`（列出任務）

| 項目 | 內容 |
|---|---|
| 檔案／服務 | `list_tasks.py`／`task_list_read`（read；`modes={'direct'}` 或 `{'direct','ptc'}`，PTC 走相同的即時授權） |
| Args | `list_scope`（`my_tasks`／`team_tasks`／`null`＝`my_tasks`）、`status`（舊欄位，等同單一 `statuses`）、`statuses`（非空陣列；`null`／省略＝**預設進行中與受阻**，已結案要明確列入）、`owner_ref`（只能是 Member Context 的 ref；DM 或兌換不到＝`INVALID_ARGUMENT`）、`due_after`（含）、`due_before`（不含，嚴格早於）、`overdue`（true／false／null，只涵蓋未結案，判定時刻封存在游標）、`sort_by`（`due_asc`／`due_desc`）、`limit`（1–20）、`cursor`（≤400 字）。新欄位都有 Python 預設值，只送舊五個欄位的呼叫仍有效，但**預設狀態已改為進行中與受阻**。 |
| 規則 | `team_tasks` 僅現任組長，否則 `ROLE_REQUIRED` 且不回資料。依 `due_at, task_id` 排序；只列來源完全在請求範圍內且每頁逐筆即時授權通過的任務；只有在「多掃到的那一筆」通過最終重新驗證、確定還有可見下一筆時才回 `next_cursor`（HMAC 簽章，綁定使用者、團隊、範圍、篩選）。游標採**嚴格標準編碼**：同一個游標只有唯一一個字串被接受，任何變體（結尾附加 `!!!!`、`=` 補位、換行或空白、截斷、任何位置改一個字元）一律 `INVALID_ARGUMENT`。授權等待之後會在單一讀取快照中重新驗證角色、指派、篩選、來源，以及每一筆（含多掃的那一筆）的**版本與截止時間是否仍等於掃描時所見**；任何一筆被移動或不再符合，整次掃描作廢，從**原本的游標**以**重新取得的即時授權**重掃（最多 3 次），仍不穩定則 `VERSION_CONFLICT`。不會回傳順序改變、重複出現或指向已消失資料的頁面／游標。純讀取，無副作用。每筆含 `task_id`、`title`、`status`、`due_at`、`overdue`、`ref`。 |

## 5. 檢查指令（離線、真實 SQLite、全為合成資料）

所有指令都從 repo 根目錄執行。全部檢查（只用內建範本，不需要任何同學的檔案）：

```
./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_task_services
./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_task_foundation
./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_provenance
./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_extension_registry
```

**一次測試你的一個檔案**（你的檔案在 `meeting_ai/task_tools/`）：

```
./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_task_services --module meeting_ai/task_tools/update_task.py
./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_task_services --module meeting_ai/task_tools/record_task_progress.py
./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_task_services --module meeting_ai/task_tools/get_task_progress.py
./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_task_services --module meeting_ai/task_tools/list_tasks.py
```

`--module` 會把你的檔案複製到暫時套件，取代**同名**範本，其餘工具仍用範本，所以任何一個檔案都能單獨測試，不需要其他同學的模組；
**不會寫入** `meeting_ai/task_tools`，也只執行該工具的檢查。範本只存在於 `check_task_services.py`，正式服務沒有任何假服務或範本程式碼。
結束碼 0 且 `all_passed` 為 `true` 才算通過。

## 6. 獨立測試涵蓋（`check_task_services.py`）

- 載入器：空套件無作用、各模組單獨載入、無效／外來檔案逐一略過、舊載入器忽略、擴充套件不能佔用名稱或服務、`task_capabilities` 預設不提供、`--module` 只替換同名範本。
- TOOL06：無封存指令即不變更、他人訊息不算證據、編輯／歷史變更擋下寫入、新主責必須出現在指令中、完整聯集（任務來源＋指令來源＋實際觀察到的來源）檢查、已授權但未觀察的來源不加入、非 reassign 擴張改查現任主責或暫停、授權等待後才觀察到的來源被拒絕且不變更、重送（含新請求）只套用一次、換任務／內容衝突、舊版 `ref` 失效、過去／無時區期限被拒、重開一律回到 `in_progress` 且需明確新期限、超過 5 筆與已取消任務可由列表 `ref` 操作、偽造／他人／範圍外 `ref` 無效、撤權、並行重送、失敗整筆回滾、舊式 `update_task` 行為不變。
- TOOL07：舊預覽事件重送（被取代／已確認／已拒絕／已過期／受眾變更／任務版本變更）都不會再宣稱待確認（過期以假時鐘推進，不依賴真實時間）、預覽只改草稿、同事件換任務／內容衝突、非本人／非 DM／已結案被拒、只記錄已確認文字、截止時間不變、重送冪等、他人／他種確認不能套用、確認後任務變動不能套用、組長更換需重新核准、無本服務證明或被竄改的草稿被拒、較舊／舊主責草稿失效、預覽重驗版本、撤權、確認過期。
- TOOL08：未知狀態、只取最新已確認進度、僅 DM（現任組長或該任務主責本人）、不擴大範圍、進度來源也要授權、撤權、`ref` 與讀取交易版本重驗；**舊式同意**：組長更換後新組長得到 unknown（不退回舊文字、改回後又可見）、確認給其他受眾的進度為 unknown、組長自己寫的舊式進度不顯示、具有效明確目的地的既有資料仍可讀；主責更換後得到 unknown。**新政策進度**與 A→B→A、草稿作廢、交接私訊見第 11 節與 `check_p49.py`。
- 共同：`ref`／游標的竄改測試一律「必定改變」字元（不會 1/16 機率不變）；缺少任何必要能力（授權、`check_execution`、`bind_operation`、`observe_resources`、`provenance`）、旗標不是字面 `True`、`capture_message` 缺少時，都不提供工具（回傳原本的 context）；未提供的工具被直接呼叫會被拒絕。
- TOOL10：範圍內穩定排序、鍵集分頁無重複遺漏、只剩隱藏列時不給游標、多掃的那一筆也會重新驗證、`due_before` 嚴格、預設 `my_tasks`、非組長 `ROLE_REQUIRED`、游標綁定與嚴格標準編碼（64 個字元變體與各種附加／截斷全部拒絕）、撤權、授權期間角色／指派變動、授權等待後（以掃描計數器證明確實發生在掃描之後）某筆被改期：整頁重掃、無重複與亂序、持續變動則 `VERSION_CONFLICT`、純讀取（每個資料表的列數不變；是計數比較，不是逐位元組比較）、PTC 僅在宣告時提供、原生迴圈。

## 7. 已知限制

- 即時 Discord 授權無法放進資料庫交易：寫入前取得授權，寫入時再驗證來源歷史版本與指令；兩者之間被撤權，儲存層看不到。
- P45 區塊最多 25 筆（唯讀的 `reference_existing_task` 與 `update_task` 共用同一個 `_target` 驗證）；超過或已結案的任務要先用 `list_tasks` 取得 `ref`（需 `task_list_read` 模組存在）。兌換時掃描上限 5000 筆任務；列表一次最多掃描 500 筆隱藏／範圍外資料，超過就失敗關閉（`UPSTREAM_UNAVAILABLE`）。
- 「實際觀察到的來源」以本次請求的 provenance 為準：P45 候選區塊顯示過的任務所屬來源也算（任務的依據來源因此可能比單純指令來源多）；這是刻意的保守設計，代價是依據來源只增不減。
- `list_tasks` 在資料持續變動時最多重掃 3 次，之後回 `VERSION_CONFLICT`（失敗關閉，不給部分頁面）。
- `update_task` 的新主責只驗證「逐字出現在已擷取指令中且是現任成員」；期限值（RFC 3339）是模型從指令換算的，後端驗證格式與未來，但不與指令文字比對。
- 同一事件重送若指令之後被編輯或刪除，會因證據失效而拒絕（安全，不重複寫入）。
- 確認事件在 `check_task_services.py` 中以 `store.confirm_action` 模擬（第一輪範圍）；真實的 Discord 預覽投遞、按鈕與可信 apply 由 Phase 3 接線，見第 8 節與 `check_task_ingress.py`、`voice_bot/test/task_*.test.js`。
- `list_tasks` 結果新增的 `ref` 是規格欄位之外的欄位。

## 8. Phase 3：真實 Discord 入口（自然語言，無新路由／無關鍵字閘）

- **開通方式**：`ToolContext.task_binder`（`task_services.TaskBinder`）。頻道（`answer_request`，僅公開同頻道提及／回覆，私訊投遞不開）與 DM（`ask_dm`）在建構請求時放入；
  `ask_channel.run` 在 P44 `extend_context` **之後**呼叫它，所以 P44 讀取模組、設定草稿計畫與四個工具並存。模型自己決定要不要呼叫工具。
- **只對未綁定請求**：`task_command`／`settings_reply`／`settings_questions`、非「領導 DM 隱含設定草稿計畫」的既有 plan（P46 指派快路徑）、沒有明確來源、沒有可信 scope，一律回傳原 context（不載入模組）。
  合併時只有一份寫入計畫：task 工具用自己的逐呼叫計畫，其餘工具沿用原計畫；註冊表建在 context 自己的 registry 之上。
- **DM 的 `#頻道` 提及**（`source_channel_id`）：有明確頻道時維持原本完整工具與「恰好該頻道」的範圍；沒有頻道時只有第 9 節（P47）的跨頻道 `list_tasks` 與第 10 節（P0-5/6）以名稱／序號查詢與回報進度的兩個後端轉接器；更新、歷史仍需明確頻道，不猜、不沿用上一個。公開頻道永遠只顯示該頻道，只有「私訊且沒選頻道」才跨頻道。
- **回覆不洩漏 ref／游標**：本次請求發出的 ref、游標會從最終文字精確移除；`update_task` 成功／`record_task_progress` 預覽用後端寫的收據文字，不用模型自述。
- **DM 來源**：任務工具只在 DM 範圍「恰好等於」本人明確提及的 `#頻道` 時提供；設定草稿的來源譜系（lineage）不會讓 DM 多出任務工具。
- **上一頁交接**（取代先前「準備回覆前寫入」的做法）：`list_tasks` 的一頁（一頁最多 20 筆且都已顯示給使用者；只限制下一輪注入的 ref 最多 8 個，序號 `n` 固定、不重編，超過的位置會附警告要求模型不要猜；原本的 `next_cursor`（含沒有）原樣保留，不重新封印）在**回覆已準備好之後**，以該回覆**實際的 delivery id** 寫入 `operation_requests`（既有資料表，`task_list_handoff_v1`，內含對話 session、答案 digest、來源、篩選與 `limit`、整份 metadata digest）。
  下一輪只有在該回覆 delivery 已 `sent`、答案／問題／對話皆未刪除／失效／取代／過期、同一人、同一頻道或 DM session、完全相同來源、30 分鐘內、digest 吻合，且全來源即時授權後，才進 `state.previous_list`。
  尚未送達或失敗的頁面會被略過（使用者沒看過）；已送出但失效的頁面直接終止交接、不退回更舊頁面；新的空頁會覆蓋舊頁；同時間戳以 `rowid` 決定較新者。已變動的 ref 列入 `unavailable_positions`，後面的項目不會遞補成該序號。交接的任務來源會併入本次交付 provenance（即使只有已結案任務）。
- **進度分享**：DM 預覽 → `queue_confirmation_preview`（格式 4：僅本人可見、不含草稿 ID／摘要雜湊的可讀預覽，保留版本）→ 本人按鈕（獨立的 `task-progress:` 按鈕家族；DM 回覆它不會被當成設定草稿回覆）→ `meeting_ai.apply_settings`（依草稿類型分派）→ 可信 apply → 組長用 `get_task_progress` 讀取。進度預覽不會成為設定焦點。apply 失敗或逾時時只說「無法確認是否已記錄」，不宣稱未記錄。
- **回條**：`update_task` 成功後由後端讀回已儲存的任務，用繁體中文寫出標題、負責人、團隊確認時區的當地截止時間、在地化狀態；任務暫停時加註暫停與暫不通知。
- **工具語意與可信時間**：只有請求真的拿到任務工具時，才在 prompt 附上 list／update／新任務（`assign_task`／`create_task_proposal`）／進度的角色與範圍說明，以及後端可信的事件時間與時區（未確認時區時要求模型先問）。指派快路徑與其他請求的 prompt 不變，沒有額外模型或網路呼叫。
- **已寫入但回覆失敗**：`update_task` 一旦開始交易，在確定已回滾（具型別的拒絕）之前都算「可能已寫入」；之後任何失敗（逾時、上游錯誤、`prepare_reply` 的 `HISTORY_CHANGED` 等）一律回 `TASK_CHANGE_UNCONFIRMED`（不建議重試，Node 顯示「請先列出任務查看目前狀態」）；`STALE_JOB` 仍保持靜默、指派流程不變；權限／驗證等確定未寫入的錯誤維持原錯誤碼。回條只在任務版本與結果相同且來源都在授權範圍內時才補上標題等細節，否則只回簡短確認。
- **P43**：model 路徑的 `update_task` 寫入前檢查整體路徑期限（剩餘 < `NL_ASSIGN_MIN_START` 不開始寫）；其餘逾時語意不變。
- 限制：Node 與 Python 的逾時同為 60 秒；舊版 `team-confirm:` 的進度預覽按鈕（本版之前送出的）現在會被視為失效，需重新查看「待確認」。

## 8b. `list_tasks` 通用篩選（單一正規化查詢）

- **一個查詢物件**：`team_storage.task_ops.ListQuery`（`resolve_query` 由模型欄位正規化、預設進行中與受阻）同時供頻道服務、無頻道 DM（`task_dm_lookup._lazy_service` 先解析一次，再以 `fixed=(query, after)` 交給同一個 TOOL10 服務）、游標綁定（`query.bind`）、上一頁交接與清單標頭使用。後端內部的名稱查詢／選項掃描（`list_candidates(status=None…)`）仍是全狀態，不受預設影響。
- **游標**：綁定操作者、團隊、全部篩選與排序（`QUERY_VERSION=2`；狀態集合排序去重後綁定，與傳入順序無關）；`overdue` 的判定時刻存在游標的 `s` 欄位（含 MAC），第一頁取一次，之後只從游標讀。舊格式游標與舊格式交接頁（無 `v`／`statuses`）一律失敗關閉。
- **負責人**：`owner_ref` 只由 `member_pins.redeem` 兌換（公開頻道的 Member Context）；DM 不擴大、不忽略（`INVALID_ARGUMENT`）。篩選只縮小已授權的集合。交接給模型的 `filters` 不含負責人，也不含 ref。**續頁**：有負責人篩選的頁面在頻道的 `TaskBinder.previous`（已送達、同一對話／範圍、游標簽章驗證通過）把 `(member_key(scope), 游標) -> 負責人 ID` 存在該請求的 binder（`owner_pins`，不落地、不給模型），只交接游標與 `previous_list.owner_scoped=true`；模型續頁時 `owner_ref` 填 null，`_list_service` 只在 `owner_ref` 為 null 且這個確切游標有綁定時才使用它，之後照常驗證 MAC 與全部篩選、逐筆即時授權。沒有可信上一頁、`cursor=null`、其他游標或明確給了不一致的 ref 一律失敗關閉；無頻道 DM（`continuation`）有負責人的頁面不交接。清單標頭只在所列任務確實屬該負責人時才具名。
- **回歸檢查**：`check_task_services`（`t_list_filters`）、`check_task_ingress`（跨回合真實交接、ref 重新編號、改篩選、偽造與不繼承）與 `check_task_cross_channel`（無頻道 DM 的預設、歷史、逾期與負責人拒絕）。
- **個人待辦與預估完成（P68，只改提示，無新工具、無新儲存）**：「我要做什麼」一律走既有 `list_tasks(list_scope=my_tasks)`，只呈現本人的正式任務；`state.work_items` 的提案與（組長才有的）問題是「待確認／待審核」事項，另外分開說明，不當成本人的工作，也不呈現他人的任務（權限仍由後端決定，提示不放寬任何東西）。「大概 17 點可以完成」可能是預估完成時間或期限調整：預估完成時間不改期限（只有主責在私訊用 `task_progress_report` 的 `estimated_completion_at`，它從不改 `due_at`）；這條規則只放在 `TASK_TOOL_GUIDE` 一處：連是否要改期限都不確定時，模型參考 state／`list_tasks` 已知的主責、期限、狀態，只用文字窄問一句，不呼叫任何寫入工具；`intent_router` 的「釐清先呼叫工具」只適用於確實是交辦／提議新工作的訊息（`clarify_new_or_update`、缺欄位與後續回覆維持原樣）。會議分析（`summarize_meeting`，獨立提示）則改以 `open_questions` 的兩個候選呈現、`deadline_local` 填 null。後端不判讀措辭。

## 9. P47：沒有選頻道的 DM 跨頻道任務清單（只讀、只有 `list_tasks`）

- **範圍不變**：`#頻道` 提及（DM）與頻道內提及／回覆維持原本完全相同的來源範圍與工具。沒有頻道的 DM 才走這條路；沒有 `assigned_by_me` 或任何新篩選（`ListTasksArgs` 不變）。
  成員預設 `my_tasks`，成員問 `team_tasks` 得 `ROLE_REQUIRED`；組長問「我指派的任務」查 `team_tasks`，清單標頭明講是全隊清單、不是依指派者篩選。一般組長 DM 一定帶有的隱含設定草稿計畫可與它並存；真正綁定的設定決定／設定來源譜系一律不提供。PTC 模式不提供。
- **惰性**：只有模型自己呼叫 `list_tasks` 才開始任何探索與即時授權；打招呼零額外呼叫。模型只提供 TOOL10 原本的欄位，從不提供頻道、來源或任務代號。
  程式：`task_services.TaskBinder(lazy=...)` → `task_dm_lookup.lazy_context`（以 `bind_task_services(only=, list_factory=)` 掛上真實的 `list_tasks` 模組，只替換 `task_list_read` 的服務本體）。
- **四個權限階段，授權不跨階段重用**：①探索：只讀角色可見的任務中介資料（依真實排序掃到填滿一頁），不呼叫 Discord；②即時檢查：掃到的每個相異來源各檢查一次（本人＋Bot，含私人討論串；上限 30 個來源、並行 4；被拒或無法確認的來源讓相關任務整筆隱藏，不報名稱、數量或錯誤）；
  ③執行：真實 TOOL10 服務在縮到「已驗證來源」的子 context（自己的 scope／tracker／audience／檢查器）；④追蹤：再縮到「實際顯示的列」的來源重新即時檢查並 `track_result`，之後才回給模型，也只有這些來源併入本次交付 provenance。
- **回覆與交付**：回覆 scope 與快照縮到實際觀察來源並再檢查一次後才 `prepare_dm_reply`；`session_source_ids` 維持空（仍是無來源 DM 對話，專案內容不進設定／歷史記憶；該輪問答因帶來源標記，之後的無來源記憶讀取會略過）。送出時沿用既有的 delivery 來源即時檢查。
- **續頁**：同一 DM 已送達的上一頁，後端用 `TaskBinder.continuation`（只讀中介資料）給模型一個不透明的代碼（不是游標，也不含任務資料）；模型照填 `cursor` 後，服務換回密封游標並重新驗證（HMAC 綁使用者／團隊／篩選、delivery 仍有效、30 分鐘內），再走完整的四階段檢查。
- **清單文字（含頻道內）**：list_tasks 是該輪唯一工具且只執行一次時，回覆由後端以 TOOL10 驗證過的資料產生（`task_list_render`）：序號＝本頁位置、`「標題」`（轉義、無 mention）、`負責 <@負責人>`、`<#頻道>`（只有跨頻道清單）、`截止`（團隊確認時區）、狀態、`已逾期`（與狀態分開）；
  不含 ref／游標／UUID；有下一頁就不說「全部」；沒有進度內容。擁有人與頻道取自同一個重新驗證快照（`recheck_rows`）。其他情況（多次呼叫、混用其他工具）維持模型組稿。
- 未提供：跨來源的任務更新（`update_task`）與歷史讀取；進度的名稱／序號解析與續接見第 10 節（P0-5/6），從 `lazy_context` 擴充，沿用同樣的階段化授權。
- 檢查：`python -m meeting_ai.check_task_cross_channel`（離線、真實 SQLite、正式 `ask_dm.answer_dm` 路徑搭配假模型）。

## 10. P0-5／P0-6：沒有選頻道的 DM 以名稱或序號查詢、回報進度（共用解析＋對話接續）

- **範圍**：只有第 9 節的無來源、未綁定 DM；`#頻道` 提及的 DM、頻道內請求、設定／歷史流程完全不變（同樣的來源範圍與工具）。組長 DM 一定帶有的隱含設定計畫可並存；子 context 不帶任何設定工具或計畫，沒有權限滲漏。
- **模型看到的工具**（`TaskBinder.local_tools` → `task_dm_lookup.progress_tools`，只在 `lazy_context` 成功的請求提供，是後端 `LocalTool`，不是 registry 工具，TOOL07/08 的 manifest 與服務一個字都沒改）：
  `task_progress_lookup`（組長讀 TOOL08）與 `task_progress_report`（主責建立 TOOL07 預覽）。參數只有結構化目標 `title_query`（使用者說的任務名稱或其中一段字）或 `ordinal`（上一則已送達頁面的第幾筆）二選一，report 另有 TOOL07 的可分享欄位。
  沒有任務代號、頻道、ref、證據、權限或確認欄位。後端不看使用者原句：`title_query` 只做 NFKC／大小寫／空白正規化後，先比「整個標題相同」，沒有才比「包含」（不用 regex、不用關鍵字路由）。
- **解析（沿用四階段授權）**：角色可見中介資料（讀＝現任組長的 `team_tasks`，**其他成員只掃自己主責的 `my_tasks`（P49）**；回報＝本人的 `my_tasks` 且主責是本人、未結案）→ 只對符合者的來源逐一即時檢查（被拒的任務直接消失，不顯示名稱、數量或原因）→ 唯一一筆才執行；找不到、無權、序號失效都是同一句中性文字。
  「整個標題相同」優先於「包含」只在**已證明可用且即時可見**的列之間比較：被隱藏的同名任務不會遮住可見的部分相符；逐批（25 筆）`recheck_rows`（角色、主責、版本、來源）後再即時檢查，累積到證明了足夠的可見列就停止。
  無法證明可見集合與唯一性時（中介資料命中超過掃描上限 `SCAN_LIMIT`、檢查超過 30 個來源且只證明 0～1 筆）一律回與「沒有符合」完全相同的中性文字，不說有符合、不說太多；只有證明 2 筆以上可見才出現選項（最多顯示 5 筆，並提示可改提及 `#頻道` 或先列出任務）。選項回覆前再做一次 `recheck_rows`，任何漂移（角色撤銷、主責或版本改變）都回中性的「請重新選擇」。
- **使用者可見文字**：`task_progress_lookup` 傳給模型的結果把 `task_status` 與進度 `status` 換成中文標籤（`state` 與真實 TOOL08 契約、儲存值不變），並提示模型維持中文狀態。回報預覽的回覆開頭由後端加上「要回報的任務：`<#頻道>`・截止 …」（僅取已驗證的頻道與截止時間，不含任何使用者字串），簽章的預覽內容與 payload 不變。
- **執行**：縮到「該任務全部來源」（讀進度另含最新一筆進度的來源，另行即時檢查）的子 context，只掛上被選工具的真實服務，後端自己鑄造該任務當前版本的 `task_ref`，用使用者本次事件（actor event）呼叫真實的 `get_task_progress`／`record_task_progress`：
  版本、主責、組長角色、最新已確認且只給目前組長的進度（換組長或換主責一律 `unknown`）、預覽草稿、隱含不確認、回條文字都是原本的服務行為。回報只會是預覽（`awaiting_confirmation`＋真人按鈕）；`first_only`：同一輪先呼叫過別的工具就拒絕回報（沒有 read→write），預覽以外的任何狀態都不會被說成「已完成」。
- **預覽投遞**：`ask_dm` 以「縮到所選任務來源」的 scope 排入預覽（先即時檢查那些來源、且必須是本次請求實際觀察過的），回覆 scope 同樣縮到實際來源。按鈕與 apply 流程不變。
- **同名多筆**：後端直接回覆最多 5 筆編號選項（`<#頻道>`、負責人、狀態、截止；序號一律從 1 起算，只對應該頁），不給模型改寫。選項以既有的 `task_list_handoff_v1`（`kind=choice`、`intent=read|report`、只有 ref 與任務 id）交接；**回報的原文、`shared_text` 都不保存**，只請主責「重新傳送完整回報並指定序號」。沒有隱含確認。
- **對話接續**：序號只解析「本人在這個 DM 實際看到、已送達、30 分鐘內」的最新頁：後端自己渲染的清單（`shown`，模型自行組稿的清單不產生序號）或編號選項；新的頁面取代舊頁，未送達的頁面略過，已送出但失效就終止、不退回更舊的頁面。
  用到序號時重新驗證：任務當前版本的 ref 必須等於交接時的 ref（任務有任何變動就失效、不重新對應）、角色、全部來源即時授權。選項頁的 `intent` 必須與工具相符（查進度的選項不能拿來回報，反之亦然）。
  `guidance()` 只在有有效頁面時附上「共 N 筆、序號 1 到 N」的提示（不含標題或代號）；招呼不會讀取任何任務資料。`list_tasks` 的續頁（「下一頁」）維持 P47 的不透明代碼，頁數不超過 `limit`、不重複，每頁序號都從 1 起算。
- **限制**：序號只對最新一頁有效；選項頁最多 5 筆；同一輪最多 3 次工具呼叫；選項頁之後的「下一頁」沒有可續的清單（請重新列出）。
- 檢查：`python -m meeting_ai.check_task_dm_resolution`（離線、真實 SQLite、正式 `ask_dm.answer_dm`＋假模型）；P47 的 `check_task_cross_channel` 仍須全過。

## 11. P49：資源擁有權與授權（組長世代、進度歸任務、組長交接私訊）

- **單一授權來源 `team_storage/authority.py`**：`current_leader`／`is_current_leader`／`require_leader`（`TeamStore.leader` 與各處原本各寫一份的組長 SQL 都改用它，語意不變）、`task_reader`（TOOL08 讀者）、`progress_visible`（誰能讀某筆已記錄進度）、`guard_progress_apply`（所有寫入進度的路徑）、`change_leader`（**唯一**寫 `teams.leader_user_id／version` 的地方）。
- **組長世代＝`teams.version`**：只有「真的換人／首次啟用」才加一；同一人重選不變、不排通知、不作廢任何東西。`administration.configure_from_event`（Discord `/team-setup`）與舊式信任種子 `TeamStore.configure_team` 共用同一份實作，世代規則一致（種子路徑不排交接私訊）。
- **真正的交接（已啟用的團隊換成另一人）**會：停止舊組長尚未送出的投遞；作廢舊組長**未完成、或已確認但從未套用**的設定／轉達草稿；作廢全隊所有**未完成、或已確認但尚未記錄**的進度草稿（新舊都是，所以 A→B→A 不會復活舊同意）；把舊組長收到的、帶來源的私訊答案標為 `invalidated`（不再進入模型 context，不刪除；沒有來源的答案不受影響）。**已套用的設定版本、已記錄的進度、確認事件、證明與稽核資料一律不動。**
- **已套用設定的證明不再被誤毀**：舊版交接會把「已套用設定」那筆 `confirmed` 草稿改成 `superseded`，使 `read_settings_proof` 失效。現在不再這樣做；對**已經被毀的歷史資料**，`read_settings_proof`（與 `resolve_settings_confirmation`）在其餘證明鏈（確認事件、原生確認紀錄、摘要、版本、`team_settings` 由該確認套用）全部成立時，才接受 `superseded`——只讀取端放寬，不改寫任何資料；從未套用的 `superseded` 草稿仍是死的。
- **進度歸任務（TOOL07/08）**：新草稿的證明帶 `audience_policy`＋`leader_epoch`，預覽（格式 5）明說受眾政策；套用成功後清除草稿 `immutable_payload`（已遮蔽，確認事件／證明／稽核／冪等保留，重送以已記錄的更新核對）。讀者＝該任務現任主責或**當下**組長（組長可回報並讀取自己的任務，含完成）。舊式同意與已發出的格式 4 預覽維持原受眾，不追溯擴大；舊主責的文字不會當成新主責的。TOOL08 對主責本人只限自己的任務；DM 名稱／序號查詢（`task_dm_lookup`）依角色掃 `team_tasks`（組長）或 `my_tasks`（其他成員，只取自己主責者），仍是結構化引數、無關鍵字路由。
- **交接私訊（E）**：真正的交接在同一交易內排入**一則** `leader_report` 私訊給新組長（`owner_only`、無來源，簽署的 `workflow_delivery_v1` 證明 kind=`leader_handover`，`delivery_authority` 回 `control`，Node 的 `authorizeDelivery` 不需修改，由既有 outbox worker 用 `user.send` 送出）。內容只由**目前已套用且證明有效**的設定欄位渲染（`leader_handover.render`），加上「用一般私訊告知要改什麼，確認後才生效」的邀請；沒有已套用設定、或設定是在特定頻道來源下確認的，只送通用邀請。每個世代最多一則（重送事件不重複、初次指定組長不發）；claim／content／begin 都重新驗證收件人仍是**同一世代**的現任組長與成員、內容仍等於目前設定的渲染，否則停止（`stale`）而不送出。不帶草稿、私人證據或原始 payload。
- **身分作廢範圍收窄（direct 模式）**：模型指令不再附原始正式身分／世代，改請模型遇到正式組長／設定版本問題時呼叫後端 `team_identity` 工具（PTC 維持原樣）。後端以自己的結果標記（`_identity_independent`：該輪沒有任何工具、清單或寫入；以及未綁定的靜態設定說明）決定回答是否獨立於組長身分——獨立者不加 `+team-identity` 標記，換組長後記憶保留；其餘（舊式 `+team-identity`、`team_identity` 回答、進度／清單／歷史／回想／預覽等）照常作廢（只標記 `invalidated_at`，不刪除）。不使用使用者字詞或 regex；提交時的身分驗證不變。
- **未做／限制**：投遞失敗（對方關閉私訊）只會依既有 outbox 規則重試至過期，不另行通知管理者；交接當下已入佇列但設定隨後改變的私訊會被停止而不重發；Discord 即時 ACL 仍無法在 DB 交易內檢查。
- 檢查：`python -m meeting_ai.check_p49`（離線、真實 SQLite、真實原生確認流程與 outbox）；`check_task_services`、`check_task_ingress`、`check_task_dm_resolution` 已隨新政策調整。

## 12. P50：TOOL04／TOOL05 原生工具、單一工具目錄與來源（origin）邊界

- **模型看到的兩個原生函式**（頻道任務通道；DM 與 PTC 不提供）：`assign_task`、`create_task_proposal`，嚴格參數在 `task_contract.AssignTaskArgs`／`CreateTaskProposalArgs`（共同欄位：`title`、`owner_reference`、`deadline_text` 為原文逐字片段或 null、`new_task`、`frame`）。**工具名稱就是操作**（`assign`／`propose`），沒有 `intent` 欄位、沒有第二次模型判斷；草稿的補充、修正、取消、暫停與繼續仍由 `frame.followup`＋`frame.relates_to`（已顯示的 `f1`、`f2`…）表達。參數不含來源、訊息／證據／提案編號、版本或冪等鍵，這些全由後端從可信事件綁定。
- **保證**：`create_task_proposal` 永遠不會立即建立正式任務（只有 `assign_task` 的「clear＋single_action＋directive＋主責與期限皆明確」才可能直接建立，且後端仍重驗）；非組長的 `assign_task` 只降級為提案；✅ 確認控制、版本、ACL、重播與逾時結算與舊行為相同。
- **內部受信任提交**維持空參數（`task_contract.AssignTaskCommit`／`CreateTaskProposalCommit`，註冊模組仍是 `task_tools/assign_task.py`／`create_task_proposal.py`），只在後端保存的 `task_nl_v1` plan 下由後端呼叫，**從不提供給模型**；`ask_channel._ask` 遇到 `requester.task_command` 但不是已驗證的 plan 時，直接回固定文字，不讓模型驅動寫入。
- **單一工具目錄（凍結快照）**：`meeting_ai/tool_catalog.ToolCatalog(context, local)` 每個請求在**所有註冊與移除都確定之後**建立一次（深拷貝、唯讀）；模型的 Available Tools 提示（**一份扁平清單** `名稱：說明`，不分登記工具或原生函式，不重複宣稱）、`capabilities` 回答（讀同一份快照）、不支援時的回答、P45 state 的能力名稱，以及傳給工具迴圈的函式清單（`run_tool_loop(definitions=…, local_tools=…)`）都出自它，不再各自重新產生（`routing.capability_text／capability_reply／unsupported_reply` 只是轉接）。使用者可見的是每項一行摘要（`LOCAL_SUMMARIES`／`REGISTRY_SUMMARIES`，未知工具取說明前 120 字），總長上限 `REPLY_LIMIT`=1900（Discord 2000 字限制），超過時明說「另有 N 項功能因篇幅沒有列出」，不會靜默省略；`settings_help` 的摘要如實說明「目前無法查詢已儲存的設定值」。
- **原生函式只綁定真正可提交的模組**：`ask_channel._answer_request_body` 在提供任何東西之前讀取一次 `task_runtime.task_registry()`；只有 `assign_task` **與** `create_task_proposal` 兩個提交模組都有效且已安裝，才建立任務通道並提供原生函式（缺任一個＝都不提供，不宣傳無法提交的流程；其他查詢工具不受影響）。同一組 `(registry, installed)` 傳給該請求的每次 runtime 建置。
- **共用 Task Service `team_storage/task_origin.py`**（頻道今天使用；P28 會議分享日後必須用同一個內部介面。目前沒有啟用 P28、沒有會議入口、沒有新的公開寫入）。核心是 `commit_assignment(store, c, scope, snap, evidence_id=, facts=AssignmentFacts, supporting=(), meeting_id=None, origin_items=1)`，在**呼叫者的交易內**一次完成「套用、重播或拒絕」：
  - 先要求現任組長（`ROLE_REQUIRED`）與 scope；**origin 由證據自己導出**（`origin_from_evidence`，無法用鬆散參數建構）：主要證據須本次已擷取、由 actor 撰寫、在 scope 內且**目前仍是原文**（編輯／刪除即 `INVALID_EVIDENCE`）；每個 `supporting` 證據（多訊息出處）須已擷取、同 team、在 scope 內且目前仍是原文；完整來源集合必須包含所有證據來源與本次觀察到的來源，且不得超出 scope。
  - 身分＝`root = command_key(team, source, message)`；`event_key = 'directive:' + root`；`task_id = identity(team, 'assignment', event_key)`（與頻道舊流程完全相同，任何入口、任務已結案之後都找到同一筆列；不看標題、期限或模型編號）。
  - 結果 `CommitOutcome.state`：`applied`（此 origin 尚無任務，由 `TeamStore._assign_task_in_transaction` 寫入，並把整組證據連到任務）、`replay`（已存在，含已結案，且主責 id 與期限瞬間相同）、`conflict`（已存在但主責或期限不同）、`ambiguous`（可信呼叫者回報同一 origin 有多個項目：不寫入、要求釐清）。決定在同名檢查之前，只用精確識別，不比對文字。
  - `meeting_id` 只是選填標籤：須是有界可列印字串，且必須是**同 team、同來源**的既有會議；不屬於身分、不授予任何權限，也不接受模型提供。
  - 頻道流程：`task_directive.assign_from_directive` 的寫入只經此服務（頻道不再自己寫任務列）；`replay` 會把本草稿封存為完成並寫入舊式 ledger；`conflict`／`ambiguous` 回 `origin_conflict`（固定文字，不宣稱建立）。`open_semantic_flow` 在欄位解析後比對：他入口已建立的**相同**指派回 `origin_exists`（任務開啟中顯示實際收據；已結案則只說明先前已建立且已結案），不同或無法確認相同則回 `origin_conflict`。限制：同一來源訊息裡主責與期限都相同的不同工作，後端無法（也不會用文字比對）區分；會議入口必須以 `origin_items` 回報多項，頻道端模型對多件工作應使用 `create_task_proposal`。
  - 寫入前的硬性前置條件（在任何查詢、重播或建立之前）：`scope` 必須是真正的 user `ExecutionScope`、`snap` 必須是同 team、仍然是目前版本（`validate_snapshot`）、來源都在 scope 內且**沒有 private owner** 的 `ProjectSnapshot`，否則一律 `INVALID_EVIDENCE`；寫入路徑 `commit_assignment` 沒有可注入的「目前性探針」參數（離線測試只能 patch 模組）。已綁定提案的草稿只有在 `applied` 時才升格該提案，`replay` 不會升格任何提案。
  - 追問（followup）不會開新任務：`task_semantic.handle` 在任何寫入前先檢查結構——`frame.relates_to` 只能是模型**看過**的 ref，且只能搭配 answer／correction／cancel／pause；ref 搭配 none／resume、未顯示或過期的 ref 一律不變更（有草稿時回固定的「請回覆要補充的那則」，沒有草稿時完全無動作）；answer／correction／cancel 沒有可接續的草稿或提案時也完全無動作，不會落入新增流程。
  - 同一事件重送：同一則事件已開出「完整的 auto 開場」（owner 與 deadline 皆已封存、非 review、無缺欄）但另一次嘗試尚未完成提交時，重送不再重顯示草稿，而是經已保存的 plan 重新進入**同一個寫入者**（`auto_commit_ok` 等所有檢查照舊）；後到者重播已保存的任務，兩次回覆都是資料庫確認過的同一份收據。review、缺欄、已修正、已暫停或其他未確認版本仍照舊重顯示草稿。
  - 隔離檢查：`python -m meeting_ai.check_task_origin`；真實資料庫、雙向（會議先／頻道先）、已結案、編輯後證據、同名新訊息與非組長檢查在 `check_task_semantic`。

## 13. P0-A：回覆提案預覽的綁定（與誰有權限無關）

- **綁定**：`task_focus.reply_binding` 只看「被回覆的 Discord 訊息 id 是否有已封存的提案預覽列」（結構判斷，不讀文字）；不是提案預覽的回覆回 `none`，完全不受影響。`ask_channel._reply_binding_gate` 在重播與固定文字之後、任何模型呼叫之前，用資料庫＋一次新的來源授權驗證。
- **不可處理／無法驗證**：沒有權限更新（含只是被提議的主責）→ `reply_denied`；過期、跨頻道、id 不唯一、封存或內容損毀、尚未送達 → `reply_blocked`。兩者都是固定文字，**不呼叫模型、不提供任何工具**、不含標題／日期／其他任務細節、不寫入。被提議的主責**不會**因此取得更新權限。
- **可處理**：後端把已驗證的 `proposal_id`＋`version` 放在 `TaskBinder.reply_bound`：不提供 `update_task`／`list_tasks`（含 `reference_existing_task`、`propose_task_change`），`_task_state` 不讀也不顯示該人的其他任務；`manage_proposals` 只接受該提案與該版本（與 work-context 的選擇無關）。Reply 只帶 `relates_to`／`choose_*` 時不會被默默導向其他草稿或釐清（回固定的「請回覆要補充的那則」）。要處理其他提案或既有任務，請另外發一則新訊息。
- **檢查**：`python -m meeting_ai.check_reply_binding`（A 提案給 B、B 另有任務 Y；模型即使選 Y 也沒有任何副作用）。
