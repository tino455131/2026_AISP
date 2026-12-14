# P15 正式接入：精簡報告

## 這次完成什麼

P15 離線解析（主責、期限）現在可以接上正式資料：

- **成員名單**：用 Discord REST 一次讀完整份名單。只要中途有任何錯誤、重複、逾時、超過上限，或回應格式不對（例如 `bot`／`system` 不是真正的布林值），就整份丟棄，不使用殘缺名單。
- **時區**：只採用 DB 中經過原生確認流程套用的目前設定。`cleanup_expired` 遮蔽草稿內容、預覽也過期之後，仍可使用。
- **參考時間**：從事件 ID（Discord snowflake）推算，重試或重播時不會改變。

每個頻道提問和 DM 的 ToolContext 都會帶一個已綁定、延遲執行的能力 `task_resolver`。建立時不讀 DB、不連網。

**「已安裝」不等於「已啟用」。** 目前沒有任何**正式 Bot 流程**呼叫它；只有本輪的 CLI smoke 和測試會呼叫。本輪沒有新增模型工具、registry service、prompt 或路由，也沒有 P29／P16 的行為。自然語言指派任務要等 P29／P16 才能從頭到尾使用。

## 安全界線

- **結果不是授權。** `TaskResolutionOutcome` 只是解析結果的檢視，不能拿來寫入任務。未來真正寫入任務時，必須在自己的交易內重新檢查角色、主責、設定、來源與期限。
- **解析欄位不是指令意圖的證明。** P15 只說明「這段文字在當時的設定與名單下可以解析成什麼」，不證明提問者真的下達了指派。P16 寫入任務前，必須自行擷取並驗證原始指派訊息的證據（例如私訊指令證據或頻道訊息 receipt），不能拿 P15 的紀錄代替。
- **只寫一種資料。** 解析只寫自己的紀錄（`operation_requests`，`task_resolution_v1`），不建立任務、提案、排程、發送、產出物或對話。
- **紀錄內容。** 紀錄只存 ID、時間、版本號與 HMAC 摘要，不存原文、名字、暱稱或訊息內容。整筆紀錄以 HMAC 封印，被改過、格式不對或封印不符一律回 `INVALID_EVIDENCE`，不附任何細節。
- **先固定，再查網路。** 解析分成三步：
  1. 在交易內固定組長、團隊版本、設定、來源依賴和事件時間，不做網路 IO。
  2. 在交易外做 Discord 與權限檢查。
  3. 再開交易，比對固定值後寫入結果（CAS）。

  有任何變動就回「過時」，但這個判定不寫入紀錄，也不重新計算。

### 來源依賴（實際觀察到的版本）

第一次固定紀錄時，會一併固定這次請求**實際用到**的來源依賴，只存中繼資料：

- 綁定的 `ProvenanceTracker` 實際觀察過的來源與 `history_version`，以及已附上的證據 ID。固定前會先用既有的 `validate_snapshot` 確認它們仍是最新；若已過時回 `STALE_SOURCE`，證據不存在或屬於別隊回 `INVALID_EVIDENCE`，兩者都不寫入任何紀錄。
- 已套用設定的來源（lineage）在**固定當下**的 `history_version`。不使用草稿當時的舊版本號，所以草稿之後頻道有變動，並不會讓新解析失敗。

之後每次完成、重播、`revalidate`（包含重啟後的新 resolver）都會用 `validate_snapshot` 重新驗證這組固定依賴：版本變了回 `STALE_SOURCE`，證據失效回 `STALE_EVIDENCE`。重試時新請求的 tracker **不能**取代已固定的依賴。

**範圍外的觀察一律拒絕（fail closed）。** tracker 實際讀過的來源必須全部在本次綁定的範圍（`scope.source_ids`）內。例如未選來源的 DM 卻讀過某個頻道，就回 `INVALID_EVIDENCE`：不寫紀錄、不查 Discord REST、不呼叫權限檢查。系統不會自動擴大範圍或權限檢查的來源集合，也不會偷偷移除那筆依賴。這個檢查在三處各做一次：
- 每次 `resolve`／`revalidate` 開始時，以及回傳前（同一個 resolver 之後才讀到範圍外來源也會被擋）。
- 儲存層固定紀錄前（已有紀錄的重播也一樣）。
- 每次載入紀錄時，確認已固定的依賴仍在紀錄自己的範圍內。

設定來源超出範圍時的 `SETTINGS_SOURCE_OUT_OF_SCOPE` 不受影響：那些來源只是被拒用，不會列為依賴。

只是在本次範圍內、但沒被讀取或使用的來源**不會**被凍結，那個頻道之後有變動也不影響結果；它仍然要可用，並通過即時權限檢查。

