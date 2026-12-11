# P04 Tool execution boundary

此契約供後端 adapter 與後續 tool handler 使用。P04 只建立執行邊界；正式 registry 仍只有 `get_current_channel_history`，不啟用 TOOL01–09、scheduler worker 或 PTC adapter。

## 可信情境與模型參數

`meeting_ai/tool_context.py::ToolContext` 保存 read_history capability、只讀正式身分 metadata、不可變 ExecutionScope、後端允許的工具名稱，以及驗證／操作綁定 callbacks。工具名稱須同時已註冊、列於當次 allowed_tools、符合 actor kind，才提供給模型或執行。它不是 Python 程式碼 sandbox；能修改後端或直接開啟 DB 的本機程式仍是受信任程式。

`ask_channel.answer_request` 只從 Discord adapter 的 guild_id／member_id／event_key 和後端計算的當前 source 建立 user scope。請求附加的 actor_id、actor_kind、source_ids、job_id、confirmation_event_id 不作授權輸入。模型問題文字與工具參數也不能建立 scope。

模型只填工具自己的業務參數，例如 title 或 task_id。executor 在 handler 前驗 JSON、schema、工具政策與保留欄位；巢狀偽造 actor／team／job／confirmation／operation／source grants、重複 JSON key、非有限數值均拒絕。業務內容如提及的 owner_user_id 仍需 handler 使用正式 service 驗證，不能只相信模型。

參數上限為64,000字元；溢位數字（例如1e400）、過深JSON及保留名稱的camelCase／大小寫變體同樣拒絕。這些限制不是文字內容審查：文字值提及某個欄位名稱，不會因此取得權限。

ExecutionScope 綁定 canonical guild／team、user 或 scheduler actor、可信事件、來源集合及可選確認／job 參照。來源集合是資料來源邊界，**不是即時 Discord ACL 許可**；P05／P06另提供共用即時驗權與可信來源證據。現有 history reader 的即時驗權保留。

P05已接入authorize_sources：source-bound工具每次取得完整三態結果，只有與execution.source_ids精確相符的allow集合可繼續，失敗或部分grant不呼叫handler／bind。結果不跨次快取；正式read_history與記憶讀取使用同一契約。Python／Node契約皆為decision、error_code、authorized_source_ids，deny／unknown不含部分來源。P06的可信內容證據另接。

正式問答只重用同請求的REST client，不建立Gateway或重用grant；原無scope相容context只能執行history，不能藉設定allowed_tools啟用其他未綁定來源的read handler。

P06已接入ProvenanceTracker與capture_evidence：由可信DB原文／事件建立receipt與SourceRef，不能讓模型自填證據、作者或provenance。後續新寫入handler必須把context.provenance.snapshot()傳入domain API，保存全體已處理來源與版本，而非僅引用來源；私人command_evidence原文不納入ProjectSnapshot。細節見[p06-evidence-contract.md](p06-evidence-contract.md)。

## User、確認與 scheduler

- `user_scope()` 只能由可信 Discord adapter／確認 controller 呼叫。既有確認事件從 DB 載入並核對 team、本人、pending 版本／digest、狀態與期限，不接受模型宣告 confirmed=true。真人確認入口仍待 P12。
- `scheduler_scope()` 只能由可信 worker 用 job ID 與持有的 lease token 呼叫；guild／team／來源／job 版本從 DB 推導。需 running、未過期且相符的 lease、已到期的工作、有效設定及任務版本。一般 user scope 不能帶 job 欄位。
- 每次 tool 呼叫前執行 check_execution；寫入綁定交易內再驗一次。確認失效、已知離開、來源失效、job／lease／版本失效時不執行 handler。寫入要求 active 正式成員，實際組長／主責角色仍由 domain service 在交易內判定。
- 無 ExecutionScope 的相容情境只沿用原本 read-only history capability，不能執行寫入。未同步到成員表的歷史唯讀使用者仍由既有 live Discord reader 驗證；已知 left 不允許透過正式 scope 執行。

