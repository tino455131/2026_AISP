# P10 共用 workflow delivery

新增 `team_storage/workflow_delivery.py`，讓固定控制預覽、本人確認的一般轉達、原來源 service 摘要共用現有 Artifact／delivery／until-ACK。一般無來源 artifact 維持拒絕，沒有 schema migration，也沒有修改正式 DB 或重啟 Bot。

控制資格由有效 pending、本人／現任角色、固定模板、來源聯集及 persisted ledger 推導；轉達綁定 confirmation、當前組長的 command evidence、固定收件人及共享文字。私訊原始指令不轉送。排程摘要使用實際 leased job，會議摘要使用已結束 meeting，送出時以 service 檢查 Bot 權限及完整原頻道受眾，不冒用人類 requester。claim／content／begin 都重驗；取消、設定版本／窗口及交付期限沿用 outbox。

驗證：Python 430 passed／1 skipped；Node 98 passed；新增針對性 Python 20／Node 6；可發布的合成範例六項 true。測試留本機。Claude Code Opus（實際 claude-opus-5-5，high）兩輪獨立靜態 review 後同意。發布副本原有測試126 Python passed／1 skipped、32 Node passed，合成範例六項true。

操作步驟與範圍見 [驗證說明](p10-workflow-delivery-verification.md)。P12 真人確認及 P13／P27–31 producer 仍是後續工作。
