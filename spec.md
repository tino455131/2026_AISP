版本：v1.4｜2026-12-10｜狀態：部分實作；各功能是否啟用以本頁能力說明與實際工具登錄為準

# Team AI Assistant 功能與系統 spec

本版將已確認的歷史保存、私人證據、`contact_failed` 與 until-ACK 決策同步回規格。規範描述預期功能，不代表全部已上線；部署細節見 [歷史／記憶政策](docs/history-memory-policy.md)。初始化／詢問的三項規則已於 2026-12-09 確認，列於第 5 節；確認規則不表示對應功能全部已上線。

**P50 設計規則（自然語言解讀與確定性檢查分工）**

- LLM 負責所有自然語言解讀，包括意圖、欄位、追問、設定說明與回覆、時間及任務判斷。
- 後端負責 schema、身分與資源解析（Discord mention ID、精確別名、任務標題／序號）、來源出處、授權、版本、新鮮度、冪等、私人分享與設定的人類同意，以及實際工具執行與回執。
- 應用決策路徑不使用片語 regex、字詞表、句型模板、引號／標點／歧義檢查，也不對 LLM 回答做 regex。live Bot 與下游執行不設依語言而異的後端閘門。
- 已授權且欄位合法的組長直接指派會立即執行，並回傳實際標題、主責與期限，組長可取消。資訊不全時不猜測，改為追問。
- 模型選定的後續操作若只有一個可用目標且參照已驗證，附加文字不影響綁定。標題只做字面比對，同名、衝突、未知標題與過期仍會拒絕。
- 明確可信的按鈕／Discord interaction，以及有效 reply 上的精確 ✅ 控制維持不變。
- 誰能呼叫 Bot（DM、mention／reply，team-setup 維持）、private／ACL 行為與人類進度／設定確認維持不變。
- 離線 `simple` 摘要器只輸出結構統計與原文摘錄，不產生決定或待辦。
- P52 既有任務參照：P45 狀態區塊最多列出 25 筆本人目前有權看的任務（組長＝團隊、成員＝自己），含後端核對過的負責人與團隊當地時間期限；超過上限、掃描被截斷或範圍查詢失敗時標示 `complete: false`，不提供隱藏任務數量。使用者重提的是已列出的任務（換說法、換語言皆同），由模型呼叫唯讀的 `reference_existing_task`（一個 ref；僅公開頻道且有任務工具時提供），後端與 `update_task` 共用同一目標驗證（即時授權、範圍、版本）後回報事實，不新增、不修改、不另呼叫模型；拿不準或名單不完整時由模型追問或先列出。後端原有的重複防護不變：只比對已存標題的結構化正規化識別（去空白、小寫），不做語意比對；相同識別預設擋下，明確要另一個同名任務時由模型設 `new_task`。回歸檢查：`meeting_ai.check_task_reference`。
- P55 標記完成：既有 TOOL06 `update_task` 新增 `action=complete`，現任組長可完成任何已授權任務，現任啟用的任務主責只能完成自己的任務；使用者在頻道明確直接宣告既有工作已完成（例如「@bot 目前影片已完成」）時由模型呼叫，提問、否定、引用、假設或指稱不明則追問，後端不讀字句，只驗證 ref、身分、版本、即時授權、來源與本人封存指令。僅 `in_progress`／`blocked`（含逾期）可完成，不擴張來源、不恢復暫停、不產生進度或代主責回覆；改派、改期限、取消、重開仍只有組長，P53 提案與會議流程仍只有四個動作，私訊 TOOL07 不變。回條固定為 `已將任務「…」標記為完成`，附負責人、狀態、結案者（組長／負責人）與當地時間。回歸檢查：`meeting_ai.check_task_complete`。
- P54 重複比對只含未結案任務（`in_progress`／`blocked`）：建立新任務時，後端的重複防護（草稿建立與最終寫入時各自於交易內重驗）只比對 `in_progress`／`blocked`（不論是否逾期；單一狀態政策在 `team_storage/task_status.py`，`task_ops.OPEN／CLOSED` 沿用）；`completed`／`cancelled` 不算重複，所以每週重複的工作可再建立。已結案任務仍可列出、指稱與明確重新開啟，同一事件重送仍回放原結果、不重複建立。模型說明（`reference_existing_task`、任務工具指引與會議整理 `DATA_NOTE`）依用途區分：指稱既有任務含已結案；判斷新工作是否重複只看未結案；名單不完整不否決明確的新工作。回歸檢查：`meeting_ai.check_task_duplicates`。

**目前實作基準（main `b3004a7` 的資料層，加上本次管理者入口；其餘能力逐項標示）**

| 範圍 | 現況 |
|---|---|
| 對話入口 | 頻道 @／reply、`/ask`、`/help` 已接通；一般 DM 接收未接通，private 回答送 DM 不代表能接收 DM 對話。管理者初始化新增 `/team-setup leader:@成員`，是可信控制入口，不是模型工具。正式組長查詢使用後端綁定當前 guild 的 teams 資料，不從聊天推定；保存前重讀設定、更換後使舊身分回答失效。 |
| 模型工具 | 正式啟用工具仍僅 `get_current_channel_history`；P07/P08模組loader、可信executor／plan、通用路由與動態能力已接入。P09正式PTC adapter可由設定啟用，啟動驗SDK／模型，不支援停止且不自動降級；function共用原驗權／證據／去重，JavaScript由OpenAI hosted runtime執行。gpt-6-luna合成API已實測，正式Discord端到端另驗。TOOL01–09尚未接入；開發合成工具不在正式清單。 |
| 資料與交付 | schema v2、歷史保存／soft delete、隔離的短期問答記憶及 QA outbox 已接通。P06新增原始訊息receipt、可信SourceRef擷取與完整來源snapshot；回答保存／新建任務／草稿合併全部實際讀過的來源，既有任務異動的來源擴增仍待P18；私人必要摘錄獨立於專案模型內容。 |
| 設定／任務／進度 | 已有部分低階 TeamStore API；管理者指定組長入口、正式人類成員初次／重新連線及加入／離開同步已接通，離開者保留歷史並暫停相關未送交付；自然語言 handlers 與真人確認入口尚未接通。 |
| 自動工作 | 新正式任務的截止前提醒＋進度詢問（每個 offset 一則 DM）已由 Scheduler 與既有 outbox worker 接通；尚無未回覆追問、彙報、每日摘要流程；既有 outbox worker 不等同完整排程系統。 |
| 會議／轉達／跨來源 | 有文字會議及摘要程式，但目前 slash registry 未啟用會議入口（舊 `/meeting` 與 JSON 路徑不重啟）；正式任務協調、一般轉達及跨來源查詢尚未接通。P27（已實作，自動檢查見 `meeting_ai.check_text_meeting`、`meeting_ai.check_meeting_safety`，正式 Discord 端到端另驗）：頻道、公開討論串或私有討論串中 @Bot 或直接回覆 Bot 的訊息（使用方式的問答也須如此，不限定固定用語），由模型自行選擇原生工具 `start_text_meeting`／`end_text_meeting`（參數 `{}`，先於其他工具且唯一，不是 TOOL01–09、不在 registry）；後端不解讀任何文字，只驗證型別化動作、現任組長（`teams.leader_user_id`）、guild、同一來源（頻道、公開與私有討論串各自獨立，只以自身為來源，絕不與父頻道合併；私有討論串須有正確來源種類與父頻道 ID；私訊、私訊交付備援與 slash 不提供）、actor＋bot 對該來源的即時授權（含各自的成員資格）、事件身分（訊息 snowflake 即邊界與固定時間）、時序現況與每事件單一冪等紀錄，並以既有 `meetings`（每 team／來源最多一場 `active`）與 `operation_requests` 持久保存，重啟、重送、同事件換動作與較舊的結束訊息都不會重複或誤關新會議；結果由後端文字回覆（P51 團隊本地時間），不呼叫第二次模型。只記錄起訖：不寫摘要、任務或排程，也不複製訊息本文；後續整理（P28／TOOL03）用 `team_storage.meetings.meeting_inputs` 讀取同來源 `start < id < end`、真人、未刪除、非空的文字（需先取得該來源的即時授權），不宣稱已記錄的訊息數。 |

**Index**

