# P13：兩個設定 tool 的實作與交接流程

P13 是 TOOL01 `draft_team_settings` 與 TOOL02 `apply_team_settings`。

分工已確認，使用者要求先完成 P13-A 共用前置。共用程式與隔離驗收已實作；正式兩個 tool 模組及分工 issues 留待後續。基準為 P12 `35001bb`／PR #37；P10–P12 仍是相依 PR，接手者須使用包含它們及 P13-A 的共同基線，不能直接從舊 main 開工。交付結果見 [P13-A 報告](p13-settings-foundation-report.md)。

## 先決定分工

1. **P13-A：共用接線**。由共用框架維護者完成 service、DB transaction、runtime、Discord 接口與驗收腳本，先發獨立 PR。
2. **P13-B：兩個 tool 模組**。A 的共同基線可使用後，tool 作者只新增兩個模組，不改 Discord、權限、DB 或 system prompt。這兩個模組可由不同人分別交付。

P13-A 提供 `ask_dm.answer_dm()` 的設定 registry／services／plan，以及確認按鈕的 native apply 對接。兩個 tool 都安裝且通過契約後才啟用；只有共用程式或一個 tool 時，不能宣稱完整 P13 可用。

## 使用者會經過的流程

```text
組長 DM 說明偏好
 → 現任組長／團隊資格驗證
 → AI 自行決定呼叫 draft_team_settings（空參數 {}）
 → service 從後端固定的「本次原始 DM」抽取偏好，未說的欄位不猜
 → 驗證欄位、基準設定版本與時段
 → 同一 DB transaction：固定草稿＋必要私人證據綁定＋preview/outbox＋操作去重
 → 缺欄位：只顯示缺項；完整：顯示全稿及確認／取消按鈕
 → 組長用 Discord 回覆指定預覽補資料：建立新草稿並 supersede 舊草稿
 → 本人按確認：P12 保存可信 confirmation event
 → 新的可信「套用已確認設定」workflow，呼叫 apply_team_settings
 → 新增一個 team_settings 版本，回覆實際 version／effective_at
```

確認與套用是兩個可恢復步驟。套用失敗只能說「已確認、尚未生效」；重按同一設定預覽應重試同一 confirmation，不能再建確認或新設定版本。未確認／取消／缺欄位／過期／換組長時不得套用。

## Tool 接口先固定

| 模組 | Handler | 模型參數 | 依賴 service | 成功／等待結果 |
|---|---|---|---|---|
| `meeting_ai/team_tools/draft_team_settings.py`（新增） | `handle(context, args)` | `{}`，使用 `ToolArguments` | `team_settings_draft`, version 1 | `awaiting_confirmation` 或 `needs_clarification`，含 pending ID／version／missing_fields |
| `meeting_ai/team_tools/apply_team_settings.py`（新增） | `handle(context, args)` | `draft_id: str`、`draft_version: int` | `team_settings_apply`, version 1 | `completed`，含 settings version／effective_at |

兩者各 export 一個 `TOOL = ToolModule(...)`，`effect='write'`、`retry_safe=True`、`modes={'direct','ptc'}`、`actor_kinds={'user'}`。handler 只呼叫一次 `await context.invoke_service(...)`，原樣回傳 `ToolResult`，不自行連 SQL、Discord 或取得 key。

TOOL01 使用空參數是刻意的：目前 P07 在模型呼叫前就要固定 plan 的 arguments digest。自然語言尚未解析前不能先知道整份 settings，所以 plan 固定 `{}`，service 使用後端綁定的原始訊息及 HMAC 防止事件內容替換；抽取器只在模型實際選擇 TOOL01 後執行。不能在看到任意 function_call 後再補一張允許它的 plan。

TOOL02 的 draft ID／version 由已確認的 pending 得知，confirmation ID、actor、team、來源與 plan 只由可信 controller 綁入，絕不能成為模型參數。

