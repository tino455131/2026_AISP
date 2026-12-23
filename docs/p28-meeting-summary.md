# P28 TOOL03：會議結束後的背景整理

## 範圍與界線

- 對應 spec 3.3、AC01／AC02。模型**只**透過隊友的 `meeting_ai/meeting_tools/summarize_meeting.py`（PR #102，另案安裝，本 PR 不複製、不修改）詮釋會議；後端不讀任何語言內容，只驗證結構、證據 ID、作者、版本、角色與即時權限（P50）。
- 沒有任何公開的模型工具可以呼叫整理；整理只由持久工作觸發。

## 流程

1. **排入。** P27 結束會議時，若 Node 設定 `meetingSummary.enabled`（請求旗標 `meeting_summary`）且 `live_activation()` 成立（已安裝整理檔、`OPENAI_API_KEY`、`VOICE_BOT_TOKEN`、未設 `MEETING_SUMMARY_DISABLED=1`），`meetings.summarizing` 的 hook 在**結束會議的同一筆交易**（SAVEPOINT 內）寫入 `meeting_summary_jobs`。回覆只有此時才說「已排入背景整理」（封存在會議紀錄中，重放同樣誠實）。否則不排入，回覆說「這次沒有排入背景整理，尚未整理摘要或建立任務」。**沒有任何掃描歷史會議的程式**，重啟、升級或啟用都不會補整理舊會議。
2. **驅動。** `voice_bot/src/meeting_summary.js` 在既有 `startOutboxWorker` 迴圈每 3 個 tick 啟動一次 `python -m meeting_ai.meeting_summary_worker --one`：不被 tick 等待、同時只跑一個、逾時終止（租約較長，會自動恢復）。閒置時只做一次索引查詢。
3. **租約與重試。** `claim` 取得租約並計一次嘗試；失敗退避 60 s／300 s，最多 3 次；租約過期的工作可被重新領取，最後一次過期則標為 `failed`。永久錯誤（整理檔不存在或無效、會議過長）立即 `failed`。`failed` 時私訊組長（代碼，無會議內容）。
4. **處理。** `MeetingAnalysisRuntime`（兩次即時授權、重建快照、結構驗證）→ 規劃（純結構）→ 即時查證（主責是否為真人成員、主責的來源權限、組長與機器人授權）→ 以可信讀取路徑擷取被引用訊息為證據 → **一筆交易**：驗租約、重建並比對整個快照、確認組長與任期、逐項寫入、排入公開貼文與私訊、完成工作。交易內沒有任何網路 I/O。
5. **逐項規則。**
   - `assign`：請求者＝目前組長（同一任期）、依據訊息由該組長撰寫且在任期開始之後、主責為真人成員、期限在已確認時區解析為未來時刻、一則訊息一個候選 → `task_origin.commit_assignment`（共用任務服務）。主責來源權限不是 `allow` → 任務暫停（`awaiting_leader_decision`），**只**私訊組長。不符任一條件 → 待確認提案。
   - `propose_task`：`task_proposals.commit_proposal`（版本化、含出處，動作者＝主要依據訊息的作者）。
   - `reference_existing`：只列出，不重複建立；同一來源訊息已有任務（含已結案）或提案：不重複、不修改。
   - `change_existing_review`：**不會自動修改**。開啟 `task_changes`（預設，見第 17 項）時，符合條件者封存成 P53 提案，摘要貼文送出後在原頻道另發預覽，由現任組長按「核准變更」或「拒絕」；不符者只留一行中性釐清。關閉時只列出供組長審核，組長可直接在頻道明確指示。
   - `dismissed`：不建立、不列出。
   - 同一則訊息含多個候選：全部不寫入，列為需要釐清。
