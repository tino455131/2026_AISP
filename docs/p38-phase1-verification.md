# P38：Phase 1 多輪對話與設定驗證

## 完成範圍

同一位組長在同一個 DM 中，只有一份有效且已送達的 source-free 設定草稿時，可直接傳「台北」，等 Bot 回覆後再傳「2天」。後端接回實際 preview，保留已答內容，設定為台北時區與截止前 2880 分鐘提醒。這不等於確認，正式偏好仍須真人按指定版本的確認按鈕。

普通短答的自動焦點只支援 source-free 團隊設定。多份草稿、來源受限或無法唯一對應時，要求用 Discord reply 指定；不取最新一份 pending。明確 reply 優先，但原訊息失效就拒絕，不能悄悄改綁另一份。

## 架構與接點

```mermaid
flowchart TD
  A[DM 訊息] --> B[同一 DM 的有界 queue]
  B --> C[DB turn lease 與原事件關聯]
  C --> D[唯一已送達焦點／明確 reply]
  D --> E[角色、來源、preview、版本重驗]
  E --> F[帶 metadata 路由／必要時載入受限前文重判]
  F --> G[TOOL01 與已綁問題的型別解析]
  G --> H[新 immutable 草稿；相同內容保留原草稿]
  H --> I[outbox ACK 後才可作下一輪焦點]
  I --> J[真人確認指定版本才執行 TOOL02]
```

- `team_storage/conversation_focus.py`：由已送達的 preview 與正式草稿關聯重建 focus；在 `operation_requests` 保存 turn lease、事件選擇與結果。只保存 metadata／HMAC，不另存私人原文。
- `TeamStore.connection()`：P38 worker 的 write transaction 在開頭與 commit 前驗 lease；coroutine 結束／取消會先標記原 worker 已取消並保留 guard，再由隔離副本釋放 lease；過期或被替換的 worker 不能繼續寫入。lease 預設 90 秒，其他未綁 P38 lease 的原有使用方式不變。
- `meeting_ai/ask_dm.py`：明確 reply／唯一 focus 綁定、最小 metadata、native 暫停／恢復、事件 replay；同一事件的重複 worker 最多短等約一秒，不能重跑成功的模型結果。
- `meeting_ai/ask_channel.py`：新增 bounded `conversation_context` 路由，必要時先取有權且有效的 DM QA 前文，最多重判一次。問候／明確職責外路由不讀完整歷史；正式身分仍從當前 DB 回答。
- `meeting_ai/settings_parser.py`：只有實際已問欄位能決定短答用途。唯一時長欄位可解析天／小時／分鐘與整數分鐘換算；兩個時長欄位或缺少必要單位時先釐清。其餘交給原 strict schema extractor，不猜未提供值。
- `team_storage/team_settings.py`：保存真實 DM origin，保留舊草稿 origin 回復方式；完全相同的設定只重新預覽同一個 pending。preview 的額外 source labels 也必須保留與驗權，不能因 pending 本身無 source 而抹除。
- `settings_presentation_v3.py`：新 source-free preview 使用 format 3，說明可直接回答；format 1／2 的文字與驗證保留。source-bound preview 仍用要求明確 reply 的 format 2。
- `dm_events.py` 與 Node DM change handler：觀察啟用後的 DM 刪除／編輯事件，保留處理版本原文，但使該 DM 的舊 QA 記憶失效、fence in-flight turn，停止依賴該輸入的未確認草稿；不改已生效正式設定。Bot 自己更新按鈕等已送達訊息的 edit 不當作本人輸入失效；刪除實際 preview 仍使該 preview 不能接續。DM 刪改會涵蓋所有設定的 DM guild，即使成員已離開也不靠 fresh membership 忽略刪改。

若上游在新草稿已 commit 後才失敗，同一舊事件重播可能回報草稿失效；不重建或套用。可等 outbox 送達新 preview，或傳「待確認」查看已保存的版本，再以新訊息繼續。

不新增 schema／migration。共用 provider metadata 的介面可由 Phase 2–4 接入任務、進度與 inquiry；這些後續領域功能本次未實作。

## Phase 1 真人驗證

使用目前正式組長帳號，準備一份未過期草稿。若有多份，先用「待確認」查看並透過各草稿按鈕取消不需要的版本；不要直接改 DB。舊草稿原期限不延長。

