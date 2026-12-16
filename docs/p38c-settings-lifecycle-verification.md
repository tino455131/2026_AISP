# P38-C 設定草稿生命週期

驗證步驟、預期結果與限制，請見 [p38c-settings-recovery-verification.md](p38c-settings-recovery-verification.md)。

設計重點：

- **確認權限**：以 `pending_actions.expires_at` 為準，1 小時，不延長。
- **結構化值保留**：只限仍符合資格的未完成 `team_settings` 草稿。資格條件：
  - 同一 DM、同一位現任組長，組長 epoch 沒變。
  - 正式設定版本沒變。
  - 來源和來源歷史沒變。
  - 預覽確實送達。
  - 沒有被取消或取代，原始輸入沒有失效。
- **沒有計時器**：資格一失效，就照原本的 cleanup 遮蔽。
- **其他規則不變**：私人摘錄、candidate ledger、歷史紀錄、AI 記憶。
- **沒有 schema 或 migration 變更。**
