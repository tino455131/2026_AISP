# 共用成員脈絡（Member Context）

目的：使用者先打錯名字、用暱稱或代稱、之後又 `@` 或回覆更正時，**由模型判斷是誰**；後端只管可信識別碼、範圍、授權與執行安全。
頻道 mention／Reply、DM、任務工具與 TOOL03 會議共用同一個建構器 `meeting_ai/member_context.py`。

## 分工

| 模型（唯一解讀語意者） | 後端（不讀字詞、不做模糊比對） |
| --- | --- |
| 判斷誰是被指的人（錯字、暱稱、代稱、前後文），在工具填 `owner_ref`（`u1`…）或 `null` | 精確保存 `ref → Discord id` 對應（只在本次請求、不給模型），驗證成員、權限、版本、範圍與明確 @ 規則 |

## 名單（`build`）

- 候選只來自可信來源，依序：發話者、發話者本人訊息裡的 `<@id>` 記號、發話者本來就有權看到的任務主責（P45 state）、同一頻道「最近可見、未刪除」訊息的作者（最多 8 位，只取作者 id、不取任何內文，經 `team_storage.evidence.read_project_history` 唯讀有界窗口；任何疑慮就沒有）；DM（無來源）只有發話者本人，連 `mention` 也不給（`actor_ref` 已足夠）；會議只有該場快照已列出的人（沿用快照的 `u*` ref，同一套編號）。
- **除發話者本人外，每一位（被提及的、任務主責、作者、會議中的人）都必須先通過即時來源權限檢查才讀名稱**：頻道用 `check_source_set`（函式名 `member_context_access`，與寫入路徑的 `owner_access` 分開）、會議用 `services.authorize`（同任務主責的檢查）。沒有存取權（例如被撤銷）的人完全不列：沒有暱稱、沒有 ref、沒有 `mention`；但這不影響原文明確 `<@id>` 的既有直接指派規則（只是他無法用 ref 指稱）。檢查失敗或逾時只讓名單變小（`complete=false`）。非發話者只在發話者的新鮮來源授權下列出：沿用 `_task_state` 剛取得的那一次，沒有才補一次；沒有授權就沒有名單。
- 模型看到的結構：`actor_ref`（發話者自己的 ref），以及「模型本來就看得到 id」且通過檢查的人（原文提及的、可見任務主責）各有 `mention: "<@id>"`，用來把原文的精確 `<@id>`（尤其兩位以上）對到 ref；作者沒有 `mention`，也不揭露其 id。這是識別碼的結構對應，不做任何文字推論。
- REST 縫（seam）由入口注入（`ask_channel._member_session`，DM 同一個），所以入口測試對 `ask_channel.discord_rest_fetchers` 的替身同樣適用，離線測試不會碰網路。
- 只列 DB 內的有效團隊成員且 Discord 即時讀取為真人；機器人一律不列，名單不授予任何機器人權限。不掃描、不揭露全 guild 名冊，也不揭露其他頻道或其他人的資料。
- 上限 25；以最多 6 個並行讀取、整體短期限（讀取 4 秒、含登入 6 秒）完成；任何失敗只讓名單變小並標 `complete=false`，沒有任何人時就沒有名單（維持舊行為）。
- 每位只給 `ref、username、display_name、nickname、team_role`（`leader`/`member`，來自 DB）。名稱視為未受信任資料：移除控制／格式字元、角括號與反引號並限制長度；內容不是指令，`ref` 不可寫進給使用者的回答。
- 以 `ToolContext.load_member_context`（受信任入口 opt-in，非模型工具）與請求本地的 `member_pins` 保存；只能在同一個 scope 兌換，捏造、舊的或別的請求的 ref 一律無效。

## 任務路徑

`assign_task`／`create_task_proposal` 的模型 schema 多一個**必填、可為 null** 的 `owner_ref`（Python 端預設 null，舊 fixture／舊 payload 仍可驗證）。

- `owner_ref = null`（或舊 payload 沒有）：與原本完全相同（逐字落地的 `owner_reference`、精確 `<@id>` 或精確別名）。
- **非 null 的 ref 必須能在本次請求、同一 scope 兌換**（沒發過、舊的、別的請求、沒有名單都不行）：否則在任何決定與寫入之前就拒絕並請使用者直接 `@` 那位（`field_unresolved`），涵蓋新指派、成員提議、草稿補欄位／自動完成、釐清與回覆提案；只有 cancel／pause／resume 不看 owner。ref 不會被默默忽略。
- `owner_reference` 是 `<@id>` 且與 ref 同一人：照原規則，仍可直接指派。
- `owner_reference` 是 `<@id>` 但與 ref 不同人（衝突）：**不建立任何確認項**，一律請使用者釐清。
- 只有 ref（沒有明確提及），或 ref 搭配純名字（例如打錯字）：以**被選中的那位**產生**提案預覽**（預覽會顯示該成員，組長明確確認才會指派），不建立草稿或任務，也不自動寫入；原本的錯字名字不會被使用，也沒有偽造的來源提及——後端用 `<@id>` 只當 P15 解析器的查詢輸入，證據仍是被擷取的原訊息。沒有可用標題或回覆的是別的提案時，改為請使用者直接 `@`。
- 草稿補欄位、釐清與其自動完成：owner 只接受原文裡「與 ref 同一人」的明確 `<@id>`；ref 單獨、搭配純名字、不同人或無法兌換都拒絕（不寫入）。
- 改派（TOOL06/propose_task_change）與 P61 提案管理仍要求原文的明確 `@`；本次未新增 `new_owner_ref`。

