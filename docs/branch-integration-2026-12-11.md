# 2026-12-11：共用功能與 TOOL01／02 分支整合

先前每個 P 的 PR 以相依功能分支為 base，merged 只表示進入該 base，不會自動一路傳回 claire／main。本次從最新 claire 建立乾淨整合分支，合併現有 main 與已完成 P02–P15 分支，再加入 TOOL01／02，保留原 commits／作者與歷史，未 force-push 或刪除共享分支。

## 整合來源

| 來源 | 範圍 |
|---|---|
| 已完成 P02–P12 分支 | 正式組長／成員、工具驗證與 registry、來源權限、provenance、自然語言路由、PTC、交付、私訊與真人確認 |
| P13-A PR #38，原基線63eaf36 | 設定 DTO／service／plan／原子草稿與確認套用 |
| P15 PR #41，bb81f73 | 離線成員與期限解析，正式 Bot 接入仍未完成 |
| [TOOL01 PR #42](https://github.com/tino455131/2026_AISP/pull/42)，5ce55ea | draft_team_settings，僅新增自己的模組 |
| [TOOL02 PR #44](https://github.com/tino455131/2026_AISP/pull/44)，625efa8 | apply_team_settings，僅新增自己的模組 |

合併無衝突。相對已完成 P15 的 bb81f73，整合程式樹只新增這兩個正式 tool；其餘程式內容相同。另更新設定驗證文件及本整合紀錄。尚待 review 的 PR #43 是新增 TOOL10／11 的 spec 擴充，保留原 PR，沒有夾入這次功能整合。

## 如何驗證

在 repo 根目錄（PowerShell）：

```powershell
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_team_settings
$LASTEXITCODE
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_task_resolution
$LASTEXITCODE
```

設定工具預期 `fixture_mode: false`、14項 true、exit0；P15 預期16項 true、exit0。前者實際載入兩個正式模組，但使用臨時 DB、fake parser 及合成 Discord ACK；後者只用合成成員與固定時間。兩者都不讀 key、不連模型／Discord、不改正式 DB。詳細操作見 [設定工具驗證](p13-team-settings-verification.md) 與 [P15離線驗證](p15-offline-resolution-verification.md)。

另用本機腳本驗正式 draft／apply 在 direct 與 PTC 合成 transport 下沿用同草稿、同原確認事件與同設定版本，draft 不在重播時重解析；一般 DM 只有 draft、不提供 apply。一般測試及腳本依既有偏好不 push。

完整回歸初次有一個舊測試仍假設組長 DM 無任何 tool；正式雙模組啟用後應只提供 draft，故調整本機斷言，繼續確認沒有 history／apply、私人 audience 與 request digest 隔離。沒有為測試改弱權限或修改正式程式。

完整回歸606 Python passed／1 skipped、126 Node passed；乾淨發布副本126 Python passed／1 skipped、32 Node passed；正式工具14項、P15離線16項及其他公開範例全通過。正式 direct／PTC 額外10項事實全true，明確驗兩個 draft runner／transport 與兩個 apply transport 均執行。Claude Code Opus（實際claude-opus-5-5、high）兩輪靜態review最終AGREE；Claude未執行測試，上述測試由Codex執行。沒有 migration、正式資料修改或 Bot 重啟；Phase 1 的離線設定閉環可驗，真實自然語言／Discord／hosted PTC 仍待部署後驗收，不因此宣稱 P15 正式接入或 Phase 2 完成。

## 後續分支流程

每個功能從最新 claire 建立自己的 feat 分支，實作、驗證、Claude review 後 PR 到 claire。整合驗證通過，再由 claire 發 PR 到 main；遵守 GitHub 保護規則，不把前一個 feat 分支當下一個 PR 的長期 base。main 同步後再讓 claire fast-forward 跟上 main 的 merge commit，維持清楚共同基線。

本機尚未提交的 README／DECISIONS／CONTRIBUTORS、測試及其他檔案不屬於本次提交；整合在獨立 worktree 執行，保留原工作目錄。