6. **貼文。** `queue_source_summary_in_transaction`（outbox 服務身分，每場會議一則，≤ 15000 字；超過 2000 字由 outbox 以附件送出）。公開貼文**不附任何來源或相關訊息連結，也沒有「依據」標示**（P57-B；模型指示也禁止在可見文字放網址），貼文長度超限時只縮短各區塊的列數；被引用的訊息仍都擷取為證據（資料庫內的出處）並綁在貼文上，下列過期檢查完全不變。貼文的 proof 同時封存來源的 `history_version`（編輯或刪除會使其遞增，一般新增訊息不會）：outbox 在領取、讀取內容與送出前（`delivery_authority`）要求來源版本仍相同，且每則被引用的訊息仍是未編輯、未刪除的當前訊息，否則停止送出。因此**來源中任何訊息（含未被引用、邊界以外的）被編輯或刪除**，尚未送出的摘要就會停止，不會公開過期內容；已完成的工作不會自動重新整理。只有整理工作產生的貼文會封存版本，其他會議貼文的檢查與先前完全相同。
7. **進度只在帳本。** `meeting_summary_jobs` 是唯一的進度權威；`meetings` 列在結束後完全不動（狀態維持 `ended`，版本不變：分析快照釘住該版本，`schema.sql` 的 `meetings_version_bump` 也不允許無版本遞增的更新）。
8. **私訊通知。** 主責無來源權限而暫停的任務、以及整理最終失敗，只私訊目前組長（`purpose='leader_report'` 的 DM，**沒有** `meeting_id`——每場會議一則公開摘要的唯一索引 `one_meeting_summary` 專屬於公開貼文；proof 綁定工作、會議、組長任期與來源版本）。組長異動會使未送出的通知失效；來源被編輯／刪除也一樣。公開貼文對暫停的任務與一般提案使用同一種中性的「待組長確認」說法，不含任何權限、風險、暫停或提醒的線索，也不承諾提醒。失敗代碼只接受固定格式的識別字，其餘一律顯示為 `ERROR`；公開貼文從不顯示代碼。
9. **提交時再檢查期限。** 期限在查證時解析為未來時刻，交易提交時若已過期，`assign` 降為待確認提案（期限留空），不會建立已逾期的任務。已存在的提案（同一來源訊息）依其真實內容回報，不會被模型的新說法覆寫；已處理過的提案只列在「已有的任務」，不會復活。

10. **輸出契約 v2：人員只以結構引用（P57）。** 摘要與決議不再是純字串，而是片段陣列 `summary_parts`、`decisions[].parts`；每個片段 `{text, person_ref}` 恰有一個非 null。`person_ref` 必須是該快照 `people` 的精確 ref（作者或被 `<@id>` 提及者），後端以綁定的可信 Discord ID 印出 `<@id>`（手機上顯示為名稱）；貼文傳送時 `allowedMentions: none`，不會通知任何人。`text` 片段只當作不可信的惰性文字：可含前後空白以銜接人員片段，但**不得含 `<@`**（原始提及一律視為結構錯誤）。後端**不**在文字中搜尋、比對或取代 `u2` 之類的代號或人名（那是語言判讀）；以提示（插件指示）要求模型一律使用 `person_ref` 片段、不得在任何文字寫出代號、提及或數字 ID。v2 沒有並存的純文字 `summary`／`text` 欄位，避免兩份內容。
    - 正式環境只接受當前版本（`CONTRACT_VERSION=3`，給模型的 `ANALYSIS_SCHEMA` 只有 v3；已發行的 v1、v2 形狀只在 `legacy=True` 原樣接受，不升級、不降級、不用於正式路徑，其項目 `commitment` 為 None，永遠不會成為明確指派）；格式錯誤的 v3（兩者皆有、皆為 null、未知 ref、多餘或缺少欄位、舊字串欄位並存）整份拒絕，不會退回 v1 解讀，工作依既有規則重試後失敗。`validate_analysis(..., legacy=True)` 只供舊測資與既有資料的 v1（純字串）相容，不在正式路徑使用。
    - 公開貼文改為手機友善：標題、`開始：`、`結束：`（團隊當地時間）各一行，接著一行狀態計數（已建立／待確認／已有任務／待審核異動／需釐清，零不顯示）。
11. **開始／結束回覆。** 分行顯示開始、結束時間（團隊當地時間，不含原始時刻）。排入背景整理才說「已排入背景整理」（封存於會議紀錄，重放一致）；沒有排入時說「這次沒有排入背景整理…尚未整理摘要或建立任務」；開始時只提示下一步（討論結束後請組長告訴我結束會議），不預告是否整理。回覆不再使用「目前只記錄會議的開始與結束」。

