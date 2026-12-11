# P07：你可以怎麼驗證

## 1. 一個指令驗主要功能

在 repo 根目錄的 PowerShell：

```powershell
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_tool_framework
$LASTEXITCODE
```

成功：以下五項全為 `true`，最後顯示 `0`。任一 `false`／非零 exit code 都不算通過。

| 結果 | 實際驗什麼 |
|---|---|
| `single_module_loaded_and_executed` | 核准的 extension package 只加入一個 tool 檔案，就能載入並執行，原 history 工具仍正常 |
| `named_plan_retry_has_one_task` | DB 重新開啟、另一請求讀入來源不同，恢復同一具名 plan 後仍只有一筆任務 |
| `unauthorized_call_has_no_write` | 模組已載入，但不在本次允許清單時沒有新增任務 |
| `confirmation_stops_model_loop` | 收到待確認結果就停止，不再向模型請求下一輪 |
| `multi_round_output_matches_call` | 模型要求工具→執行→以相同 call ID 回填統一結果→模型回答 |

此示範用臨時合成 SQLite、臨時 package 及假模型 response；不讀 key／`.env`，不連 Discord／OpenAI、不發訊息，不影響正式 DB，不需 Bot 重啟。程式隨 PR 提供，乾淨 clone 安裝原有依賴後可跑。

## 2. 驗載入失敗、權限與邊界

測試依既有偏好只留本機，乾淨 clone 沒有新增測試檔。目前本機可執行：

```powershell
$env:PYTHONPATH = "$PWD;$PWD\text_bot;$PWD\voice_bot\voice_stt"
& .\text_bot\.venv\Scripts\python.exe -m pytest tests/test_tool_framework.py -v
```

成功：66 項 `PASSED`，沒有 failed。包含重名、不相容版本、import 失敗、無效／巢狀保留 schema、缺 service／錯誤 mode、無 plan／snapshot、具名步驟衝突、寫入後 timeout 重播、完整 resource lineage、私人資源拒絕、四種終止狀態、call 次數／timeout 上限、結果過大及錯誤清理；也驗 context 換 tracker 後記入新 tracker、換 scope 拒絕沿用舊 capability、service 缺來源在寫入後失敗仍可安全重播。

驗原問答與前置功能相容：

```powershell
& .\text_bot\.venv\Scripts\python.exe -m pytest meeting_ai/tests/test_ask_channel.py tests/test_tool_boundary.py tests/test_evidence.py -q
```

預期全部 passed、無 failed；這組也包含先前本機未推送的測試。

## 3. 看組員要寫哪個檔案

開啟 `meeting_ai/tool_examples/count_discussion.py`，對照 [模組開發說明](p07-tool-module-guide.md)。它是一個完整 read tool；共用 service 不足時，應先補前置 service，再交由組員寫 handler。

目前正式清單仍只有 history。不能用 `@Bot 指派工作` 驗 P07，也不能把合成模型測試視為真實 OpenAI／PTC 驗收。現有 Discord 問答可在部署後用 `@Project Assistant 摘要目前頻道` 回歸，會讀正式 DB 並呼叫 OpenAI；此項沒有由本次合成測試代為完成。

新增模組後，長駐 registry 的使用端需重新載入／重啟；目前 Python QA worker 每次問答是新程序，會讀取當下工作目錄。P07 不會自動將新模組加入本次操作允許清單；自然語言工具選擇與 PTC 分別待 P08／P09。