### 每次回傳前都重新檢查

包括第一次完成、重播和 `revalidate`。若是第一次計算，會先做一道前置檢查（提問者＋來源權限），失敗就完全不抓名單。不論有沒有前置檢查，**在名單和主責等耗時步驟之後、真正回傳之前**，都會依序再檢查一次：

1. 用 REST 確認提問者還在伺服器、不是 Bot，DB 中也仍在隊。
2. 用 REST **逐一**重新查詢主責或每位候選人（單一成員查詢）。同一請求內快取的名單只用來判斷「名字是否唯一」，**絕不**拿來證明某人仍在伺服器。
3. 重新檢查來源權限。
4. 在 DB 交易內比對固定值與來源依賴，通過後才把設定來源記入 provenance，然後回傳。

任何一步失敗、拒絕或無法確認，都只回原因碼，不會走到 provenance 記錄或回傳內容。候選人離開時只會被移除（`candidates_reduced=True`），剩一人也不會升級成已決定，也不會重新比對名字；全部離開就回 `STALE_OWNER`。

### 哪些結果只有原因碼

以下情況，結果**只有** `status`、`reason_code`、`reason_codes`，其他欄位（`resolution_id`、`actor_role`、`reference_at`、主責、候選人、期限、當地時間、時區、設定版本、來源 ID）全部是空的：

- 提問者、主責／候選人或來源權限的即時檢查失敗、被拒或無法確認。
- 任何過時判定（`STALE_*`、`DEADLINE_PASSED`、`RESOLUTION_EXPIRED`）、衝突、封印不符、逾時、暫時無法使用。
- 只靠 DB 就能決定的設定問題：`TIMEZONE_REQUIRED`、`SETTINGS_TRANSITION_PENDING`、`SETTINGS_CHANGED_SINCE_EVENT`、`SETTINGS_PROOF_INVALID`、`SETTINGS_SOURCE_OUT_OF_SCOPE`。範圍外的設定不會透露來源 ID 或數量。

只有在所有即時檢查都通過時，「實際算出來」的結果才會帶完整欄位。這包括 `resolved`，以及因主責或期限本身需要補充的 `needs_clarification`（例如 `OWNER_AMBIGUOUS` 帶候選 ID、`AMBIGUOUS_LOCAL_TIME` 帶候選時間）。

### 其他

- **整體逾時。** 整次解析最多約 45 秒，包含 REST 提問者檢查、名單分頁、候選人檢查和來源權限，不會無限等待。
- **規則來源。** `actor_role` 只回報、不強制。若將來要限制組長才能指派，只能由可信程式傳參數，不能從模型輸入取得。
- **設定確認鏈的額外檢查。** 除了原本的確認鏈，還會檢查：
  - `base_version + 1` 等於套用版本。
  - 確認時間早於草稿到期時間，且不晚於生效時間。
  - 原生確認紀錄的 `result_resource_id` 指向同一個草稿。

  這些都不依「現在時間」判斷，所以已套用的設定不會因草稿過期而失效。

## 修改的檔案

新增：

- `meeting_ai/discord_roster.py`：REST 成員名單、單一成員查詢，以及 SDK 版本／簽名檢查。
- `team_storage/task_resolution.py`：設定確認鏈驗證、紀錄 pin／封印／CAS、來源依賴固定與驗證、過時判定。
- `meeting_ai/task_resolution_runtime.py`：`TaskResolutionRuntime`、`BoundTaskResolver`、`Origin`、`TaskResolutionOutcome`。
- `meeting_ai/check_task_resolution_runtime.py`：離線 smoke、`--real-rest-readonly`，以及測試共用的原生設定 fixture。
- 兩份文件（本報告、[操作與 expected](p15-production-adapter-verification.md)）。

修改：

- `meeting_ai/tool_context.py`：新增 `task_resolver` 欄位和 `resolve_task_fields()` 包裝，`require_capabilities` 不變。
- `meeting_ai/ask_channel.py`、`meeting_ai/ask_dm.py`：建立 context 時綁定能力，使用真實的入口頻道。
- `meeting_ai/tool_arguments.py`：`RESERVED_ARGUMENTS` 只新增 `task_resolver`、`resolve_task_fields` 兩個後端名稱，維持 P04／P07 的保留命名空間約定。既有正規化（去底線、不分大小寫，所以 `taskResolver`、`TASK_RESOLVER` 等也算）與巢狀 JSON 檢查原樣適用：模型參數出現這些名稱會在 handler 之前以 `INVALID_ARGUMENT` 拒絕；工具模組的參數模型（含巢狀、list 內模型）使用這些名稱，registry 載入時就會拒絕。`resolution_id` 等未來工具酬載欄位**沒有**保留。registry 其他行為不變。

