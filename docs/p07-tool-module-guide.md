# P07：新增一個 tool 模組

## 先跑一次

在 repo 根目錄執行：

```powershell
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_tool_framework
$LASTEXITCODE
```

五項 `true`、最後為 `0` 就通過。只用臨時合成 DB；不讀 `.env`、不連 Discord／OpenAI、不需重啟 Bot。完整判準見 [驗證步驟](p07-tool-framework-verification.md)。

## 組員交什麼

共用 service 與依賴已具備、package 已核准的前提下，只交該 package 內的一個 `.py` 模組。不必修改 Discord 入口、`ask_channel.py` 或 registry 名稱清單。

可照寫的完整範例是 [count_discussion.py](../meeting_ai/tool_examples/count_discussion.py)。`meeting_ai.tool_examples` 是開發範例 package，沒有加入正式問答的允許清單。正式 package 目前為 `meeting_ai.builtin_tools`，只啟用既有 history 工具。

```python
from meeting_ai.tool_contract import Tool, ToolArguments, ToolModule, ToolResult

class Arguments(ToolArguments):
    topic: str

async def handler(context, args):
    rows = await context.read_history()
    return ToolResult('completed', {'matched_count': sum(args.topic in r['content'] for r in rows)})

TOOL = ToolModule('count_topic_messages', Tool(
    '計算目前頻道中包含指定討論主題的文字筆數。', Arguments, handler))
```

這段範例只供開發說明，未另外註冊。工具名稱需為英文 `snake_case`，最長 64 字元；每個模組必須匯出 `TOOL`。handler 必須為 `async def handler(context, args)`，回傳 `ToolResult`。

## 載入與可用是兩件事

```text
後端選定 package → 掃描頂層模組 → 驗 manifest/schema/service 版本
→ 建立不可變 registry → 依可信 context 篩選本次工具
→ 共用 executor 重驗 → handler → service → 統一結果
```

`load_registry('approved_package', service_versions={'service_name': 1})` 掃描 package 內所有非底線開頭的頂層模組；不遞迴載入子 package。可用 `base=existing_registry` 加到共同基線，不需列出既有工具名稱；service_versions須包含基線與新增模組所需版本的聯集，重名仍拒絕。缺 `TOOL`、import 失敗、不相容 contract／service 或無效 schema 都會讓本次載入失敗，不發布部分 registry，也不覆寫既有 registry。

Python 模組是經 review 的可信程式，import 會執行程式碼。package 名稱只能由後端部署設定，不接受使用者／模型傳入路徑；這不是執行不可信程式的 sandbox。

| 模組欄位 | 契約 |
|---|---|
| `ToolModule.contract_version` | 目前為整數 `1`；不相容版本拒絕 |
| `name`、`description` | 唯一英文名稱與明確用途；描述不能授予權限 |
| `arguments` | 繼承 `ToolArguments`，strict 且禁止額外欄位 |
| `handler` | async；只使用允許的 context capability／共用 service |
| `effect` | `read` 或 `write`；write 另需 `retry_safe=True`、具名 plan、provenance 及 service |
| `actor_kinds` | `user`／`scheduler`；一般使用者不能自填 scheduler 身分 |
| `requires` | 如 `(('task_assignment', 1),)`；載入及執行都核對版本 |
| `modes` | 預設只允許 `direct`；`ptc` 須明確宣告並於P09接入驗收，不能因載入就開啟 |

載入成功後，仍須符合後端 `allowed_tools`、actor、mode、service capability、scope 與來源驗權。正式角色由可信 controller 篩選允許清單，並由 domain service 在寫交易內再次驗證。組長身分不增加來源權限。未有可信 scope 的舊 context 只能沿用 history。

執行端也核對service effect：read模組不能取得write service，write模組至少有一個write service。loader的service版本表只驗版本；實際service capability與effect在當次context篩選及執行前驗證。

## 參數與結果

schema 只包含使用者要操作的內容，例如工作標題、主題、task ID；權威資料來自 context。所有欄位都必填，選擇性內容用「必填但允許 `None`」，不用 Python default 隱藏省略值。巢狀model也必須strict且禁止額外欄位；不接受無界 `dict`、欄位alias、computed field或自訂field/model serializer作為模型參數，避免schema名稱與後端欄位／plan digest不同。