初版在真正呼叫 TOOL01 時會多一次受限抽取 API；問候／職責外問題不呼叫抽取器。A2 須設定輸入／輸出上限、可取消的 timeout、max_retries=0，並把時間納入現有 ASK 總期限；A12 分開記錄 parser 與 direct／PTC 的成本／延遲。隔離 smoke 不會為此呼叫真實 API。

## P13-A：按順序修改什麼

| 步驟 | 檔案與 function（標新增者為新接口） | 要做什麼／完成判準 |
|---|---|---|
| A1 | 新增 `meeting_ai/settings_contract.py`：`SettingsPatch`、`ApplyTeamSettingsArgs`；新增 `team_storage/team_settings.py`：`validate_candidate()` | 內部抽取 DTO 與 apply 模型參數分開。DTO 均 strict／extra=forbid；TOOL01 也使用現有 extra=forbid 的 ToolArguments。只接受已知欄位；缺少用 null 表示，不把 actor／確認／來源放入 DTO。回傳 missing_fields／validation_issues，而非補預設值。完整值仍須通過此完整欄位 gate。 |
| A2 | 新增 `meeting_ai/settings_parser.py::extract_settings_patch()` | 受限抽取器，輸入本次 DM 及可信選定的草稿／現有設定；使用同一部署的 OpenAI client／選定 model。無 DB write、無工具、無排程；可注入 fake parser 做離線驗收。只抽原文有據偏好，結果還要後端驗證及本人確認。 |
| A3 | 修改 `team_storage/store.py::draft_action()`，抽出 `_draft_action_in_transaction(c, ...)`；修改 `team_storage/workflow_delivery.py::queue_confirmation_preview()`，抽出 `_queue_confirmation_preview_in_transaction(c, ...)` | 舊 public API 保持行為；內部 helper 使用呼叫者 transaction，不再開第二條 write connection。允許後端指定由 operation key 導出的 pending ID。 |
| A4 | 新增 `team_storage/team_settings.py::create_settings_draft()`；修改 `workflow_delivery.py::render_preview()` 的 team_settings 分支 | 在單一 transaction 驗 leader／base_version／來源版本、保存固定草稿、綁私人 ref、supersede 明確選定的舊草稿、排 preview/outbox、記 completed operation。`settings-draft:<operation.key>` 固定一筆；重試回同 pending/delivery，不再 uuid4 建新草稿。固定預覽明列每個設定及 missing_fields／validation_issues，只有完整無衝突稿可確認。 |
| A5 | 修改 `team_storage/tasks.py::apply_settings()`，抽出 `_apply_settings_in_transaction(c, ...)`；新增 `team_storage/team_settings.py::apply_confirmed_settings()` | 同一 transaction 驗證 ce kind／actor／pending／digest／version／期限／來源／base_version 與 P12 真人證明，再呼叫既有 apply 邏輯。重播先識別同一 ce 的既有版本，不能重複新增。回傳實際 version／effective_at 及原 pending resource ID。 |
| A6 | 新增 `meeting_ai/team_tools/__init__.py`（先是空 package）；新增 `meeting_ai/settings_runtime.py::build_dm_settings_runtime()` | 用現有 atomic `load_registry(..., base=DEFAULT_REGISTRY, service_versions=...)` 載入。runtime 額外驗 manifest／schema 完全符合上表，只接受兩個預定檔名及 tool 名稱。兩個模組都通過才向現任組長 DM 開放 TOOL01；TOOL02 永遠不在一般 DM allowed_tools。draft service 設 private_control=True；使用 workflow=`team_settings_draft` 的 `{}` plan。單檔可做契約驗收，但不開放半套正式設定。 |
| A7 | 修改 `voice_bot/src/dm_chat.js::handleDmMessage()`、`meeting_ai/ask_dm.py::answer_dm()`；新增 `team_storage/team_settings.py::prepare_inputs()`／`_selected_parent()` | 將實際 Discord reply 的訊息 ID 經後端驗證後綁到本人、此 DM 的 preview。未明確選定舊草稿時不合併／覆寫舊草稿；需補充時請本人 reply 指定預覽。選定後的新內容形成新 immutable 草稿。`answer_dm` 在 `runner` 前注入 runtime。讀取內容與 commit 前重驗原 preview／來源版本。 |
| A8 | `settings_runtime` 的 draft service／`ask_dm.answer_dm()`／`dm_chat.handleDmMessage()` | 由 service/backend 收集已入列的 preview delivery ID，透過新增的 `workflow_delivery_ids` 回傳給 Node 再走 `deliverQueued`。不靠模型 final text 或自填 delivery ID。原 `prepare_dm_reply()` 繼續保存輸入／固定回覆的私人歷史，不能為了送 preview 而漏存本次 DM。 |
| A9 | 修改 `team_storage/confirmation.py::inspect_confirmation()`；新增 `resolve_settings_confirmation()`；新增 `meeting_ai/settings_runtime.py::build_confirmed_settings_runtime()` | 支援「同一設定已確認，仍待套用／已生效」的安全狀態讀取，保留 preview ACK／本人／現任 leader／來源檢查。原 P12 等待確認路徑保留。重新按同一 yes 只取回原 ce；不能靠一般對話選一個 ce。 |
| A10 | 新增 `meeting_ai/apply_settings.py::apply_from_confirmation()`；新增 `voice_bot/src/ingest.js::runSettingsApply()`；修改 `voice_bot/src/confirmation.js::handleConfirmationInteraction()` | 只由本次可信確認按鈕 handler 取得 ce 後啟動，不由 answer_dm／dm_chat 文字路徑啟動。使用 workflow=`team_settings_apply`，scope.event_key 必須是 ce 原始 interaction 事件，apply args 固定綁該 pending/version；透過共用 executor 呼叫 TOOL02。原始 DM／LLM 私人記憶不進此 workflow；只讀固定已確認 settings 欄位、保留全部專案來源。apply service 不設 private_control。 |
| A11 | A10 的恢復流程與 `team_settings.apply_confirmed_settings()` | 確認與 apply 之間 crash／timeout 可重試；既有 ce 與設定版本不重建。若已生效後又重按，先回傳原版本的歷史結果，不能因 base_version 已增加而誤建新版本。若已換組長／離隊，不因重播而恢復舊權限。 |
| A12 | 新增 `meeting_ai/check_team_settings.py`、`docs/p13-team-settings-verification.md` | 提供臨時 DB＋fake parser 的可重現驗收。A 階段可用臨時 fixture module 測共同契約，但輸出必須標 fixture；B 完成後須載入真正兩個模組驗收。另跑 direct／PTC 合成 transport 及原有回歸。 |