12. **承諾程度、未定案結論與未解決問題（P58，契約 v3）。** 全部由模型以結構表達；後端只驗證結構、列舉值、證據與精確索引，不讀任何措辭、不在候選之間挑選。
    - `items[].commitment`：`assign`／`propose_task` 必填 `explicit｜volunteer｜tentative｜unclear`，其餘 kind 必為 null。**只有** `assign` 且 `commitment=explicit`，並通過原有全部檢查（目前組長同任期、依據訊息由組長撰寫、主責為真人成員、期限在已確認時區為未來、一則訊息一個候選）才會經 `task_origin.commit_assignment` 建立任務；`volunteer／tentative／unclear` 即使欄位齊全也只成為 `task_proposals` 提案（結果追蹤記錄 `NOT_EXPLICIT`）。沒有另一套任務狀態或指派路徑。
    - **被問題連結的項目不建立任務。** 規劃時只看精確的 `open_questions[].item_index`：被連結的 `assign` 即使 `explicit` 且欄位齊全，也只成為待確認提案（原因碼 `OPEN_QUESTION`，貼文註明「尚有未解決的問題」）；沒有連結的問題不影響任何項目，不比對問題或訊息文字。候選時間不會成為任何任務或提案的期限。
    - `decisions[].status`：`decided` 才列在「決議」；`tentative` 列在「討論中（尚未定案）」。
    - `open_questions[]`：`parts`（P57 片段，人員只用 `person_ref`，印出不通知）、`candidates`（最多 4 個，各有 `parts` 與選填 `deadline_local`，只是候選：不會套用到任何項目，貼文明說「尚未套用到任何任務」）、`evidence`（真實的 `line` 與該行真正作者）、`item_index`（選填，精確整數、對應一個非 `dismissed` 的 item，且與該 item 至少共用一行證據；布林、浮點數、字串、越界、無共同證據一律拒絕）。**沒有收件人欄位**（不得有 `target_user_id`），問題屬於這場會議與其來源；不自動提問任何人。除了顯示在貼文，也由 P59 寫入有版本的問題帳本（見第 13 點）。
    - 結果追蹤（job result，僅結構）：`decisions`（已決議數）、`tentative`、`questions[{item_index, lines, candidates}]`、`reasons{item index: [codes]}`；不含任何會議文字。
    - **離線評估流程。** ① 固定一份對話（含自願承擔、尚未定案的建議、有歧義的時間、簡短回應）；② 以同一份 `inputs.model_input()` 錄下三種相反的結構化輸出（保守：volunteer＋tentative 決議＋問題；明確：explicit assign；標錯：assign＋volunteer）；③ 驗證輸入逐字相同、後端依各輸出原樣處理：保守與標錯都不產生任務、明確（且通過檢查）才產生任務、候選時間不改變任何項目的期限；④ 對真實模型只做人工抽樣（不入自動測試），記錄其 JSON 與貼文以便比對指示；⑤ 指示改動後重跑 `python -m meeting_ai.meeting_tools.acceptance [--candidate …]` 與 `python -m meeting_ai.check_meeting_summary`。測試中的對話文字只是餵給腳本化模型的 fixture，後端不讀。
    - OpenAI strict schema 的巢狀深度為 5 層（open_questions→候選→片段），仍在供應商上限內；實際相容性仍須以真實呼叫確認，不接受時工作會誠實失敗並私訊組長。

