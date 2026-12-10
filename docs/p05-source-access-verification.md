# P05：你可以怎麼驗證

目前分支為 `feat/p05-source-access`。先驗只讀 CLI，再視需要測 Discord；CLI 不需要重啟 Bot，不讀聊天原文、不寫 DB、不發訊息、不呼叫 OpenAI。既有 Bot 的 Node 交付政策需部署並重啟後才載入。

## 1. 直接檢查真實權限

Discord 開啟開發者模式後，複製目標成員及頻道／thread ID。使用一般測試帳號；Administrator 或 Manage Threads 成員可能本來就有 private thread 存取權，不能拿來驗「未加入者無權」。

在 PowerShell 執行，將兩個變數換成實際 ID（guild 預設讀根目錄 `.env` 的 DISCORD_GUILD_ID）：

```powershell
cd C:\Users\96013\Desktop\1151\AI\2026_AISP
$memberId = '貼上測試成員ID'
$channelId = '貼上頻道或threadID'
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_source_access --member-id $memberId --channel-id $channelId
$LASTEXITCODE
```

| 你安排的情境 | 預期輸出 | exit code |
|---|---|---|
| 成員與 Bot 都有 View Channel、Read Message History | decision=allow、error_code=null | 0 |
| 成員可讀 parent，但未加入 private thread，且無管理 threads 權限；Bot 可讀該 thread | decision=deny、error_code=ACCESS_DENIED_USER | 1 |
| 使用者可讀，但 Bot 確定無權／無法取得該來源 | decision=deny、error_code=SOURCE_UNAVAILABLE_BOT | 1 |
| Discord 查證失敗、網路逾時等無法確定情況 | decision=unknown、error_code=PERMISSION_UNVERIFIED | 1 |

依序驗「可讀→撤銷 Read Message History→恢復」；每次重跑 CLI，應是 allow→deny→allow。CLI 不會自行修改角色或 ACL，也不會顯示來源名稱、成員名單、原文或隱藏來源數量。HTTP 查證失敗時可能是 unknown，不要把它當成無訊息。

若 private thread 未加入卻 allow，先確認測試成員是否為 owner／Administrator／具有 Manage Threads，或其實已是 thread member。規則依 [Discord 官方 Threads 說明](https://github.com/discord/discord-api-docs/blob/main/developers/topics/threads.mdx) 與 [Permissions 說明](https://github.com/discord/discord-api-docs/blob/main/developers/topics/permissions.mdx)。

## 2. 本機模擬難以手動重現的情況

測試使用臨時 DB／合成 Discord 回應，不碰正式 DB 或 server 權限、不消耗 OpenAI token。依既有偏好，新增測試只留本機；乾淨 clone 不會包含下列兩份檔案。

```powershell
$env:PYTHONPATH = "$PWD;$PWD\text_bot;$PWD\voice_bot\voice_stt"
& .\text_bot\.venv\Scripts\python.exe -m pytest tests/test_source_access.py -v
node --test .\voice_bot\test\source_access.test.js
```

成功判準為全部 PASSED／pass、fail=0。覆蓋：parent 可讀但 private thread 不可讀時 DB 原文讀取數=0；Bot／使用者拒絕分開；unknown 不變 allow；一個來源失敗不回部分 grant；兩個人不混用授權；過期／不匹配來源 grant 不執行 tool；outbox 在內容產生後再次發現撤權，begin／送出次數=0。

本機預期Python **26 passed**；Node **pass 9、fail 0**。其中另驗REST登入不connect Gateway、同問答只開關一個client但仍逐次驗權，以及Bot在使用者查證階段失去來源權限時回unknown，不誤判為使用者無權。

## 3. Discord 正常流程回歸

部署重啟後，在一般可讀測試頻道放一段無敏感內容的討論，再 `@Project Assistant 摘要目前頻道`。成功判準是只引用該頻道、正常經 outbox 回覆。這一步會呼叫 OpenAI，與前兩項無 token 的驗證分開。

「生成後剛好撤權」等精準競態以第2項合成測試為主要可重現證據。Discord／REST／DB 無法跨系統鎖定，最後送出開始後才撤權的網路窗口仍存在，不宣稱能撤回已送出的訊息。