沒有 schema migration，也沒有改設定檔、prompt、工具模組或 requirements。

**本機測試 fixture 時間對齊（只在本機，不推送）。** 既有測試 `tests/test_delivery_status_identity_fix.py::test_two_independent_cli_processes_compete_for_one_lease` 的 `db` fixture 固定時鐘在 2026-12-11，但它啟動的真實 CLI 子程序使用實際時間，回覆在子程序看來已過期，兩邊都拿不到 lease（實際 0，預期 1）。只在這個測試內把父程序的參考時間設為 `datetime.now(timezone.utc)`（在 `prepare_reply` 之前），讓父子程序使用相近的時間。沒有改產品的 outbox 到期行為，沒有刪除、跳過或放寬任何斷言，也沒有使用 monkeypatch 外掛或 CLI 測試專用環境變數；其他假時鐘測試不變。

## 已知限制

- **舊設定不支援。** 用低階 seed 函式寫入、沒有原生 `human_confirmation_v1` 紀錄的設定，一律回 `SETTINGS_PROOF_INVALID`。這是刻意的，避免把來路不明的設定當成正式設定；舊 API 本身不變。
- **設定來源嚴格比對。** 若設定是在某頻道起草的，未選來源的 DM 無法使用它，會回 `SETTINGS_SOURCE_OUT_OF_SCOPE`。
- **設定來源頻道變動會讓紀錄過時。** 已固定的紀錄在設定來源頻道的 `history_version` 改變後（例如訊息被刪除或編輯失效），回 `STALE_SOURCE`，需要重新下指令。
- **權限檢查與 DB 判定之間仍有極短空窗。** 最後一次權限檢查是回傳前的最後一個網路步驟，之後只剩 DB 交易。真正寫入任務時，仍須在自己的交易內重新檢查。
- **紀錄不會自動清除。** 紀錄 48 小時後就不能再使用，但資料列本身不會刪除；本輪沒有排程清理。紀錄裡沒有原文或名字。
- **需要 Server Members Intent。** Developer Portal 必須開啟它，否則一律回 `ROSTER_FORBIDDEN`。
- **依賴 discord.py 內部 HTTP 函式。** 使用的是 2.x 的 `HTTPClient.get_members`／`get_member`，執行前會檢查，不符就回 `ROSTER_UNAVAILABLE`。
- **候選人只回 ID。** 部分 Discord 用戶端顯示 `<@id>` 時可能看不到名字，未來 P29 呈現時需要即時取名。
- **REST 呼叫次數。** 每次回傳前都會逐一查詢主責／候選人（最多 1＋10 次單一成員查詢），再加上提問者檢查。這是刻意用呼叫次數換取資料新鮮度。
- **DB 成員同步延遲。** Discord 上有、但 DB 尚未同步的人，若被當成同名候選，會在回傳時被移除。
- **離線 smoke 不是真實環境驗證。** 預設 smoke 使用合成 DB 和假的 Discord REST，不代表真實 Discord 或真人按確認的端對端驗證。

## 驗證結果（Codex 執行，2026-12-13）

本次依新流程：Codex 與 Claude 先對齊目標，Claude 實作，Codex review／驗證並提供獨立重現案例，再由 Claude 修正。作者自己撰寫的測試通過後，Codex 仍重現並要求修正主責名單快取、查詢中途撤權、已觀測依賴版本與 scope 邊界等問題。

- 完整 Python：885 passed，其中 P15 專項 220 項；Node：162 passed。
- 僅含待發布檔案的乾淨副本：原有 Python 81 passed、Node 32 passed，不依賴本機 tests。
- 新 runtime 公開 smoke：16 checks 全 true；舊 P15 離線 smoke：16 true；設定 fixture smoke：14 true。
- 真實 Discord REST 唯讀：1 頁、7 位真人、1 個 Bot、complete=true。只讀成員名單，沒有開正式 DB 或發送訊息；不等於真實 Discord 任務指派驗收。
- Codex 獨立 probes：離隊／觀測來源漂移／途中撤權／越界依賴均正確拒絕，沒有回傳舊時區或寫入越界 resolution。
- 一個舊本機跨子程序測試原本固定在 12/11，子程序卻用實際時間，因過期失敗。僅把該測試的建立時間對齊現在；所有原 assertions 經 AST 比對確認不變，產品到期規則未修改。

上述 tests 依使用者約定留在 local、不推送；公開 smoke 與這份文件會推送。Claude 沒有執行 shell／tests，測試由 Codex 在既有 venv 執行。Bot 自然語言建任務與真實 hosted PTC 未於本輪驗證；本輪沒有新增正式任務工具或變更部署模式。
