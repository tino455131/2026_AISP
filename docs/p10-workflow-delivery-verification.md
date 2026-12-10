# P10 共用交付：如何驗證

在 repo 根目錄執行（PowerShell）：

```powershell
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_workflow_delivery
$LASTEXITCODE
```

預期六項皆 `true`，exit code `0`：`private_control`、`stable_delivery`、`shared_only`、`until_ack`、`service_without_requester`、`cancel_blocks_send`。這是使用臨時 SQLite DB 的完整排入／claim／content／begin／ACK 合成範例，不讀 key、不呼叫模型、不連 Discord、不動正式 DB。不需重啟 Bot。

可以看見的結果：私人預覽沒有假造 channel；只轉送共享版本；重播取得相同 delivery；只有 provider ACK 才標 sent；摘要沒有假造真人 requester；job 取消後不能 begin。

本機細項測試（依既有要求不推送，因此乾淨 clone 不含這些測試檔）：

```powershell
$env:PYTHONPATH = "$PWD;$PWD\text_bot;$PWD\voice_bot\voice_stt"
& .\text_bot\.venv\Scripts\python.exe -m pytest tests/test_workflow_delivery.py -v
Push-Location voice_bot
node --test test/workflow_delivery.test.js
Pop-Location
```

預期 Python 20 passed；Node pass 6、fail 0。包含換組長／過期／確認後攔截、偽造無來源 artifact、來源污點保留、固定收件人、原始私人指令不外流、service 原頻道受眾不足及 Bot／成員資格驗權。任何 false、非零 exit 或 fail 都代表未通過。

P10 是共用 adapter。設定 tools、真人確認 UI、每日摘要與會議 producer 分別屬 P13、P12、P30–31、P27–28；本版沒有新增可在 Discord 直接觸發的這些完整功能，也沒有重新啟動正式 Bot。真實 Discord 的送出／撤權案例要在相應 producer 接入後驗收，不能把本機合成通過當成正式端到端驗收。

# 給後續 producer 作者

`TeamStore.queue_confirmation_preview(scope, pending_id, snapshot=...)` 由固定 immutable payload 產生本人 DM 預覽。`queue_confirmed_announcement` 只允許本人確認的固定 DM 收件集合，不能以額外的 preview destination 擴大轉達範圍。`queue_source_summary` 接受真實 leased scheduler daily-summary scope，或可信會議 controller 的組長 scope 與已結束 meeting；發布身分一律是 service，沒有虛構的真人 requester。

這些是 backend-only API，不直接註冊為 model tool。使用 P07 `WriteInvocation` 的 execution、snapshot 傳入，不能自行用空 snapshot 取代已讀來源。來源聯集包含 scope、pending 和 snapshot；有來源就不適用無來源控制例外。service summary 僅限一個原來源，混合來源會拒絕。

每次 claim、讀取 content、begin 都會檢查 ledger 綁定及現任資格。Node 讀 content 前及 begin 前重新驗 Discord；source-less 僅接受 backend 推導的 control／confirmed announcement，其他仍拒絕。provider nonce、until-ACK、retry backoff、late ACK 沿用既有 outbox。權限檢查與外部 send 無法原子化，仍存在最後一次檢查到 Discord 接受訊息之間的時間差；不宣稱絕對消除這個限制。

交接約束：announcement pending 在 fan-out 未全部 ACK 前維持 confirmed；job 在未全部 ACK 前維持 queued／running／retry_pending。成員離開後暫停交付；入列時若固定收件集合有非成員，整筆拒絕，需修改草稿重新確認。預覽的 pending ID 綁在 authority ledger，artifact 的 pending FK 留空，以免修改轉達的固定收件關係。
