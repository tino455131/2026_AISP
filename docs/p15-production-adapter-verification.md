# P15 正式接入（production adapter）：操作與 expected

本輪把 P15 離線解析接上正式資料來源：Discord REST 成員名單、DB 中經原生確認流程套用的團隊設定，以及固定的事件參考時間。每個頻道提問與 DM 的 ToolContext 都會帶一個已綁定、延遲執行的能力（`task_resolver`）。**目前沒有任何正式 Bot 流程呼叫它**（只有下面的 CLI smoke 和測試會呼叫），所以 Bot 對外行為不變。自然語言指派任務要等 P29／P16 才會串起來。

## 先跑一次（離線 smoke）

在 repo 根目錄執行（PowerShell，使用現有 venv）：

```powershell
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$env:PYTHONPATH = "$PWD;$PWD\text_bot;$PWD\voice_bot\voice_stt"
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_task_resolution_runtime
$LASTEXITCODE
```

預期輸出 `ok: true`、`offline: true`，以及下表 16 項 checks 全部 `true`，exit code `0`。任一項 false 時 exit code 為 `1`。

這個 smoke 會在暫存資料夾建立合成 DB，用假的 Discord REST，結束後刪除暫存資料夾。它不需要 token、OpenAI key、網路或重啟 Bot，也不會碰正式 DB、設定檔或 prompt。**它是離線合成檢查，不是真實 Discord 或真人按確認的驗證。**

| check | 代表什麼 |
|---|---|
| applied_payload_redacted_and_preview_expired | 設定走真實原生流程（草稿 → 預覽送出 → 按確認 → 套用），再把時間往後推並執行 `cleanup_expired`；草稿內容已遮蔽、預覽已過期 |
| resolved_after_cleanup | 遮蔽後仍能用已套用的時區解析出主責與期限 |
| only_one_ledger_row_written | 只多一筆 `operation_requests`；任務、提案、排程、發送、產出物、對話等表筆數不變 |
| no_text_or_names_persisted | 紀錄中沒有原文、名字或 mention 文字 |
| next_day_replay_keeps_due_at | 隔天重送同一事件，期限不變（「明天」不會被重新計算） |
| same_event_new_text_conflicts | 同一事件改了內容，回 `RESOLUTION_CONFLICT` |
| same_name_returns_ids_only | 同名時只回候選 ID，不回名字，也不替使用者挑人 |
| timezone_required_without_roster | 沒有設定時回 `TIMEZONE_REQUIRED`，而且完全不抓成員名單 |
| legacy_settings_rejected | 用低階 seed 函式寫入、沒有原生確認紀錄的設定，回 `SETTINGS_PROOF_INVALID` |
| acl_denied_is_sanitized | 來源權限被拒時，只回狀態和原因碼，不回時區、主責、期限或來源 |
| source_free_dm_cannot_use_sourced_settings | 設定來自頻道、提問卻是未選來源的 DM 時，回 `SETTINGS_SOURCE_OUT_OF_SCOPE` |
| transient_failure_not_cached | Discord 暫時失敗時回 `unavailable`，紀錄保持 `started`，重試後成功 |
| missing_credentials_unavailable | 沒有 token 時回 `unavailable／ROSTER_UNAVAILABLE` |
| owner_left_same_resolver_is_stale | 同一個 resolver 先解析成功，主責離開 Discord（DB 仍在隊）後 `revalidate` 回 `STALE_OWNER`；請求內快取的名單不能證明他還在 |
| acl_revoked_during_walk_is_sanitized | 抓名單前權限通過、抓名單途中被撤銷時，回 `SOURCE_UNAUTHORIZED`，不回主責、期限或時區 |
| observed_source_drift_is_stale | tracker 解析前已讀過的來源版本之後改變，`revalidate` 回 `STALE_SOURCE` |

## 選用：唯讀檢查真實 Discord 成員名單

這一步只在維護者想確認 Bot 真的能讀成員名單時才需要，不是必要步驟：

