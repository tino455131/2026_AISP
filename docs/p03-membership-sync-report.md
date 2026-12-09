# P03 正式成員同步報告

日期：2026-12-09。以 P02 的正式組長設定為基線，不新增 schema migration。

## 修改

- `text_bot/bot.py`：啟動、重新連線及 guild 恢復時取得完整成員清單；加入與 raw remove 事件以 REST 重查最新資格。只同步目標 server 的人類成員，raw remove 不依賴 cache。
- `team_storage/membership.py`：交易內更新 active／left，保留首次觀測 joined_at 及離開時間；重新加入清除 left_at。分頁失敗不提交部分清單，Bot 離開使舊快照失效。
- `team_storage/store.py`、`tasks.py`：正式操作檢查當前成員資格；新主責／協作者不可為離開者，離開者不能確認或發布共享進度。原任務、主責與來源證據保留。
- `team_storage/outbox.py`：離開者的相關未送交付暫停，claim／content／begin 再檢查。worker 的 hold 或失敗回填不能恢復已暫停／停止的工作；已開始發送後收到 ACK 仍如實保存 sent。
- `spec.md`、`team_bot/README.md`：更新已接通能力、Server Members Intent、啟用方式與限制。

## 驗證

- 完整本機 Python：211 passed、1 skipped（選用 opencc）；Node：73 passed。
- 從 Git index 匯出隔離副本，排除未推送檔案後，倉庫原有測試：Python 126 passed、1 skipped；Node 32 passed。
- 本機新增 19 個成員案例，涵蓋完整／失敗快照、事件與快照競態、uncached remove、Bot 移出、重新加入、外部 guild／bot 排除、原任務與證據保留、離開者權限及發送期間狀態變動。
- Claude Code Opus 第一輪指出 hold 可覆寫離開暫停原因；已修正並加入「重新加入不復活舊交付」「停止工作不可恢復」案例。第二輪明確同意，沒有剩餘阻擋問題。
- 測試依既有偏好留本機，不隨 PR 推送。Claude 只做靜態 review，測試由 Codex 執行，不宣稱 CI 或真實 Discord 成員進出驗收通過。

## 啟用與限制

需重啟文字 logger 並開啟 Server Members Intent；此次未重啟正式 Bot、未手動變更正式 DB 或真實成員。同步不授予頻道 ACL，不啟用新模型 tools／排程。重新加入不自動恢復舊交付，恢復入口由後續 workflow 提供。

查驗失敗保留最後已知狀態，下一次連線／成員事件重新查證，目前沒有獨立 retry timer。Discord 查驗與 DB 寫入、外部送出無法形成原子交易；Node 送前仍即時驗權，發送已開始後的離開可能無法撤回該則訊息。
