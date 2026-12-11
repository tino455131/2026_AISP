# P08 自然語言路由報告

日期：2026-12-09；基於 P07，無 schema migration。

- `ask_channel.py`／`routing.py`：通用 tools 路由與真實能力說明，不再要求正式操作先讀 history。問候、拒答、功能／正式身分／尚未提供功能查詢不載入歷史或問答記憶；資料路由才驗權載入。可信 metadata 與 QA 保存仍使用 DB。
- `tool_loop.py`：需要資料時不能接受沒有工具依據的捏造回答；沒有適當工具時固定說明尚未提供，不誤報上游故障。待確認／釐清／queued 固定呈現，一次 write 完成就停止，由後端恢復下個具名步驟。
- `prompt_loader.py`／`core.md`：從同一次讀取取得正文與版本指紋，QA 實際保存該 revision。core 1.2.0 同步 spec v1.3 的歷史／記憶分離、soft delete 與 until-ACK。
- P07 的 scope、來源與 write service／plan 檢查保留；無 scope 舊 `current_channel` 呼叫保留原相容行為。未提前啟用 P13 tools。

## 驗證

- 最終 Python **381 passed、1 skipped**；Node **86 passed**。P08 **16 項**針對性案例通過；測試只留本機。
- 隔離發布副本使用 staged tree 與原有測試：Python **126 passed、1 skipped**；Node **32 passed**。P08 CLI 五項 true、exit 0；P07 CLI 回歸也通過。
- Claude Code Opus（claude-opus-5-5）兩輪靜態 review；修正未提供功能被誤報上游失敗後同意無剩餘 P08 阻擋問題。Claude 未執行測試。
- 一個原有本機測試原先假設提早載入記憶，已改為資料路由主動呼叫 lazy loader，仍驗同 owner／live grant 與不同 owner 隔離；沒有為舊預期恢復提前讀取。

## 你怎麼驗

```powershell
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_routing
$LASTEXITCODE
```

在 repo 根目錄執行；五項 true、最後 0 即成功。無 key／網路／正式 DB／Bot 重啟需求。完整案例與限制見 [P08 驗證](p08-routing-verification.md)。

本次未主動修改正式 DB／ACL、未重啟 Bot 或發真實測試訊息；Python worker 下一次問答會載入工作目錄。未宣稱真實 OpenAI／PTC／Discord 驗收，router 仍可能誤判，也不保證模型呼叫前零 token。完成此項 PR 後才接續 P09。
