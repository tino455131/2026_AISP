# Team Bot 使用說明

Team Bot 使用一個 Discord 帳號。Node.js 負責指令和錄音，Python 負責把文字存進共用資料庫。完整資料流見[系統流程圖](../docs/SystemWorkflow.html)。

## Discord 權限

1. 在 [Discord Developer Portal](https://discord.com/developers/applications) 選擇使用 `VOICE_BOT_TOKEN` 的應用程式。
2. 在 **Bot → Privileged Gateway Intents** 啟用 **Message Content Intent** 和 **Server Members Intent** 並儲存。
3. 邀請 Bot 時使用 `bot` 和 `applications.commands` scope。依要用的功能，在來源頻道授予 **View Channel**、**Read Message History**、**Send Messages** 和語音頻道的 **Connect**。邀請連結可用[語音 Bot 的設定檢查](../voice_bot/README.md#一次性設定)產生。

## 啟動

從[根目錄 README](../README.md#從專案根目錄設定與啟動)完成安裝與啟動。Terminal 的 `[語音]` 和 `[文字]` 前綴可分辨兩個程序。按 Ctrl+C 會一起停止，正在錄音時會先收尾。啟動旗標可用 `node team_bot/start.mjs --help` 查詢。

## 指令

一般指令目前只啟用 `/help` 和 `/ask`；管理者另有 `/team-setup`（見下節，不列入一般 `/help`）。`/help` 一律只顯示給執行者。`/ask` 預設在原頻道公開回覆，需要私人回覆時可將 `private` 設為 `true`。

| 指令 | 範例 | 作用 |
|---|---|---|
| `/help` | `/help` | 私下查看目前可用指令。 |
| `/ask` | `/ask question:我們剛才決定了什麼？` | 在同一則互動回覆中顯示提問者、完整問題與答案。 |

`/ask question:這個頻道最近決定了什麼？ private:true` 會將整則結果只顯示給提問者。即使使用公開模式，含歷史的答案也只有在所有可見成員都有權讀取來源時才會公開。聽眾權限不足時，頻道只顯示通用提示。

`/ask` 使用根目錄 `.env` 的 `OPENAI_API_KEY` 和 `MEETING_SUMMARY_MODEL`。模型會用提問者的 Discord ID 對照近期訊息的作者。開發教學見 [AI 團隊接手指南](../docs/ai_team_guide.md)。

其餘斜線指令暫停註冊。錄音、文字記錄與既有按鈕仍依啟動設定運作。

## 已知限制

- **直接錄音模式。** 目前預設模式將成員標成 `included`，轉寫只接受 `agreed`，因此錄音可能被略過並刪除，即使開啟 `KEEP_AUDIO`。這個模式在錄音通知發送失敗時仍可能開始錄音。可從根目錄執行 `node team_bot/start.mjs --consent ask --auto-record off`，暫停自動錄音。 [錄音開始](../voice_bot/src/commands.js) · [轉寫匯入](../voice_bot/voice_stt/stt/ingest_recording.py)
- **文字會議整理失敗。** `/meeting end` 先清除進行中的會議，再讀 Discord 和呼叫摘要器。後續步驟失敗時，同一場會議無法用原指令重試。 [文字會議](../voice_bot/src/meetings.js)
- **聊天保存與同步。** 文字記錄程序會保存可讀頻道的一般聊天；保留期限仍需由部署設定。Bot 離線期間發生的編輯和刪除可能留在本地舊紀錄。 [文字記錄](../text_bot/README.md)


## 管理者指定正式組長

在目標伺服器執行 `/team-setup leader:@成員`。這是一次性的可信管理入口，不經模型，不能用一般聊天自稱管理者代替。server owner 或 Discord `Administrator` 才能執行；`Manage Guild`、`LEADER_ROLE_ID` 與語音控制角色不授予正式團隊管理權。

啟動合併 Bot 後會註冊此 guild command；Discord 預設只向管理者提供，後端仍重新取得 guild／member／role 驗證，並在寫入前再次查驗。目標須為同 server 的人類成員且已完成成員審核。回覆為 ephemeral，不公開 ping，也不修改 Discord 角色或頻道 ACL。

成功寫入 `teams` 與組長的 `team_members`，回傳設定版本；其他正式成員由下述 P03 文字 logger 同步。事件與稽核在同一 transaction 保存，重播不重複修改，延遲舊事件不覆寫新設定。更換組長會停止對前組長的受限待送報告及其設定／轉達草稿相關交付，草稿標記 superseded，原文及歷史任務保留；舊確認不能在前組長恢復職務後重新套用。

此入口只設定正式組長，不啟用設定對話、任務 tools 或提醒排程。CLI 的 `configure-team` 是可信本機 bridge，從未註冊為模型工具或對外 API；它依賴 Node adapter 的 Discord 驗證，不能把本機任意執行 Python 的能力視為隔離邊界。Discord 驗權與 SQLite 無法跨系統形成原子交易，寫入前重驗可縮短權限變動競態，但不宣稱外部角色狀態可鎖定。


### 設定後查詢正式組長

設定成功後可 `@Project Assistant 組長是誰`（或 `/ask question:組長是誰`）。後端將當前 guild 的最小正式身分資料提供給問答路由，純身分查詢由後端固定文字呈現，不從聊天自稱或舊 AI 回答猜測，也不新增可任選 guild 的模型工具。

純身分回答保存時在同一交易內重新讀取最新設定；其他問答若生成期間正式身分改變，會拒絕保存並要求重新查詢。以正式管理入口設定或更換組長後，曾取得正式身分資料的舊回答保留原文但標記失效、退出記憶並停止待送（保守涵蓋混合問題）。既有正式身分設定不需重新執行。尚未設定時明確提示管理者先使用 `/team-setup`。這不授予任何來源權限，也不啟用其他任務工具。

### 正式成員同步（P03）

合併啟動器的 Python 文字 logger 沿用 `BotClient`，在 ready、resumed、guild available／加入時抓完整成員清單，成功後更新 `team_members`，只啟用目標 server 的人類成員。需在 Developer Portal 開啟 **Server Members Intent**；不需新增 key 或指令。Bot 已運行時須重新啟動文字 logger 才會載入這項功能。

成員加入與 raw member remove 事件共用 snapshot lock，取得鎖後以 REST 查驗最新資格，避免延遲的加入／離開事件覆寫新狀態。raw remove 不依賴 member cache。完整清單分頁失敗時不套用部分名單、不誤標其他人離開；Bot 被移出 server 時使進行中的快照失效並標記既有成員 left。查驗失敗保留最後已知資料並記錄警告，下一次連線／guild available 會重試同步，交付仍須即時 Discord 驗權。

離開者保留原文、任務、證據及首次觀測 `joined_at`，只更新 membership_state／left_at；重複事件不重置離開時間，重新加入清除 left_at。不自動換組長或任務主責。已離開者不可作為新任務主責／協作者，也不能以舊組長資格執行正式操作。

離開成員作為收件者／提問者的未送交付會暫停，claim、讀取交付內容及 begin 也會檢查已知離開狀態。重新加入不自動恢復舊交付；後續恢復入口仍由 P20 等 workflow 提供。Discord 發送已開始後才離開，仍可能收到該則訊息；若有 ACK 仍如實保存 sent，不把已送當失敗，失敗重試也不得清除既有暫停狀態。

同步只維護正式資格，不授予任何頻道 ACL，也不啟用自然語言任務 tools／排程。可在 log 搜尋 `Membership sync guild=... active=... left=...` 確認同步結果；此項新增 log 不包含成員名單或私人原文。

第一版「目前人類成員」包含仍在 membership screening 的人類帳號；這不放寬 `/team-setup` 對組長須完成審核的限制。Node 管理入口與 Python 同步無法跨 Discord／SQLite 鎖定；若人員恰於管理入口最後查驗後離開，DB 可能暫時仍是 active，直到離開事件／後續快照修正，交付仍由當下 Discord 權限攔截。同步失敗目前不啟動獨立 retry timer，須由下一次上述連線／成員事件重新查證，不宣稱一定即時收斂。

### 可信工具執行邊界（P04）

正式問答由後端建立不可變 ToolContext／ExecutionScope，綁定操作者、team、來源及可信事件，模型不能自填 actor／job／confirmation。每次呼叫先驗工具白名單、參數及情境；寫入需要穩定邏輯 slot 與 domain 原子去重，不能用每次不同的模型 call_id 去重。完整契約見 [tool-boundary-contract.md](../docs/tool-boundary-contract.md)。

目前仍只啟用 history tool，保留既有即時權限查驗；確認／scheduler 的 context 支援不代表真人確認入口、排程 worker 或 PTC 已啟用。無新增環境變數或 migration。

### 即時來源存取與交付範圍（P05）

正式AI讀取與記憶改用共用來源契約：allow／deny／unknown，分別區分使用者無權、Bot無權與無法確認；唯有完整授權才讀原文，成功讀取但沒有訊息才是NO_HISTORY。一個來源失敗不回部分授權集合，不提供隱藏名稱／數量。

正式Python adapter明確使用 `ChannelAccess(..., fresh=True)`：REST取得當前guild owner／角色定義、member、channel及thread parent，private thread再查指定成員是否加入（Manage Threads仍須有View Channel與Read Message History）。舊布林／viewer介面保留預設行為供既有standalone相容，不作新tool的授權入口；正式工具一律使用ToolContext的authorize_sources與read_history capability。

工具執行前重新取得精確來源grant，不能拿舊grant／模型宣告取代；Node outbox同樣重新取得guild／roles／member／來源，內容載入前與送出前各驗一次，unknown暫停，不降級允許，也不把private thread混入parent或跨來源公開發布。無來源artifact的拒絕政策保留，P10另接特定控制workflow。

可直接執行 `python -m meeting_ai.check_source_access --member-id 成員ID --channel-id 頻道ID`，只輸出decision與error_code，不讀原文／寫DB／發訊息／呼叫AI。完整PowerShell步驟、預期結果及本機／Discord驗證分列於 [P05驗證說明](../docs/p05-source-access-verification.md)。CLI不需重啟；Node交付政策需部署重啟載入。

權限查證採REST-only登入，不建立Gateway連線；同一次問答的記憶、工具驗權與history讀取共用一個延遲建立的client，結束即關閉。只重用連線，不快取角色／來源授權結果，每次仍查REST。舊cached ChannelAccess不可傳入正式來源gate。

### 可信來源證據與完整標籤（P06）

正式history在驗權後，以同一讀交易取得原始訊息及來源版本，記入請求獨立的provenance tracker；記憶衍生內容也保留完整來源。只引用A但讀過B時，回答保存／新建任務／草稿仍帶A+B限制，來源在生成後變動則新保存失敗，不讓模型刪改標籤。既有update_task的來源擴增仍待P18接入，不能提前註冊為模型工具。

證據capability從當次可信read receipt，或與Discord當次事件ID及actor相符的原始DB命令取得必要摘錄；來源／作者／內容digest與版本重驗後存source_refs。一般history排除刪除原文；已成立任務的必要證據保留，舊證據不能當成新指派原文。私人DM／interaction必要摘錄只透過可信controller的獨立介面存command_evidence，使用opaque ref關聯，不加入ProjectSnapshot或組長可分享進度；DM／確認UI仍待後續任務。

完整介面見 [P06契約](../docs/p06-evidence-contract.md)。可直接執行 `python -m meeting_ai.check_provenance` 重現五項合成驗證；只用臨時DB、不需key／網路／Bot重啟，成功為五個true、exit0。[PowerShell步驟與預期結果](../docs/p06-evidence-verification.md)。無新增migration或正式model tool。

### 工具模組與共用執行（P07）

`meeting_ai.builtin_tools`採固定ToolModule v1格式，history已由package loader載入；新模組不需改中央名稱清單。loader檢查strict schema、名稱、manifest與service版本，失敗不發布部分registry。當次仍受可信allowed_tools／actor／mode／capability及逐次來源驗權限制，正式啟用清單沒有新增任務工具。

共用loop序列執行，保留call ID／reasoning、呼叫次數與timeout上限；待確認、需釐清、queued或error就結束，不在模型裡等真人／交付。write service必帶P06 snapshot及由DB恢復的具名操作plan，resource結果／重播在進handler／模型前驗權並追蹤全部來源。私人受眾projection仍待P11，不用DM transport猜授權。

可跑 `python -m meeting_ai.check_tool_framework` 驗單檔載入、重試僅一筆任務、未授權零寫入、待確認停止、多輪結果回填；五項true／exit0。只使用臨時DB與假模型，不需key、網路或Bot重啟。[驗證步驟](../docs/p07-tool-framework-verification.md)／[組員開發說明](../docs/p07-tool-module-guide.md)。自然語言新工具路由、真正PTC與DM／真人確認由P08／P09／P11／P12後續接入。

### 自然語言路由（P08）

正式問答新增通用tools路由與依當次context產生的能力說明；不要求每種操作先讀history。問候／拒答／功能查詢不讀聊天或問答記憶，記憶在資料路由才驗權載入；可信metadata與QA保存仍使用DB。等待／queued固定呈現，一次write完成後結束，不能由模型次序分配下個plan步驟。

核心prompt更新為1.2.0、來源spec v1.3，歷史保存／記憶分離及until-ACK政策同步；正式QA保存loader實際版本與正文指紋。可跑 `python -m meeting_ai.check_routing`，五項true／exit0；[驗證與限制](../docs/p08-routing-verification.md)。此項不提前啟用P13設定工具，正式清單仍只有history。

### 正式PTC（P09）

設定 `TEAM_AI_TOOL_MODE=ptc` 後，啟動先用純合成API檢查模型／SDK，不支援就停止，不改direct。舊部署未設定則維持direct；可另設 `TEAM_AI_PTC_MODEL`。hosted program的function call共用P07 executor與scope／來源／plan，client不執行模型JS；program/caller/replay狀態每請求獨立。history已opt-in，其他module預設direct，沒有新增正式任務tool。

無網路驗 `python -m meeting_ai.check_programmatic_tools`（五項true／exit0）；SDK檢查 `python -m meeting_ai.check_ptc` 不代表模型支援。`--live` 才用key對固定常數function做小型API驗證；會消耗token、不讀專案DB或發Discord。已實測gpt-6-luna支援；啟用與完整判準見 [P09驗證](../docs/p09-ptc-verification.md)。本次未改正式.env或重啟Bot。
