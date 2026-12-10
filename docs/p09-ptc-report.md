# P09 正式 PTC 接入報告

日期：2026-12-09；基於 P08，無 schema migration。

- `ptc.py`：OpenAI hosted PTC 接到正式問答；client只執行已登錄function，從不eval模型JavaScript。驗program／caller／狀態與完整batch，保留fingerprint／reasoning／結果，等待最終message；每請求狀態獨立。
- 共用P07 executor、P05/P06來源／證據與可信plan，operation key不取自program／call ID。唯讀batch序列處理，混合／多筆write batch先拒絕；待確認、queued、error或一次write後立即停止。
- `ptc_config.py`／`check_ptc.py`：SDK契約與純合成模型probe。Node在Discord Client建立前檢查PTC，失敗停止；舊部署保留direct，配置PTC後不自動降級。model由Python統一解析，controller marker不接受.env偽造，也不代替ACL。
- 正式history明確opt-in；其他module預設仍direct。問答保存實際選定的model；Node／Python失敗訊息不輸出key或private例外。一般QA API故障映射位於ask_channel層，shared PTC loop不吞probe的HTTP錯誤。

## 證據

- 最終Python **410 passed、1 skipped**；Node **92 passed**。P09 **29 Python／6 Node**，測試留本機。
- 最終staged-tree隔離發布副本：原有Python **126 passed、1 skipped**；Node **32 passed**；PTC CLI五項true／exit0、SDK契約檢查通過。SDK-only `verified:false` 不宣稱模型已驗。
- 真實純合成OpenAI smoke：gpt-6-luna／SDK3.57.0，2次API，1498 input／147 output tokens。只回傳數字2；沒有專案資料、正式DB、Discord訊息或業務寫入。前兩次協定診斷未通過；實際pending call為in_progress，按正式回傳修正後成功；成功用量不含所有診斷總額。
- Claude Code Opus（claude-opus-5-5）：核心完整靜態review同意，啟動診斷修正後精簡差異複查再同意；中間一次全檔複查無輸出超過8分鐘，停止後重送，未當作review通過。Claude未執行測試。

## 你怎麼驗

```powershell
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_programmatic_tools
$LASTEXITCODE
```

五項true／最後0。無key、網路或正式DB需求。SDK／live probe與部署啟用見 [P09驗證](p09-ptc-verification.md)。本次未改正式.env、未重啟Bot、未主動改正式DB／ACL或發Discord訊息。正式Discord端到端與多筆read的live測試尚未進行；P10–P13尚未藉此啟用。