### 必須固定的安全與恢復次序（實作要求）

1. **模組失敗隔離**：不改 P07 loader 的 atomic 行為。若 settings package 有 import／schema／manifest 錯誤，runtime 捕捉 RegistryError，整包設定擴充停用並回安全診斷，built-in history 與 Bot 保持可用。不是默默載入壞 package 的一部分。驗證上表 manifest 的範圍是新增的 settings entries，不把 base 的 history 誤認為未知設定工具。只有一個健康模組時可驗收它的契約，但設定功能不啟用；沒有 TOOL02 不發出可確認但無法套用的草稿。
2. **限制釋出私人內容的邊界**：`build_confirmed_settings_runtime()` 只接受 native controller 本次取得且後端重新查證的 ce。重新按同一個原 yes 按鈕時，先驗原訊息與目前資格，若該 pending 已 confirmed，就取原 ce 並跳過再次 act；不是由使用者輸入 ce。apply scope 永遠綁 ce 原始 event_key，新一次 click ID 只作恢復稽核，不能重分配操作 key。一般 DM runtime 永不允許 TOOL02；同一私人模型請求不得換 tracker 來套用。
3. **固定已確認投影**：讀 `immutable_payload.data` 的已知設定欄位，驗整個 immutable_payload digest 等於 ce.payload_digest、pending.version 等於 ce.pending_version。payload 不保存原始 DM、parser reasoning 或自由 notes；原文只在原本私人 archive／短期 evidence。`missing_fields`／`validation_issues` 是固定結構的控制資訊，不是模型任意文案。
4. **同 ce 重試次序**：先驗 active member、當前 leader、required_confirmer、原 preview／native ce 關聯，再以 ce 查既有 team_settings 版本；有既有版只讀回其實際 version／effective_at，不寫新版本。前組長即使只重播也拒絕，不能因 historical result 放寬角色。尚未套用才檢查期限、digest／version、來源、base_version。`confirmation_events.pending_action_id` 現有 UNIQUE，查不到或不唯一均拒絕。
5. **有效期**：首次 apply 必須 ce.confirmed_at < pending.expires_at 且 now < pending.expires_at；使用原草稿期限，不自動延長。超過後回「已確認但已過期、未生效，請重建」。已套用結果的只讀重播不因草稿到期而再執行 TOOL02；仍需目前角色／本人／必要來源權限。
6. **sealed window 衝突**：P13 預設只支援套用當下生效。若 existing daily_summary_windows 的封存邊界阻止 apply-now，回 `needs_clarification`、既有 pending resource 及 `sealed_until`／草稿到期時間，UI 明確說「已確認、尚未生效」。不默移 effective_at；若等不到解鎖就到期，需重建。成功或重播都從 team_settings 讀回 effective_at，不從 clock 假造。
7. **保留來源聯集**：採支援來源的方案，不洗掉來源。pending／preview 的 resource_sources 與 source_versions 必須包含 execution、provenance、明確選定舊草稿與沿用正式設定的全部來源。native apply 再做真正的完整 live check_source_set；deny／unknown 不寫。不能把來源限定為 `[]` 來模仿本次簡化 spike。
8. **candidate 持久化**：使用 `settings-candidate:<operation.key>`；request_digest 綁原事件 HMAC、選定草稿 ID/version、固定 base_version 及來源界線／版本。model ID／prompt version 放 result metadata，不放 request_digest。相同 key 不同 fingerprint 回 VERSION_CONFLICT，不重新解析或建草稿；兩 worker 首次 commit 的候選勝出，其他讀回同候選。
9. **candidate 私密與保存**：ledger 只保存必要設定候選，不放原文／推理。綁 private evidence purpose／owner／expires_at，候選到期不晚於原草稿期限。修改 `team_storage/conversations.py::cleanup_expired()` 只清理 tool_name=`settings_candidate_v1` 的 result_json，保留 opaque 操作記錄；到期重播固定要求新事件，不能再抽取。驗證失敗／缺欄位／版本衝突也固定結果，不能重試變成另一份內容。
10. **不補偏好**：完整欄位 gate 逐一驗證所有必填欄位，不能從 Discord locale／server region 猜 timezone。未選 contact_failed 卻有門檻，先澄清或拒絕，不保存多餘門檻。DST spring-forward／fall-back 都驗，原當地時間不得默改。
11. **不能讓模型自稱生效**：沿用 `ask_channel._ask()` 現有 terminal result 固定文案，不接受 TOOL01 之後的模型 final success 文案；私人 archive 保存後端「待補／待確認」狀態文字。只有可信 apply 結果的 UI 可說「已生效」，且附實際 version／effective_at。tool handler 原樣回 service 結果，不改寫狀態。
12. **preview 恢復**：既有 `voice_bot/src/outbox.js::startOutboxWorker()` 會處理同一已提交 preview，不能只靠 messageCreate 重送。驗收 Node 在 commit 後、deliverQueued 前 crash，重啟後仍只用原 artifact／delivery／nonce。