13. **持久的會議問題（P59）。** 模型的 `open_questions` 在**同一筆提交交易**中與貼文、提案一起寫入 `meeting_questions`／`meeting_question_evidence`（任何拒絕都整筆回滾）：
    - 歸屬與內容：`team + meeting + source`、穩定 id（`meeting_questions.question_id(team, meeting, ordinal)`，與任何文字無關）、P58 的問題片段與候選（人員只存後端綁定的可信 Discord ID）、真實擷取的證據（`source_ref_id` + 作者，由外鍵保證存在）、`version`、`status`（`pending｜resolved｜dismissed`），以及**選填的精確提案連結**（只在被連結的 item 實際產生或已有提案時才填；不連結任務）。**沒有 `target_user_id`、收件人或預設權限**；候選（含候選時間）只是惰性資料，不會被自動套用或選擇。問題不建立任務、不改任務、不複製任務狀態；任務與提案仍只在既有系統。
    - 重用 P56：描述子 `adapter='meeting', kind='question'`（`pending_clarification.register`），`epoch`＝任務結束時的 `teams.version`。有效狀態 `stale`（**不寫入**，讀取時推得）：領導人 epoch 不同（含 A→B→A）或任一證據訊息被編輯／刪除；過期的問題只回傳 id／版本／狀態，不含內容，也不可作答。**同樣的條件對所有狀態都成立**：已結束（`resolved｜dismissed`）的問題在 epoch 過期、任一證據被編輯／刪除、沒有證據、來源不是 `present`，或選填的提案連結已不只存在於這個來源時，也只回傳 id／版本／狀態（不含內容與提案 id），歷史資料仍保留在資料表。來源不存在或非 `present` 時讀取整個被拒絕。
    - 提案連結只接受「同一團隊、唯一來源就是該問題的來源、且與問題證據共用起源訊息」的提案（`persist` 與每次讀取都檢查）；不會透露其他來源。產生問題的一方在同一交易內先用同一個連結規則（`meeting_questions.link_provable`）預檢：連結不能證明（例如既有提案只含別的訊息，或存在於其他來源）時，問題改為**不連結**保存，不中止整個摘要工作、也不外洩其他來源的 id。冪等綁定包含會議、來源、epoch、提案連結與內容：同一序號以不同連結或 epoch 重播一律 `VERSION_CONFLICT`。
    - 存取：`meeting_questions.read(store, scope, grant, meeting_id)` 與 `answer(store, scope, grant, question_id, expected_version, 'resolved'|'dismissed')` 都先要求針對該來源的即時 `SourceAccessResult`（在任何資料庫讀取之前），再要求目前組長；答覆以 `version` 做 CAS，已結束的問題不可變（資料庫觸發器）。作答只關閉問題，不產生任何任務效果。沒有新的公開工具，沒有自動提問、確認或提及（後續情境屬 P60 以後）。
    - 證據邊界：被儲存問題的證據行在擷取時優先於決議連結；超過 `MAX_CAPTURED` 而未擷取證據的問題整個不儲存、也不顯示（結果追蹤 `questions_dropped`），不會半套保存。
    - 同時補上既有缺口：`task_origin.commit_assignment` 驗證過的 `meeting_id` 現在會轉交既有任務寫入器，**只**寫入這次新建任務的 `tasks.meeting_id`（標籤，不是身分或去重鍵；重播不會編輯或補標既有任務；不回填）。非會議的指派不變。

