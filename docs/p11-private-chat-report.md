# P11 一般 DM 與私人受眾

新增獨立 `dm_chat.js`／`ask_dm.py` 入口，DM 不需 @，由部署 server 與即時成員資格綁定團隊。明確提及一個來源才提供 history；多來源、非成員或無法驗權先拒絕／澄清，不讓文字自行指定 guild。

新增 `private_chat.py`，使用實際 DM channel ID 與 owner／來源集合隔離 session；不建立假 source、不將 DM 寫入普通 messages。owner-only Artifact 與既有 outbox 在 ACK 後提供私人記憶，歷史永久保存，memory／delivery TTL 分開。私人 input digest 使用獨立 key 的 HMAC，不進模型或 log。

新增 PrivateAudience 與 sticky 私人 provenance；private projection 需綁定本人／現任組長及來源 ACL。一般 project write service 與共享資源寫入會攔截私人污點，固定私人草稿由 backend service 明確註冊，模型不能設定例外。

未新增 migration、未重啟正式 Bot；真人確認 UI 留在 P12、設定 tools 留在 P13。驗證與實測步驟見 [P11 驗證](p11-private-chat-verification.md)。完整本機測試449 Python passed／1 skipped、106 Node passed；新增針對性19 Python／8 Node。Claude Code Opus（實際claude-opus-5-5，high）兩輪靜態review後同意。發布副本原有126 Python passed／1 skipped、32 Node passed，P11範例七項true、P10範例六項true。測試留本機。