`pending_actions.state` 現有 CHECK 已包含 `superseded`，不必為此 migration。若實作確實需要 allowlist 以外的共用檔，先修訂計畫與 common PR 清單，再動該檔；不能把它夾進 tool 作者的 PR。

### Claude 複查後固定的細節

- **apply 結果與重試**：只有具有該 confirmation_event_id 的 team_settings row 才算完成。sealed-window／needs_clarification／transient error 不永久快取成該 operation 的最終結果；到期前重新驗資格與衝突。可保存安全 attempt 診斷，但不能讓首次未生效結果卡住所有後續重試。
- **重試按鈕**：確認後尚未套用時，由後端把原 Bot preview 的 components 改成「重試套用」，customId 為 `team-confirm:apply:<原preview artifact ID>`；A9/A10 擴充正式按鈕 parser。保留原 provider message ID，仍驗該原始預覽、本人的 DM 與 native ce。新 click ID 只稽核，operation key 綁原 ce event；不能把新回覆訊息的 ID 冒當原 preview。若元件更新失敗，原 yes 按鈕的 confirmed-settings 分支也只能重試原 ce，不再建立確認。
- **draft replay 查詢次序**：先查 `settings-draft:<operation.key>` 是否已完成，核對存檔的原訊息 HMAC／明確選定草稿 ID/version，匹配才回原 pending/delivery；不拿目前的新 base_version 重算原指紋。已有候選但未完成時也沿用候選凍結的 base_version；真正提交前才對照目前 DB，衝突就拒絕。換原文／選定目標仍須 VERSION_CONFLICT，不得因優先查 completed 就略過原輸入比對。
- **patch 省略與清除**：null 表示本次未提及；明確的空 events 清單表示關閉事件。從既有設定移除 contact_failed／no_response 時，一併清除其相依門檻，固定預覽明列「停用事件，移除原門檻」，等本人確認。max_followups=0／改成 event-only 時同理清理不再使用的間隔／schedule。若不是停用，而是單獨提供未選事件的門檻，仍澄清或拒絕，不能偷偷保留。首次設定沒有舊值可沿用時，省略仍是缺欄位。
- **apply 再驗**：`_apply_settings_in_transaction()` 寫入前須再跑 `validate_candidate()` 的完整規則，不僅依賴舊 `validate_settings()` 或 digest；禁止未選事件卻寫門檻等非規範資料。
- **apply 來源只由 Python 後端查**：scope.source_ids 從已驗證 pending 的 resource_sources／source_versions 及原設定 lineage 取得，不接收 Node／模型提供的來源清單作權限依據。Node 只帶原 artifact／訊息／本次 actor 等 controller 事實；後端查關聯並重新做完整 live grant。
- **ToolResult 最小化**：模型只需 pending ID/version／缺項或實際 settings version；delivery ID 走 A8 backend side channel，不必放進模型可見 data。所有負面測試同時驗 error_code、正式 row count；測 bind 前拒絕時先驗 bind 計數至少有一筆，避免錯誤 SQL filter 的假通過。