- [1. 目的](#1-目的)
  - [1.1 適用範圍](#11-適用範圍)
- [2. 系統 spec](#2-系統-spec)
  - [2.1 系統命名規則](#21-系統命名規則)
  - [2.2 角色與權責](#22-角色與權責)
  - [2.3 事件與啟動條件](#23-事件與啟動條件)
  - [2.4 任務狀態與異動權限](#24-任務狀態與異動權限)
    - [2.4.1 任務狀態與追蹤欄位](#241-任務狀態與追蹤欄位)
    - [2.4.2 任務異動權限](#242-任務異動權限)
  - [2.5 權限、來源與訊息交付](#25-權限來源與訊息交付)
    - [2.5.1 權限政策類別命名](#251-權限政策類別命名)
    - [2.5.2 存取與來源標籤](#252-存取與來源標籤)
    - [2.5.3 交付政策](#253-交付政策)
    - [2.5.4 錯誤類別命名](#254-錯誤類別命名)
  - [2.6 概念資料模型](#26-概念資料模型)
    - [2.6.1 既有狀態與類型識別值](#261-既有狀態與類型識別值)
- [3. 功能 spec](#3-功能-spec)
  - [3.1 已確認的功能需求](#31-已確認的功能需求)
  - [3.2 初始化與設定](#32-初始化與設定)
  - [3.3 會議與任務建立](#33-會議與任務建立)
  - [3.4 提醒、追問與](#34-提醒追問與-teamleader-彙報) `TeamLeader` [彙報](#34-提醒追問與-teamleader-彙報)
    - [3.4.1 任務進度回報](#341-任務進度回報)
    - [3.4.2 排程提醒](#342-排程提醒)
    - [3.4.3 未回覆追問](#343-未回覆追問)
    - [3.4.4 組長彙報](#344-組長彙報)
  - [3.5 每日摘要](#35-每日摘要)
  - [3.6 一般代為轉達](#36-一般代為轉達)
  - [3.7 工具定義與呼叫](#37-工具定義與呼叫)
    - [3.7.1 工具定義（Function Tools）](#371-工具定義function-tools)
      - [TOOL10 列出任務](#tool10-列出任務)
      - [TOOL11 搜尋專案歷史](#tool11-搜尋專案歷史)
    - [3.7.2 工具呼叫方式](#372-工具呼叫方式)
    - [3.7.3 確認、重試與訊息送達](#373-確認重試與訊息送達)
    - [3.7.4 後續 workflow 入口契約](#374-後續-workflow-入口契約尚待實作)
- [4. 驗收](#4-驗收)
- [5. 初始化決策與部署待決事項](#5-初始化決策與部署待決事項)

## 1. 目的

Team AI Assistant（以下簡稱 Assistant）支援 Discord 上的團隊合作。組長（`TeamLeader`）確認工作內容與分工，組員（`TeamMember`）參與討論與執行。Assistant 協助組長把文字會議的決議整理成可追蹤的任務。

每筆任務有一位主責（`TaskOwner`），負責回報該任務的進度。Assistant 依組長的設定提醒主責、詢問進度，並將有依據的進度及風險彙報給組長。

### 1.1 適用範圍

- **團隊與頻道。** 第一版使用一個 Discord 伺服器，支援一個團隊和一位組長。團隊可以在多個文字頻道（channel）協作，各頻道的資訊仍受各自的存取權限限制。
- **文字輸入。** Assistant 只查閱有權取得的文字。文字討論串（thread）是獨立的來源，適用相同的查詢與摘要規則。讀取私人討論串時，另須檢查成員資格。
- **第一版的功能邊界。** 語音轉錄、附件內容解析和跨伺服器協作留待後續規劃。

## 2. 系統 spec

### 2.1 系統命名規則

下表所列的類別、資料型別、政策、欄位、角色識別值、事件、狀態、錯誤代碼與 Discord 原生權限，統一使用英文名稱或英文程式值。

| 命名對象 | 格式 | 範例 |
|---|---|---|
| 類別／資料型別／政策類別 | `PascalCase` | `Task`、`TaskOwner`、`SourceAccessPolicy` |
| 欄位／角色識別值／事件／狀態 | `snake_case` | `owner_user_id`、`team_leader`、`meeting_ended`、`awaiting_confirmation` |
| 錯誤代碼／Discord 原生權限 | `UPPER_SNAKE_CASE` | `ACCESS_DENIED_USER`、`VIEW_CHANNEL` |

- **規格說明與訊息。** 系統／功能 spec 的說明、使用者發言及顯示給使用者的訊息使用繁體中文。
- **已定義的欄位與固定值。** 欄位名稱沿用規格中的英文寫法，例如 `owner_user_id`。狀態欄位可接受的固定值也沿用已定義的英文值，例如 `in_progress`（進行中）。
- **產品名稱與程式名稱。** 正文以 Assistant 指稱 AI 助理。事件識別值與錯誤代碼沿用已定義的拼法。

### 2.2 角色與權責

| 英文名稱 | 中文名稱 | 識別值 | 操作權限 |
|---|---|---|---|
| `Administrator` | 管理者 | `administrator` | 透過 Assistant 的設定介面驗證身分，指定伺服器對應的團隊與組長。 |
| `TeamLeader` | 組長 | `team_leader` | 確認設定／開始與結束會議／正式指派與修改任務／取消與重開任務／確認代為轉達的內容與對象。 |
| `TeamMember` | 組員 | `team_member` | 依來源權限參與對話／查詢／提出建議。組員身分本身不授予正式指派或異動權限。 |
| `TaskOwner` | 主要負責人／主責 | `task_owner` | 回報自己負責的任務進度／阻礙／完成情形，並確認可分享的回報版本。 |
| `Collaborator` | 協作者 | `collaborator` | 協助完成所列的任務，正式進度由該任務的主責回報。 |
| `AIAssistant` | AI 助理（Assistant） | `ai_assistant` | 整理資訊／擷取任務／追問／提出建議／依排程提醒與彙報。只能使用已授予的存取權限。 |
| `Scheduler` | 排程系統 | `scheduler` | 依已確認的設定建立／延後／取消排程工作。工作到點時，驗證後只可啟動該工作指定的提醒／追問／組長彙報／每日摘要。 |

- **單筆任務的分工。** `TaskOwner` 與 `Collaborator` 只適用於該筆任務，分別記在主要負責人的使用者識別值（`owner_user_id`）與協作者清單（`collaborators`）。組長也可以擔任某筆任務的主責。
- **Assistant 的權限。** Assistant 使用已授予的權限執行工作。不得自行提高資訊存取權或修改 Discord 權限。
- **排程系統的權限。** 排程系統只按工作授權。到點時須重新檢查任務、設定版本、來源權限與可發訊息時段。組長的任務指派及確認權限由組長本人行使。
- **操作權限與讀取權限。** 組長可以執行上表的操作，但讀取來源仍須檢查目前有效的 Discord 頻道權限。判斷需同時考慮 Discord 角色與頻道的個別權限設定。 [Discord Permissions](https://docs.discord.com/developers/topics/permissions)

### 2.3 事件與啟動條件

| `trigger_kind` | 觸發條件 | 系統處理 |
|---|---|---|
| `member_message` | 收到一般成員訊息 | 可記錄每日活動進度（watermark），或納入已啟動的會議。 |
| `bot_mentioned`／`command_invoked` | 成員標註 @Assistant／送出明確指令 | 依已驗證的操作者身分啟動查詢／指令。 |
| `direct_message_received` | 收到使用者直接傳給 Assistant 的私訊 | 依既定設定辨識伺服器／團隊，處理該人的查詢／任務回報。 |
| `meeting_started`／`meeting_ended` | 組長明確開始／結束會議 | 記錄會議範圍。收到結束事件後啟動整理。 |
| `scheduled_job_due` | 已安排的工作到點 | 排程系統依工作類型啟動提醒／追問／組長彙報／每日摘要。 |
| `confirmation_received` | 收到真人確認 | 只執行已確認的草稿內容。模型不得改寫後直接執行。 |
| `bot_message` | Assistant 發出訊息 | 不啟動下一輪回答或每日活動計算，避免重複觸發摘要與提醒。 |

- 已接受的 @Assistant、回覆 Assistant 或私訊，在處理完成前於該頻道／討論串／私訊顯示「輸入中」：每個頻道引用計數，立即送出一次並每 8 秒補送（同時最多一個請求），單次處理最長 90 秒；送出失敗或卡住不影響回答，關閉時清除計時器。一般訊息與其他 bot 不顯示。
- 表中的名稱是本專案的內部事件識別值。Discord SDK 的原生事件名稱仍在接收 Discord 訊息時使用。
- 一般成員訊息可先記錄活動或供後續整理，無須每則都呼叫模型。

### 2.4 任務狀態與異動權限

#### 2.4.1 任務狀態與追蹤欄位

| 類別 | 狀態值／欄位 | 意義 | 變更來源／判定條件 |
|---|---|---|---|
| 任務狀態（`status`） | `in_progress` | 進行中 | 任務成立（指派）時的預設狀態；重開已完成／已取消任務也回到此狀態。這不代表主責已開始或已回報，也不產生進度紀錄；進度以主責明確回報並確認分享的紀錄為準。已淘汰的 `not_started` 不再接受；舊資料由 migration 003 轉為 `in_progress`，歷史進度紀錄保留不改。 |
| 任務狀態（`status`） | `blocked` | 有工作阻礙 | 主責明確回報受到阻礙。 |
| 任務狀態（`status`） | `completed` | 已完成 | 主責明確回報完成，或現任組長／該任務現任啟用主責在頻道明確宣告或明確要求標記該既有任務完成（TOOL06 `complete`，P55）。 |
| 任務狀態（`status`） | `cancelled` | 已取消 | 組長明確取消任務。 |
| 追蹤標記 | `overdue` | 已超過正式期限（`due_at`） | 任務尚未完成／取消，且目前時間已超過期限。曾否逾期完成依完成紀錄判定。 |
| 追蹤標記 | `awaiting_progress_reply` | 等待進度回覆 | 進度詢問已送達，尚未收到可關聯的回覆。 |
| 通知啟用狀態 | `activation_state` | 任務通知是否可啟動 | 來源權限有問題時，暫停相關通知並記錄在此欄位。 |

- **任務狀態。** `status` 表示工作進行到哪個階段，每筆任務同一時間只有一個值。
- **追蹤標記。** 逾期和等待回覆各自判定，一筆進行中的任務可以同時有兩個標記。
- **通知啟用狀態。** `activation_state` 表示相關通知能否啟動。來源權限造成的通知暫停由此欄位表示，工作本身受阻時才將 `status` 記為 `blocked`。

#### 2.4.2 任務異動權限

| 角色 | 可執行的異動／限制 |
|---|---|
| 主責（`TaskOwner`） | 可明確將尚未完成／取消的任務更正為 `in_progress`／`blocked`，並保留更正依據。可提出修改建議，正式指派／改期限／取消由組長處理。 |
| 協作者（`Collaborator`） | 可以協助執行任務，正式進度由主責更新。 |
| 組長（`TeamLeader`） | 可修改分配／期限、取消任務，或重開已完成／取消的任務。重開一律回到 `in_progress`，並須明示新的期限。 |

- **異動紀錄。** 每次異動保存操作者、證據、前後值與版本。

### 2.5 權限、來源與訊息交付

#### 2.5.1 權限政策類別命名

| Policy class | 規格中的責任 |
|---|---|
| `RoleAuthorizationPolicy` | 檢查操作是否由合適的 `Administrator`、`TeamLeader`、`TaskOwner` 或合法 job 執行 |
| `SourceAccessPolicy` | 檢查使用者與 Assistant 對全部依據來源的存取權；衍生資料沿用來源限制 |
| `TaskAssignmentPolicy` | 指派給無來源權限的 `TaskOwner` 時，等待 `TeamLeader` 決定，不修改權限或轉達 |
| `ProgressSharingPolicy` | 私訊草稿只給本人；確認後的共享版本只提供給既定受眾 |
| `ConfirmationPolicy` | 檢查確認者、固定 payload、接收對象與版本；模型不能代替真人確認 |
| `DeliveryPolicy` | 決定合法交付位置，發送前驗權；私訊失敗不轉成公開發送 |
| `ContextIsolationPolicy` | 依使用者、受眾及來源範圍隔離檢索資料、執行上下文與對話歷史 |

- **存取判斷。** `AccessDecision` 使用 `allow`（允許）、`deny`（拒絕）或 `unknown`（無法確認）。只有 `allow` 可以放行。

#### 2.5.2 存取與來源標籤

- **資料標籤。** 每筆資料記錄團隊識別碼（`team_id`）、依據來源及可見範圍。
- **多來源授權。** 使用多個來源產生結果時，接收者必須有權讀取每個依據來源。後端在把資料交給模型或回傳給工具呼叫流程之前篩選，實際發送前再驗證。系統提示無法授予存取權限。
- **追蹤全部來源。** 來源清單由後端處理程式記錄，模型不能自行刪減。凡是進入同一次模型處理的來源都會限制輸出的交付範圍，包括未直接引用的內容。
- **隔離模型工作。** 頻道摘要每次只使用一個來源。不同使用者、接收對象或權限範圍的工作須隔離檢索資料、程式化呼叫的執行上下文及對話歷史。
- **私訊與共享進度。** 私訊草稿只提供給本人。主責確認後，另存一筆共享進度，只提供給主責和**當下**有任務來源權限的組長：進度歸任務而不是歸某一位組長，組長異動後由接任的組長讀取、舊組長不再能讀；組長回報自己主責的任務（含完成）也適用。這個政策不再以長段文字放在預覽裡（預覽只列工作、頻道、期限、狀態和要分享的內容；分享通知在任務提醒中），政策仍由後端驗證，且只有真人確認才生效；確認成功後草稿內容即清除，確認事件、證明與稽核保留。改制前已確認的進度維持當時的受眾，不追溯擴大。使用過共享進度的模型工作不能直接用來產生公開頻道摘要。
- **組長世代與授權失效。** 團隊設定與正式組長身分彼此獨立：已套用的設定版本及其證明不因組長異動而失效。`teams.version` 是組長世代，只在真正換人時加一（同一人重選不變）；換人時，舊組長未完成或已確認但從未套用的設定／轉達草稿、以及所有未完成或已確認但尚未記錄的進度草稿都會作廢（A→B→A 也不復活），舊組長帶來源的私訊答案不再進入模型 context；歷史資料一律保留、不刪除。真正換人後系統自動私訊新組長目前已套用的團隊偏好與調整方式（沿用一般私訊流程，不會自動變更任何設定）。
- **Discord 歷史訊息。** 同時檢查 `VIEW_CHANNEL`、`READ_MESSAGE_HISTORY` 及 Assistant 取得訊息內容的能力。私人討論串另查成員資格。`MESSAGE_CONTENT` 是獨立的 Discord 事件設定，僅有標註 @Assistant 的內容例外不足以整理完整會議或每日摘要。 [Discord Gateway](https://docs.discord.com/developers/events/gateway#message-content-intent) · [Message resource](https://docs.discord.com/developers/resources/message#get-channel-messages) · [Threads](https://docs.discord.com/developers/topics/threads)
- **已封存的討論串。** 訊息讀取元件（adapter）按需查閱有權取得的歷史。Gateway 尚未同步討論串時，先檢查可讀歷史再判斷是否有對話。

#### 2.5.3 交付政策

| `policy_case` | 中文情境 | 處理 |
|---|---|---|
| `unaddressed_channel_message` | 一般群聊、無 @Assistant／指令 | 不回答 |
| `same_channel_query` | 頻道提問，只使用同頻道資料 | 可在原處回覆，但仍檢查 Assistant 發言權與來源限制 |
| `cross_source_channel_query` | 頻道提問需要其他來源 | 原處僅說明「將以私訊回答」；對提問者驗權後私訊交付 |
| `cross_source_direct_query` | 跨來源私訊查詢 | 只檢索該人目前可讀的來源；無權部分不進模型 |
| `leader_without_source_access` | `TeamLeader` 無來源權限 | 不因 `TeamLeader` 身分提供內容 |
| `owner_without_source_access` | `TaskOwner` 無來源權限 | 先告知有權限的 `TeamLeader`，等待決定，不轉達 |
| `source_access_unavailable` | 權限無法確認／來源頻道已刪除 | 暫停該來源的內容交付，記錄待處理，不以歷史快取放行 |
| `direct_message_delivery_failed` | 私訊失敗 | 記錄 `delivery_failed`，沒有自動公開 fallback |

- **原因可安全區分時。** 分別告知是使用者無權取得、Assistant 無權讀取，或查無資料。
- **原因無法安全區分時。** 只告知無法驗證或取得資料。錯誤訊息不得透露接收者無法取得的私人頻道名稱、任務標題或隱藏結果數量。
- **權限查驗失敗。** 記為工作／交付錯誤，主責的權限維持待查驗。
- **來源權限恢復。** 先通知組長，等組長決定解除暫停後，才執行先前待處理的轉達。

#### 2.5.4 錯誤類別命名

| `ErrorCode` | 錯誤原因（中文） |
|---|---|
| `INVALID_ARGUMENT` | 參數或格式不符 |
| `ACCESS_DENIED_USER` | 使用者沒有來源存取權 |
| `SOURCE_UNAVAILABLE_BOT` | Assistant 無法讀取要求的來源 |
| `PERMISSION_UNVERIFIED` | 無法確認目前權限 |
| `NOT_FOUND` | 在可安全識別的範圍內沒有符合資料 |
| `ROLE_REQUIRED` | 操作者不具備該操作所需的業務身分 |
| `CONFIRMATION_REQUIRED` | 所要求執行的版本尚未經真人確認 |
| `INVALID_EVIDENCE` | 來源參照無效、跨範圍或證據不符 |
| `VERSION_CONFLICT` | 資源版本已變動 |
| `STALE_JOB` | 排程工作已失效 |
| `DESTINATION_NOT_ALLOWED` | 目的地或接收者不符合來源與確認限制 |
| `RATE_LIMITED` | 上游服務限制呼叫頻率 |
| `UPSTREAM_UNAVAILABLE` | 上游服務暫時不可用 |

- **錯誤代碼（**`ErrorCode`**）。** 程式用它識別原因。表中的「錯誤原因（中文）」供閱讀規格時查閱。
- **顯示訊息（**`message`**）。** Assistant 在實際操作失敗時提供給使用者的繁體中文文字，依情境組成。訊息可揭露的資訊依第 2.5.3 節判斷。

### 2.6 概念資料模型

- **伺服器識別碼（**`guild_id`**）。** 標示資料與操作屬於哪個 Discord 伺服器。
- **團隊識別碼（**`team_id`**）。** 標示資料與操作屬於哪個團隊，對應團隊紀錄的 `Team.id`。

| Entity | 主要欄位與用途 |
|---|---|
| `Team` | `id, guild_id, leader_user_id, version`；避免固定全域 `TeamLeader` |
| `TeamSettings` | `team_id, version, confirmed_by, effective_at` 與排程設定 |
| `SourceRef` | opaque `id, team_id, channel_id, thread_id?, message_id?, author_id, captured_at, content_digest, evidence_excerpt` |
| `Meeting` | `id, team_id, source_id, started_at, ended_at, boundary_ids, state, version` |
| `Task` | `id, team_id, title, description, owner_user_id, collaborators, due_at, status, activation_state, source_refs, version` |
| `TaskChange` | `task_id, old_version, new_version, actor_id, reason, before, after, source_refs` |
| `ProgressUpdate` | `task_id, owner_id, status, shared_text, blockers, estimated_completion_at?, confirmed_at, inquiry_id?, source_refs` |
| `Inquiry` | `id, task_id, owner_id, delivery_id, sent_at, reply_received_at?, shared_progress_id?, state, followup_count, version`；`state` 以 `awaiting_reply`、`reply_received`、`closed` 區分未回覆、已回覆待釐清／確認與結案 |
| `PendingAction` | `id, kind, immutable_payload, payload_digest, required_confirmer, state, source_refs, base_version, confirmed_at?` |
| `Artifact` | `id, purpose, content, source_refs, audience_policy, destination_binding, approval_state, expires_at?, deleted_at?, invalidated_at?`；固定內容的可交付輸出，版本另由父資源／工作管理 |
| `ConversationSession`／`ConversationMessage` | 依 team、本人、來源與私密範圍隔離；`memory_expires_at` 只管記憶，Assistant 原文參照 Artifact 一份 |
| `ScheduledJob` | `id, team_id, kind, task_id?, source_id?, settings_version, task_version?, scheduled_at, state, dedupe_key` |
| `Delivery`／outbox | `id, artifact_id, destination, state, provider_message_id?, attempts, last_error, dedupe_key` |
| `AuditEvent` | `request_id, actor/job_id, tool, resource_id, result_code, version, timestamp`；避免把完整私訊寫進 log |

- **時間欄位。** 時間戳以 UTC 儲存，格式採 RFC 3339。畫面依已設定的時區顯示。Bot 產生的時間（回覆、任務清單與詳情、預覽、設定到期與進度）一律顯示為已確認團隊本地時間 `YYYY/MM/DD HH:MM`，必含日期（跨午夜不省略），不顯示秒數、偏移或時區名稱；沒有可信時區時明確標示 `UTC`，不使用主機時間。這只改顯示：儲存、工具原始資料、篩選、比較與授權維持原 RFC 3339 值；已封存的預覽以封存時固定的時區重現，不受之後的時區變更影響，已發出的舊預覽文字維持不變；不改寫自由文字。輸入格式不受顯示格式影響：絕對時間點依各工具參數，`task_request.frame.deadline_local` 與設定的每日時刻維持原格式，也不得由顯示文字推定時間。每日排程保存時區名稱，以便按當地時間執行。
- **權限資料。** 來源限制和共享進度的可見範圍由後端保存與驗證。向量資料庫與模型提示中的資訊不能作為放行依據。
- **歷史保存。** 已保存的人類文字訊息、正式 AI 問答與文字會議摘要原文不設定自動清除期限。訊息編輯更新目前文字版本；本版未新增逐次編輯歷史。
- **刪除與失效。** Discord 單則／批次刪除採 soft delete，保留原文及 `deleted_at`／tombstone；頻道／server 移除時保留文字歷史並標記來源不可用。一般讀取與 AI 記憶排除已刪除／失效內容。衍生回答與摘要保留原文並標記 `invalidated_at`，停止相關待送回答。已成立任務及任務來源證據（`SourceRef`）維持原狀與原來源限制。既有語音撤回／移除維持實際刪除流程。
- **AI 記憶。** `memory_expires_at` 只決定可否載入自動問答上下文；`CONVERSATION_MEMORY_HOURS` 部署預設 24 小時，可設 1–8760。到期不抹除歷史，載入仍須已送達、未刪除／失效及即時驗權。此期限不禁止經授權工具按需查詢較舊的有效人類紀錄。
- **交付期限。** Artifact 的 `expires_at` 用於交付有效期；QA 的 `QUERY_DELIVERY_TTL_HOURS` 部署預設 24 小時，可設 1–8760，與記憶獨立。到期停止待送，不抹除歷史；已送達回答可在自己的記憶期限內繼續使用。
- **其他留存。** 確認草稿與私人指令摘錄 `command_evidence` 各依獨立 TTL 清理；不等同一般對話歷史或任務來源證據 `SourceRef`。現有 API 預設值見 [資料層部署參數](docs/database-implementation-decisions.md#部署參數與相容性)，不把 API 預設當成組長已確認的排程偏好。備份／WAL 需另行管理，soft delete 不保證備份同步抹除；舊版已清空的原文不自動還原，也不開放已刪除原文的模型工具。
- **正式任務的必要資料。** 至少包含工作內容、主責、明確期限、來源及指派依據。協作者及成果說明可補充。
- **期限解析。** 可唯一解讀的相對日期依已確認的時區解析，並顯示明確日期與時間。日期有歧義時請組長釐清。
- **身分關聯。** 顯示名稱供閱讀。授權及資料關聯使用 Discord 使用者 ID。

#### 2.6.1 既有狀態與類型識別值

| 欄位／用途 | English values |
|---|---|
| `Task.status` | `in_progress`、`blocked`、`completed`、`cancelled` |
| `Task.activation_state` | `active`、`awaiting_leader_decision` |
| `Inquiry.state` | `awaiting_reply`、`reply_received`、`closed`；`reply_received` 不代表內容已確認分享 |
| `Delivery.state` | `queued`、`sent`、`delivery_failed`、`delivery_unknown` |
| `Artifact.purpose` | `summary`、`task_notice`、`leader_report`、`announcement`、`query_answer`、`confirmation_preview` |
| `ToolResult.data.state` | `needs_clarification`、`awaiting_confirmation`、`awaiting_leader_decision`、`ready`、`queued` |

- **處理結果（**`ToolResult.data.state`**）。** `needs_clarification` 表示等補充資料。`awaiting_confirmation` 表示等真人確認。`awaiting_leader_decision` 表示等組長決定。實際的處理步驟由各功能規格定義。

## 3. 功能 spec

### 3.1 已確認的功能需求

「實作歸屬」沿用 [2.2](#22-角色與權責) 的角色，標示功能提供給哪個角色操作，或由哪個系統角色執行。

| ID | 實作歸屬 | 規則 |
|---|---|---|
| R01 | `Administrator` | 管理者設定一個 Discord 伺服器對應的團隊與組長，保留多團隊擴充。 |
| R02 | Assistant | 採用 OpenAI Responses API 的直接函式呼叫與程式化工具呼叫。自訂函式由後端驗證及執行。見 [3.7](#37-工具定義與呼叫)。 |
| R03 | `TeamLeader`／`TeamMember`／Assistant | 成員可依權限查詢。Assistant 只在群聊收到 @Assistant 或明確指令時回答，組長的查詢以私訊為主。 |
| R04 | `TeamLeader`／Assistant | Assistant 詢問組長偏好、整理設定，組長確認後啟用。 |
| R05 | `TeamLeader`／Assistant | 組長開始／結束文字會議，Assistant 於會後在原頻道發布紀錄。 |
| R06 | `TeamLeader`／Assistant | 組長明確指定工作、主責與期限時，Assistant 建立正式任務。歧義或缺漏先追問。 |
| R07 | `TeamLeader` | 組長為每筆任務指定一位主責，可另列協作者。 |
| R08 | `TaskOwner`／`TeamLeader`／Assistant | 主責與組長各依權限更新任務。Assistant 分開記錄五種正式狀態及逾期／未回覆標記。 |
| R09 | `TeamLeader`／`Scheduler` | 組長設定提醒、追問、彙報週期及可發訊息時段。排程系統依設定啟動工作。 |
| R10 | Assistant | Assistant 私訊主責提醒，私訊有來源權限的組長彙報進度／風險，並記錄發送結果。 |
| R11 | `TaskOwner`／Assistant | 主責明確回報進度。Assistant 保留原意，避免推定完成或編造百分比，彙報風險時附上依據。 |
| R12 | `TaskOwner`／Assistant | Assistant 先告知進度的分享對象，主責確認草稿後才分享。一般私聊留在原對話。 |
| R13 | `TeamLeader`／`Scheduler`／Assistant | 組長設定每日摘要時間，排程系統觸發。Assistant 在有成員新訊息的原頻道發布摘要。 |
| R14 | `TeamLeader`／Assistant | 組長確認轉達內容與對象，Assistant 驗權後發送並標示「代組長轉達」。 |
| R15 | Assistant | 衍生資料沿用來源限制，組長也須驗權。可以安全區分時，分別說明使用者無權、Assistant 無權或查無資料。 |
| R16 | Assistant | 頻道內的跨來源查詢先告知改用私訊，再驗權並交付答案。 |
| R17 | Assistant | 保存必要的專案資料與證據。原訊息編輯／刪除後，已成立的任務維持原狀。 |
| R18 | `TeamLeader`／Assistant | 主責缺少來源權限時，Assistant 暫停轉達與提醒，請有權限的組長決定如何處理。 |

### 3.2 初始化與設定

- **指定組長。** server owner 或 Discord `Administrator` 使用 `/team-setup leader:@成員` 設定正式 `TeamLeader`；後端重新查驗權限及目標成員，不接受 Manage Guild、語音角色或模型自稱。回覆僅本人可見，不修改 Discord ACL。重送同一事件不重複修改，延遲舊事件不能覆寫新設定。
- **收集設定。** Assistant 私訊組長詢問偏好，整理為下表的欄位。

| 欄位 | 說明與驗證 |
|---|---|
| `timezone` | IANA timezone；`TeamLeader` 確認後才決定相對日期、排程與畫面時間 |
| `remind_before_minutes` | 截止前提醒 offsets；非負、去重、排序 |
| `followup_interval_minutes` | 未回覆後的追問間隔；有追問時必須大於零 |
| `max_followups` | 每次進度詢問週期最多追問次數；可為零 |
| `leader_report_mode` | `event`／`scheduled`／`both` |
| `leader_report_events` | 已勾選的 `blocked`、`overdue`、`no_response`、`progress_updated`、`contact_failed` 事件；`contact_failed` 須明確選取，不預設啟用，不擅自新增事件或週期 |
| `leader_report_schedule` | 若選定期彙報，`kind` 為 `interval`、`daily` 或 `weekly`，並提供對應間隔或當地時間 |
| `no_response_report_after_minutes` | 選擇未回覆事件彙報時，設定已送達詢問後多久通知 `TeamLeader`；與追問間隔分開 |
| `contact_failed_after_minutes` | 選取 `contact_failed` 時，組長須確認大於零的無法聯繫彙報門檻；與未回覆門檻分開 |
| `daily_summary_time` | 每日摘要的當地時間 |
| `delivery_windows` | 以 `weekdays`、`start`、`end` 表達當地星期與可發訊息時段；窗口可跨日，須明確解析 |

- **缺少明確設定時。** Assistant 詢問組長補充，等組長提供可驗證的值。
- **設定相依性。** 選擇 `scheduled`／`both` 時須提供 `leader_report_schedule`。選擇 `no_response` 時須提供未回覆多久後通知組長（`no_response_report_after_minutes`）；選擇 `contact_failed` 時須提供 `contact_failed_after_minutes`。未選事件不得自行啟用或猜測門檻。
- **確認後生效。** Assistant 用易讀的摘要呈現設定，組長確認後才生效，並記錄版本與生效時間。修改設定也須重新確認。
- **時間衝突。** 可發訊息時段衝突或無法安排每日摘要時，先向組長指出衝突，由組長決定如何調整。

### 3.3 會議與任務建立

**會議流程**

1. **開始會議。** 組長在可讀取的文字來源開始會議。Assistant 記錄頻道（`channel_id`）、開始時間及訊息邊界，會議輸入限於同一來源。
2. **結束並整理。** 組長結束會議後，Assistant 依訊息邊界讀取可取得的成員訊息，整理摘要、決議及任務候選。
3. **判定任務。** Assistant 依下表區分正式任務與待確認提案。正式指派另檢查主責的來源權限。
4. **發布紀錄。** Assistant 在原頻道分列正式任務與待確認提案，可列出原頻道已有的指派。公開紀錄只用原頻道的內容。任務無法啟用時，相關權限或風險提示只私訊有權限的組長。

| 任務判定條件 | 處理方式 |
|---|---|
| 組長明確指定工作、一位可辨識的主責及期限 | 可直接建立正式任務。後端驗證來源作者、主責身分、時間、必要欄位及對應證據。Assistant 產生的 `confirmed=true` 不構成驗證依據。 |
| 只提議或詢問、否定指派、缺少主責／期限，或無法辨識對象／日期 | 保留為待確認提案，請組長釐清。 |
| 正式指派的主責缺少來源權限 | 保留任務與指派依據，設為 `activation_state=awaiting_leader_decision`，私訊仍有權限的組長。等待組長調整指派或由人處理權限。等待期間暫停轉達及提醒。 |

- 正式任務的欄位、期限解析及身分關聯共用 [2.6](#26-概念資料模型) 的規則。

### 3.4 提醒、追問與 `TeamLeader` 彙報

| 共用規則 | 系統處理 |
|---|---|
| 排程驗證 | 排程系統（`Scheduler`）保存工作，由後端到點處理。執行前重新檢查任務、設定版本、來源權限及可發訊息時段。 |
| 可發訊息時段 | 時段外先延到下一個可發時段，再檢查工作是否仍有效。**例外：**任務提醒與進度詢問不套用此規則（見 [3.4.2](#342-排程提醒)），設定本身與其他工作的行為不變。 |
| 版本異動 | 期限／主責／設定變更後，原工作版本失效，依新資料重算。任務完成後停用尚未發出的提醒及詢問。 |
| 私訊結果 | `sent` 表示 Discord 已接受並回傳訊息 ID，已讀情形仍未知。失敗記為 `delivery_failed`。私訊失敗時不改發公開訊息。 [Discord 交付錯誤](https://docs.discord.com/developers/topics/opcodes-and-status-codes#json-json-error-codes) |
| 停機恢復 | 只重算仍有效的工作。已失去時效的期限提醒不補發，後續依目前任務狀態及已確認的彙報規則處理。補跑仍遵守去重及當下權限；除任務提醒與進度詢問外，也遵守發送時段。 |

#### 3.4.1 任務進度回報

1. **先告知分享對象。** Assistant 私訊詢問進度時，須提示「本次提交的任務進度將分享給有來源權限的組長」。
2. **確認對應任務。** 若訊息無法唯一對應到一筆任務，Assistant 先請主責選擇，確認後才處理。
3. **依回報原意整理。** 回報不明確時保留原意或追問。沒有回覆時，進度維持未知。主責提供的預估完成時間只記入進度回報，正式期限（`due_at`）維持原值。
4. **確認後才寫入及彙報。** Assistant 私訊主責可分享的進度草稿，讓他確認要分享的內容。回覆混有私人資訊時，也用這一步確認分享範圍。確認後才寫入團隊進度並啟動彙報。未確認的一般私聊留在原對話。

> 主責回覆「快好了」時，Assistant 保留原意或追問，不自行填成「完成 90%」。

#### 3.4.2 排程提醒

- **依設定發送。** 截止前提醒時間到達後，Assistant 私訊當時的主責。
- **停止條件。** 任務已完成／取消、等待組長處理來源權限、主責已不在團隊，或該次提醒已發送時，不再送出。
- **只含新正式任務。** 只有排程功能啟用（一次性、跨重啟保留的切點）之後建立的正式任務才會提醒；啟用前已存在的任務，即使之後被啟用、修改或重開，也不提醒。
- **依 offsets 排程。** 每個截止前 offset 一個工作，時間以 UTC 保存、顯示時換算當地時間；offsets 為 `[]` 時停用。新指派若已錯過部分 offsets 且仍在截止前，合併成一則立即提醒，其餘 offsets 保留。
- **時效與不補發。** 每個工作有效至下一個 offset 或截止時間（取較早者）；offset 0 於截止時間起有 1 分鐘寬限。逾期不補發；停機後只送出仍在有效期內、最新的一則。
- **近期進度略過。** 送出時若主責在過去 3 小時內已有確認的正式進度，略過該次，後續 offsets 不受影響；未確認的草稿不算進度。
- **不重複。** 已處理（送出、略過或逾期）的 offset 不因任務版本、設定或進度更新而重發；更換主責或期限視為新指派，重新規劃。
- **提醒私訊內容與送達。** 每個工作一則只給主責的私訊（來源權限由 Discord 即時檢查，不改發公開訊息）：任務名稱（純文字）、當地截止時間、請以 Discord「回覆」說明進度，並說明「確認後，本次提交的任務進度將分享給有來源權限的組長」，未確認前不分享。送達由後端保存的 `task_reminder` 綁定紀錄（固定事實加 SHA-256 摘要，以重新計算比對，並非密碼學簽章）在領取、讀取內容與送出前重新驗證（任務／版本／設定／來源／收件人／文字／期限任一不符即停止）；只有 Discord 回傳訊息 ID 才開始未回覆計時，未確認結果以同一 nonce 重試至期限。已有進行中的詢問時沿用，不重設起算時間與次數。
- **不套用可發訊息時段。** 新規則只對任務提醒與進度詢問覆蓋 `delivery_windows`；設定本身及其他工作（每日摘要、彙報等）不變。

#### 3.4.3 未回覆追問

1. **開始計時。** 進度詢問已送達後，才依設定計算未回覆時間。私訊失敗不計入。
2. **按設定再問。** 尚未收到回覆時，依追問間隔及次數上限處理。重試同一工作不增加追問次數。
3. **收到回覆就停止追問。** Assistant 收到可關聯至詢問的主責回覆後，立即記錄已回覆。資料不足時標為 `needs_clarification`，等待分享確認時標為 `awaiting_confirmation`。未確認內容不分享。
4. **結束本輪。** 新的共享進度結束本次詢問週期，下一輪依設定產生。

#### 3.4.4 組長彙報

- **彙報內容。** 可包含任務、最新已確認進度、詢問時間、未回覆或阻礙的依據及來源。
- **接收權限。** 組長只能收到有來源權限的項目，報告不得顯示被隱藏項目的數量或標題。
- **定期彙報。** 可按固定分鐘間隔、每日或每週。固定分鐘間隔從設定生效時間起算。
- **未回覆事件。** `no_response` 只從已 ACK 的詢問計時，依獨立門檻觸發；追問次數與彙報門檻各自設定。
- **無法聯繫事件。** `contact_failed` 僅對正式任務聯繫，依組長確認的事件與門檻處理；不得將拒送／unknown 當成主責未回覆，也不向組長透露一般私人查詢的失敗。

### 3.5 每日摘要

1. **選定摘要區間。** 每個來源分開處理。用兩次相鄰的排定時間定義 `[window_start, window_end)`，截止後的訊息進下一個區間。若設定改動，以生效時間切一次區間，之後按新時間計算，避免空隙或重疊。
2. **讀取成員訊息。** 只處理區間內有新成員訊息的來源。機器人／webhook 的自動輸出不計入。
3. **整理內容。** 摘要只使用同一來源的討論、決議、已公開待辦與未解問題。私人進度及跨來源風險評估留在各自的交付流程。一般聊天中的工作想法可列入摘要，正式建檔由組長明確指令或會議流程處理。
4. **在原來源發布。** 同一組 `(team_id, source_id, window_start, window_end)` 只產生一份正式 Artifact 與邏輯 delivery；外部送出依 [until-ACK 政策](#373-確認重試與訊息送達)，可能重複訊息。

- **讀取失敗或不完整。** 該來源標記待重試，保留原摘要區間。其他來源可繼續處理，待重試的來源不得記為「今日無新訊息」。

### 3.6 一般代為轉達

1. **組長提出請求。** Assistant 只在 `TeamLeader` 明確要求時啟動轉達。
2. **組長確認草稿。** Assistant 整理要傳的內容與接收對象，交給組長確認該版本。
3. **送前驗證。** Assistant 檢查接收對象的來源權限。若要把私人來源的內容送到頻道，必須能確認該頻道的受眾都有權取得。無法驗證時，請組長重新選擇合法的接收對象。
4. **發送。** 驗證通過後，依確認內容與接收對象發送，並標示「代組長轉達」。

- **重新確認。** 確認內容變更、收件人增加或來源範圍改變時，原確認失效。
- **交付限制。** 來源權限在組長確認後仍適用。Assistant 不自行更改收件名單或改成公開公告。

### 3.7 工具定義與呼叫

#### 3.7.1 工具定義（Function Tools）

Assistant 透過 Responses API 使用下列工具。每項函式定義包含英文名稱、用途及以 JSON Schema 描述的輸入欄位。

| ID | 工具 | 函式名稱 | 主要輸入 | 後端驗證與回傳 |
|---|---|---|---|---|
| TOOL01 | 提出團隊設定 | `draft_team_settings` | 組長的偏好訊息、目前設定版本（如有） | 依 [3.2](#32-初始化與設定) 驗證組長身分及設定欄位，回傳草稿版本或待補欄位。 |
| TOOL02 | 套用已確認的設定 | `apply_team_settings` | 草稿 ID、草稿版本；確認事件由可信 controller 綁入 context，不是模型參數 | 驗證組長的確認及基準版本，回傳生效設定、版本與時間。 |
| TOOL03 | 整理會議 | `summarize_meeting` | 會議 ID、來源參照、文字訊息邊界 | 驗證會議範圍、結束事件及來源權限，回傳摘要、決議、任務候選與依據。 |
| TOOL04 | 建立待確認提案 | `create_task_proposal` | 任務候選、來源與尚待確認的資料 | 驗證來源與候選依據，回傳提案 ID 及待釐清事項。提案不啟動任務通知。 |
| TOOL05 | 正式指派任務 | `assign_task` | 組長明確指派的依據、工作、主責、期限，可附提案 ID 與協作者 | 驗證組長指派、必要欄位、成員資格及來源權限，回傳任務 ID 與通知啟用狀態。主責缺少來源權限時依 [3.3](#33-會議與任務建立) 暫停通知。 |
| TOOL06 | 異動任務 | `update_task` | 組長的異動請求、任務 ID、操作、新值及預期版本；P55 另有 `complete`（現任組長，或該任務現任啟用主責僅限自己的任務；其餘欄位為 null） | 驗證組長身分（`complete` 為組長或該任務主責）、狀態轉換及版本，回傳異動結果與版本。若影響排程，依新資料重算。 |
| TOOL07 | 記錄任務進度 | `record_task_progress` | 主責回報、任務 ID 或回覆關聯、提交草稿版本；確認事件由可信 controller 綁入 context | 驗證主責身分、任務及分享確認。需釐清或確認時回傳對應狀態，確認後才寫入共享進度並依設定啟動彙報。 |
| TOOL08 | 查詢任務進度 | `get_task_progress` | 組長或該任務主責本人的查詢請求、任務 ID | 驗證現任組長（全隊任務）或該任務現任主責（只限自己的任務）與來源權限，回傳任務狀態、可分享進度及依據，或依 [2.5.3](#253-交付政策) 回傳可揭露的結果。 |
| TOOL09 | 向主責追問 | `request_task_followup` | 排程工作參照、任務 ID、原詢問 ID | 驗證排程授權、未回覆條件、版本與當前主責，回傳追問的排入狀態與詢問 ID。 |
| TOOL10 | 列出任務 | `list_tasks` | 查詢範圍、任務狀態、截止時間、每頁筆數及分頁游標 | 驗證團隊身分、查詢範圍與逐筆來源權限，回傳可見的正式任務清單及下一頁游標。 |
| TOOL11 | 搜尋專案歷史 | `search_project_history` | 關鍵字、來源範圍、時間區間及結果筆數 | 先驗證來源讀取權限，再搜尋有效的人類文字紀錄，回傳相關片段與來源。跨來源結果依 [2.5.3](#253-交付政策) 交付。 |

##### TOOL10 列出任務

- **用途。** 找出符合條件的正式任務。取得 `task_id` 後，有權限的組長可再用 TOOL08 查詢單筆進度。頻道內或 DM 明確選定頻道時只列該頻道（標頭「本頻道」）；沒有選頻道的 DM 才列所有可見頻道（標頭「所有可見頻道」，隱藏頻道不揭露）。沒有指派者篩選；清單由後端依驗證結果產生。
- **輸入。** `scope` 為 `my_tasks`（預設）或 `team_tasks`。選填 `status`（沿用 [2.6.1](#261-既有狀態與類型識別值) 的 `Task.status`）、`due_before`（RFC 3339 時間，只列期限早於該時刻的任務）、`limit` 和 `cursor`。相對日期依已確認的團隊時區換算，有歧義時先釐清。
- **權限。** `my_tasks` 只列本人擔任主責或協作者的任務。`team_tasks` 只供現任組長使用，其他成員提出此查詢時回 `ROLE_REQUIRED`。操作者與團隊由後端驗證並綁定。每次查詢及翻頁都須依 [2.5](#25-權限來源與訊息交付) 重新檢查每筆任務的來源權限。
- **回傳結果。** 成功回傳 `completed`，`data.items` 每筆包含 `task_id`、`title`、`status`、`due_at` 和 `overdue`。依 `due_at`、`task_id` 升冪排序。只有仍有可見結果時才回 `next_cursor`，游標綁定操作者、團隊及查詢條件。沒有可見結果時回 `items: []`，不揭露受限項目或數量。
- **操作效果。** 唯讀查詢，不回傳待確認提案或私人草稿，不修改任務或排程，也不發送提醒、追問或彙報。查詢結果的交付依 [2.5.3](#253-交付政策)。

##### TOOL11 搜尋專案歷史

- **用途。** 從已保存的專案文字訊息找出決議、討論內容和可追溯的來源。TOOL11 尚未啟用。
- **輸入。** `query` 為非空關鍵字。`scope` 為 `current_source`（預設）或 `authorized_project`（跨來源選項）。選填 `from`、`to`（RFC 3339 時間，區間含起點、不含終點）及 `limit`。若沒有可信的當前來源或日期有歧義，先請使用者釐清。
- **權限。** 後端在檢索前確認操作者的團隊身分，以及操作者和 Assistant 目前可讀的來源。沿用 [2.5.2](#252-存取與來源標籤) 的 Discord 歷史權限，私人討論串另驗成員資格。工具只搜符合權限且有效的專案人類文字訊息。一般私聊、附件、語音逐字稿及已刪除或失效的內容都排除。無權資料不得進入模型。
- **回傳結果。** 成功回傳 `completed`，`data.items` 每筆包含相關文字片段、訊息時間、`SourceRef` 及可用的原始訊息連結。沒有可見命中時回 `items: []`，不揭露受限來源或命中數量。對明確指定且無法讀取的來源，依 [2.5.3](#253-交付政策) 回報可安全揭露的原因。
- **交付。** 後端記錄實際進入模型的全部來源。跨來源結果在原頻道只提示改用私訊，後端在私訊送出前重新驗證全部依據來源。查詢為唯讀，不修改歷史或任務資料。

#### 3.7.2 工具呼叫方式

| 方式 | 怎麼呼叫 | 官方文件 |
|---|---|---|
| 直接函式呼叫（Function Calling） | 模型提出函式名稱與參數，後端執行並回傳結果。 | [OpenAI 函式呼叫](https://developers.openai.com/zh-Hant/api/docs/guides/function-calling?api-mode=responses) |
| 程式化工具呼叫（Programmatic Tool Calling，PTC） | 模型可透過 OpenAI 代管的 JavaScript 執行環境組合多個工具。可用工具由 `allowed_callers` 指定，自訂函式仍由後端執行。 | [OpenAI 程式化工具呼叫](https://developers.openai.com/zh-Hant/api/docs/guides/tools-programmatic-tool-calling) |

1. **準備呼叫。** 後端依使用者、來源及工作範圍提供當次真正登錄的工具和資料。啟動 PTC 前核對官方文件及實際模型能力，不支援或未驗證時不啟用該模式，明確回報；不暗中降級。直接呼叫與 PTC 共用後端驗證。此處是整合目標，尚非目前 Bot 已具備的能力聲明。
2. **驗證並執行。** 兩種方式共用後端的函式處理規則。後端從已驗證的事件與既有資料取得操作者、來源、確認及排程工作身分，再檢查參數、權限和版本。
3. **回傳結果。** 後端把範圍內可提供的結果回傳給 Responses API。若仍須真人確認或等 Discord 送達，按下節記錄狀態並結束本次呼叫。

#### 3.7.3 確認、重試與訊息送達

- **儲存紀錄。** 後端保存任務、排程、確認草稿及待送訊息紀錄（outbox），供後續工作繼續處理。
- **等真人確認。** 工具回傳 `awaiting_confirmation` 後結束呼叫。收到真人確認事件時另啟工作，驗證草稿、版本及確認人。
- **等訊息送出。** `queued` 表示訊息已排入 outbox。Discord 接受並回傳訊息 ID 後才標記 `sent`。
- **重試同一操作。** 寫入與發送操作使用去重鍵和版本檢查。同一操作已完成時，回傳原結果。需同時更新任務與 outbox 時，在同一筆資料庫交易內寫入。
- **until-ACK。** 明確拒送記 `delivery_failed`，外部結果不明記 `delivery_unknown`；沿用同一邏輯 delivery、nonce 及去重 key，遵守退避與限流重試，直到 Discord ACK 與 message ID。無需新增人工解除 unknown 的角色。發送窗口、權限、取消、任務終止、版本失效與交付期限仍可暫停或停止；不能為了重試而繞過。
- **去重範圍。** 任務／outbox 的邏輯操作必須去重；Discord 外部送出與 DB 回填不能是同一交易，結果不明或晚到 ACK 仍可能造成重複訊息。第一版接受此風險，不宣稱 exactly-once 或已讀。

#### 3.7.4 後續 workflow 入口契約（尚待實作）

除 [3.7.1 所列工具](#371-工具定義function-tools) 外，每日摘要、一般轉達及確認控制流程由可信 workflow 啟動；若暴露為模型工具，須先在 registry／JSON Schema 明確登錄。此規格不表示現有工具已自動擴權。

| workflow | 可信輸入／檢查 | 可驗證結果 |
|---|---|---|
| `daily_summary` | 有效 scheduler job、固定來源／區間、設定版本；只處理完整的人類活動，送前驗 Bot 與原來源受眾 | 固定 Artifact 與邏輯 delivery，逐來源失敗可重試；無真人 requester 時使用受限 service actor，不冒用組長。 |
| `confirmation_preview` | 後端從 `purpose=confirmation_preview`、有效 PendingAction、`owner_only`、收件者等於 `required_confirmer` 推導；交付前重驗現任角色 | 無專案來源時只能以已驗證 immutable payload 的固定模板呈現；組長更換後舊預覽不可送給前組長。 |
| `announcement` | 當前組長的可信 command evidence、固定共享內容／來源／收件集合、有效真人確認；收件者逐一驗權 | 僅送確認版本，標示「代組長轉達」；私人原始指令不轉發。無專案來源的獨立新指示僅能走此明確確認類型。 |

控制訊息或轉達不能以模型自由旗標取得無來源例外。同次執行或實際載入的記憶若使用過專案來源，所有來源限制都須保留，不能改標為控制訊息清除限制。一般無來源 Artifact 仍預設拒絕。這些例外及 service actor adapter 目前尚未接入；現有 QA outbox 的拒絕規則不因文件更新而放寬。

## 4. 驗收

- 下表列出預定案例及預期結果，尚待實作後執行。
- **主流程。** 組長結束文字會議，Assistant 發布紀錄並建立已明確指派的任務。排程到點後，Assistant 私訊主責提醒或詢問。主責確認分享版本後，Assistant 依設定彙報給有來源權限的組長。
- **工具呼叫。** 依 [3.7](#37-工具定義與呼叫) 驗證直接函式呼叫與程式化工具呼叫各自的流程、權限檢查及重試結果。

| ID | 操作／條件 | 預期結果 |
|---|---|---|
| AC01 | 組長在文字會議中明確指定工作、主責與期限，並結束會議。 | `TOOL03` 整理會議，`TOOL05` 建立一筆來源可追溯的正式任務。Assistant 在原頻道發布紀錄，依設定啟動提醒。 |
| AC02 | 組員在會議中提出可能的主責，期限仍不明確。 | `TOOL04` 建立待確認提案。Assistant 請組長釐清，提案期間不啟動提醒。 |
| AC03 | 重送同一會議結束事件，或重試同一次工具呼叫。 | 正式指派不重複建檔；同版會議紀錄的 Artifact／邏輯 delivery 各一份。外部送出依 until-ACK，可能重複訊息。 |
| AC04 | 正式指派的主責缺少來源權限。 | 保留任務並標為 `awaiting_leader_decision`。只私訊有權限的組長，暫停轉達及提醒。 |
| AC05 | 組長與主責都缺少來源權限。 | 兩人均收不到該來源內容，系統留下受限的內部待處理紀錄。 |
| AC06 | 組員在群聊問進度，未 @Assistant 也未送出指令。 | Assistant 保持安靜。 |
| AC07 | 成員在頻道 @Assistant 查詢，答案需使用其他有權來源。 | Assistant 在原處只提示改用私訊，驗權後私訊答案給提問者。 |
| AC08 | 組長缺少來源權限／Assistant 無法存取來源／查無資料。 | 能安全區分時，Assistant 回覆對應原因並隱去受限資訊。 |
| AC09 | 到達提醒時間，但目前在可發訊息時段外，或任務已完成。 | 任務提醒與進度詢問不受時段限制，到點即送；其他有效工作延至下一個可發時段。已完成任務的提醒停止。 |
| AC10 | Discord 拒絕發送進度詢問私訊。 | 記為 `delivery_failed`，不改發公開訊息，也不計入未回覆。 |
| AC11 | 主責僅回報進度接近完成。 | Assistant 保留原意或追問，維持原任務狀態，不產生百分比。 |
| AC12 | 主責的回報混有私人內容。 | 草稿只給主責本人，`TOOL07` 在主責確認後才寫入共享版本。有來源權限的組長只收到該版本。 |
| AC13 | 協作者代主責回報，或主責要求直接改正式期限。 | `TOOL07` 不接受代報，`TOOL06` 不接受主責直接改期限。主責可向組長提出修改建議。 |
| AC14 | 進度詢問已送達，主責仍未回覆。 | 依設定追問／彙報。彙報說明進度未知並附上詢問依據。 |
| AC15 | 摘要區間內只有 Assistant 的摘要與提醒。 | 該來源不產生新的每日摘要。 |
| AC16 | 摘要截止後收到新訊息，本次摘要同時重試。 | 新訊息進下一個區間。本次維持原區間，只產生一份正式 Artifact 版本與邏輯 delivery；外部重試可能重複訊息，依 until-ACK 政策驗收。 |
| AC17 | 每日摘要讀取某個頻道時失敗。 | 該頻道保留原區間待重試。其他可處理的頻道繼續整理。 |
| AC18 | 原指派訊息被編輯／刪除。 | 保留正式任務、必要依據及原來源限制。 |
| AC19 | 組長改期限或更換主責，舊提醒同時啟動。 | 執行前的版本檢查判定舊工作失效，依新資料重算排程。 |
| AC20 | 轉達草稿確認後，內容或收件人又變動。 | 需請組長重新確認新版本，完成送前驗權後才發送。 |
| AC21 | 直接呼叫／程式化呼叫嘗試提供偽造的操作者、來源、確認或排程工作。 | 後端以可信事件和既有紀錄驗證，拒絕該請求，沒有越權讀取、寫入或發送。 |
| AC22 | 同一團隊的兩名成員有不同的來源權限。 | 兩人的檢索資料、模型上下文及程式化呼叫的執行上下文各自隔離。 |
| AC23 | 答案產生後、送出前，接收者失去來源權限。 | 送出前再次驗權並攔截答案。 |
| AC24 | 直接呼叫／已授權的程式化呼叫在操作寫入後逾時，後端重試同一操作。 | 兩種方式都回傳原操作結果，任務及 outbox 邏輯操作不重複。送出結果不明時沿用 delivery／nonce 重試；驗證 ACK 前不記 sent，接受外部訊息可能重複，並驗證撤權／失效／到期會停止。 |
| AC25 | 主責已回覆，但仍待釐清或確認分享草稿。 | 停止未回覆計時，記錄待釐清或待確認狀態。共享進度等主責確認後才寫入。 |
| AC26 | 成員可讀主頻道，但缺少私人討論串的存取權限。 | Assistant 不為該成員取得或交付討論串內容，主頻道的摘要也不納入該討論串。 |
| AC27 | 組員用 TOOL10 查 `my_tasks`，測試資料包含本人主責、本人協作、他人任務及待確認提案。該組員另嘗試查 `team_tasks`。 | 只列本人主責或協作且有來源權限的正式任務。組員查 `team_tasks` 時回 `ROLE_REQUIRED`，不回傳任務資料。 |
| AC28 | 組長用 TOOL10 以 `blocked` 及 `due_before` 查 `team_tasks`，符合狀態和時間的任務中有一筆來源受限。 | 只列符合篩選條件且有權讀取的任務，排除剛好等於截止篩選時間的任務。不透露受限項目或數量。沒有可見結果時回 `items: []`。 |
| AC29 | 用 TOOL10 查兩頁，包含相同期限的任務。再重跑一次，在翻頁前撤銷第二頁其中一筆的來源權限。 | 資料未變動時以 `due_at`、`task_id` 穩定分頁，沒有重複或遺漏。翻頁前被撤權的任務不回傳，其他操作者不能沿用該游標。 |
| AC30 | 用 TOOL10 查詢後檢查任務、排程及待發提醒。 | 查詢不改動任務狀態、排程或待發提醒，也不建立追問或組長彙報。 |
| AC31 | TOOL11 搜尋同時命中可讀頻道及無權讀取的私人討論串。 | 只回傳可讀頻道的片段與來源。私人討論串內容不進模型，結果也不揭露該討論串或其命中數。 |
| AC32 | 成員在 A 頻道用 TOOL11 提問，結果需要用到 B 頻道。再測一次，於私訊送出前撤銷成員的 B 頻道權限。 | A 頻道只顯示私訊提示。送出前重驗全部依據來源，撤權時攔截私訊答案。 |
| AC33 | TOOL11 依日期搜尋同時命中已刪除／失效的紀錄，以及超過自動對話記憶期限、仍有效且有權讀取的文字訊息。 | 排除已刪除或失效的紀錄。有效且有權讀取的舊訊息仍可回傳，並保留來源參照。 |
| AC34 | TOOL11 查無可見命中，或在無法辨識當前來源的私訊裡要求查 `current_source`。 | 已在授權範圍內完成查詢且沒有可見命中時回 `items: []`，不暗示存在受限結果。無法辨識來源時先釐清，不自行擴大搜尋範圍。 |
| AC35 | P50：以不同語言與說法，送出已授權、欄位合法的組長指派；另送缺主責或期限的指派。檢查後端應用決策路徑。 | 合法指派立即建立，回傳實際標題／主責／期限，組長可取消。資訊不全時不猜測，改為追問。決策路徑沒有片語 regex、字詞表、句型模板、標點／歧義檢查，也沒有對 LLM 回答的 regex。後端只驗證 schema、身分、授權、版本與冪等；DM、mention／reply 入口、private／ACL 與人類進度／設定確認不變。 |
| AC36 | P50：離線 `simple` 摘要器處理含「決定」「我會…」等字句的逐字稿。 | 只輸出句數、發言者、可能聽錯句數與開頭原文摘錄，並標明未解讀，`decisions` 與 `action_items` 為空。附明確來源與 owner 的 fixture 仍能驗證出處過濾與 mention 轉換；OpenAI 摘要器測試不變。 |

## 5. 初始化決策與部署待決事項

以下三項已由使用者於 2026-12-09 確認，作為後續實作規則。管理者初始化與正式成員同步已接通；詢問／排程仍待各自任務接通，不自行加入其他頻率。

| 已確認項 | 規則 |
|---|---|
| `Administrator` 判定 | server owner 或 Discord `Administrator`；不直接沿用 `Manage Guild` 或語音 `leaderRoleId`。 |
| 第一版 `team_members` 範圍 | 目標 server 現任非 Bot 成員；以 membership adapter 保留指定成員／多 team 擴充。 |
| 首次 `progress_inquiry` | 每個已確認提醒 offset 送一則「提醒＋詢問」DM；已有未結束詢問則沿用，不重置 `sent_at` 或次數；offsets 為空不自動詢問，仍可主動回報。不新增未確認頻率。 |

- **開發與部署。** 現有實作使用 Python／Node、SQLite 與 Discord SDK；正式部署平台與後續維運設定仍待選定。
- **模型。** OpenAI 模型及其 ID，選定後驗證是否支援程式化工具呼叫。
- **操作參數。** Discord 指令名稱、工具處理逾時、重試上限、每頁筆數。
- **整合測量。** 依實際使用流程量測效能與 API 費用。
