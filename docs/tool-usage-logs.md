# 工具使用紀錄（TOOL_LOG）

AI 每次**實際執行**一個工具，後端會寫 `TOOL_LOG` 紀錄：正常情況下是開始（`started`）一行、結束（`finished`）一行。紀錄只有中繼資料，用來即時看「AI 剛剛用了哪個工具、結果狀態、花多久」。例外情況見下方「只有 started 或完全沒有紀錄」。

預設開啟。若要關閉，啟動 Bot 前在該程序的環境變數設 `TOOL_USAGE_LOG=0`（不需要改 `.env`）。

## 在 PowerShell 即時查看

**本機背景啟動（本次部署）**：`.runtime/start-project-bot.ps1` 用隱藏視窗執行 `node team_bot/start.mjs`，並把 stderr 導到 `.runtime/project-bot.stderr.log`。在專案根目錄執行：

```powershell
Get-Content .runtime/project-bot.stderr.log -Tail 50 -Wait -Encoding UTF8 | Select-String 'TOOL_LOG'
```

按 Ctrl+C 只會停止「查看」，Bot 照常執行。檔案路徑取決於啟動腳本；用別的方式啟動就看那個腳本導向的檔案。

**前景啟動**（`node team_bot/start.mjs`）：紀錄直接出現在同一個主控台，前面會加上 `[語音] `。

## 範例

以下是離線 demo（`python -m meeting_ai.check_team_settings`）產生的格式，ID 都是合成的示範值：

```text
TOOL_LOG {"v":1,"phase":"started","ts":"2026-12-14T14:30:12.399Z","call_id":"00000000-0000-4000-8000-000000000001","event_key":"message:100","tool":"draft_team_settings","context_mode":"direct"}
TOOL_LOG {"v":1,"phase":"finished","ts":"2026-12-14T14:30:12.458Z","call_id":"00000000-0000-4000-8000-000000000001","event_key":"message:100","tool":"draft_team_settings","context_mode":"direct","status":"needs_clarification","error_code":null,"elapsed_ms":60}
TOOL_LOG {"v":1,"phase":"started","ts":"2026-12-14T14:30:12.748Z","call_id":"00000000-0000-4000-8000-000000000002","event_key":"interaction:700","tool":"apply_team_settings","context_mode":"direct"}
TOOL_LOG {"v":1,"phase":"finished","ts":"2026-12-14T14:30:12.789Z","call_id":"00000000-0000-4000-8000-000000000002","event_key":"interaction:700","tool":"apply_team_settings","context_mode":"direct","status":"completed","error_code":null,"elapsed_ms":41}
```

第一組：設定草稿缺欄位，工具回 `needs_clarification`，**沒有**套用設定。第二組：隊長按下確認按鈕後，後端直接執行 `apply_team_settings`（不經 AI 模型），回 `completed`。

## 欄位

| 欄位 | 意義 |
|---|---|
| `ts` | UTC 時間（毫秒） |
| `call_id` | 後端為每次實際執行產生的新 UUID；同一次的 started／finished 相同。不是模型的 call ID |
| `event_key` | 觸發的 Discord 事件：`message:<數字>` 或 `interaction:<數字>`；其他情況為 `null` |
| `tool` | 已註冊的工具名稱；未註冊或不合格的名稱一律寫 `<unregistered>` |
| `context_mode` | 這次請求設定的執行模式 `direct`／`ptc`，**不是**呼叫者。按鈕確認也會顯示設定的模式 |
| `status` | 工具回傳的狀態：`completed`、`awaiting_confirmation`、`needs_clarification`、`queued`、`error`；舊式字典結果為 `returned`；被中止為 `cancelled` |
| `error_code` | 只有 `error` 才有，限定已知錯誤碼；未分類的錯誤為 `UNCLASSIFIED`。Node 端的允許清單（`tool_logs.js` 的 `ERROR_CODES`）必須和 Python 的 `tool_logging.ERROR_CODES` 一起維護，新增錯誤碼時兩邊都要改，否則該行會被 Node 丟棄 |
| `elapsed_ms` | 從開始執行到結束的毫秒數 |

`TOOL_LOG` 紀錄**不包含**：工具參數、結果內容、提示詞、使用者訊息、使用者名稱、私訊、金鑰、例外訊息或 traceback。Node 端只轉送通過嚴格檢查（欄位、列舉、格式完全符合）的 `TOOL_LOG` 行，並把所有含 `TOOL_LOG` 的行從 Python 失敗時的錯誤摘要中移除。

這只是工具使用紀錄本身的安全設計，**不是**整個專案的日誌遮罩（P35 完整範圍）。其他 stderr 與既有的一般日誌維持原本的處理方式：不會被轉送成 `TOOL_LOG`，但仍可能出現在既有的錯誤摘要裡（例如 Python 失敗時錯誤訊息附上的最後幾行）。不要假設專案的所有日誌都不含內容。

## 怎麼解讀

- **只記實際執行**。模型「可以用」但沒呼叫的工具不會出現。被拒絕的呼叫（例如沒有權限的工具）仍算一次執行，記為 `error`。
- **沒有紀錄不代表錯誤**。以下情況可能不會呼叫工具：一般問答（後端直接回答）、已經套用過的設定確認被再按一次（直接回傳既有版本）。P38-B 的後端提問本身不會呼叫寫入工具，但同一輪問答仍可能呼叫讀取聊天紀錄的 `get_current_channel_history`，所以不保證完全沒有 `TOOL_LOG`。
- **`completed` 不等於 Discord 已送達**。它只代表工具回傳了結果；回覆是否送到 Discord 另外處理。`needs_clarification`、`awaiting_confirmation` 時，工具可能已經儲存提案或草稿，但這**不能**證明正式任務已建立或設定已套用。

## 只有 started 或完全沒有紀錄

正常執行（輸出可寫入）時，每次執行恰好一組 started／finished。以下情況可能只看到 `started`，或一行都沒有：

- 程序被強制終止（例如工作管理員結束、SIGKILL）或整個程序崩潰：來不及寫 `finished`。
- 紀錄輸出失敗（stderr 關閉或寫入錯誤）：為了不影響工具執行，失敗會被忽略，該行就消失。
- 已設定 `TOOL_USAGE_LOG=0`：完全不寫。

缺少 `finished` **不代表**成功，也**不代表**還在執行。程式內正常處理的非同步中止（例如請求逾時被取消）會寫 `status: "cancelled"` 並把中止繼續往上傳；但強制終止無法保證會有結束紀錄。
- **模式**：目前部署是 `direct`。hosted PTC（`ptc`）路徑有離線測試覆蓋，但尚未在線上實際驗證。

## 原始碼

- `meeting_ai/tool_logging.py`：產生紀錄（寫到 stderr，不影響 stdout 的 `RESULT` 協定；寫入失敗不影響工具執行）
- `meeting_ai/tools.py`：`execute_tool`、`execute_tool_result`、`invoke_tool` 三個共用入口；正常情況下每次執行一組 started／finished（例外見上方）
- `voice_bot/src/tool_logs.js`、`voice_bot/src/ingest.js`：Node 端逐行檢查後用 `console.error` 即時轉出（單行上限 2 KB）

P38-B 的手動對話測試步驟見 PR61 的指南（這個分支的基準版本還沒有該檔案）。
