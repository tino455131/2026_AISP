# P12 真人確認：如何驗證

先在 repo 根目錄執行（PowerShell）：

```powershell
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_confirmation
$LASTEXITCODE
```

預期七項 `true`、exit code `0`：指定版本確認、事件重播去重、沒有直接套用設定、缺欄位不能確認、取消不共享、私人證據用途綁定、私人證據綁定真人事件。全程臨時 DB、合成 Discord ACK；不連模型／Discord、不讀 key、不動正式 DB，不需重啟。

本機細項測試依使用者要求不推送，乾淨 clone 不含它們：

```powershell
$env:PYTHONPATH = "$PWD;$PWD\text_bot;$PWD\voice_bot\voice_stt"
& .\text_bot\.venv\Scripts\python.exe -m pytest tests/test_confirmation.py -v
Push-Location voice_bot
node --test test/confirmation.test.js
Pop-Location
```

預期 Python 23 passed；Node pass 9、fail 0。false、非零 exit 或 fail 都表示驗證未通過。

# Discord 操作與預期

需部署／重啟這個分支才有 UI。本次未重啟正式 Bot。P13 草稿 tool 尚未接上，因此目前通常沒有正式可按的草稿；正向按鈕流程由合成範例驗證，待 P13 接上再做真實 Discord 正向 E2E，不要為測試直接改正式 DB。

| 操作 | 預期 |
|---|---|
| 私訊 `待確認`／`查看草稿` | 列本人有效草稿；最多十份，逐份來源驗權後以固定預覽送達 |
| 私訊 `好`／`好的`／`確認`／`取消` | 不執行確認或取消，只顯示可選草稿；沒有草稿時固定回覆 |
| 有兩份草稿時私訊 `好` | 不任選其中一份，不產生確認事件 |
| 按已送達預覽的「確認此版本」 | 本人、角色、版本、內容、來源均有效才記錄 confirmation event；此步不直接套用設定／共享進度／轉達 |
| 按「取消草稿」 | 草稿 rejected，不產生確認、共享內容或新的 fan-out |
| 草稿缺欄位 | 固定顯示缺少哪些欄位，只提供取消；偽造 yes 仍被後端拒絕 |
| 舊版／過期／換組長／離隊後按鈕 | 拒絕，需重新查看草稿 |
| 複製按鈕至其他訊息／公開頻道 | 必須符合原 Bot、本人 DM、provider ACK message ID，否則拒絕 |
| Discord 重播同一 interaction | 相同確認結果，不重複建 ce；替換 action／binding／actor 拒絕 |

伺服器裡仍只透過原本 @／reply／slash 入口。正式 `team-confirm:`／`task-progress:` 與舊 demo 的 `track:`／`progress:` 分流；尚未實作的正式 task-progress 會固定回覆未啟用，不落入 demo 寫入。

# 後端對接

`team_storage/confirmation.py`：metadata → 來源驗權 → 固定 preview → Discord ACK → inspect → 再驗來源 → 原子確認／取消與事件去重。只允許 Node 可信 controller 使用 CLI；沒有新增 AI 可呼叫的確認工具。來源集合採整份 preview 的聯集，並綁來源 history_version；模型不能提供 confirmed=true 代替真人。

`capture_private_command(..., purpose=...)` 必須由 backend 指定 `team_settings`／`progress_share`／`announcement`／`task_assignment`。typed ref 以 HMAC 綁定原事件，再綁定單一目標；確認時另存 ce ID／pending version／payload digest／真人 interaction 的內部證明。私人 hash 與原文不進 tool wire／一般 log。既有低階 seed API 保留相容，不能當 model tool；native UI 會拒絕帶有未綁用途之舊 evidence 的草稿，需用新事件重新建立。

`draft_action(..., missing_fields=...)` 由 service 檢查欄位後建立 needs_clarification；不就地修改 immutable payload。補欄位應建立新草稿並 supersede 舊草稿。P13 需用已確認的固定共享 payload 接續 apply，不帶私人原始內容；announcement pending 在 fan-out 未全部 ACK 前保持 confirmed，job 也維持非終態。DB transaction 與 Discord ACL 查驗不能原子化，仍有最後一次驗權至動作間的時間差。

重新查看草稿是新的真人事件，會產生新預覽；相同事件重播仍沿用同一 delivery／nonce。這樣不會因舊預覽已送過，就只顯示提示而找不到按鈕。

最終驗證：472 Python passed／1 skipped、115 Node passed；Claude Code Opus（實際claude-opus-5-5，high）兩輪靜態review後同意。draft immutable payload 與 preview authority 都固定來源版本；新增對話不變更版本，編輯／刪除／來源恢復會使舊草稿失效，需新草稿。此為頻道層保守判定，即使編輯的是同頻道其他訊息，也需重新確認。P12之前未固定來源版本的 source-bound 草稿／預覽會拒絕，不能強制沿用。正式部署只支援設定的單一 server。