loader 採保守 JSON Schema 子集：object／array／primitive、local `$defs`／`$ref`、`anyOf`、enum／const 及基本長度／數值限制。未知關鍵字明確拒絕。每個 object 都須 `additionalProperties=false` 且 `required` 包含全部 properties，依據 [OpenAI strict function calling](https://developers.openai.com/api/docs/guides/function-calling)。本機 schema 驗證不代表任何模型／API 的實際支援驗收。

保留欄位見 `meeting_ai/tool_arguments.py::RESERVED_ARGUMENTS`，包含 actor、team、guild、context、source_ids、confirmed、job、lease、operation、plan、provenance、evidence、services、mode 等。大小寫、camelCase／底線變體及巢狀欄位都會檢查；重複 JSON key、NaN／Infinity、過大參數也拒絕。

| `ToolResult.status` | 行為 |
|---|---|
| `completed` | 回填結果，模型可繼續回答或請求下一個允許的工具 |
| `needs_clarification` | 結束本輪，交給 controller 釐清 |
| `awaiting_confirmation` | 結束本輪，等真人確認事件 |
| `queued` | 結束本輪，不在模型中等待交付完成 |
| `error` | 結束本輪，只含安全錯誤碼，不含 exception 原文 |

外部 envelope 固定為 `status`、`data`、`error_code`；`resource_ids` 是內部來源追蹤參照，不送給模型。結果必須可序列化，總長最多 64,000 字元；錯誤的 data 必須為空。raw exception 不當成結果回傳。`execute_tool_result` 是安全結果入口；`execute_tool` 保留舊呼叫者介面。現有 QA 使用明確的相容錯誤 adapter，沿用既有 Discord 錯誤碼呈現。

## 寫入怎麼接

handler 宣告 service，並只傳內容 payload：

```python
async def handler(context, args):
    return await context.invoke_service('task_assignment', args.model_dump(mode='json'))

# Tool(..., effect='write', retry_safe=True, requires=(('task_assignment', 1),))
```

service 由後端綁定，不由模組／模型自行建立。`context.invoke_service` 會提供獨立 `WriteInvocation(execution, operation, provenance)`；snapshot 缺少或 team 不符時，service 不執行。每個executor invocation只允許一次write service呼叫；即使第一筆失敗，也須以同plan重新進executor重試，不能在handler內改payload或換service連寫兩次。多筆domain修改應由一個共用service在同transaction完成，或拆成不同具名plan步驟。service 必須在 domain transaction 核對角色、意圖、確認與版本，傳入全部 provenance，並使用 `operation.key` 去重。service 預設 `resource_results=True`，成功／等待結果缺 resource IDs 時會拒絕；純計算／固定控制結果必須由共用 service 的維護者明確宣告 `resource_results=False` 並 review，不能靠 tool 自行略過來源。

例如既有 `assign_task` service 需傳 `assignment_event_key=call.operation.key`、`operation_digest=call.operation.request_digest` 與 `provenance=call.provenance`；`source_ids` 是可信 command 的固定來源界線，不應由模型的引用清單決定。新的 semantic replay 路徑不將額外讀入的來源／evidence IDs 納入命令 fingerprint；重試回傳原邏輯結果，當次回覆仍保留此次全部觀測來源。未使用新參數的可信舊 seed API 保持相容，不能作新模組寫入捷徑。

若共用 service／migration／必要依賴不存在，先完成前置工作，再分派 tool；不讓組員在自己的 tool 模組裡自建 DB 寫入、取得 token 或繞過 executor。Python 是可信程式，這項規範仍需要 code review，不能靠型別檢查阻止任意本機 I/O。write結果為error也可能已有domain提交，不能宣稱完全沒改；用原plan／operation重播核對，不換key重送。

## 穩定 plan 與重試

可信 workflow 先建立 `PlannedCall.from_arguments('report', 'assign_task', normalized_args)`，再 `save_plan(store, scope, 'assignment_workflow', calls)`。`normalized_args` 必須是 arguments model 的 `model_dump(mode='json')`；plan 僅保存 semantic digest 與具名步驟，不保存原始私人參數。controller 必須先完成意圖／欄位驗證，不能照抄模型提出的 plan 就視為授權。

重新啟動後用 `load_plan` 恢復，executor 透過 `resolve_plan_step` 核對 DB 中的 plan，再分配具名 slot。workflow＋step key 固定 namespace；不使用 call ID、模型呼叫次序或重試次數。相同步驟改參數會 conflict，不另開一次寫入。兩個不同具名步驟若工具／參數完全相同，後端必須明確綁 `planned_step`，不可猜第一筆。

`planned_step`只代表一個具名命令；同context重複呼叫會重播該命令。P08多筆相同內容的workflow必須由後端逐步建立對應context，或在一筆write後結束再恢復；不能讓模型呼叫兩次就認定兩個步驟均完成，也不能用呼叫次序直接遞增slot。

plan／binding 只代表操作身分已保留，不代表任務已寫入或 Discord 已送達。工具 handler 必須 await 所有 capability；不得在回傳後留下背景讀寫。同一 context 的工具執行採序列 lock，domain 本身仍須在 transaction 做原子去重，timeout 後可能已提交。job／角色／版本由後端每次重驗，不能因 replay 略過。

## 來源與私人內容

history reader 及 service 讀到的內容必須進同一 P06 tracker。service／handler 回傳既有或 replay resource 時，`ToolResult(..., resource_ids=(resource_id,))` 不能省略；executor 會在結果進模型前，重新驗權並加入全部來源。`invoke_service` 在將結果交回 handler 前就處理來源，因此後續寫入 snapshot 會包含 service 已讀資料。

service 必須在自己的讀交易核對資源有效性、角色及內容／版本，不能讓 data 與 resource ID 指向不同內容；generic observer 只負責 metadata 驗權／完整來源追蹤，不會從任意 data 推測來源。

`observe_resources`／`capture_message` callback只預綁store；scope、tracker與authorize由ToolContext每次呼叫帶入。history使用`scoped_history(current_tracker)`；複製context換tracker仍寫入新tracker，舊式已綁tracker的reader則拒絕沿用。scope與capability_scope不符時，工具／reader／service／capture／結果追蹤都拒絕；換操作者或來源界線須重建context與權限capability，不能只replace execution。直接replace read_history會明確拒絕；需要換reader時重建context或提供scoped_history；不能從另一個context移植已包裝的reader。read service目前仍接收可信context，縮小facade列為後續維護，不因此允許service略過domain／來源檢查。

P11 已提供 `PrivateAudience(scope, tracker)`；`owner_only`／`owner_and_leader` 結果必須通過本人／現任組長、完整來源與相同 tracker 的共用 observer，不能只憑 private transport 放行。私人原文及私有記憶會保留受眾污點，不能直接寫成共享專案資源。一般 write service 遇私人污點即拒絕；後端固定私人草稿／預覽 service 才能宣告 `private_control=True`，且必須 `resource_results=True`。tool 不能自設例外。

P12 typed private ref 必須由可信 controller 指定用途：`capture_private_command(store, event, purpose='team_settings')`；可用用途另有 `progress_share`、`announcement`、`task_assignment`。ref 綁定單一目標及真人確認事件，不能因 owner 相同就換用途。不要從模型文字自行建立 `PrivateCommandEvent`；草稿確認由 native UI controller 處理，tool 不生成 confirmation event。補欄位要產生新 immutable 草稿，不能修改舊 payload。舊記憶仍不能當新指派的原始證據。

## 這版做到哪裡

已將 history 移為正式模組，現有問答改用共用 bounded loop，但仍保留原先 route 與 first-history 行為。P08 才改自然語言路由／動態能力說明；P09 才接真正 PTC；P11／P12 才接一般 DM 與真人確認 UI。合成 write／waiting demo 不在正式 package，不會讓使用者現在就能指派任務。

loop強制`store=False`，完整回送response output items；不自動加舊版reasoning include參數。目前官方[stateless reasoning說明](https://developers.openai.com/api/docs/guides/reasoning#preserve-reasoning-without-stored-responses)指出encrypted_content會隨stateless output回傳，include仍相容但不再必需；實際API回歸仍待部署驗證。

可信舊呼叫者的`execute_tool`／`TOOLS`測試hook保留contract-0相容；正式ToolRegistry只產生v1，不接受任意假registry。這不是讓模型註冊舊handler的入口；contract-0 hook沒有v1 write budget，不能呼叫v1 write service。縮減handler能看見的context facade可另作維護改進，仍不把Python capability當sandbox。
