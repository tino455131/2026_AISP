# P05 即時來源授權報告

日期：2026-12-09。Phase 1，基於 P04；不新增 schema migration 或模型工具。

## 修改

- `team_storage/access_policy.py`：不可變 SourceRef／SourceAccessResult，統一 allow／deny／unknown、錯誤碼與完整授權來源集合。失敗不回部分來源或隱藏資料。
- `text_bot/source_access.py`、`channel_access.py`：正式 gate 同時確認人與 Bot；以新 REST guild／roles／owner、member、channel及parent判權。private thread獨立查指定成員資格；相容舊cached介面不作正式來源gate。
- `meeting_ai/ask_channel.py`、`tool_context.py`、`tools.py`：問答／記憶及每次source-bound工具呼叫使用同一契約，拒絕部分或不匹配grant；沒有scope的舊context只能使用history。原文在驗權成功後才讀取。
- `meeting_ai/discord_session.py`：權限查證採REST-only，不connect Gateway。同一次問答共用延遲建立的client並在結束關閉；只重用連線，不快取grant。
- Node `source_access.js`、`replies.js`、`outbox.js`：送前重抓owner／roles／member／來源與private membership；內容載入前、begin／送出前各驗一次。unknown暫停，跨來源公開目的地拒絕，無來源artifact的拒絕政策保留。
- `meeting_ai/check_source_access.py`：只讀CLI，輸出decision／error_code，不取原文、不寫DB、不發訊息、不呼叫AI。spec／README及tool契約同步。

## 證據

- 完整本機：Python **275 passed、1 skipped**；Node **86 passed**。P05新增26個Python及9個Node案例，測試依既有偏好只留本機。
- 覆蓋private thread不繼承parent存取資格、角色變更、使用者／Bot拒絕、查證失敗、部分授權、跨使用者隔離、偽造grant、內容產生後撤權時begin／送出數=0、REST-only及client重用。
- 最終REST-only CLI實際檢查目前server的一位成員及頻道，回allow／error_code=null、exit0。只驗真實權限metadata；沒有做真實撤權、private outsider或Discord訊息發送測試。
- Claude第一輪同意安全設計，建議降低Gateway連線負擔及補網路例外；已改REST-only、共用client並補驗。第二輪明確同意，無剩餘P05阻擋問題；Claude僅做靜態review，測試由Codex執行。
- Git index隔離發布副本原有測試：Python **126 passed、1 skipped**；Node **32 passed**，不依賴本機未推送檔案。不宣稱CI或真實Discord撤權／發送整合通過。

## 你可以怎麼驗證

請依 [P05驗證說明](p05-source-access-verification.md)：先執行不需重啟的只讀CLI，比對allow／deny／unknown及exit0／1；再跑本機Python（26 passed）與Node（pass9、fail0）測試。真實@Bot回歸需部署重啟Node，會呼叫OpenAI，與無token驗證分開。

目前未重啟正式Bot、未手動變更正式DB或server ACL。最終判權與外部發送之間仍有網路窗口；新來源證據／完整來源污點由P06接入，不宣稱跨系統原子授權或已完成PTC。