| 步驟 | 操作 | Expected |
| --- | --- | --- |
| 1 | 私訊「我要設定團隊偏好，先問我需要的資料」 | 新預覽先問最多兩題，只有取消；尚未生效。若有正式設定，帶入既有值，不重問已知值。 |
| 2 | **不用 Discord reply**，直接傳「台北」 | 保留台北時區；不再問台北是哪個會議／任務。 |
| 3 | 等 Bot 回覆後直接傳「2天」 | 顯示截止前 2 天提醒，時區保留；繼續問缺欄位，尚未生效。 |
| 4 | 傳「不用追問；只在遇到阻礙或逾期時通知組長；每天18:00整理摘要；每天09:00到21:00可以發訊息」 | 完整中文預覽，含台北、2天、不追問、阻礙／逾期、18:00、每日09–21；出現確認與取消。 |
| 5 | 先只傳「好」 | 僅查看待確認草稿，不能新增正式設定。 |
| 6 | 核對後按指定訊息的「確認此版本」 | TOOL02 保存正式設定、顯示生效版本；相同確認重試不能多新增一版。 |

若已有正式設定，步驟 2／3 請明確說「時區改台北」「截止前改成2天提醒」，或開一個確實缺少這兩項的測試草稿。已填滿的草稿不會假裝重新問過問題；含糊短答應釐清。

### 其他必要情境

1. **切題與恢復**：設定中途問「組長是誰」或傳「暫停設定」。接著只傳短答時應提示恢復；傳「回到設定」後重新顯示同一個有效 pending，再可回答，不新增相同草稿。也可用「待確認」重新查看。
2. **一般追問**：「組長是誰」→「那我呢」應回答本人是否正式組長，以當前 DB 為準。一般問候、無關查詢及群聊未 @ 的原規則不變。
3. **多份草稿**：兩份有效設定並存時，普通短答應要求選擇；明確 reply 到其中一則才續填，不把答案填進另一份。
4. **取消／到期／取代**：按取消、讓草稿到期、或用新版取代後，舊 preview 不能被恢復或確認。傳「回到設定」只會說明無有效草稿，不因恢復指令另建一份。改組長／成員離開後重新驗證資格。
5. **重啟**：等一輪問題與草稿送達後重啟 Bot，再傳下一個答案，應仍能接續；不是只靠 Node 記憶體。如果中斷正在執行的 Python worker，可能要等最多約 90 秒 lease 回收，再重試未收到回答的訊息。
6. **快速連發**：同一 DM 的「台北」「2天」依序處理到上一輪 preview 送達；超過 8 則待處理會明確提示等候。不同使用者不互相卡住。Node 尚未處理的 queue 不是 durable message inbox；程序中斷後，沒有收到答覆的訊息需重新送出，不能假稱已套用。
7. **刪改**：在 Bot 啟用後刪除／編輯這輪的本人設定輸入，舊 QA 記憶及依賴的未確認草稿應失效；不能以舊內容接續。處理版本原文保留供歷史查核，編輯後不自動重跑舊指令；以新訊息重新提供。更新前錯過的 Discord 刪改事件不會自動回溯重建。
8. **隔離／來源**：其他組員不能續填或套用組長草稿；沒有明確來源的 DM 不自動帶入某頻道。source-bound preview 的權限仍在讀取與送出時重驗。

以上會消耗目前配置的 OpenAI API 額度，成功問答／設定會依既有規則寫入正式 DB。這次功能只收集與保存偏好，不宣稱提醒／追問／摘要 scheduler 已上線。

## 離線與合成驗證

```powershell
.\text_bot\.venv\Scripts\python.exe -m pytest tests/test_p38_conversation_focus.py tests/test_settings_foundation.py tests/test_settings_presentation.py tests/test_private_chat.py -q
.\text_bot\.venv\Scripts\python.exe -m pytest tests meeting_ai/tests text_bot/test -q
Push-Location voice_bot
node --test --test-reporter=dot "test/**/*.test.js"
Pop-Location
```

tests 依既有約定只留 local。direct／PTC 的 focus/service 合成案例不等於真實 hosted PTC 驗收。目前部署 mode 保持原值；真實 OpenAI 合成測試使用 temp DB、合成身分與假 Discord ACK，不讀正式對話、不發 Discord 訊息。真人 Discord Phase 1 結果由上述步驟另驗，不用 unit tests 代替。