### Transaction／恢復規則

- 私人原始命令 capture 可先保存成短期 evidence；草稿及 preview 的正式建立必須在 A4 同一 transaction，不能寫完 pending 才另外寫 outbox。
- parser 的候選結果要先以 operation key＋原始事件 HMAC 固定在內部 ledger；API 結果重播不得重新抽出不同內容。網路呼叫在 SQLite transaction 外執行；同 operation 的競爭提交採同一候選，已固定後只讀回。
- `operation_requests` 已可保存上述內部 workflow、候選及結果，不需新增 table。
- private draft service 的 ToolResult 必須回 `resource_ids=(pending_id,)`；apply service 也回該 owner-only pending reference，不能回不存在的 team_settings resource ID。
- A10 是另一個由可信真人事件啟動的 workflow，不是清除同一私人模型請求的 tracker。它不帶原文／聊天記憶；只把明確確認的設定投影寫入設定版本。
- reply 草稿／沿用正式設定時，先只取 metadata，收集其 confirmation→pending 的完整來源，重新驗權後才讀設定內容。`answer_dm` 必須在建立 user_scope／PrivateAudience 前確定這些後端來源界線；不可在已固定的 context 裡直接 replace execution 擴權。原本只選一個 history channel 的限制仍保留，設定 lineage 不等於提供跨頻道 history 搜尋。