```powershell
$p15GuildId = Read-Host 'Discord Guild ID'
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_task_resolution_runtime --real-rest-readonly --guild $p15GuildId
$LASTEXITCODE
```

它從 `.env`／環境變數讀 `VOICE_BOT_TOKEN`，只用 REST 讀一次成員名單。它不開 DB、不送訊息、不連 gateway，輸出只有頁數、真人數、Bot 數、是否完整和原因碼，不會印出任何 ID 或名字。

- 成功：`{"ok": true, "mode": "real-rest-readonly", "pages": n, "humans": n, "bots": n, "complete": true, "reason_code": null}`，exit `0`。
- 失敗：`ok: false`，exit `1`。`reason_code` 可能是：
  - `ROSTER_FORBIDDEN`：通常是 Developer Portal 沒開 Server Members Intent。
  - `ROSTER_UNAVAILABLE`：沒有 token、登入失敗、網路錯誤，或 discord.py 版本／內部函式簽名不符。
  - `ROSTER_TIMEOUT`、`ROSTER_TOO_LARGE`（超過 10,000 人）、`ROSTER_INCONSISTENT`（分頁資料不一致）。

## 結果怎麼讀

`TaskResolutionOutcome.status` 只有三種：

- `resolved`：主責和期限都唯一確定。
- `needs_clarification`：需要使用者補充或重新下指令，例如同名、缺時間、設定不符、資料過時。
- `unavailable`：暫時無法確認，例如 Discord 或權限檢查失敗，可以稍後重試。

**只有原因碼的結果。** 以下情況只會帶 `status`、`reason_code`、`reason_codes`。`resolution_id`、`actor_role`、`reference_at`、候選人、主責、時區、設定版本、期限、當地時間和來源 ID 都是空的：

- 提問者、主責／候選人或來源權限的即時檢查失敗、被拒或無法確認。
- 資料已過時、衝突、封印不符、逾時或暫時無法使用。
- 只靠 DB 判定的設定問題：`TIMEZONE_REQUIRED`、`SETTINGS_*`。其中 `SETTINGS_SOURCE_OUT_OF_SCOPE` 不會透露任何來源 ID 或數量。

**帶完整欄位的結果。** 只有所有即時檢查都通過、而且是實際算出來的結果，才會帶完整欄位。包括 `resolved`，以及主責或期限本身需要補充的 `needs_clarification`，例如 `OWNER_AMBIGUOUS` 帶候選 ID，`AMBIGUOUS_LOCAL_TIME` 帶候選時間。

**檢查時機。** 這些即時檢查一定在名單、主責等耗時步驟之後、回傳之前再做一次，順序是提問者 → 主責／候選人（逐一單一成員查詢）→ 來源權限。

常見原因碼：

| 原因碼 | 意思 |
|---|---|
| ACTOR_NOT_MEMBER | 提問者已不在 Discord 伺服器，或在 DB 中已離隊 |
| ACTOR_UNVERIFIED／ACCESS_UNVERIFIED／OWNER_UNVERIFIED | Discord 或權限檢查暫時無法確認，或 Discord 回應格式不對（例如 `bot`／`system` 不是布林值），一律不當成真人 |
| SOURCE_UNAUTHORIZED | 提問者目前沒有讀取相關頻道的權限 |
| STALE_TEAM／STALE_SETTINGS／STALE_SOURCE／STALE_OWNER | 紀錄之後組長、設定、來源（含已固定的來源版本）或主責有變動，請重新下指令 |
| STALE_EVIDENCE | 解析時固定的證據 ID 已失效 |
| DEADLINE_PASSED／RESOLUTION_EXPIRED | 期限已過，或紀錄已超過 48 小時 |
| EVENT_TOO_OLD／EVENT_IN_FUTURE | 第一次解析時，事件超過 24 小時，或比現在晚超過 60 秒 |
| RESOLUTION_CONFLICT | 同一事件、同一 slot 的內容、來源或入口不同 |
| INVALID_EVIDENCE | 紀錄格式或封印（HMAC）不符；第一次解析時 tracker 帶了不存在／別隊的證據；或 tracker 讀過本次範圍以外的來源（每次呼叫都檢查，不寫紀錄、不查 REST），一律拒絕 |
| TIMEZONE_REQUIRED／SETTINGS_* | 沒有設定、設定即將切換、設定晚於事件、確認鏈不完整，或設定來源超出本次範圍 |
| OWNER_*／期限相關原因碼 | 與 P15 離線解析相同，另外多了 OWNER_NOT_TEAM_MEMBER 和 DEADLINE_NOT_FUTURE |