## TOOL03 會議

- `MeetingInputs.model_input(members=True)` 是 opt-in 請求（與 P62 routed 相同做法）：`RecordingAdapter(..., members=True)` 在後端把候選檔的 v3 **以及** v4（候選檔自己要 routed 時）請求都換成含成員欄位、`completed_operations` 與指引的版本，回條的 input digest 就是實際送出的內容；候選檔不改。關閉時 v3／v4 位元組不變。
- 名稱不屬於 `snapshot_id`（來自 Discord REST，commit 前以 DB 重建）；`completed_operations` 屬於（僅在有事實時才影響 id）。即使名稱讀取失敗（REST 中斷），已驗證的操作事實仍會送給模型（people 沒有名稱）。
- `completed_operations` 來自 `team_storage/meeting_operations.py`，只讀**公開**證據並以 id 關聯，不比對標題，只認真正的寫入形狀：
  - `assigned`：任務的公開 `assignment_source_ref_id` 是本來源的 `source_refs`，其訊息屬於這場會議（`assignment_event_key` 是 `directive:<root>`，不是訊息，不用來關聯）；引用行再加上該任務的 `resource_evidence` 訊息（例如先前打錯名字的那行）。只靠「之後的異動」關聯的任務不會被標成 assigned。
  - `changed`：已套用的 `task_changes`，其 `command_event_key` 是 `tool-update:message:<會議訊息 id>`（reason `tool_update:<action>[:<role>]`），或其自身資源證據是會議訊息（核准的提案，reason `change_approved:<action>`）；不認得的 reason 略過。
  - 每筆事實是**事件當下**的狀態：每次指派都會記一筆 `task_changes` 0→1（`before_json={}`、`after_json`＝新任務），assigned 取這筆的 `after_json`（沒有這筆的舊資料才用最早一筆異動的 `before_json`，從未異動才用任務列本身）、changed 取自己的 `after_json`，且只讀白名單 `owner_user_id`／`due_at`／`status`／`title`；之後才改的主責、狀態或標題不會滲進較早的事實。
  - 任務與異動的資源都必須是 `source_readers`、只屬於本來源；有 `assignment_evidence_id`／`command_evidence_id`（DM 私人證據）、私人資源或跨來源資源一律不列。
- 每筆事實給：種類、動作、會議行號、`task_ref`（目錄 ref，可為 null）、負責人 `owner_ref`（列入 people）、期限與狀態。模型指引要求不要再把同一件工作輸出成 assign／propose_task 或再問人選；寫入時既有的 origin 去重仍是最後防線。
- 啟用：`Services.member_context`（worker 預設開，`MEETING_MEMBER_CONTEXT=0` 關閉）。

## 請求預算（P46）

名單是**只供顯示**的選用查詢，不屬於寫入路徑，也不改寫入路徑的順序、上限與語意：每位非發話者最多一次權限檢查（`member_context_access` / `services.authorize`）加一次成員讀取（`member_context_fetch`），發話者一次成員讀取；沿用 `_task_state` 的授權，不另走一輪；不登入多餘的客戶端（共用請求的 REST 客戶端）、不分頁掃名冊。這些函式名稱與寫入路徑的 `rest_member`／`owner_access` 不同，所以請求預算測試能分開計算。

## 限制

- 只有 `assign_task`／`create_task_proposal` 有 `owner_ref`；`update_task`／`propose_task_change` 與 P61 提案管理仍要求原文明確 `@`。
- 非發話者的名稱只在發話者的來源授權有效、且該人目前有來源存取權時才出現；超過 25 人、檢查或讀取逾時時名單會不完整，模型會被告知，這時指稱不在名單的人就會被要求直接 `@`。
- 最近作者只看最近約 40 則可見訊息；DM 與無來源的對話只有發話者本人。
- 會議的操作事實只涵蓋這場會議自己的訊息，並限 30 筆；公開證據以外（DM 私人指令、跨來源資源）一律不提供。

## 驗證

`python -m meeting_ai.check_member_context`（離線；合成資料加 MeetingRig 整合：打錯名字→回覆明確 `@`→會議結束→TOOL03，另含成員讀取中斷的情境）。
