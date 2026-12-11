# 交付狀態與組長身分回答修正

## 問題與修改

私訊 handler 與每 5 秒執行的 outbox worker 都可能領取同一筆回答。DB 租約已阻止兩者同時發送，但 handler 領不到租約時，原本將尚在處理中的回答顯示為「尚未確認送出」。

`team_storage/outbox.py::delivery_status()` 保留原有 `state` 作為最後一次發送結果，另外回傳唯讀的 `dispatch_state`。不新增 schema 或 migration，也不改變直到收到 Discord acknowledgement 才停止重試的規則。

| dispatch_state | 判斷／處理 |
| --- | --- |
| `sent` | DB 已保存 Discord message ID 與成功時間。 |
| `in_progress` | 其他流程持有尚未到期的租約；不代表已送出，也不是發送失敗。 |
| `queued` | 等候發送；沒有可確認的有效處理租約。 |
| `retry_pending` | 前次失敗或結果不明，尚未到下一次重試時間；保留原始 `state` 供區分。 |
| `delivery_failed` | 前次發送被明確拒絕，目前已到可重試時間。 |
| `delivery_unknown` | 前次結果無法確認，目前已到可重試時間。 |
| `held` | 因交付條件暫停，不能當成外部發送失敗。 |
| `stopped` | 回答失效或交付期限已過；不承諾再重試。 |

狀態是查詢當下的快照，不保證 worker 還存活。租約到期後可重新領取。租約 token、原文不會透過 status API 回傳；查詢不改寫 DB。

`voice_bot/src/outbox.js::deliverQueued()` 使用上述狀態，`deliveryPendingText()` 統一各入口的提示。DM、@Bot 與待確認草稿在 `in_progress`／`queued` 時不額外發警告；失敗、結果不明、暫停及停止各有提示。結果不明的重試仍可能產生重複訊息，不宣稱 exactly-once。

公開 `/ask` 在呼叫可能保存回答的 Python 程式前，就保留正式回答目標的所有權給 outbox。狀態、失敗及例外通知改成 ephemeral follow-up，不再編輯 worker 的答案目標；即使 Python 已 commit、但 Node 尚未收到回傳就 timeout，也不能覆蓋已送出的答案。公開 placeholder 使用「已收到 /ask，回答完成後會更新這則訊息」，處理失敗時以私人通知交代。私人 `/ask` 的 placeholder 與 DM 答案不是同一個目標，因此可顯示排隊或傳送中狀態。

所有入口在已取得 `delivery_id` 後遇到交付例外，一律提示「回答已保存，但暫時無法查證交付狀態」，不再誤稱 AI 生成失敗或團隊資格驗證失敗。尚未取得保存結果的失敗則不能宣稱已保存。

身分問題新增 `team_identity_self` 路由，讓「我是組長嗎」使用可信的提問者 ID 比對 `teams.leader_user_id`，由 `team_storage/team_identity.py::render_identity()` 固定回答是或不是，不依顯示名稱、聊天自稱或模型生成答案判斷。既有 `team_identity` 路由仍處理「組長是誰／設定版本」。這裡的版本是組長身分設定版本，不是團隊偏好版本。

頻道與 DM 保存身分答案時都在 transaction 內重新讀取正式設定，並標記 `backend:team-identity`。兩個正式 adapter 的回答均使用既有身分失效機制識別的 `+team-identity` prompt revision suffix；因為一般回答也會收到正式身分 context，更換組長時會保守地使這批舊回答失效，但保留歷史原文。這也會移除該批回答的 AI 記憶資格，可能相當於全團隊短期對話記憶重置；不是刪除歷史。DM 一般回答也在保存時驗證產生回答所依據的身分版本。此修正不回填歷史 artifact 的 marker。

## Discord 驗證

先確認 Bot 已重新啟動並載入本次修正。測試不需重新指定組長或更改團隊偏好。

1. **組長私訊：**「我是組長嗎」→「是，你是目前設定的正式組長。」
2. **其他有效成員私訊：**「我是組長嗎」→「不是，目前正式組長是 @正式組長。」即使顯示名稱相同，也不能變成組長。
3. **私訊：**「組長是誰」→ 列出 DB 中的正式組長與組長設定版本。
4. **組長私訊：**「你好」與「我是組長嗎」各測幾次；一般正常排隊／傳送中不再夾帶「尚未確認送出」警告。不要以大量訊息測試 API。
5. **頻道：** `@Bot 我是組長嗎` 與 `/ask question:我是組長嗎` → 依實際提問帳號回答；公開 `/ask` 的正式答案不能被交付狀態通知覆蓋。若受眾驗權不允許公開，仍依原有流程改走私人交付。
6. **私人 `/ask`：** 選 `private:true`；私人 placeholder 可顯示正在傳送或已私訊，正式答案只送本人 DM。
7. **待確認入口：** 私訊「待確認」；若有可用草稿，預覽仍照原流程交付與驗權，不因其他 worker 正在傳送而多出交付警告。此步不確認或套用草稿。

真實競態、Discord 拒絕與 timeout 不一定能靠手動對話穩定重現，改以離線注入驗證，不修改正式 DB 或故意破壞正式權限。新測試依專案約定只留 local，不隨 PR 推送。

## Local 驗證方式

在 repo 根目錄執行：

```powershell
.\text_bot\.venv\Scripts\python.exe -m pytest tests/test_delivery_status_identity_fix.py tests/test_team_identity.py tests/test_private_chat.py tests/test_team_storage.py -q
Push-Location voice_bot
node --test test/delivery_status_identity_fix.test.js test/outbox.test.js test/dm_chat.test.js test/confirmation.test.js test/mention_chat.test.js test/help_and_ask.test.js
Pop-Location
```

新測試涵蓋兩個獨立 Python CLI 程序同時領取、Node 交付競態、租約到期、失敗與結果不明的重試、權限暫停、內容失效、各入口提示及例外、Python 回傳前 timeout 的公開答案覆蓋防護、可信帳號比對，以及頻道／DM 的正式答案存檔與更換組長後失效。SQLite write transaction 使用既有的 `BEGIN IMMEDIATE` 與 30 秒 busy timeout。Claude review 與最終測試結果記於 PR。
