# 團隊設定流程與可讀性

## 本次行為

初次要求設定時，建立尚未生效的團隊草稿。待補充預覽每次先問最多兩個問題，顯示已填入的內容，並明確要求用 Discord 的「回覆」功能回覆該則草稿。可以一次提供更多設定；不替使用者選擇預設值。

新版不顯示 JSON、英文欄位名稱、收件陣列、完整 UUID 或校驗雜湊。時間、星期、提醒與事件改成中文；完整草稿顯示本次設定與確認方式。未補齊時只有取消按鈕，補齊後才顯示「確認此版本」。設定尚未確認時不會生效。

偏好會影響整個團隊，不是一般組員的個人設定。提醒、追問與摘要的偏好可保存，但這次沒有新增後續排程功能。

## 實作位置

| 檔案／function | 工作 |
| --- | --- |
| `team_storage/settings_presentation.py` | 固定中文格式、值翻譯與最多兩個問題的順序。 |
| `team_storage/workflow_delivery.py::render_preview()` | 保留原版文字；依交付 proof 的格式版本驗證預覽。 |
| `WorkflowDeliveryMixin._queue_confirmation_preview_in_transaction()` | 新的標準設定預覽使用 format 2；同事件 replay 沿用既有格式、artifact、nonce 及內容。 |
| `team_storage/team_settings.py::prepare_inputs()` | 讀取被回覆預覽綁定的問題欄位，與原有來源／草稿綁定一起驗證。 |
| `meeting_ai/settings_runtime.py` | 中文操作提示，將可信問題脈絡交給預設解析器；原有兩參數 injected parser 介面保留。 |
| `meeting_ai/settings_parser.py` | 理解回覆草稿的短答；未提及的值仍為 null，歧義不猜。 |
| `meeting_ai/ask_dm.py`、`ask_channel.py` | 後端標記設定草稿回覆，讓簡短偏好回答走設定工具路由。 |

問題欄位放在既有 workflow authority 的 JSON，參與 request digest，並在交付時核對是否對應實際顯示的問題；不新增 DB 欄位或 migration。確認仍綁定原本的完整 pending ID、payload digest、版本、真人帳號與實際 Discord 訊息，不依顯示文字或模型回覆授權。

解析前與保存新版草稿時，會再次比對問題欄位與已驗證的實際預覽；同一 Discord message ID 若對應多筆預覽交付，會拒絕猜測。預覽呈現已保存的偏好與所選彙報方式；資料中未啟用的排程成員另行標明。畫面標籤不是既有 worker 是否發送事件通知的保證；本次不新增後續排程，也不修改既有任務聯繫 worker 的政策。

## 舊草稿相容性

- 沒有格式標記的舊 preview 繼續使用 format 1，原文與雜湊不重寫。舊訊息上的按鈕仍依原有規則驗證。
- 同事件 replay 不建立新格式的重複預覽；仍使用原本 artifact、交付及 nonce。
- 回覆有效舊草稿可保留已填設定，產生新版預覽；舊草稿本身不會被重新排版。
- 私訊「待確認」可為仍有效的舊 pending 產生另一則可讀預覽；這不等於確認或套用。
- 既有到期、取消、被新版取代、已套用、角色及來源權限限制仍有效。相容性不延長原本約一小時的草稿期限。
- 舊的非標準手動 seed 資料仍採舊 renderer，避免改寫其既有證據；正式 TOOL01 流程產生的標準設定使用新版。
- format 2 的文字是 immutable evidence；日後改這個格式的文字應增加格式版本，不能覆寫已使用版本的 renderer。
- 新 renderer 的時區顯示、時間／星期語法與問題順序固定在自身模組，不依執行環境 tzdata 或日後 scheduler validator 的變更重排舊文字。有效設定仍由原本的 domain validator 決定，預覽不取代驗證。

## 在 Discord 驗證

使用已指定的組長帳號私訊 Bot。若要保留現有正式設定，測到完整草稿後可選擇取消，不必確認套用。

1. 傳送「我要設定團隊偏好，先問我需要的資料」。首次沒有正式設定時，預期先問時區與截止前提醒，沒有 `{}`、英文欄位清單或長雜湊；只有「取消草稿」。
2. 用 Discord **回覆剛剛的草稿訊息**：「台北時間，截止前 1 小時提醒。」預期保留這兩項，先問接下來最多兩個問題，仍未生效。
3. 回覆最新草稿：「不用追問；只在遇到阻礙或逾期時通知組長；每天 18:00 整理摘要；每天 09:00 到 21:00 可以發訊息。」預期顯示完整中文設定，含台北時間、1 小時、不追問、阻礙／逾期、18:00、每天 09:00–21:00，以及確認與取消按鈕。
4. 核對後按「確認此版本」。預期保存正式設定並顯示生效版本；重複操作不能重複新增設定。這只驗證偏好保存，不代表提醒或摘要排程已上線。
5. **取消與修改：** 另建草稿後取消；原正式設定不變。或回覆草稿修改摘要時間，預期保留其他值，原草稿失效，必須確認新草稿。
6. **舊格式：** 若仍有未到期的舊預覽，可回覆它補充偏好；或私訊「待確認」查看新格式。舊的完整草稿也可直接用原按鈕確認／取消。已過期的舊草稿應拒絕，不會因本次更新重新有效。
7. **一般組員：** 用其他有效成員帳號要求修改團隊設定，不得取得可套用的團隊設定草稿。
8. 若已有正式設定，初次建立修改草稿會帶入現有值，可能直接顯示完整摘要；每次不必重問已確認的資料。

請回覆草稿本身，而非上方的「已建立草稿」提示訊息。單獨說「好／確認」仍只列出草稿，不會自動套用。模型解析可能需要再釐清，以中文預覽為核對依據；歧義不應變成預設值。

## 離線驗證

測試依專案既有約定只保留 local，不推送。

```powershell
.\text_bot\.venv\Scripts\python.exe -m pytest tests/test_settings_presentation.py tests/test_settings_foundation.py tests/test_workflow_delivery.py tests/test_confirmation.py -q
.\text_bot\.venv\Scripts\python.exe -m pytest tests meeting_ai/tests text_bot/test -q
Push-Location voice_bot
node --test --test-reporter=dot "test/**/*.test.js"
Pop-Location
```

範圍包含空白／部分／完整草稿、條件欄位、跨日與週別時段、問題脈絡、無權限／偽造輸入、舊格式原文 golden check、舊排隊預覽 replay、舊確認／取消／套用、同一 pending 的新版預覽，以及分段補充至套用的完整流程。