## 本機細項測試（不推送）

```powershell
$env:PYTHONPATH = "$PWD;$PWD\text_bot;$PWD\voice_bot\voice_stt"
& .\text_bot\.venv\Scripts\python.exe -m pytest tests/p15_production_adapter -q
```

測試檔：

- `test_discord_roster.py`：分頁、去重、上限、逾時、錯誤訊息不外洩、SDK 簽名檢查、`bot`／`system` 非布林值一律拒絕。
- `test_task_resolution_storage.py`：設定確認鏈（含 `result_resource_id` 與確認時間早於草稿到期）、遮蔽後仍穩定、pin／封印／CAS、衝突、過時不寫入、事件時間界線、來源依賴固定與驗證。
- `test_task_resolution_runtime.py`：完整流程、只回原因碼的結果、每次重查 REST（同一個 resolver 也一樣）、名單途中權限撤銷、來源版本變動、證據不存在／別隊、tracker 讀過範圍外來源一律拒絕（含同一 resolver 事後才讀到）、暫時失敗後依賴仍保留、暫時失敗可重試、交易中不做網路 IO、整體逾時、不產生其他資料。
- `test_tool_context_task_resolver.py`：ToolContext 包裝、複製後重新綁定、不出現在工具清單、問候與設定流程不呼叫 Discord REST；以及保留命名空間：`task_resolver`、`resolve_task_fields` 和它們的大小寫／camelCase／底線變體，不論出現在頂層、巢狀、深層或 list 內的 JSON，都在 handler 之前以 `INVALID_ARGUMENT` 拒絕（不產生解析紀錄）；工具參數模型（含巢狀、list 內模型，以及以套件載入的工具檔）使用這些名稱時 registry 拒絕。對照組：`resolution_id` 沒有保留，相同路徑可以到達 handler、可以載入；內建 registry 仍可正常載入。

**保留命名空間的 expected。** `meeting_ai/tool_arguments.py` 的 `RESERVED_ARGUMENTS` 只多了 `task_resolver`、`resolve_task_fields` 兩個名稱，沿用既有的正規化與巢狀檢查，其他 registry 行為不變。

**既有測試的時間 fixture（只在本機）。** `tests/test_delivery_status_identity_fix.py::test_two_independent_cli_processes_compete_for_one_lease` 會啟動使用真實時鐘的 CLI 子程序，但 `db` fixture 固定在 2026-12-11，導致回覆在子程序看來已過期、兩個子程序都拿不到 lease。本輪只在這個測試內把父程序參考時間設為目前時間（在 `prepare_reply` 之前）。產品的到期行為和所有斷言都不變。預期：兩個子程序 exit `0`、都 `ok: true`，剛好一個拿到 lease，狀態為 `in_progress`。這個修正只留在本機，不推送。

另外請跑既有的完整 Python／Node 測試，以及 `meeting_ai.check_task_resolution`、`meeting_ai.check_team_settings --fixtures` 這兩個舊 smoke，確認原本行為沒有改變。Codex 最終已執行完整 Python 885 passed（P15 專項 220 項）與 Node 162 passed；測試數量與結果以 Codex 實際執行為準（本輪最終版本已重新執行通過），見[精簡報告](p15-production-adapter-report.md)。
