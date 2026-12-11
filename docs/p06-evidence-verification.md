# P06：你可以怎麼驗證

## 1. 最簡單：執行可重現示範

在專案根目錄的PowerShell貼上：

```powershell
# 先進入你本機的 2026_AISP repo 根目錄，再執行：
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_provenance
$LASTEXITCODE
```

成功時五個結果都應為true，exit code為0：

| 結果 | 在驗什麼 |
|---|---|
| all_observed_sources_retained | 讀過A與B，即使只指定A，正式任務仍保留A+B |
| fake_message_rejected | 虛構的訊息ID不會變成正式證據 |
| task_evidence_retained_after_delete | 刪原訊息後，既有任務與必要證據仍在 |
| deleted_message_excluded_from_history | 一般history不能取出已刪原文 |
| private_excerpt_isolated | 私人摘錄在獨立表保存，不出現在專案snapshot或可共享任務內容 |

此程式自建並清理臨時合成DB，不讀`.env`或正式DB、不連Discord、不發訊息、不呼叫AI；不需重啟Bot。程式本身隨PR提供，乾淨clone也能使用。

## 2. 本機完整案例

新增測試依既有偏好只留本機，乾淨clone不包含測試檔。在目前本機可執行：

```powershell
$env:PYTHONPATH = "$PWD;$PWD\text_bot;$PWD\voice_bot\voice_stt"
& .\text_bot\.venv\Scripts\python.exe -m pytest tests/test_evidence.py -v
```

預期全部PASSED、無failed。除了上面的五項，另驗：假作者、編輯前後版本變動、capture後commit前來源變更、不同請求receipt隔離、舊AI回答不是原始命令、private ref不能換owner、私人TTL清理不刪任務SourceRef、已讀B不能從工具驗權集合移除。

## 3. 實際Discord回歸

正式問答的Python worker會載入目前程式；部署時仍應依團隊流程統一重啟版本。可在可讀測試頻道放無敏感討論，再問`@Project Assistant 摘要目前頻道`。應正常回覆；回覆生成後若來源訊息編輯／刪除，既有失效處理仍會阻止舊回答交付。

這一步會用正式DB及OpenAI，與前兩項純本機驗證分開。新任務tool尚未接通，不能靠`@Bot 指派任務`驗P06；正式任務／私人DM端到端流程待後續階段，不以本機demo宣稱已通過Discord整合。