14. **共用工作脈絡（P60，唯讀）。** 公開頻道、同一來源、真實的 Discord 訊息事件（`event_key == 'message:'+message_id`，非 DM、非私訊回退、非 slash）在 `_task_state` 的**同一次即時授權**之後，多讀一份 `state.work_items`（`team_storage/work_context.read` → `conversation_context.build_work_state`；沒有新工具、沒有任何寫入，也不宣稱寫入）：
    - 內容：最近 3 場**已送達**的會議整理（`deliveries.state='sent'` 且有 provider message id、送到這個頻道、未被取代／刪除／失效，機器人自己的貼文若在 Discord 被刪除也排除）；開啟中的提案（會議與直接提出的，只限只存在於這個來源者；標題、主責、當地期限、缺少欄位、狀態、主責是否仍為現任成員）；待回答的會議問題（沿用 `meeting_questions.read`：現任組長、epoch／證據／連結有效）。各上限 3／12／12，超出或被省略時 `complete=false` 並附提示。**明確回覆的項目優先且不受 12 的上限限制**（最多 24）：回覆的單一提案預覽、或回覆的那場會議的提案與問題先讀、先列，但仍通過同樣的可見範圍、來源與證據檢查。回覆的預覽已過期或已結案時只顯示 `reply: {state: stale}`，不選任何項目，**不會改指向較新的提案**。已授權的 `meeting_questions.read` 發生預期外失敗時，問題清單標為不完整（不透露它本來會有什麼）；只是角色／權限被拒則什麼都不提示。
    - 可見範圍：提案只給提案者或現任組長（同提案指令）；問題只給現任組長（非組長看不到、也沒有任何提示）；提案的任一證據訊息被編輯或刪除即不列出。最後會重讀 epoch、組長、來源 `history_version`，中途改變就整份不給。拒絕、非成員或權限失效時不給任何東西；其他失敗只回報「名單不完整」，一般回答不受影響。
    - 會議整理**文字**只在兩個條件都成立時給：貼文的送出 proof 仍有效（`delivery_authority`：來源版本未變、被引用訊息未編輯／刪除），且工作結果帶 `post_format = 2`（P57-B 起的無連結貼文）並與貼文的 `content_digest` 相符。較早的貼文（沒有標記）**不剝除、不解析**，只提供結構事實，`summary` 標為 `unavailable`。（P68）每一場列出的會議（最多 3 場）各自驗證，**文字共用同一份 2500 字額度**（`conversation_context._shares`，無新工具）：使用者 Reply 的那一場優先、完整給出（至多整份額度）；其餘由新到舊，先各保留至少 300 字的短摘錄，剩餘額度再依序補給；被截斷者標 `truncated`，額度用完而沒有文字者標 `omitted_for_size`。整份區塊超過 7000 字時先拿掉較舊的文字，再拿掉所有文字，最後才依序省略尾端項目（被選的永遠最後）並標 `complete=false`。額度不擴大任何授權：每場文字仍各自通過上述 proof 與標記檢查。
    - 回覆選擇：只比對使用者 Discord 回覆的訊息 id 與**已 ACK 的機器人訊息** `deliveries.provider_message_id`（會議整理貼文，或既有 `task_focus.reply_focus_in` 的單一提案預覽）；證據 ref、使用者訊息 id、重複或無法對應的 id 一律不選。選到某場會議時只標記該場（`selected`），其他會議的問題不被假設屬於它；提案與連到它的未解決問題（`open_questions`）一併呈現。
    - 傳給模型的只有不透明 ref（`wm`／`wp`／`wq`＋序號）、<@id> 標示、當地時間與事實欄位；team／source／proposal／meeting／delivery／provider id 都不出現。釘住（團隊、本人、來源、項目 id 與版本、epoch、history）放在**專屬的 `WorkPins`**（與任務 `CandidatePins` 分開，各自清除），回覆送出前和任務 ref 一起以精確 token 移除。所有標題與文字標為未受信任、候選時間只是候選、不是授權。
    - 驗證：`python -m meeting_ai.check_work_context`。
15. **自然語言管理提案（P61）。** 同一個公開頻道訊息事件（P60 的條件，另需 P15 解析器、指令擷取與即時成員查詢）多註冊兩個原生工具，來源（會議整理、直接提出）共用同一套服務；提示與 `capabilities` 都由同一份請求工具清單產生。DM、slash、機器人、非訊息事件都不提供。
    - `list_proposals`（唯讀，空參數）：依當下資料重讀並以後端文字列出：來源（會議／直接提出）、標題、主責、當地期限、還缺什麼或「資料齊全，待組長確認」、是否尚有未解決的問題（`meeting_questions.pending_blockers` 的精確證明，不含內容）、名單是否完整。不含連結或內部 id。
    - `manage_proposals`（寫入，必須是本輪第一個也是唯一的工具）：`actions` 1–5 項，每項 `ref`（只能是 P60 `wp` ref，經 `WorkPins` 重新授權／驗證版本與組長任期後才換成提案 id 與版本）、`action`（`update｜approve｜dismiss`）、`title`／`owner_mention`／`deadline_local`（皆可為 null）、`resolved_questions`（要一併結案的 `wq` ref，預設 `[]`）。一個提案一則訊息只能一個動作（重複者逐項拒絕）。語意（哪個提案、要不要核准、日期換算）全由模型決定，後端只驗證結構：新主責必須是這則訊息裡的 `<@id>` 提及，並經密封的 P15 解析器（即時成員查詢）解出；期限是 `deadline_local`，由解析器依團隊已確認時區換算且必須在未來。
    - 權限：`approve`／`dismiss` 只有現任組長；`update` 為提案者或現任組長（沿用既有服務規則）。核准另需：欄位齊全、**期限在交易內以資料庫時鐘判定仍在未來**（原本的或新設的期限已過一律拒絕，回報「期限已過」，不會產生逾期任務）、最終主責即時為真人成員、主責的來源權限（沿用暫停語意，公開文字不洩漏）、沒有「仍有效」的連結問題：`meeting_questions.blocker_rows` 在交易內重證（與有限的 P60 內容無關，只回報數量），只有 `resolved_questions`（P60 已列出的 `wq` ref，釘住 id 與版本）**恰好涵蓋全部仍未解決的問題**才通過，並由共用的 `answer_in_transaction`（CAS）在同一個交易內結案；單靠布林、缺漏、過期或隱藏的問題一律拒絕（只說還有幾項，不洩漏內容）。駁回提案時同一交易內把連結問題標為 `dismissed`，不留幽靈問題。
    - 後端範圍：本次明確回覆的結果（`WorkPins.selection`，P60 的 `reply`）也由後端強制：過期的預覽 → 所有動作拒絕（不改指向較新的提案）；回覆某個預覽 → 只能處理該提案；回覆某場會議整理 → 只能處理該場的提案；另核對 ref 的 `history` 與目前來源版本。名單不完整時工具仍可用，只對 state 內已列出且所指唯一的提案生效。
    - 一個動作＝一個交易（`team_storage/proposal_actions.py`）：更新用既有 `task_proposals.apply_update`、駁回用 `apply_dismiss`、任務用 `task_origin.commit_proposal_assignment`（與 `commit_assignment` 同一個持久化路徑與同一個精確識別碼重複規則）再 `promote_in_transaction`。核准＋補欄位是原子的：任何拒絕都整筆回滾，不會留下半套更新；同一則訊息的各動作互相獨立，逐項回報（含部分失敗），絕不新建提案、也不重複建任務。
    - 任務身分＝提案**自己的原始訊息**（`candidate_key`，可以是成員寫的），指令證據＝組長本則訊息；成員的證據從不被當成組長指令。因此一則訊息核准多個提案會各建一個任務，同一個原始訊息之後的對話指派或會議整理（`commit_assignment`）會重播／衝突而不是再建一個；沿用提案的 `meeting_id` 標籤。
