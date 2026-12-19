# P29／P16 任務工具作者指南（TOOL04／TOOL05）

> 共用底座已完成；你只需要寫**一個檔案**。不要改核心、測試、schema 或設定。

## 0. 先看限制（第一版）

- 只支援**頻道**中的**結構化指令**，主責必須用 `@提及`：
  - `指派：工作；主責：@成員；期限：明天下午三點`（可加 `；協作者：@甲 @乙`）
  - `提案：工作[；主責：@成員][；期限：…]`
  - 補充提案：**用 Discord「回覆」**提案預覽訊息，寫 `主責：@成員` 或 `期限：…`
- 問句、否定／保留語氣、引用（`>`）、程式碼、多個指令、超過 2000 字 → 一律不處理。
- 不支援：一般短答自動接續、私訊（DM）寫入專案任務、排程提醒、風險私訊。
- 指派缺主責或期限 → 只會變成**提案**，不會變成正式任務。欄位齊全的提案也**不會**自動變成任務。
- direct／PTC 模式設定不變；hosted PTC 尚未實測。這不是 Phase 2 驗收。

## 0.5 前置條件：先拿到正確的共用底座

- 你的 checkout 必須已包含本共用前置 PR，以及它依賴的 P15（`feat/p15-trusted-resolution`）與 P38 變更。
- 共用 PR 合併前：從它的**依賴分支／共用 PR 分支**開自己的分支；**不要假設舊的 `origin/main` 已有這些檔案**。
- 共用 PR 合併後：先 `git pull` 正確的共用基底（合併到的那個分支），再開自己的功能分支。
- 檢查方式：`meeting_ai/task_contract.py` 與 `meeting_ai/check_task_foundation.py` 必須存在。

## 1. 你負責哪個檔案

| 作者 | 唯一可新增的檔案 | Args 類別 | 服務名稱 |
|---|---|---|---|
| TOOL04 | `meeting_ai/task_tools/create_task_proposal.py` | `CreateTaskProposalCommit`（內部提交，空參數） | `task_proposal_write` |
| TOOL05 | `meeting_ai/task_tools/assign_task.py` | `AssignTaskCommit`（內部提交，空參數） | `task_assignment_write` |

> 模型看到的 `assign_task`／`create_task_proposal` 是後端的原生函式（嚴格公開參數 `AssignTaskArgs`／`CreateTaskProposalArgs`，見 `docs/task-tool-handoff.md` 第 12 節）。
> 本節的模組只是**內部受信任提交步驟**：空參數、只在後端保存的 plan 下由後端呼叫、永遠不提供給模型。請勿匯入公開的 `*Args` 類別。

## 2. 檔案內容（範本，照抄後只改描述文字）

```python
from meeting_ai.tool_contract import Tool, ToolModule
from meeting_ai.task_contract import AssignTaskCommit   # TOOL04 改成 CreateTaskProposalCommit


async def handle(context, args):
    return await context.invoke_service('task_assignment_write', args.model_dump(mode='json'))
    # TOOL04 改成 'task_proposal_write'


TOOL = ToolModule('assign_task', Tool(          # TOOL04 改成 'create_task_proposal'
    '內部受信任提交步驟：依後端已保存並驗證的組長本則指派建立正式任務。',
    AssignTaskCommit, handle, effect='write', retry_safe=True,
    requires=(('task_assignment_write', 1),),   # TOOL04 改成 'task_proposal_write'
    modes={'direct', 'ptc'}, actor_kinds={'user'}))
```

規則（不符合就會被自動停用，只影響你的工具）：

1. 檔名＝`ToolModule` 名稱。
2. Args 必須**就是**上表的 `*Commit` 類別（空參數；不要加欄位）。
3. `effect='write'`、`retry_safe=True`、`requires` 一個服務版本 1、`modes={'direct','ptc'}`、`actor_kinds={'user'}`。
4. `handle` 必須是 `async`，只呼叫 `context.invoke_service(...)`。不要自己讀 DB、Discord 或模型參數。

## 3. 本機驗證（依序執行）

以下在 PowerShell 執行，不需要啟用 venv 或改執行原則。

1. 用你的檔案跑離線檢查（會複製到暫存套件，不會寫入正式目錄）：
   ```powershell
   Set-Location 'C:\Users\96013\Desktop\1151\AI\2026_AISP'
   .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_task_foundation --module meeting_ai\task_tools\assign_task.py
   $LASTEXITCODE
   ```
   TOOL04 把路徑換成 `meeting_ai\task_tools\create_task_proposal.py`。
2. 預期輸出：`"offline": true`、`"modules_under_test": ["assign_task"]`、每個 check `"passed": true`、`"all_passed": true`，最後 `$LASTEXITCODE` 顯示 `0`。
3. 失敗時只看失敗的 check 名稱；不要改共用程式。

## 4. Push 允許清單與步驟

- TOOL04：**只有** `meeting_ai/task_tools/create_task_proposal.py`
- TOOL05：**只有** `meeting_ai/task_tools/assign_task.py`
- 禁止：測試檔、`team_storage/**`、`meeting_ai/` 其他檔、`schema.sql`、checksum、`.env`、任何 DB／金鑰檔。

依序執行（以 TOOL05 為例；分支名稱範例：`feat/tool05-assign-task`、`feat/tool04-create-task-proposal`）：

```powershell
git switch -c feat/tool05-assign-task
git add -- meeting_ai/task_tools/assign_task.py
git diff --cached --name-only
git diff --cached --check
git commit -m "feat: add TOOL05 assign_task module"
git push -u origin feat/tool05-assign-task
```

- `git diff --cached --name-only` 的輸出**只能有你那一個檔案**；多出任何檔案就先 `git restore --staged -- <檔案>`，不要 commit。
- `git diff --cached --check` 必須沒有輸出。
- 不要用 `git add .` 或 `git add -A`；不要直接 push `main` 或 `claire`，只 push 自己的功能分支再開 PR。

## 5. 需要新資料欄位時

先另開一個經審查的 migration／共用 API PR。不要手改 `schema.sql` 或 checksum；工具 PR 不得夾帶 DB 變更。