## 欄位與驗證範圍

現有 `team_settings` 已有全部 P13 spec 欄位：timezone、remind_before_minutes、followup_interval_minutes、max_followups、leader_report_mode、leader_report_events、leader_report_schedule、no_response_report_after_minutes、contact_failed_after_minutes、daily_summary_time、delivery_windows；另有 version／confirmation_event_id／effective_at。

- 首次設定缺欄位要問，不猜 timezone、提醒 offsets、追問次數／間隔、事件或門檻。
- 沒選 `contact_failed` 不新增；選了但沒門檻先澄清。沿用已生效設定時，預覽要明列沿用值，不把保留舊設定當成新啟用。
- `max_followups > 0` 需正數間隔；scheduled／both 需相應 schedule；no_response 需獨立門檻。
- 檢查跨午夜 windows、空 windows、無法安排摘要的衝突，先澄清，不靜默換時間。
- 儲存 IANA timezone＋使用者確認的當地時間；DST 情境不偷偷平移輸入。P13 不產生 UTC job，具體排程時刻仍由後續 P22 等工作驗收，不能宣稱提醒已上線。

## P13-B：tool 作者實際只做這些

前提：A 的 common baseline 已可取得，兩個 service、DTO 與空 package 已存在。

1. 從共同基線建立自己的 branch。
2. 新增自己的 `meeting_ai/team_tools/<tool_name>.py`，依上表 export `TOOL` 與 `handle()`。
3. 跑契約／service stub 驗收；兩個模組都可用後跑完整 check_team_settings。
4. Claude review 至問題修正，再送自己的 PR。先推一個模組時可做載入／契約驗收；正式設定功能要等兩個模組都可用，不能宣稱完整 P13。

**TOOL01 作者只 add／commit 這個檔：**

```powershell
git add -- meeting_ai/team_tools/draft_team_settings.py
git diff --cached --name-only
git diff --cached --check
git commit -m "feat: add draft_team_settings tool"
$p13Base = "替換成共同基線commit"
git log --oneline "$p13Base..HEAD"
git diff --name-only "$p13Base...HEAD"
git push -u origin <你的工具分支>
```

**TOOL02 作者只 add／commit 這個檔：**

```powershell
git add -- meeting_ai/team_tools/apply_team_settings.py
git diff --cached --name-only
git diff --cached --check
git commit -m "feat: add apply_team_settings tool"
$p13Base = "替換成共同基線commit"
git log --oneline "$p13Base..HEAD"
git diff --name-only "$p13Base...HEAD"
git push -u origin <你的工具分支>
```

同一人做兩個可同時 add 這兩個檔。不要 `git add .`／`git add -A`。`git push` 推的是 commit；暫存檔清單也不是唯一保證，必須同時查該 branch 相對共同基線的全部 commits／diff，不能夾帶先前無關 commit。

push 不等於部署。維護 Bot 的人仍須合併／取得作者模組到共同執行環境，且該環境已啟用 A 的基線；不能宣稱推到遠端就會讓目前電腦的 Bot 自動更新。B 不要求作者重送 A 的程式，也不要求作者交付 key／本機 DB。

**A 的 common PR allowlist（不要求 tool 作者推）：**

```text
docs/p13-team-settings-implementation-plan.md
docs/p13-team-settings-verification.md
docs/p13-settings-foundation-report.md
meeting_ai/team_tools/__init__.py
meeting_ai/settings_contract.py
meeting_ai/settings_parser.py
meeting_ai/settings_runtime.py
meeting_ai/apply_settings.py
meeting_ai/check_team_settings.py
meeting_ai/ask_dm.py
team_storage/team_settings.py
team_storage/common.py
team_storage/store.py
team_storage/tasks.py
team_storage/workflow_delivery.py
team_storage/confirmation.py
team_storage/conversations.py
team_storage/private_chat.py
voice_bot/src/dm_chat.js
voice_bot/src/confirmation.js
voice_bot/src/ingest.js
```

