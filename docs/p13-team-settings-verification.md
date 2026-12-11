# P13 設定工具：如何驗證

先在 repo 根目錄執行（PowerShell，不需啟動 Bot）：

```powershell
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_team_settings --fixtures
$LASTEXITCODE
```

預期 `ok: true`、`fixture_mode: true`、14 項 checks 全部 `true`，exit code `0`。它使用臨時 SQLite DB、臨時 tool 模組、fake parser、合成 Discord ACK，直接跑正式共用 service／transaction／確認入口；不連模型或 Discord、不讀 key、不改正式 DB。結束會清除臨時檔。

| checks | 驗證結果 |
|---|---|
| missing_fields_do_not_apply、unconfirmed_zero_versions | 缺欄位／尚未確認不新增設定版本 |
| backend_status_not_model_success | 模型自稱成功的文字被後端待確認文案取代 |
| complete_draft_waits_for_confirmation、old_draft_superseded | 回覆指定草稿補齊後建新稿，舊稿失效 |
| pair_loads、native_confirmed_workflow_applies | 兩模組契約可載入，真人確認後透過共用 executor 套用 |
| new_click_reuses_old_confirmation、one_settings_version | 新一次按鈕重試沿用原 ce，只新增一個設定版本 |
| no_unselected_contact_failed | 不擅自加入未選事件或門檻 |
| no_schema_migration、input_archive_kept | schema 仍 v2，私人輸入歷史仍保存 |
| dm_replay_not_a_new_draft、former_leader_replay_denied | 同 DM 重播不建新稿，前組長不能重播套用結果 |

再執行不含 fixture 的檢查：

```powershell
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_team_settings
$LASTEXITCODE
```

**正式 TOOL01／02 已由 PR #42／#44 交付。取得整合版本後，這個不含 flag 的指令應為 `ok: true`、`fixture_mode: false`、14項 true、exit0**，確實載入 `meeting_ai/team_tools/` 的兩個正式模組。只有舊 P13-A 共用前置或缺少任一模組時，才預期 `TOOLS_NOT_INSTALLED`／exit2。`--fixtures` 只驗共同基線，不能取代正式模組驗收；不要把臨時 fixture 當正式 tool 提交。

## 本機細項與回歸

一般測試依使用者要求不 push，乾淨 clone 不包含下列新增測試：

```powershell
$env:PYTHONPATH = "$PWD;$PWD\text_bot;$PWD\voice_bot\voice_stt"
& .\text_bot\.venv\Scripts\python.exe -m pytest tests/test_settings_foundation.py -q
Push-Location voice_bot
node --test test/settings_foundation.test.js
Pop-Location
```

預期 Python51 passed、Node pass11／fail0。案例涵蓋必填／條件欄位、原子 rollback、候選持久化與雙 worker、相同事件換原文、普通 DM 看不到 apply、來源撤權／編輯、確認後期限、換組長、sealed window 重試、direct／PTC 同一操作、延遲 parser 的取消，以及 Node reply／確認／重試／已生效只讀流程。另驗證設定 lineage 不切換一般 DM session／記憶、不觸發不必要 ACL；其他預覽回覆、失效草稿提示、清理後重建無 null 欄位，以及 history 與 draft plan 共存。正向 scheduled／both 與跨午夜時段、到期候選不得重解析、抽取器 strict schema、只有取消按鈕的澄清預覽仍可回覆，也包含在內。完整回歸數量與 Claude review 結果見 [交付報告](p13-settings-foundation-report.md)。

抽取器使用 Responses API 的 `text.format` Structured Outputs；參數形式依 [OpenAI 文件](https://developers.openai.com/api/docs/guides/structured-outputs)。本輪不驗真實 API 的可用性、自然語言品質或延遲／費用。

## 正式 tools 完成後的 Discord 驗收

正式模組與共用基線已整合；仍需部署該整合版本並重啟 Bot，才可做以下 Discord 驗收。本輪分支整理沒有重啟 Bot；離線 fake parser／合成 ACK 不等於 live OpenAI、hosted PTC 或 Discord E2E。

| 操作 | 預期 |
|---|---|
| 現任組長 DM「時區台北」 | 待補欄位預覽，不能確認，未生效 |
| 使用 Discord reply 回覆該預覽，補上全部偏好 | 新草稿明列完整設定；舊草稿 superseded，舊按鈕失效 |
| 不 reply，只說「好」 | 不任選草稿，不產生確認或設定版本 |
| 按本人完整草稿的確認 | 保存真人確認，再套用，回實際 version／effective_at |
| 已確認但套用暫時失敗 | 不宣稱生效；原預覽提供重試套用，不新增 ce |
| 同一預覽再按一次 | 回同一歷史版本，不重複新增 |
| 前組長／已撤來源權限／過期後首次套用 | 拒絕，無新設定版本 |
| 一般成員 DM 或 @Bot | 保留原問答；無權呼叫組長設定工具 |

P13-A 沒有啟用提醒、每日摘要排程或額外 DB 欄位。Discord ACL 查驗與 SQL transaction 不能原子化，仍有最後一次驗權至操作間的時間差；不能將離線驗收當作正式 Discord E2E。