16. **主動釐清（P62，共用經紀＋來源轉接器）。** 契約 v4 為每個 `open_questions` 多一個 `ask={route: speaker｜leader｜team｜none, line}`（v3 照舊可用，installed TOOL03 不改；`Services.proactive` 開啟時由後端把 v3 請求換成 v4 請求，`MEETING_QUESTION_ASKS=0` 關閉）。`speaker` 的人必須是該問題證據行的真正作者（可信快照綁定，非模型 id）；發言者就是組長時改問組長本人。
    - 分層：`team_storage/question_asks.py` 是來源無關的經紀（階段、角色、草稿、證明、重播、按鈕、鉤子），只透過 `question_sources.py` 的轉接器（今天只有 `meeting`：plan／subject／live／close）取得來源事實；表 `question_asks`（migration 008）以 `source_kind`＋`subject_id`＋原貼文 `anchor_delivery_id` 綁定，會議專屬的硬 FK 是可為空的 `meeting_id`／`meeting_question_id`。沒有新排程：原貼文被 Discord 確認送達（`finish_delivery` 的 ACK 鉤子，SAVEPOINT 內，任何失敗都不影響 ACK 與摘要）才開始，沿用既有 outbox／proof／`leader_report`／`announcement`（證明種類 `question_ask`）。
    - 流程：`speaker`＝私訊提問（帶「不回答」按鈕，同時是 Node 辨識的結構標記）→ 本人以 Discord Reply 回覆該則已送達訊息 → 只給本人看的原文預覽＋兩個按鈕 → 本人按「分享給組長」才私訊組長（原文、不改寫）；`leader`＝私訊組長；`team`＝先私訊組長預覽公開全文，按「發到原頻道」才以回覆原貼文發一則公開訊息，取消則不發。獨立問題組長可按鈕結案／略過／稍後；連到提案的問題只能在原頻道用自然語言交給 P60/P61 處理（`resolved_questions`），私訊內容不進任何公開脈絡，也不自動套用到任務。
    - 每次送出、點擊、回覆都重驗：階段與期限、組長＋任期、成員、原貼文仍是已送達且未刪除的那則、問題仍是釘住的版本且所有證據現行、連結提案未變更或結案，以及文字等於後端重新產生的內容；失敗只給固定回條。回覆在自己的編輯／刪除事件之後才被處理時以墓碑拒絕；私訊被刪的提問／同意訊息使該詢問結束。Discord 明確拒絕（50007）且沒有任何未知嘗試才停止詢問並私訊組長固定通知（無引用）；沒有任何公開備援。Node（`question_ask.js`）只做 Discord 事實：點擊者與機器人的即時成員／來源權限，且只有帶 `qask:` 標記的訊息才進詢問流程（team-confirm／task-progress／無標記訊息維持原路徑）；已標記但查不到、未確認送達或重複的回覆一律失敗關閉，不進一般私訊、記憶或模型。
    - 冪等：每個動作的鍵＝`<指令訊息鍵>:<提案 id>`（`task_proposals._prepare(slot=…)`，舊呼叫者鍵不變）。同一事件再送達時，`recorded` 在**任何模型呼叫之前**重播已儲存的回條（整批都成功時文字與原回覆完全相同；只有一部分時保留原序號並明說「沒有列出的項目沒有被處理」），且重播前需要**新的即時授權**與目前的角色檢查，而且是**整批全有或全無**：批次紀錄（第一個成功動作寫入、不可改）保存當時是否為組長與任期（epoch）；組長批次要求現在仍是同一任期的組長，其他人要求每一列都是自己提案的更新，任何一列不符就整批拒絕（不會只顯示剩下的子集）；任一請求中只要有提案動作可能已提交（含被取消的交易），回覆路徑一律用既有的 `TASK_CHANGE_UNCONFIRMED`，不給重試建議、不產生新的模型文字（`TaskBinder.proposal_inflight`／`proposal_committed`，提交後黏著，型別化回滾才解除進行中）；（授權、角色檢查失敗或紀錄讀不到時一律回類型化失敗 `PERMISSION_UNVERIFIED` 且**不準備任何回覆**——同一事件的 `prepare_reply` 會交回舊的已儲存文字，所以必須繞過；不含標題、不說「已處理」、不重送舊訊息、也絕不改走模型。授權與角色都通過時，已快取的原回覆照舊交回）。同一則指令的第一個成功動作還會綁定整批內容的摘要（已解析的提案 id、動作、值）：另一個處理程序對同一則訊息送出不同的批次（例如崩潰或競爭後模型換了目標）會被拒絕，不會對其他提案動作。任務身分的共用尾段是 `task_origin._finish`（`commit_assignment` 與 `commit_proposal_assignment` 同一份程式）。
    - 驗證：`python -m meeting_ai.check_proposal_tools`（真實 P28 管線＋真實工具註冊＋真實服務；混合批次、角色、偽造 ref、原子性、問題阻擋、主責存取、撤權、重送、直接提案預覽）。未涵蓋：以預先存在的同原點任務觸發 `existing_task` 的專用案例（共用 `find_task` 規則，行為與 `commit_assignment` 相同）。
