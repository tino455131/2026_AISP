# P09：正式 PTC 接入與驗證

## 無 token／網路的驗證

在 repo 根目錄：

```powershell
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_programmatic_tools
$LASTEXITCODE
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_ptc
```

第一個指令五項 `true`、exit code `0` 即通過。驗 caller／fingerprint 回填、等最終 message、直接／PTC 共用結果、外來 program 零副作用、待確認停止。使用假 provider 與合成 context，不讀正式 DB、不連 Discord／OpenAI、不讀 key。

第二個指令只驗已安裝 SDK 的 PTC 型別契約。`ok:true` 但 `verified:false` 是正常結果，**不表示模型已實測支援**。目前依賴版本是 openai 3.57.0。

## 用官方 API 驗目前模型

```powershell
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_ptc --live
$LASTEXITCODE
```

會讀 root `.env` 的 key，只呼叫「回傳數字 2」的固定合成 function。最多 4 次 API 回覆，每次最多 1024 output tokens，無專案資料／DB／Discord／寫入；會消耗 API 額度。成功為 `ok:true`、`mode:ptc`、`verified:true`、exit0，並列 model、SDK、API 次數與 token 用量。失敗為非零 exit 與安全錯誤碼，不印 key／完整 exception，也不換 direct。

2026-12-09 成功實測：`gpt-6-luna`、SDK3.57.0，2 次 API、1498 input／147 output tokens。先前兩次協定診斷在 pending function 的狀態驗證處停止；修正後成功。成功測試用量不是包含所有診斷的總額。

## 啟用部署設定

在 `.env` 明確設定：

```ini
TEAM_AI_TOOL_MODE=ptc
TEAM_AI_PTC_MODEL=gpt-6-luna
```

未設定或 `direct` 保留舊部署行為；這不是 PTC 失敗後的自動降級。PTC 模型留空沿用 `MEETING_SUMMARY_MODEL`。`voice_bot/src/index.js` 在 Discord Client 建立前執行合成 startup probe；不支援／無法查證就停止。Python統一解析requested_model，Node驗證與已probe的model相同；成功的 model／SDK marker 只供同一可信 Node process 的 Python workers 跳過重複 probe，不是來源／身分授權；.env中的marker會被剔除，只有原先繼承的controller環境才保留。獨立 Python worker 沒有相符 marker 時會自行 probe。

本次沒有修改你的正式 `.env` 或重啟 Bot；部署設定需由啟動流程重新載入。核心／route 模型與正式 artifact 記錄使用實際選定的 PTC model，沒有錯記成摘要模型。

## 實作邊界

依 [OpenAI PTC 文件](https://developers.openai.com/api/docs/guides/tools-programmatic-tool-calling)，新增 hosted tool，eligible function 宣告 programmatic caller；程式只轉交 function_call 並回填原 call／caller，從不在本機 eval 模型 JavaScript。模型能力以 [模型頁](https://developers.openai.com/api/docs/models/gpt-6-luna) 與合成 API 實測核對，不因 SDK 有型別就假定支援。

P09 的 adapter 每請求持有獨立 program／call 集合，拒絕外來 caller、跨 namespace、async、incomplete、重複 ID、超額或過大 replay；完整回送 program、fingerprint、reasoning 與結果。`in_progress` 在 completed response 中表示等待 client 結果，是實測合法狀態；仍須完整 JSON／schema 與共用驗權。

所有 client function 走原 P07 executor／P05-P06來源與證據規則。唯讀 batch 有界且在後端序列執行；含多筆 write 的 batch 在任何 handler 前拒絕。waiting／queued／error 或一次 write 完成即停止，不把結果回送程式讓它繼續。program_output 不等於最終回答，沒有 pending calls／未結束 program 且收到最終 message 才回覆。

正式 history 已明確 opt-in PTC；其他模組預設仍 direct，未核准的 write 不會出現。即使 program 減少了中間結果，後端保留所有讀入來源限制。穩定 operation key 仍來自可信 plan，不含 program ID／function call ID。

## 本機細項

新增測試只留本機，不隨 PR 推送：

```powershell
$env:PYTHONPATH = "$PWD;$PWD\text_bot;$PWD\voice_bot\voice_stt"
& .\text_bot\.venv\Scripts\python.exe -m pytest tests/test_programmatic_tools.py -v
Push-Location voice_bot
node --test test/tool_mode.test.js
Pop-Location
```

預期 Python29 passed；Node pass6／fail0。涵蓋 protocol、跨人／跨請求、caller政策、直接／PTC重播、寫入後timeout、一次write停止、budget、超時、不相容設定與啟動失敗。API smoke 是純合成相容性驗證；沒有宣稱真實 Discord 端到端、P10交付或P13任務 tools 已驗收。

啟動bridge用RESULT.ok傳遞錯誤（Python transport exit0），Node收到ok:false仍以exit1停止Bot，保留PTC_UNSUPPORTED／PTC_UNVERIFIED差別。正常問答API暫時故障使用UPSTREAM_UNAVAILABLE；能力probe失敗才屬PTC_UNVERIFIED。