一般 `tests/`、`*.test.js`、本機測試改動依既有偏好不 push；`.runtime/`、`.env`、key.txt、private-digest key、DB／backups、其他同學的修改也不 push。可重現的操作範例 `check_team_settings.py` 依既有交付方式放 common PR。

## 驗收清單（兩個模組都存在後）

| 情境 | 必須看到的結果 |
|---|---|
| 組長 DM 提供部分設定／沒 timezone | needs_clarification；team_settings 仍 0 筆 |
| 完整資料但尚未按本人確認 | awaiting_confirmation；team_settings 仍 0 筆 |
| 有兩份草稿，說「好」／補資料但沒選定 | 不任選、不確認、不合併；提示 reply 指定預覽 |
| reply 指定預覽補資料 | 新 pending；舊 pending superseded；舊按鈕不能確認 |
| 本人確認完整指定版本 | TOOL02 經共用 executor；team_settings 新增恰一版，回實際 version／effective_at |
| 同一次 DM／ce／provider call 改 ID 重播、commit 後 timeout、重啟重試 | 同 pending／delivery／設定版本，不重建 |
| 非組長、前組長、離隊者、假 ce、錯 draft ID／version／來源撤權 | 無新設定版本 |
| contact_failed 未選／選了缺門檻、時間衝突／跨午夜／DST | 不擅加事件或猜值；衝突先澄清；原時間不被默改 |
| 只放一個 tool 模組 | 可載入／驗契約；完整設定功能未啟用，不建立可確認的半套草稿 |
| direct／PTC | 同一套 plan／service／結果／去重；PTC 缺能力仍停止，不降級 |

已實作的操作指令（A 階段先用臨時 tool fixtures）：

```powershell
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_team_settings --fixtures
$LASTEXITCODE
```

需有14項 true、exit0，且原有 Python／Node 回歸通過。去掉 `--fixtures` 會驗真正兩個模組；A 階段應回 `TOOLS_NOT_INSTALLED`、exit2。B 完成後才要求無 flag 的完整 true。真實 Discord 驗收須部署共同基線＋兩個工具、重啟 Bot，確認畫面顯示「已生效」與 DB 同版；此步會使用正式 API，須與離線 smoke 分開記錄。

另外必驗：TOOL01 額外參數、TOOL02 假 confirmation_event_id／錯版本在 bind_operation 前拒絕；DM runtime 看不到 TOOL02；假 DM apply scope 或不同原事件 ce 拒絕；各必填欄位逐一刪除；未選事件卻有門檻；來源撤權／未知；同事件換原文；雙 worker／重啟讀回同候選；候選到期清理；取消／supersede；確認後過期／換組長；先確認後 crash 再按同一 yes；已套用後又新增別版再重按原 yes；sealed window 衝突；延遲 fake parser 的 direct／PTC timeout；commit 後 Node 尚未 deliver 就 crash；TOOL01 呼叫時同 response 夾帶「已生效」的模型文案也不得顯示為成功。

## 如果之後真的需要新增 DB 欄位

**P13 本身不需要 migration；以下是未來擴充 SOP，不在此次 tool 作者的 push 清單。**

