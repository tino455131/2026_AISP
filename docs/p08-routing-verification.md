# P08 驗證與接入說明

## 一個指令驗主要行為

在 repo 根目錄：

```powershell
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_routing
$LASTEXITCODE
```

成功：五項都是 `true`、最後為 `0`。使用假模型／合成 context，不讀 key、不連 Discord／OpenAI、不影響正式 DB，不需 Bot 重啟。

| 結果 | 判準 |
|---|---|
| greeting_and_refusal_read_no_content | 問候／固定拒答不讀 history 或 conversation memory |
| settings_selected_without_first_history | 可直接選提供的設定工具，tool_choice 為 auto |
| waiting_stops_without_extra_model_call | 待確認立即結束，不再請模型生成下一輪 |
| capabilities_match_context | 能力說明只列該 context 真正可用工具 |
| prompt_revision_from_loaded_file | 使用 loader 同一次讀取的版本及正文指紋，來源 spec 為 v1.3 |

## 本機案例

測試檔依既有偏好只留本機；乾淨 clone 不包含新增測試。可執行：

```powershell
$env:PYTHONPATH = "$PWD;$PWD\text_bot;$PWD\voice_bot\voice_stt"
& .\text_bot\.venv\Scripts\python.exe -m pytest tests/test_natural_language_routing.py -v
```

預期 16 passed。包含兩種 registry／允許清單、五種非資料路由、設定類工具選擇、四種 terminal 呈現／寫入停止、禁止無工具捏造完成、實際 QA 保存 prompt revision，以及歷史保存／until-ACK prompt 政策。

## 實作範圍

正式 context 使用 `tools` 路由並依實際 tool definitions 產生能力說明。handler 仍走 P07 executor，沒有可信 plan／service 的 write 不會出現；完成一筆 write 後停止，後端 workflow 需明確恢復下一個具名步驟，不能照模型呼叫次序遞增 slot。

`capabilities` 與 `out_of_scope` 由後端固定呈現。路由本身仍由模型判定；prompt 拒答不代表 API 呼叫前零 token，也不保證模型永不誤判。一般問候／拒答不載入專案或問答內容；可信身分、來源版本 metadata 與 QA 歷史／outbox 保存仍可存取 DB，不宣稱整個 Discord 事件完全不做 SQL。

history／conversation memory 在需要資料的路由才讀取。既有無 ExecutionScope 呼叫者的舊 `current_channel` 路由保留 first-history／flat-result 相容；正式使用者 context 不受這項相容路徑限制。沒有適當工具時以unsupported固定呈現實際能力，不偽報UPSTREAM_UNAVAILABLE，也不捏造結果；空 history 回 NO_HISTORY，等待／排隊使用固定文字，不宣稱已確認、已套用或送達。

核心 prompt 更新為 1.2.0、依據 spec v1.3：歷史無期限與短期記憶分離、soft delete 及 until-ACK。實際保存的 prompt_version 為 loader metadata＋正文指紋；正式組長回答另標記後端模板。舊 seed API 的常數不是正式 QA 版本來源。

正式 registry 仍只有 history；P13 設定工具未提前啟用。真人確認 UI、一般 DM 與 PTC 由後續 P12／P11／P09 接入。部署後可用 `@Project Assistant 你現在可以做什麼`、`摘要目前頻道`、無關查詢回歸；會讀正式設定／資料並呼叫 OpenAI，本次離線案例沒有代替真實驗收。Python worker 下次問答會讀取工作目錄；本次未主動重啟 Bot。