## 操作識別與重試

後端為同一可信事件的各個邏輯操作分配穩定的非負整數 slot。key 綁 team、actor kind／actor、event_key、slot；不使用 Responses call_id，不把整則 message ID 當作所有操作共用 key，也不把 arguments 放進 key。

例如同一則訊息的兩筆指派分別使用 slot 0 與 1。重新執行同一筆仍沿用原 slot；模型重規劃後若對同 slot 改工具、參數、來源或確認參照，回 VERSION_CONFLICT，不能當作新的寫入。內容相同但不同 slot 代表兩個不同邏輯操作，不自動合併。

`team_storage/tool_operations.py::bind_operation()` 在既有 operation_requests 保存 `tool-binding:<key>`，將 slot 綁定工具、正規化參數及情境摘要。tool_name=`bind_tool_operation`、state=completed **只代表綁定動作完成，不代表業務寫入或 Discord 交付完成**。不保存原始模型參數或私人文字，只保存 digest 與操作 key。

寫入 handler 必須經 review 並宣告 retry_safe，將 `context.operation.key` 交給具備原子去重的 domain API，例如 assign_task 的 assignment_event_key。重試會重新驗權並重新呼叫該 API，原結果由該 API 回傳；共用層不快取或直接回放可能已失去權限的內容。若 DB 已提交但回覆丟失，再次使用同 key 不新增第二筆任務。

綁定交易與 domain 交易刻意分開，不在 SQLite transaction 內等待網路，也不重寫 TeamStore 既有交易。handler 若尚未具備 domain 原子去重，必須保持停用；retry_safe 是可信後端的契約聲明，不會把任意副作用自動變成 exactly-once。handler 失敗可能留下已完成的綁定，該 slot 只能以同內容重試；取消／新指示須使用新的可信事件或穩定的不同邏輯 slot。

重試結果遵守domain API的既有契約：assign_task沿用同一任務ID，若任務後來已異動，回傳當前任務資料，不保證凍結最初的整列snapshot；角色已變更則可拒絕重試。寫入尚未改變時，重試回傳同一結果。綁定digest不是匿名化或結果快取，不作獨立隱私保證；binding metadata目前不設自動清除期限。

Scheduler 重試可換 lease token；穩定 key／digest 不包含 lease 或 Responses attempt，但每次重試仍核對當下 lease。PTC 未接入；未來 P09 必須由可信 adapter 分配／恢復同一組邏輯 slot，再呼叫同一 executor，不能讓模型自填 slot 或 scheduler 身分。

目前ask_channel仍不啟用寫入。P07已提供tool_plan的持久化具名步驟與workflow namespace，v1寫入由DB恢復plan再解析slot，不能使用模型呼叫次序或外傳operation_index；P08再接可信workflow規劃。P22的scheduler寫入API還必須在自己的domain交易內再次檢查job／lease／版本；共用bind檢查不會跨交易鎖住外部狀態。

## 驗收與後續

本機合成測試使用正式 TeamStore 的指派交易，驗兩筆操作、DB reopen、併發重播、寫入後 timeout、同 slot 改內容衝突、偽造參數、跨人隔離、來源／確認／job 失效。測試依作者偏好留本機，不隨 PR 推送；實際 Discord／PTC API 驗收另記，不以離線測試代替。

P07已提供固定模組格式、loader／registry、統一結果DTO與範例接入，見[p07-tool-module-guide.md](p07-tool-module-guide.md)。P08再改自然語言路由與動態能力說明。正式Bot仍只啟用history，模組載入不等於當次獲授權。

已知left或已標記失效的source採fail closed，即使狀態可能尚未收斂也不忽略DB限制。P03的成員重新查證與live source discovery會修正狀態，失敗時等待後續成功同步；Node對ROLE_REQUIRED顯示正式資格尚未確認，對INVALID_EVIDENCE顯示來源紀錄不可用，不把兩者當成一般OpenAI故障。