1. 先定義欄位英文名稱、型別、nullable／舊資料策略、確認與套用規則。不能用默認值替組長決定新偏好。
2. 新增下一號 SQL，例如 `team_storage/003_team_settings_extension.sql`；不能修改已套用的 `schema.sql` 或 `002_*.sql`，它們有 checksum。
3. 修改 `team_storage/migrations.py`：`VERSION=3`、增加新檔 Path、`migrate()` 的 `scripts` map 加入 `3: 新檔內容`，讓既有 checksums／backup／順序執行接管。保留 v2 與 legacy SQL 組合 checksum 的規則。
4. 優先用 additive `ALTER TABLE ... ADD COLUMN ...`；舊設定可保留 NULL，後續必填時重新詢問與確認，不回填猜測值。若牽涉 CHECK／FK／trigger 改動，另設計 table rebuild，不能硬改原 migration。
5. 同步 `SettingsPatch`／`validate_candidate()`、`TeamStore.validate_settings()`、`_apply_settings_in_transaction()` 的 INSERT 欄位，以及固定預覽／驗證說明。只加 column 不接讀寫不算完成。
6. 在臨時舊版 DB 驗證 v2→v3、重跑無變化、完整性／foreign_key_check、舊資料保留、新欄位確認後才寫入及備份可還原。
7. DB 維護者另外發 migration PR，push 新 SQL＋migrations.py＋必要讀寫相容程式與文件；工具作者等取得新 baseline 後仍只推自己的模組。
8. 正式部署先停 Node Bot 與 Python logger，使用 SQLite backup API 備份（包含 WAL 一致性）；執行 `python -m team_storage.upgrade --db <DB路徑>`，核對 integrity=ok／foreign_key_violations=0，再重新啟動。不要在仍載入舊 checksum 的 logger 運行時自動升級。

新 SQL 的形式例如下列 nullable 欄位（僅示意，P13 不新增此欄）：

```sql
ALTER TABLE team_settings ADD COLUMN new_setting_minutes INTEGER
  CHECK(new_setting_minutes IS NULL OR new_setting_minutes > 0);
```

## 本次可行性驗證

Claude Code Opus（實際 `claude-opus-5-5`、high）已實際執行兩輪隔離 smoke：第一輪22項，補強後第二輪40項全部 true／exit0，第二輪結論 AGREE。六項交接文字補充已整理到上節，Claude 註明不需因此新增 spike。

本機可重跑（不推送此測試檔）：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .runtime/p13-feasibility/run.ps1
```

僅本次 PowerShell 程序執行該腳本，不改全域 ExecutionPolicy。暫存 DB／fixture tools 會清除，沒有正式 API、Discord 或 DB 操作。

40項驗證涵蓋 registry 獨立模組、空參數 plan、額外參數在 bind 前拒絕、事件換原文、私人 draft service、P12 confirmation、不同事件不可套用、apply 去重、各核心必填欄位、未選 contact_failed 不新增、spring／fall DST helper、來源標籤與撤權、前組長拒絕。

**早期 spike 的證據界線**：該40項驗證使用擬議 service 的最小實驗程式，並非正式 P13-A。後續共用程式的實際驗收使用 `meeting_ai.check_team_settings --fixtures`、本機 Python／Node 測試及 Claude code review；結果另見驗證文件與報告。自然語言品質、真實 OpenAI／Discord E2E、完整 P13 正式 tools 與後續排程仍不屬於已完成的隔離驗收。

P13-A 以獨立 PR 交付，不建立分工 issue 或提交正式兩個 tool。一般測試與 `.runtime` 材料依使用者要求留本機。

P13-A實作補充：`private_chat.prepare_dm_reply()` 新增受限的 `reply_source_ids` 與 `session_source_ids`，均不得超出後端 scope；實際 snapshot 來源永遠聯集進 resource，不能移除。session／讀取私人記憶仍依使用者明確選定的來源，設定 service 的完整 capability bounds 不改變一般 DM session，也不把繼承 lineage 宣稱成 explicit history selection。一般問候不因此發出來源 ACL 請求；實際執行設定 tool 前仍由既有 executor 驗全部來源。明確選單一 history 頻道時若設定 lineage 需要額外來源，該次只保留原 history 功能，設定請另用 DM／指定草稿 reply，不自行擴成跨頻道檢索。新增 `SETTINGS_DRAFT_STALE` 錯誤，回覆非設定預覽仍維持一般 DM，失效設定預覽則明確提示重選。
