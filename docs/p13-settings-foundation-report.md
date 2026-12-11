# P13-A 共用前置交付

完成供兩個設定 tool 使用的 service、DTO、registry／plan、原子草稿與設定 transaction，以及 Discord reply／確認／重試接口。tool 作者只需依 [交接流程](p13-team-settings-implementation-plan.md) 新增自己的模組；兩個都通過契約後才啟用。正式 tool package 本輪只有 `__init__.py`。

流程為：組長 DM → AI 選 draft → 受限抽取 → 固定候選 → 草稿／preview／outbox 同次 commit → 本人確認 → native workflow 呼叫 apply → 回實際設定版本。原文、actor、來源與 confirmation authority 不由模型參數傳入；一般 DM 不能呼叫 apply。

缺欄位不猜值，回覆指定預覽才沿用未確認草稿；新稿使舊稿失效。同事件與多 worker 沿用同候選／草稿，確認後重試沿用原 ce。前組長、失效來源、首次套用已過期均拒絕；sealed summary window 衝突可重試，不能默改生效時間。訊息歷史保留規則不變；candidate 到期只清其 ledger JSON。

沒有 migration，schema 仍 v2；未實作兩個正式 tools、排程或建立分工 issues。沒有重啟 Bot。本輪測試使用隔離 DB／fake provider，未呼叫正式 OpenAI／Discord；尚未驗證真實自然語言及 Discord E2E。

驗證：完整本機523 Python passed／1 skipped、126 Node passed；P13-A 針對性51 Python／11 Node。精確 staged 檔案匯出的隔離發布副本：126 Python passed／1 skipped、32 Node passed，P06／P10／P11／P12 範例全部 true，P13-A fixture smoke14項 true／exit0。不含 fixtures 時 `TOOLS_NOT_INSTALLED`／exit2，符合正式模組未交付的狀態。

Claude Code Opus（實際 `claude-opus-5-5`、high）完成三輪靜態 review，最終 AGREE。修正一般 DM session／記憶被 lineage 干擾、非設定／失效預覽回覆、清理後重建的 null 欄位，並補上原取消按鈕可供澄清 reply 的跨 adapter 證據。Claude 只審閱提供的程式，沒有執行本輪測試；上述執行結果由 Codex 完成，不能當作真實 API 品質保證。

非阻擋後續：過期但未套用的 confirmed 設定 payload 清理、永久錯誤時不顯示重試按鈕，以及儲存層依賴內部 Pydantic DTO 的分層整理；不影響本輪的權限／確認 gate。來源不相容與少數 commit-time 競爭仍以保守拒絕處理，UI 提示可再細分。

使用者可依 [驗證步驟](p13-team-settings-verification.md) 跑14項公開 smoke；一般測試、runtime、key、DB 與無關改動不推送。
