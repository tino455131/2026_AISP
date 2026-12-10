# P15 離線解析元件

新增 `task_resolution.py` 的純解析接口與 `check_task_resolution.py` 的公開驗收指令。精確解析 mention／ID／唯一名稱，對同名、離隊、Bot 或未驗完整名單要求釐清；日期以顯式確認時區及固定參考時間解讀，回 UTC、當地時間、參考時間與 settings version。缺時刻、模糊日期、DST gap／fold 不猜值。

本輪僅為 P15 離線部分，未完成 Phase 2 或 P15 的正式 Bot 接入。沒有模型呼叫、DB／Discord 操作、新 tool、migration 或 Bot 重啟；P13 TOOL01／02 保持交由原組員實作。resolved 是欄位解析結果，不是建立任務的授權；未來正式接入仍需確認時區及完整成員快照的可信讀取、指派意圖、來源／角色與版本重驗。

驗證：公開 smoke16項 true／exit0；本機專項83 Python passed，完整606 Python passed／1 skipped、126 Node passed。精確 staged 檔案匯出的發布副本126 Python passed／1 skipped、32 Node passed，P15公開smoke與P13 fixture smoke均通過。文件的自訂輸入流程已在 Windows PowerShell 5.1／PowerShell 7 實際執行，中文與 UTC round-trip 正確；這些均為合成資料，未驗正式 Bot／API。

Claude Code Opus（實際 `claude-opus-5-5`、high）三輪靜態 review，最終 AGREE、無具體阻擋問題。前兩輪審閱完整元件／CLI／驗證文件與本機測試；第三輪聚焦更動函式、相關測試及更新文件。修正晚間／凌晨語意、未補零時刻、DST 過期候選、時區例外／主機別名、數字名稱與 ID 衝突，以及「下週日」兩種週起點歧義。Claude 沒有執行測試，上述測試由 Codex 執行。

操作與輸入範例見 [驗證說明](p15-offline-resolution-verification.md)。一般測試留本機，PR 只提交兩個程式檔與這兩份文件。
