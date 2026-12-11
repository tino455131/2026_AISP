# P11 一般 DM：如何驗證

先跑離線範例（repo 根目錄、PowerShell）：

```powershell
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_private_chat
$LASTEXITCODE
```

預期七項 `true`、exit code `0`：無來源 DM、私人交付、真實 DM origin、沒有假造來源、keyed 私人 digest、私人污點不能清除、非成員拒絕。這個指令只用臨時 DB、假模型與合成身分；不讀 key、不發 Discord 訊息、不碰正式 DB，不需重啟。

本機細項（測試留本機，不包含在乾淨 clone）：

```powershell
$env:PYTHONPATH = "$PWD;$PWD\text_bot;$PWD\voice_bot\voice_stt"
& .\text_bot\.venv\Scripts\python.exe -m pytest tests/test_private_chat.py -v
Push-Location voice_bot
node --test test/dm_chat.test.js
Pop-Location
```

預期 Python 19 passed；Node pass 8、fail 0。任一 false、非零 exit 或 fail 代表未通過。

部署此分支並重新啟動 Node Bot 後，才可以做以下 Discord 驗證。本次未自行重啟；會使用現有正式 OpenAI 設定，實測會消耗 API 額度，成功問答會保存到正式 DB。以單一 `DISCORD_GUILD_ID` 綁定團隊，該團隊須先完成 `/team-setup` 和成員同步。

| 操作 | 預期 |
|---|---|
| 現任成員直接私訊 `你好`，不 @ | 只在 DM 回覆；不在 server 頻道發文 |
| 私訊 `目前正式組長是誰` | 讀正式 teams 身分，不採聊天自稱 |
| 私訊 `你能做什麼`，未指定來源 | 能力清單不包含頻道讀取，不宣稱已設定提醒／完成指派 |
| 私訊 `請整理 <#頻道ID> 的討論`（實際替換頻道 ID） | 只讀該明確來源；本人與 Bot 都須有權限；回答只送 DM |
| 同時提及兩個不同頻道 | 要求選一個，不呼叫模型或讀任何來源 |
| 未授權的來源頻道 | 明確拒絕或回報無法驗權，不提供內容 |
| 非成員私訊 | 模型呼叫前拒絕，不保存私人問答 |
| server 群聊未 @／未 reply Bot | 保持安靜；既有 @／reply 流程不變 |
| 同一人改選另一來源，或未指定來源再問 | 不帶入上一來源的專案記憶 |

頻道選擇使用 Discord channel mention `<#ID>`，不是只輸入純文字頻道名稱。無來源 DM 不猜測 project channel；跨來源搜尋及延續上一來源的自動選擇屬後續 P33。多個部署 team 都可能匹配時，adapter 回覆需釐清，不任選；目前預設部署只啟用設定的單一 server。

# 實作與維運邊界

`dm_chat.js` 接收一般 DM，`ask_dm.py` 建可信 scope／PrivateAudience、沿用核心 prompt 與 direct／PTC executor；`private_chat.py` 保存 owner-only 問答與 delivery。session 使用實際 DM channel ID 作 origin，並以 team、owner、明確來源集合分開；沒有新增假的 sources 或把 DM 寫到普通 messages。只有 ACK 後的有效問答進私人記憶；歷史無期限、記憶與待送預設各 24 小時。

原文不進一般 log；私人輸入 digest 使用 HMAC-SHA256，key 檔為 DB 路徑後加 `.private-digest.key`（例如 `messages.sqlite3.private-digest.key`），已加入 gitignore。首次私人問答建立 key；DB 備份以外需另外保護並備份此 key，恢復時一併帶回，否則舊事件重播的 digest 無法比對。它不是加密，DB 仍保存私人原文。

PrivateAudience 綁 scope 及同一 provenance tracker；私人原文／私有結果／私有記憶會標記受眾，換 tracker 不能消除。一般 write service 會被拒絕；僅後端註冊的 `private_control=True` service 可產生 owner-only 固定草稿／預覽，且必須回傳可驗資源。`TeamStore.resource` 也拒絕把帶私人污點的 snapshot 寫成專案共享資源。P12 的真人確認可另取已確認的共享 payload，不能把私人原文交給模型自行宣告可分享。

DM Gateway 設定使用 [`DirectMessages` 與 `Partials.Channel`](https://github.com/discordjs/discord.js/discussions/8864)，並核對 [官方 partials 說明](https://discordjs.guide/legacy/popular-topics/partials)；repo 安裝 discord.js 14.28.1。一般 DM 入口不處理群組 DM。本階段未新增 DM 編輯／刪除事件同步；不以此宣稱私人原文生命週期已完成完整 Discord E2E 驗收。

Key 先以 binary temp 寫入及 fsync，再用 atomic link 發布，避免半成品與競爭覆寫。Windows 檔案 ACL 繼承 DB 所在資料夾，部署時須保護該資料夾；`0o600` 不是 NTFS ACL 設定。

最終完整回歸：449 Python passed／1 skipped、106 Node passed；Claude Opus high 兩輪靜態review同意。key 的 atomic publish 需要支援 hard link 的檔案系統（本機 NTFS），不支援時停止私人問答，不改用無 key 的 digest。