17. **會議中的任務異動走 P53（P63）。** `change_existing_review` 不再只是列出：`Services.task_changes` 開啟時（`MEETING_TASK_CHANGES=0` 關閉，回到只列出），每一項符合條件的異動在**同一個提交交易**裡由 `task_change.stage_in_transaction` 封存成一份 P53 提案（`stage_change` 只是它的薄包裝，舊指令的 id 與行為不變）；沒有新的任務寫入器、決策系統或 migration，核准仍是原頻道按鈕 → `act_change` → TOOL06 共用變更核心，點擊時照舊重驗現任組長／任期／任務版本／即時授權。
    - 提案人＝引用行的真正作者（可信快照綁定；不以組長代替發言的成員）。該作者必須在該異動證據中**只有一則**自己的訊息（否則視為不明）、是現任組長或該任務的現任主責（其他人只得到不含任務資訊的中性釐清）、即時為真人成員且有來源權限；改派的新主責必須由提案人自己的那則訊息實際提及（既有的 `<@id>` 結構檢查）。任務與版本取自可信 pin，期限只用結構化 `deadline_local` 以已確認時區經既有 helper 轉 UTC；後端不讀訊息文字。
    - 以下一律不暫存，只在摘要中留一行**不含任務／人名／數值**的中性釐清：模型連結了未解決問題的項目、同一場會議對同一任務有多項異動、缺少提案人自己的明確證據、角色或授權不符、證據／任務／版本已過期或被編輯、值不合法（與直接指令同一個 `change_values`）、同一則證據已被直接指令或另一份提案處理（`task_changes`／已封存提案，以訊息 id＋任務 id 判斷）。個別項目在 SAVEPOINT 內失敗只影響該項，其他異動、任務、提案與 P62 照常。「已處理」的判斷在 `stage_in_transaction` 內（重播之後），所以兩個入口（會議、頻道 `propose_task_change`）無論先後都不會對同一則訊息＋同一任務產生第二份提案；同一則訊息的**不同**任務不受影響。每位提案人／新主責的即時查詢各自獨立（有界並行、逾時）：單一查詢失敗只讓需要它的異動成為中性釐清，不會讓整場會議重試；取消不被吞掉。
    - 提案 id＝`(會議, 證據訊息, 任務)` 的穩定 key，與模型的項目順序／index 無關；沿用 P53 的 6 小時 TTL。每項一則**獨立**的預覽（`purpose=announcement`，證明種類 `task_change_preview`，**不帶 `meeting_id`**），只在原頻道、且**只在摘要貼文被 Discord 確認送達後**由 `finish_delivery` 的 ACK 鉤子（SAVEPOINT 內，失敗不影響 ACK／摘要／P62）排入，回覆該則摘要；之前不存在任何可被領取的預覽，因此不會被提早領取而永久停止或餓死。摘要在「待組長審核的異動」只寫**一次**「請組長在各項變更預覽按『核准變更』或『拒絕』」，不逐列重複、不宣稱已送出；不暫存的項目依類型合併成帶數量的中性行。每次領取／內容／開始都由 `verify_preview` 重驗封存、固定文字、錨點貼文、同一任期的組長、任務／來源版本與提案證據；失效則由既有 outbox 停止。
    - 驗證：`python -m meeting_ai.check_meeting_changes`（真實 `run_one`、真實 outbox 領取／內容／ACK、真實 P53 `inspect_change`／`act_change`；多項、混合、版本、權限、重試、舊行為）與既有 `check_task_change`／`check_meeting_summary`／`check_question_asks`。

