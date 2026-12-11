# P12 真人確認與澄清

新增 native `confirmation.js`／`team_storage/confirmation.py`，提供本人待確認清單、固定版本預覽、確認／取消與 interaction 去重。按鈕僅攜 opaque artifact ID，後端核對實際 ACK 訊息、本人 DM、當前角色、immutable payload、來源聯集與版本；單句「好」不代替確認。

新增缺欄位草稿狀態與固定呈現；缺欄位不能確認，補齊需新草稿。新增 `private_proof.py`，typed 私人證據綁用途、單一目標與真人確認事件，避免同 owner 跨用途重用。正式 customId 路由與舊 demo 分離，未新增 model 確認工具。

只新增確認事件，不直接套用設定、共享進度或轉達。P13 工具與真正 Discord 正向驗收仍是後續工作。沒有 migration、正式 DB 修改或 Bot 重啟。驗證說明見 [操作與 expected](p12-confirmation-verification.md)；完整本機472 Python passed／1 skipped、115 Node passed；P12針對性23 Python／9 Node。Claude Code Opus（實際claude-opus-5-5，high）兩輪靜態review同意。發布副本126 Python passed／1 skipped、32 Node passed，P06／P10／P11／P12範例全true。測試留本機。