## 設定

| 項目 | 說明 |
|---|---|
| `MEETING_SUMMARY_WORKER=0` | 關閉 Node 驅動與排入（預設開啟）。 |
| `MEETING_SUMMARY_DISABLED=1` | Python 端停用開關。 |
| `MEETING_SUMMARY_MODEL`、`OPENAI_API_KEY` | 沿用既有模型設定；Responses API、strict JSON schema、`store=False`。 |
| `DISCORD_GUILD_ID` | 只處理設定的伺服器。 |

## Migration

`team_storage/006_meeting_summary.sql`（只新增、有 checksum）：`meeting_summary_jobs`（不可刪除、身分不可改、結束後不可變）。
`team_storage/007_meeting_questions.sql`（P59，只新增、有 checksum、不回填）：`meeting_questions`、`meeting_question_evidence`（不可刪除、內容不可改、只有 `status`／描述子／`version` 可前進一步、結束後不可變）。`migrations.VERSION=7`。

## 已知限制

- 待確認提案的澄清目前列在貼文並說明組長可直接在頻道指示，尚未提供單筆可回覆的預覽。
- 對既有任務的異動只能對「整個歷史都在該會議來源」的任務暫存為 P53 提案；其他任務與不符條件者只留中性釐清（`MEETING_TASK_CHANGES=0` 時只列出）。
- 為了最大的供應商相容性，傳給 OpenAI 的 schema 只拿掉 `minLength`／`maxLength`（`wire_schema`，只在線路上）；插件使用的 `ANALYSIS_SCHEMA` 原物件不變，後端 `validate_analysis` 仍嚴格驗證所有長度與結構。其餘關鍵字是否被接受仍需實際呼叫確認；不接受時工作會誠實失敗並私訊組長。
- 來源版本一旦因任何編輯／刪除改變，尚未送出的摘要會停止且不會自動重做；組長需要時請在頻道重新說明（本 PR 不新增重新整理指令）。
- P60：同一個原因（來源版本改變）也讓已送出的整理貼文不再有「有效 proof」，其**文字**就不再提供給模型（提案與問題仍各自依證據檢查）。P60 的工作脈絡本身只讀；目前可用的 P61 僅限同一個公開來源的訊息事件（頻道提及或回覆），以自然語言列出、補欄位、核准與駁回提案（見第 15 點）；DM、slash 與自動追問（P62）不在其內。
