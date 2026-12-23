# Decisions Log

## Code steward review log

擔任 Code steward 的次數按 PR 計算。同一任期負責兩個 PR 就算兩次，同一個 PR 經過多輪審查仍只算一次。輪值起日只用來標示當期由誰負責。

合併前，當期 steward 將姓名和自己的 GitHub 審查連結填入對應決策的 **Code steward** 欄位。沒有對應決策時，每個 PR 在下表各填一列，附上 PR 和審查連結。每個 PR 只登記在一處。

| 輪值起日 | PR 連結 | Code steward | 審查連結 |
| --- | --- | --- | --- |
| 2026-12-21 | [#124](https://github.com/tino455131/2026_AISP/pull/124) | ping | [核准意見](https://github.com/tino455131/2026_AISP/pull/124#pullrequestreview-6442517489) |

## 2026-09-21 — Initial code steward

**Decision / What:** [Tino] is the initial code steward for the team.

**Why:** He is assigned by team agreement.

**Led by:** Group 20

**Code steward:** Tino

## 2026-10-23 — Develop platform decided

**Decision / What:** Discord Bot is our develop platform.

**Why:** Discord is a common platform for collaboration, and the developer platform of bot is mature to integrate AI model. It also provided text and voice modality to fullfil our develop demand.

**Led by:** tino

**Code steward:** ping ( [#7](https://github.com/tino455131/2026_AISP/pull/7#pullrequestreview-5626077251) )

## 2026-10-28 — Python Discord bot starter

**Decision / What:** 新增 `discord_bot/`，以 `discord.py` 建立提供 `/ping` 的斜線指令 bot。

**Why:** 將 bot 起始程式放在既有課程專案內，並以獨立資料夾避免覆蓋專案文件；斜線指令不需要 Message Content Intent。

**Led by:** tino

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-10-28 — 指定伺服器訊息紀錄與歷史匯入

**Decision / What:** 依使用者本次要求，bot 記錄指定伺服器中它有權讀取的文字頻道與討論串訊息，首次啟動並匯入可存取的歷史訊息。此決定取代上方起始版本「不需要 Message Content Intent」的設定。

**Why:** 為未來 AI 記憶建立有伺服器與頻道來源的原始資料。以本機 SQLite 保存，查詢介面限定單一頻道；目前不提供 AI 回答或跨頻道讀取。資料保留期限及成員知情方式仍待團隊決定。

**Led by:** tino

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-17 — 依目前 Discord 權限限制訊息讀取

**Decision / What:** 新增內部 ChannelAccess 與 AuthorizedMessageReader。訊息仍按 guild_id／channel_id 保存；每次查詢重新取得頻道、成員及權限，可列出目前能看見頻道的人類成員。讀取已存訊息須有 View Channel 與 Read Message History；私人討論串另須為成員或在父頻道有 Manage Threads。無法確認權限時不回傳資料。

**Why:** 讓未來 AI 記憶能區分來源頻道，並避免把私人頻道文字交給沒有目前存取權的人。可見名單不持久保存，避免角色、覆寫或成員資格變更後使用過期資料。此決定需要 Server Members Intent；目前仍未加入公開查詢指令或 AI 回答功能。

**Led by:** tino

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-18 — 語音轉文字模組 `voice_stt/`（F6）

**Decision / What:** 新增 `voice_stt/`，把一個音檔轉成台灣繁體中文逐字稿（JSONL 給程式、Markdown 給人看）。在本機 GPU 以 faster-whisper 執行聯發科的 Breeze-ASR-25（Apache-2.0），並做 VAD 跳過靜音、OpenCC `s2twp` 轉台灣繁體、過濾模型在靜音時亂生的句子，沒把握的句子標 ⚠️。與 `discord_bot/` 分開資料夾與 `.venv`，因為語音辨識的套件（含 CUDA 函式庫）很大，bot 本身不需要。程式由 AI（Claude）協助撰寫，見 `PROMPT_LOG.md`。

**Why:** F6「語音輸入、文字輸出」需要能處理台灣口音與中英夾雜（PR、merge、token）的語音辨識；Breeze-ASR-25 正是為此調整的模型。在本機執行，會議錄音不會離開主機。不採用雲端語音 API（例如 OpenAI、Gemini 的音訊模型），因為會把私人會議錄音交給第三方，而且依分鐘計費。Discord 本來就把每個人的聲音分開送給 bot，因此不需要另外做說話者辨識。

**Led by:** ping

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-18 — 語音逐字稿存進 bot 資料庫，沿用頻道權限

**Decision / What:** 新增 `discord_bot/transcript_store.py` 與 `transcript_reader.py`。逐字稿存在與文字訊息相同的 `data/messages.sqlite3`，新增三張表：`voice_sessions`、`voice_lines`、`voice_session_summaries`。資料庫改用 WAL 模式。`AuthorizedTranscriptReader` 沿用 `ChannelAccess`，以語音頻道的 View Channel + Read Message History 判斷能否讀取。`bot.py` 在刪除語音頻道或被移出伺服器時，連同逐字稿與摘要一起刪除。`voice_stt` 新增 `python -m stt.import_session`：每人一個音檔，分別辨識後依時間合併寫入。另新增 `docs/ai_memory_api.md`，作為給 AI 組的讀取介面草稿。程式由 AI（Claude）協助撰寫，見 `PROMPT_LOG.md`。

**Why:**

- 另開新表而不塞進 `messages`：語音句子沒有 Discord 訊息 ID，又多了信心分數與警告標記；分開也讓皓元的表與測試完全不受影響。
- 沿用 `ChannelAccess`：私人語音頻道自動得到和文字相同的保護。
- 開 WAL：bot 與 `voice_stt` 是兩個程式，可以同時寫入，不會互相卡住。
- 會議摘要的「存放、權限、失效」放在資料層，「內容與 prompt」由 AI 組負責：摘要含有原始內容，必須和原始資料遵守同一套權限與刪除規則（撤回同意、刪頻道時一起刪），不能變成繞過權限的後門。

**Alternative rejected:** 把逐字稿寫成 `messages` 表的假訊息；跨頻道的摘要（權限無法沿用單一頻道）。

**Open questions:**

- 沒參加會議但看得到語音頻道的人，能否讀逐字稿？
- 輸出前的聽眾檢查由 AI 組實作。

**Led by:** ping

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-18 — 語音錄音 bot `voice_bot/`（Node.js）與可替換的摘要介面 `meeting_ai/`

**Decision / What:**

- `voice_bot/` 是另一個 Discord 應用程式（自己的 token），用 discord.js 14.28.1 加 @discordjs/voice 0.19.2（內建 DAVE 加密）錄音。
- 組長用 `/record start` 開始錄音。bot 暱稱改成 `[REC]`，並在語音頻道聊天室貼出同意按鈕。**只錄有按「同意」的人**，一句話存成一個 WAV。
- 撤回同意會立刻刪掉那個人的錄音。所有人離開時會自動停止。
- `/record stop` 之後的流程：
  1. 執行 `voice_stt` 的 `stt.ingest_recording`，轉文字寫進資料庫，然後刪除錄音。
  2. 執行 `meeting_ai.summarize_session` 產生摘要：存進 `voice_session_summaries`，並貼回同一個語音頻道（不發 @ 通知）。
- `meeting_ai/` 定義 `MeetingSummarizer` 介面，內建兩個版本：
  - `simple`：關鍵字，不用 API，供測試
  - `claude`：Claude API，用 JSON schema 固定輸出
  - 用 `MEETING_SUMMARIZER` 切換；AI 組可以換成自己的實作。
- 程式由 AI（Claude）協助撰寫，見 `PROMPT_LOG.md`。

**Why:**

- 收音只能用 Node：Python 有 DAVE 解密函式庫（`davey`、`dave.py`），但到 2026-11-18 為止，還沒有正式版的 Python Discord 套件把它接進收音（見下方 Open questions）。Node 的 `@discordjs/voice` 0.19.2 已經可以收音。所以 Node 只負責錄音和同意流程，轉文字與摘要都在 Python，沿用已測過的 `voice_stt`。
- 用獨立的 bot 帳號：同一個 token 不能被兩個程式同時登入，分開也讓錄音出錯不會影響文字紀錄。
- 一句話一個檔：可以精準刪掉撤回者的部分，時間位移也直接記在 `manifest.json`。
- 摘要用介面隔開：使用者想先測完整流程，正式的摘要由 AI 組負責，換實作時不需要改錄音或資料庫。

**Alternative rejected:**

- 用 Craig 等第三方錄音 bot：錄音會經過第三方伺服器，同意流程也無法自訂。
- 把錄音功能塞進皓元的 Python bot：Python 無法收音。

**Open questions:**

- 已在 Discord 實測收音（2026-11-19）：錄到的片段沒有漏收；照稿念 10 句時錯字率約 9%，主要錯在英文術語。1–2 秒的短片段辨識很差，因此轉文字前會把同一人相近的片段接起來。兩人對話的發言順序還沒照稿驗證。
- 錄音同意的公告文字要請全組確認。
- 什麼時候可以改用 Python 錄音（2026-11-18 查到的狀況）：
  - discord.py 本體不支援收音；它的收音外掛 `discord-ext-voice-recv` 有多個社群送的 DAVE 修補，都還沒合併。
  - py-cord 的 DAVE 收音在 PR #3159，預計進 2.9.0rc1；正式版 2.8.1 還不行。
  - 重新評估的條件：py-cord 出了包含 DAVE 收音的正式版，而且有人實測可用。
  - 即使改用也要注意：py-cord 和 discord.py 的模組都叫 `discord`，不能裝在同一個環境。錄音仍然要是獨立的程式和 bot 帳號，省下的只是「多一種語言」。

**Led by:** ping

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-19 — 錄音結束不主動貼摘要：靜音訊息＋「查看」按鈕，透過讀取介面讀

**Decision / What:**

- voice_bot 在語音頻道發的訊息全部改成靜音（Discord 的 SuppressNotifications：只有未讀紅點，不跳通知、不發聲）。
- `/record stop` 之後的進度只用**一則訊息**更新：從「正在轉成文字」到「完成」。
- 摘要不再貼到頻道，只存進資料庫。完成訊息附「查看摘要」「查看逐字稿」按鈕，按的人才看得到（ephemeral）。
- 按鈕執行新的 `meeting_ai/show_session.py`，它只透過 `AuthorizedTranscriptReader` 讀，由 Discord 當下確認按的人能不能讀這個語音頻道，同時當作 AI 組使用讀取介面的範例。
- 程式由 AI（Claude）協助撰寫，見 `PROMPT_LOG.md`。

**Why:**

- 使用者希望不要吵到伺服器裡的其他人。
- 摘要屬於資料庫裡的資料，讀取應該是 AI 組（透過 reader）的事；按鈕是為了現在就能測試這條讀取路線。
- 摘要只留在資料庫，撤回同意或刪頻道時仍能一起刪除。私訊或貼在頻道的副本則刪不到。

**Alternative rejected:**

- 私訊每位參加者：私訊裡的副本無法跟著刪除規則刪掉，關閉私訊的人也收不到。
- 只改成靜音、照樣貼在頻道：看得到頻道的人都會看到全文，也就繞過了 reader。

**Open questions:**

- 看得到語音頻道、但沒參加會議的人，按鈕也能看。這是目前 reader 的規則，測試期間先維持，待團隊決定。
- 為了確認權限，每按一次都會用同一個 bot 帳號短暫連上 Discord，要幾秒。這只適合測試；正式版應由 AI 組在 bot 程式裡直接呼叫 reader。

**Led by:** ping

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-20 — 新增摘要器 `claude-code`：用主機上已登入的 Claude Code 整理會議（測試用）

**Decision / What:**

- `meeting_ai/claude_code.py` 新增 `ClaudeCodeSummarizer`，用 `MEETING_SUMMARIZER=claude-code` 選用。
- 每次摘要執行一次 `claude -p`，提示和 JSON schema 與 `claude` 版相同，做完就結束。
- 安全設定：
  - 在空的暫存資料夾執行
  - 關掉所有工具和 MCP
  - 不把對話存到硬碟
  - 執行時拿掉 `ANTHROPIC_API_KEY`，確保用的是登入帳號
- 摘要器會把文字送到 Anthropic 時（`claude`、`claude-code`），錄音開始的同意訊息會多一行說明。
- 程式由 AI（Claude）協助撰寫，見 `PROMPT_LOG.md`。

**Why:**

- 使用者想在不申請 API key 的情況下，用自己的 Claude Code 訂閱測試真正的 AI 摘要。
- 沒有摘要要做時沒有常駐程式，不佔用額度。

**Alternative rejected:**

- 常駐的 Claude Code 加 Channels：還是預覽版，自己寫的程式只能用開發者測試模式接。
- 透過 Claude 內的介面（mod）轉交：不是官方支援的串接方式。

**Open questions:**

- Anthropic 規定給別人用的產品要用 API key，所以這只用於測試，正式上線要改用 `claude`（API key）或 AI 組的版本。
- 主機（皓元的電腦）要另外安裝並登入 Claude Code。
- 逐字稿會送到 Anthropic：同意訊息已加註，但要請全組確認可以接受。

**Led by:** ping

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-20 — bot 在線上時，有人進語音頻道就自動開始錄音

**Decision / What:**

- voice_bot 新增自動錄音，預設開啟，`AUTO_RECORD=0` 可以關掉。
- 有人進入語音頻道約 3 秒後，bot 自動加入並貼出同意按鈕，不必再等組長下 `/record start`。同意規則不變：**只錄按了同意的人**。
- 一個伺服器同時只錄一個頻道，選人最多的那個；AFK 頻道不錄。`AUTO_RECORD_CHANNELS` 可以只指定某些頻道。
- 自動開始、但最後什麼都沒錄到時，收回 bot 發的訊息，也刪掉空的錄音資料夾。
- 組長手動 `/record stop` 後，那個頻道清空前不會再自動開始。
- `/record start`、`/record stop` 照舊可用。
- 程式由 AI（Claude）協助撰寫，見 `PROMPT_LOG.md`。

**Why:**

- 使用者希望開會時不用記得下指令，只要 bot 在線上就會進入錄音狀態。
- 同意仍然一人一按，所以自動加入不會錄到沒同意的人。

**Alternative rejected:**

- 自動錄下頻道裡所有人：違反知情同意。
- 只要有人進來就一直留紀錄：短暫進出也會在聊天室留下訊息，吵到大家。

**Open questions:**

- bot 會自動進入任何有人的語音頻道（包括閒聊用的），要請全組確認可以接受，或用 `AUTO_RECORD_CHANNELS` 限定開會用的頻道。
- 改成自動之後，錄音開始的時間點變成「第一個人進來」，不再是「組長宣布開會」。

**Led by:** ping

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-20 — 「查看」按鈕的拒絕原因改用 spec 的英文錯誤代碼

**Decision / What:**

- `meeting_ai.show_session` 拒絕時回傳 `{"ok": false, "error_code", "message"}`，代碼照 `spec.md` v1.1 的 `ErrorCode`：
  - 看不到語音頻道：`ACCESS_DENIED_USER`（原本叫 `denied`）
  - Discord 暫時無法確認權限：`PERMISSION_UNVERIFIED`（原本叫 `unavailable`）
  - 找不到錄音、或這場沒有摘要：`NOT_FOUND`（原本叫 `not_found`、`no_summary`），用 `message` 說明是哪一種
- 給使用者看的繁體中文訊息統一由 `show_session` 產生，voice_bot 只負責顯示。
- 程式由 AI（Claude）協助撰寫，見 `PROMPT_LOG.md`。

**Why:**

- `spec.md` 規定程式用英文 `ErrorCode` 判斷原因，繁體中文 `message` 給人看；全組用同一套代碼，AI 組讀取時才不用另外對照。

**Alternative rejected:**

- 保留舊的小寫原因名稱：和 spec 不一致。
- 「沒有摘要」另外新增代碼：spec 的代碼表沒有這一項，而它本來就是「找不到資料」，用 `message` 區分就夠了。

**Led by:** ping

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-20 — 語音頻道改成進來就錄，保留「不要錄我」

**Decision / What:**

- voice_bot 新增 `CONSENT_MODE`，預設 `direct`：
  - 語音頻道裡的人都會被錄，中途進來的人也一樣，bot 會在聊天室 @ 他告知。
  - 不用再按「同意錄音」。
- 按鈕改成「不要錄我」和「繼續錄我」：
  - 按「不要錄我」：刪掉他這次已錄的部分，這次錄音不會再錄他，離開再回來也一樣。
  - 按錯可以按「繼續錄我」恢復。
- `CONSENT_MODE=ask` 可以改回原本「按了同意才錄」。
- 程式由 AI（Claude）協助撰寫，見 `PROMPT_LOG.md`。

**Why:**

- 使用者決定 bot 進語音頻道不用逐一徵求同意，進來的人直接錄。

**Alternative rejected:**

- 完全拿掉退出的方法：不想被錄的人沒辦法刪掉自己的聲音。
- 每個人進來都私訊或 @ 他、要他按同意：使用者不要這種逐一詢問。

**Open questions:**

- 全組要先知道並同意「語音頻道會被錄音」，可以在伺服器公告。也可以用 `AUTO_RECORD_CHANNELS` 只錄開會用的頻道，閒聊頻道不錄。
- spec 沒有錄音同意的規則，見 spec 問題 V3。

**Led by:** ping

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-20 — 摘要器拆成「共用流程＋各來源一個方法」，換來源不用改程式

**Decision / What:**

- 新增 `meeting_ai/llm.py` 的 `LLMSummarizer`。這些都放在這裡共用：
  - 提示詞、輸出格式（JSON schema）
  - 逐字稿排法
  - 回覆解析（JSON 字串、dict、包在程式碼區塊裡的都可以）
  - 負責人代號修正、去掉不存在的行號
- `claude`（API）和 `claude-code` 都改成它的子類別，各自只寫「怎麼呼叫模型」的 `generate()`，所以摘要格式完全一樣。
- `MEETING_SUMMARIZER` 可以填「模組路徑:類別名稱」，掛上任何其他來源，不用改 meeting_ai 的檔案。
- voice_bot 錄音通知裡「逐字稿會交給誰」不再寫死 Claude：
  - simple、claude、claude-code 會自動判斷。
  - 其他來源用 `MEETING_SUMMARY_SENDS_TO` 寫名稱，在這台電腦上跑的模型填 `none`。
- 程式由 AI（Claude）協助撰寫，見 `PROMPT_LOG.md`。

**Why:**

- 使用者之後可能從 claude-code 換成 Claude API 或其他來源，希望很容易切換。

**Alternative rejected:**

- 每多一個來源就在 `get_summarizer()` 加一個判斷：每次都要改 meeting_ai 的檔案。
- 每個來源各寫一份提示詞：摘要格式會不一致，讀取端要分別處理。

**Led by:** ping

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-21 — 語音 bot 和文字 bot 合併成同一個 bot 帳號；新增文字會議 /meeting

**Decision / What:**

- 合併成一個 bot 帳號，用語音 bot 的 token。內部還是兩支程式：
  - Node（voice_bot）負責語音，並註冊所有指令。
  - Python（`team_bot/text_logger.py`，沿用 discord_bot 的程式）負責記錄文字訊息，不註冊指令。
  - 兩支寫同一個資料庫，用 `node team_bot/start.mjs` 一起啟動。
- 原本的 `discord_bot/bot.py` 不改、不刪，還是可以用它自己的 token 單獨跑。
- 新增 `/meeting start`、`/meeting end`、`/meeting status`（spec R05），只有組長能開始和結束：
  - 結束時，直接向 Discord 讀兩則 bot 訊息之間的發言，bot 的訊息不算。
  - 交給和語音會議同一個摘要器，在原頻道貼出會議紀錄。
  - 紀錄存進 `text_meetings` 表，只存摘要和依據的訊息 ID。
- 邀請連結多要「讀取訊息歷史」和「附加檔案」兩個權限。
- 程式由 AI（Claude）協助撰寫，見 `PROMPT_LOG.md`。

**Why:**

- 使用者想在 Discord 裡只看到一個 bot，並且要有開始文字會議的指令。
- 收 Discord 的語音只能用 Node.js（`@discordjs/voice`），文字 bot 是 Python，所以不改寫任何一邊，只讓兩支程式共用帳號。
- `/meeting end` 直接向 Discord 讀那段訊息，不依賴文字記錄有沒有在跑，也符合 spec「結束後按邊界讀取可取得的成員訊息」。

**Alternative rejected:**

- 把文字 bot 改寫成 Node.js：要重寫別人的程式和測試。
- 保留兩個 bot 帳號：Discord 裡會看到兩個 bot，而且要拿到文字 bot 的 token。

**Open questions:**

- 正式任務的建立、提醒、彙報（spec R06–R10）是 AI 組的部分，這裡的待辦只是候選。
- 組長判斷還是用 Discord 身分組，spec 是由管理者設定（spec 問題 O1）。
- 文字記錄會把伺服器的歷史訊息全部存進資料庫，和 spec「一般聊天不長期完整保存」不一致（spec 問題 S3）。

**Led by:** ping

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-21 — 摘要和語音辨識都做成可換的單元；ChatGPT 版本先寫好不開；新增測試用 AI 單元 ai_demo

**Decision / What:**

- 摘要新增 `openai`（ChatGPT API），和 Claude 共用提示詞、格式和檢查。預設不開，現在照舊用 `claude-code`。
- 語音辨識改成可以換的引擎（`voice_stt/stt/engines.py`）：
  - `local`（預設，本機 Breeze）
  - `openai`（OpenAI 語音轉文字 API，預設不開）
  - `模組路徑:類別名稱`
- voice_bot 和 team_bot 啟動時可以加參數，只對這次啟動有效，會蓋過 `.env`：`--summarizer`、`--stt`、`--consent`、`--auto-record`。API key 只能放 `.env`。
- 錄音通知會依設定寫出「錄音交給誰轉文字」「逐字稿交給誰整理」。用本機 STT 時才寫「錄音檔不會送出去」。
- 新增 `ai_demo/`（標成測試用）：唯讀讀本機 SQLite，照 spec 做兩件事：
  - 整理任務：AI 只能提案，由程式檢查四個條件才算正式任務，其餘是待確認提案。
  - 問會議問題：只根據會議內容回答並附依據，找不到就回 `NOT_FOUND`。
  - AI 預設用 Claude Code。
- 文字會議的紀錄多存「代號對應的作者」（`speakers`），之後的 AI 功能才知道 S1、S2 是誰。
- 程式由 AI（Claude）協助撰寫，見 `PROMPT_LOG.md`。

**Why:**

- 使用者之後可能把系統搬到別人的電腦，希望摘要和語音辨識能快速換來源；啟動參數比改設定檔方便。
- AI 組的功能還沒出來，先有一個照 spec 的測試版，可以拿真資料試流程，也讓 AI 組參考。

**Alternative rejected:**

- 只用參數、不用 `.env`：每次啟動都要記得打一長串，API key 放在參數裡也不安全。
- 讓 AI 自己決定是不是正式任務：spec 規定後端要驗證，AI 說是明確指派不能取代驗證。

**Open questions:**

- `ai_demo` 不檢查 Discord 權限，只能在開發者自己的電腦上用。正式版要由 AI 組接上讀取介面和確認流程（R15、R18、ConfirmationPolicy）。
- OpenAI 的摘要和語音辨識都沒有實際呼叫過（沒有 API key，而且要付費）。

**Led by:** ping

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-21 — 新增 Discord 測試指令 /ai，讓 bot 直接呼叫 AI 單元

**Decision / What:**

- voice_bot 新增 `/ai tasks` 和 `/ai ask`，標成測試，背後呼叫 `ai_demo`。
- 會議選項可以打字搜尋，只列出下指令的人看得到的頻道裡的會議。
- 讀資料前，bot 先確認這個人看得到會議的頻道（檢視頻道＋讀取訊息歷史，spec R15）。判斷結果照 spec 的 `AccessDecision`：`allow`、`deny`、`unknown`，`unknown` 不放行。
- 結果只回給下指令的人（ephemeral）。被拒的情況照 spec 回 `ACCESS_DENIED_USER`、`PERMISSION_UNVERIFIED`、`NOT_FOUND` 的訊息。
- `ai_demo` 新增 `--bot` 模式：只印一行 `RESULT {json}`，Discord ID 一律用字串。
- `ai_demo` 沒指定 AI 來源時，跟著目前的摘要器（simple 除外），所以 `--summarizer openai` 會一起套用到 `/ai`。
- 程式由 AI（Claude）協助撰寫，見 `PROMPT_LOG.md`。

**Why:**

- 使用者想直接在 Discord 跟 bot 互動來測試 AI 單元，不用開終端機。
- `ai_demo` 本身不檢查權限，所以由 bot 在讀資料前補上權限檢查，結果也只給本人看。

**Alternative rejected:**

- 結果貼在頻道裡：會把 AI 整理的內容公開，spec R16 要求跨來源的回答改用私訊。
- 讓 `ai_demo` 自己連 Discord 查權限：每次要多登入一次（像查看按鈕那樣要幾秒），bot 本身已經有伺服器和成員的資料。

**Led by:** ping

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-21 — 測試版「要不要追蹤進度」；/ai 讀文字會議時當場向 Discord 讀原文

**Decision / What:**

- `/ai tasks` 有正式任務時，提供「追蹤進度」按鈕，標成測試。
  - 只有下指令的組長能確認；確認的就是當時顯示的那幾項，按一次就失效。
  - 負責人看得到來源頻道才私訊詢問，看不到就等組長決定（R18）。私訊失敗不改公開發布（R10）。
  - 負責人用按鈕回報四種狀態之一，bot 再私訊通知看得到來源頻道的組長。
- 資料存在 `demo_tasks`、`demo_inquiries`、`demo_progress_updates`。名稱和狀態值照 spec 的 Task、Inquiry、ProgressUpdate、Delivery。
- `/ai` 遇到文字會議時，bot 當場向 Discord 讀原文交給 ai_demo，不另外保存。被 @ 的人也會有代號，所以認得出負責人。
- 新增 `docs/database_schema.md`：資料庫架構圖，以及每個功能讀寫哪些表。
- 程式由 AI（Claude）協助撰寫，見 `PROMPT_LOG.md`。

**Why:**

- 使用者想先有一個簡單的「詢問是否要追蹤進度」來測試流程。
- 原本文字會議沒存原文，`/ai` 只能看摘要，組長的明確指派認不出來，永遠不會有正式任務。

**Alternative rejected:**

- 把會議原文存進資料庫：違反 spec「一般聊天不長期完整保存」，而且 spec 本來就要求按需讀取。
- 組長按下去後讓 AI 重新整理一次：spec 規定確認的是固定的版本，不能讓模型改寫後直接執行。

**Open questions:**

- 正式版要有排程提醒、追問、可發訊息時段、取消和改期限（R09、R10）。這是 AI 組的部分。

**Led by:** ping

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-21 — 給 AI 組用假資料庫和讀取介面測試，不 push 真資料、不開 SQL API

**Decision / What:**

- 新增 `demo_data/`：用 `Demo_Script.md` 產生和真的 bot 資料庫同樣結構的假資料庫，以及不用連 Discord 的 `FakeAccess`。
- AI 組的 tool 一律透過讀取介面拿資料（`AuthorizedTranscriptReader`、`AuthorizedMessageReader`）。開發時用 `FakeAccess`，正式時換成 `ChannelAccess`，其他程式不改。
- 新增 `docs/ai_team_guide.md`：怎麼在自己電腦和 Discord 上測，以及對照 spec v1.1 的結果。
- 對照 spec 後修正 6 處：
  - 回報完成後負責人不能再改。
  - 按鈕回報後詢問結案。
  - 結果不明的私訊記 `delivery_unknown`。
  - Bot 讀不到來源時回 `SOURCE_UNAVAILABLE_BOT`。
  - 送出前再確認權限（AC23）。
  - 私人討論串要確認成員（AC26）。
- 程式由 AI（Claude）協助撰寫，見 `PROMPT_LOG.md`。

**Why:**

- 有人提議 push 含真實語音資料的 SQLite，再開一個可以直接下 SQL 的 API，讓 AI 組先測 tool。
- repo 是公開的，push 真資料等於公開，而且撤不回來；組員同意的是錄音和摘要，不是公開。
- 直接下 SQL 會跳過權限檢查（spec R15），也要把主機開放對外連線。
- 最後所有程式都跑在同一台主機上，同一個 Python 介面就夠了。

**Alternative rejected:**

- push 真資料庫：隱私問題，而且 `.gitignore` 本來就刻意擋掉。
- 開放可以下 SQL 的網路 API：跳過權限檢查；表結構一改，AI 組的程式就會壞。
- 私下傳真資料：只有在需要真實辨識錯誤時才考慮，要所有說話的人同意，用完刪除，也不進 git。

**Open questions:**

- 指南「和 spec 不一樣」那一節要團隊決定：語音、文字記錄長期保存、組長怎麼設定、`team_id`、時區、`/meeting end` 的紀錄格式。

**Led by:** ping

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-22 — 統一文字與語音的 SQLite 存取介面

**Decision / What:** 將文字訊息、語音逐字稿及會議摘要的存取集中在根目錄的 [sqlite_api.py](sqlite_api.py)，由 `SQLiteStore` 提供統一命名的讀寫方法。面向 Discord 使用者的讀取仍由授權 reader 驗證頻道權限。方法、欄位及讀寫範例記錄在 [SQL_API_README.md](SQL_API_README.md)。

**Why:** 讓文字 Bot、語音轉寫及 AI 工具共用同一份資料介面，避免各自維護 SQL 語句、連線和資料表定義。將 Discord 權限保留在 reader，讓儲存層可供內部流程共用，並在使用者查詢時以當下權限決定是否提供內容。

**Led by:** tino

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-22 — 將 SQLite 資料目錄移至專案根目錄

**Decision / What:** 將原本的 `discord_bot/data/` 搬到根目錄 `data/`，文字 Bot、語音 Bot、轉寫與摘要共用 `data/messages.sqlite3` 作為預設位置，可透過 `BOT_DB` 覆寫。既有資料表與紀錄沿用同一資料庫檔。

**Why:** SQLite 是跨元件共用的資料，放在根目錄可讓資料歸屬與備份位置更清楚，並降低不同元件因路徑不一致而各自建立資料庫的風險。

**Led by:** tino

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-22 — 會議摘要改用 OpenAI API

**Decision / What:** `meeting_ai` 的雲端摘要實作由 Claude 換為 OpenAI，透過 `MEETING_SUMMARIZER=openai` 啟用，以 `OPENAI_API_KEY` 驗證。預設仍是供本機測試的 `simple`。OpenAI 版沿用 `MeetingSummarizer` 介面，輸出摘要、決定、待辦及對應的來源行號。

**Why:** 團隊可以用 OpenAI 憑證執行會議摘要，錄音、轉寫與資料庫流程也能沿用同一份摘要介面。本機測試可用 `simple` 驗證流程，無須呼叫外部服務。

**Led by:** tino

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-22 — 從專案根目錄管理執行設定

**Decision / What:** 由根目錄 [環境範本](.env.example) 建立一份 `.env`，集中設定文字 Bot 的 `TEXT_BOT_TOKEN`、語音 Bot 的 `VOICE_BOT_TOKEN`、共用的 `DISCORD_GUILD_ID` 及 `OPENAI_API_KEY`。Windows 與 macOS 的安裝和啟動說明集中在 [README.md](README.md)，兩個 Python 元件各自使用原有的虛擬環境。

**Why:** 兩個 Bot 可以保留各自的 Discord 帳號，團隊成員則只需到一個地方設定伺服器、憑證及摘要選項。各自的虛擬環境也能讓語音辨識依賴與文字 Bot 分開管理。

**Led by:** tino

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-22 — 修好皓元重構後的連接，文字和語音統一由 team_bot 跑

**Decision / What:**

- 沿用皓元的新結構：`text_bot/`、`voice_bot/voice_stt/`、共用的 `sqlite_api.py`、根目錄 `.env` 和 `data/messages.sqlite3`。
- 把合併時遺失或沒跟上的部分接回新結構：
  - 摘要器補回 `claude-code` 和「模組路徑:類別名稱」；照皓元的決定，Claude API（`claude`）維持移除。
  - OpenAI 摘要器只留皓元的 `meeting_ai/openai.py`：補上缺的 import，加 `generate()` 讓 `/ai` 也能用；刪掉重複的 `openai_summarizer.py`。
  - `voice_bot` 改讀根目錄 `.env`（原本 `index.js` 還在讀 `voice_bot/.env`）。
  - `team_bot`、`ai_demo`、`demo_data`、文字會議改用 `text_bot/`、`sqlite_api` 和新的資料庫路徑。
  - 根目錄 `.env.example` 補回錄音同意、自動錄音、語音辨識引擎、`/ai` 引擎等設定。
- 合併版（`node team_bot/start.mjs`）是一個 bot 帳號：語音、所有指令、文字記錄都用 `VOICE_BOT_TOKEN`。`TEXT_BOT_TOKEN` 只給單獨跑 `text_bot/bot.py`。
- 程式由 AI（Claude）協助修改，見 `PROMPT_LOG.md`。

**Why:**

- 皓元的重構是從舊的暫時版（`cb2c63a`）開始的。合併新版時有些檔案只留了一邊，例如摘要器清單、說明檔。
- 改名和換資料庫介面後，我們較新的程式還指著 `discord_bot/`、`voice_stt/` 和舊的函式名稱，測試有 5 組失敗。
- 一個 bot 帳號：組員在 Discord 只看到一個 bot，也只要設定一組權限。

**Alternative rejected:**

- 把 `text_bot/`、`voice_bot/` 再搬進 `team_bot/`：剛重構完又搬，衝突和改路徑的成本太高；team_bot 當成唯一的啟動入口就夠了。
- 兩個 bot 帳號各跑各的：Discord 裡會有兩個 bot，指令和權限要分開設定。

**Open questions:**

- （已在下一則處理：文字會議併進 `sqlite_api`、OpenAI 改用共用提示詞。）

**Led by:** ping

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-22 — 文字會議紀錄併進 sqlite_api；OpenAI 摘要改用共用提示詞

**Decision / What:**

- `text_meetings` 表改由 `sqlite_api.SQLiteStore` 建立和讀寫（`save_text_meeting`、`get_text_meeting`），刪掉 `meeting_ai/text_meeting_store.py`。表的欄位沒變，舊資料庫不用搬資料。
- `delete_channel`、`delete_guild` 也會刪掉那個頻道或伺服器的文字會議紀錄。
- `meeting_ai/openai.py` 改成繼承 `llm.LLMSummarizer`，只負責呼叫 OpenAI；提示詞、格式、解析和 claude-code 共用 `llm.py`。共用的提示詞版本改名為 `meeting-3`。
- `demo_` 三張表（測試用的追蹤進度）和 `ai_demo` 在終端機的唯讀查表維持原狀。

**Why:**

- 文字會議紀錄裡的摘要來自頻道訊息，照 spec R15 要和來源一起受限制；以前刪掉頻道時，訊息和逐字稿會刪，文字會議紀錄卻會留下來。
- OpenAI 用的是舊版提示詞，少了兩條規則：行號只能寫在 `source_line_ids`，文字裡要寫名字。兩個摘要器各自維護一份提示詞，很容易越改越不一樣。

**Alternative rejected:**

- 把 `demo_` 表也放進 `sqlite_api`：它們只是 AI 組正式任務表出來前的示範，放進共用介面會讓人以為是正式格式。
- 保留 `TextMeetingStore` 當成包一層的轉接：多一層，沒有好處。

**Led by:** ping

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-22 — 根目錄 README 作為專案首次使用入口

**Decision / What:**

- 將根目錄的 [README.md](README.md) 設為首次使用入口，集中提供 Windows、macOS、Linux 的安裝步驟、根目錄 `.env` 設定與 Team Bot 啟動方式。從此頁也能找到 Bot 操作、AI 工具開發、SQLite API 與系統流程圖。
- 操作細節、開發介面與測試範例由各主題文件維護，根目錄 README 提供對應連結。

**Why:**

- 新成員可以從同一頁完成環境設定並啟動 Bot，再依需要查閱開發或操作文件。共用步驟集中維護，能降低多份 README 的設定與指令不一致的情況。

**Led by:** tino

**Code steward:** claire ( [#12](https://github.com/tino455131/2026_AISP/pull/12#pullrequestreview-6012242981) )

## 2026-11-23 — 示範版先開放 `/help` 和 `/ask`

**Decision / What:** 由同一份指令清單控制註冊與執行，暫停 `/meeting` 和 `/ai` 等測試指令。`/ask` 用 Discord 傳入的使用者 ID 辨認提問者。回答引用頻道歷史時，若無法確認所有人都有權讀取，就只讓提問者看到內容。[a0a1806](https://github.com/tino455131/2026_AISP/commit/a0a1806cdb004b8cf3ed6bd41612747c43d8838b)

**Why:** 讓 `/help` 列出的操作都能使用，也避免同名成員或提問中指定的 ID 改變查詢對象。能看到頻道的人未必能讀取先前的訊息。

**Led by:** tino

**Code steward:** mt-alex ( [#14](https://github.com/tino455131/2026_AISP/pull/14#pullrequestreview-6015964894) )

## 2026-11-23 — 問答逾時或工具呼叫不合法時停止查詢

**Decision / What:** `/ask` 最多等待 60 秒。逾時時提示使用者縮短問題或稍後重試。工具名稱或參數不合法時不執行該次讀取，模型回覆不完整時也不發布部分答案。

**Why:** 查不到紀錄、沒有權限與服務暫時無法回覆，需要使用者採取不同的下一步。若把查詢失敗說成「沒有紀錄」，成員可能誤以為團隊從未討論過這件事。

**Led by:** tino

**Code steward:** mt-alex ( [#14](https://github.com/tino455131/2026_AISP/pull/14#pullrequestreview-6015964894) )

## 2026-11-23 — 把系統規則、功能流程和驗收案例分開維護

**Decision / What:** 在 `spec.md` v1.2 集中整理共用規則與驗收案例，依工作流程描述從會議紀錄到指派、提醒和進度彙報的步驟。[e20a414](https://github.com/tino455131/2026_AISP/commit/e20a414077c43e86380968f6798febb383beff40) 將 PR 模板放進 `.github/`，保留決策、理由及主導者欄位，並列出 AI 協助內容、驗證方式和風險。[9e60b1e](https://github.com/tino455131/2026_AISP/commit/9e60b1ee86277ecce5c166108245ecf251d7135f)

**Why:** 同一項權限規則會影響多個流程。集中維護後，審查者能從 PR 找到對應規則，再用驗收案例核對預期行為。

**Led by:** mt-alex

**Code steward:** tino ( [#15](https://github.com/tino455131/2026_AISP/pull/15#pullrequestreview-6015982867) )

## 2026-11-27 — AI 協助的變更要留下可核對的測試與審查紀錄

**Decision / What:** 在 [AI 使用規範](docs/ai-usage-guidelines.md) 要求作者說明 AI 產出，用到 AI 時連結提示紀錄。涉及任務資料的變更需列出測試資料庫的檢查結果及未執行項目。一般 PR 至少由一位其他組員審查，修改 `DECISIONS.md` 時至少兩位。

**Why:** 只寫「測試通過」無法判斷哪些情境已驗證。改動權限或回答範圍時，審查者還需記錄越權要求是否被拒絕、私人紀錄有沒有外洩。

**Led by:** mt-alex

**Code steward:** claire ( [#20](https://github.com/tino455131/2026_AISP/pull/20#pullrequestreview-6086556871) )

## 2026-11-27 — 允許在頻道 @Bot 或直接回覆 Bot 提問

**Decision / What:** 在 Node 的 `mention_chat.js` 辨認 @Bot 和回覆事件，核對被回覆訊息的作者，再呼叫 `/ask` 已使用的 Python 問答流程。一般聊天不觸發回答。[8274f4e](https://github.com/tino455131/2026_AISP/commit/8274f4e42d1159ef3128b7bbe5c71744dbd0ca95)

**Why:** 成員可在原討論中追問，關閉回覆通知也能使用。共用同一條查詢路徑，能讓兩種入口套用一致的資料讀取與授權規則。

**Alternative rejected:** 只保留斜線指令，或讓 Python 文字記錄程式另做一套 AI 回覆流程。

**Led by:** claire

**Code steward:** mt-alex ( [#21](https://github.com/tino455131/2026_AISP/pull/21#pullrequestreview-6086585123) )

## 2026-11-29 — 用共用核心提示詞限制 Bot 的回答範圍

**Decision / What:** 以 `meeting_ai/prompts/core.md` 維護有版本的角色與行為規則。路由、工具呼叫及回答都載入同一份規則，再加入當次可用的能力。檔案缺失或格式錯誤就停止該次問答。[faca1e0](https://github.com/tino455131/2026_AISP/commit/faca1e041ad4df67c7b8b3ac5747cc3fa7ba2a93)

**Why:** 舊版會直接回答「2+2 等於多少」。加入核心規則後，同題會引導使用者回到團隊工作，也避免 Bot 宣稱已完成當時尚未接通的指派或排程。

**Alternative rejected:** 只在最後產生回答時才要求拒答。此時模型可能已經要求讀取不必要的紀錄。

**Led by:** claire

**Code steward:** mt-alex ( [#22](https://github.com/tino455131/2026_AISP/pull/22#pullrequestreview-6102405769) )

## 2026-11-29 — CP2 以同頻道問答驗證整合版本

**Decision / What:** 全組在 Walking Skeleton 走讀 `@Bot → AI → 工具 → SQLite → Discord 回覆`，由非原作者說明各段。Merge Day 先核對待合併 PR，再由當天未擔任 steward 的 claire 依 README 從全新副本啟動並測試。當日結案版本為 [89164bf](https://github.com/tino455131/2026_AISP/commit/89164bf5f5c3b8ce0edbc59d683609e4ae319804)，共 17 筆合併、1 筆關閉未合併，沒有待處理 PR。

**Why:** 先確認另一位成員能查到有權讀取的分工紀錄，避免把測試版任務追蹤當成正式流程。claire 備妥 token 後完成同頻道提問與職責外拒答測試，當次未保留逐題輸出。

**Open questions:** 若頻道內有人能看新訊息卻不能讀歷史，如何避免公開回答透露舊內容？後續處理見 [#23](https://github.com/tino455131/2026_AISP/pull/23)。

**Led by:** Group 20

**Code steward:** mt-alex ( [#22](https://github.com/tino455131/2026_AISP/pull/22#pullrequestreview-6102405769) )

## 2026-12-03 — 將文字歷史、AI 記憶和待送回答的期限分開

**Decision / What:** 文字訊息和正式問答原文不設自動清除期限。刪除或失效時保留標記，排除一般查詢及 AI 記憶。AI 自動載入前文與待送回答各有獨立期限，預設各 24 小時。語音撤回仍沿用原有刪除流程。[188253c](https://github.com/tino455131/2026_AISP/commit/188253ca10f8b0943413d0474a973b2b6a067755)

**Why:** 隔天仍可能需要追查專案決議，但不應讓模型一直帶入舊對話。待送答案過期也只需停止交付，無須連同原始紀錄一起清除。

**Alternative rejected:** 用同一個 24 小時期限控制原文保存、問答記憶和發送。

**Led by:** claire

**Code steward:** tino ( [#23](https://github.com/tino455131/2026_AISP/pull/23#pullrequestreview-6168931700) )

## 2026-12-03 — 公開回答前檢查整個頻道的受眾

**Decision / What:** `@Bot`、回覆及 `/ask` 在產生答案前先查驗公開受眾。若有人缺少歷史讀取權，或無法確認全體權限，改以私訊交付，原頻道只留下提示。私訊失敗不轉貼公開頻道。

**Why:** CP2 的離線測試顯示，只查提問者與 Bot 的權限，會讓其他無法讀歷史的成員從公開摘要看到舊內容。先決定收件範圍，才能讓後續的儲存與重試沿用同一組限制。

**Led by:** claire

**Code steward:** tino ( [#23](https://github.com/tino455131/2026_AISP/pull/23#pullrequestreview-6168931700) )

## 2026-12-03 — 收到 Discord 回執後才記為送達

**Decision / What:** 回答先寫進待送佇列（outbox），送出前重新驗權。失敗或結果不明時沿用同一筆交付及 nonce 重試，收到 Discord 訊息 ID 才記為 `sent`。撤權、取消、版本失效或逾期時可暫停或停止發送。

**Why:** 寫入資料庫只代表已排隊。若 Discord 已收件但回執遺失，重試仍可能造成重複訊息，因此不保證外部只收到一次，也不把送達當成已讀。

**Led by:** claire

**Code steward:** tino ( [#23](https://github.com/tino455131/2026_AISP/pull/23#pullrequestreview-6168931700) )

## 2026-12-10 — 區分私人回報、可分享的進度與聯絡失敗

**Decision / What:** 在規格中明定，必要的私人回報摘錄需隔離保存，組長報告只使用本人確認分享的版本。將 `contact_failed` 與 `no_response` 分開，前者須由組長確認啟用及門檻。同步更新資料保存規則。[d3cc1fa](https://github.com/tino455131/2026_AISP/commit/d3cc1fac7d2fef6da83a73bfe148c97a2cf1b618)

**Why:** 私訊可能含有不適合公開的說明。Bot 未能聯絡到成員時，也不能把對方列為已收到詢問卻沒有回報。

**Led by:** claire

**Code steward:** mt-alex ( [#25](https://github.com/tino455131/2026_AISP/pull/25#pullrequestreview-6277145283) )

## 2026-12-10 — 由 Discord 驗證組長與成員資格

**Decision / What:** 只允許伺服器擁有者或 Discord Administrator 透過 `/team-setup` 指定組長。查詢組長時讀取團隊正式設定。取得完整的非 Bot 成員名單後才整批更新資料，離隊時保留任務與歷史並暫停相關待送通知。

**Why:** 聊天自稱、顯示名稱和語音角色都不足以證明管理權。若名單只下載一半就套用，可能把仍在團隊中的成員誤判為離隊。

**Led by:** claire

**Code steward:** mt-alex ( [#27](https://github.com/tino455131/2026_AISP/pull/27#pullrequestreview-6277161720)、[#28](https://github.com/tino455131/2026_AISP/pull/28#pullrequestreview-6277199937) )

## 2026-12-10 — 首次進度詢問沿用組長確認的提醒時間

**Decision / What:** 規格將提醒與首次進度詢問合併成一則私訊。已有未結案詢問時沿用原紀錄，不重設時間與次數。未設定提醒時不主動詢問，成員仍可自行回報。

**Why:** 額外發送詢問會讓同一件任務產生多則通知。保留原詢問時間也能避免每次提醒都重新計算等待時間。

**Open questions:** 這次確認的是排程規則，仍需在排程接入後驗證不同提醒時間是否會重複詢問。

**Led by:** claire

**Code steward:** mt-alex ( [#27](https://github.com/tino455131/2026_AISP/pull/27#pullrequestreview-6277161720)、[#28](https://github.com/tino455131/2026_AISP/pull/28#pullrequestreview-6277199937) )

## 2026-12-10 — 後端綁定工具身分，追蹤回答實際讀過的來源

**Decision / What:** 由後端綁定操作者、團隊、來源及操作步驟。讀取及交付前重新查驗本人與 Bot 權限，私人討論串另查成員資格。若回答讀過 A、B 兩個來源，即使只引用 A，後續取用仍須有兩邊的權限。

**Why:** 只保存模型列出的引用會漏掉影響答案的其他資料。建立新指派時也必須核對當次取得的原始人類訊息，避免把先前的 AI 摘要誤認為組長命令。

**Alternative rejected:** 讓模型傳入操作者或確認狀態，或把主頻道的讀取權直接沿用到私人討論串。

**Led by:** claire

**Code steward:** mt-alex ( [#29](https://github.com/tino455131/2026_AISP/pull/29#pullrequestreview-6277217465)、[#30](https://github.com/tino455131/2026_AISP/pull/30#pullrequestreview-6277222323)、[#31](https://github.com/tino455131/2026_AISP/pull/31#pullrequestreview-6277226875) )

## 2026-12-10 — 依當次權限提供工具，需要資料時才讀取歷史

**Decision / What:** 從核准的套件載入符合共用介面的工具，再按當次身分與操作範圍篩選。問候、拒答或詢問目前能力時不讀取完整歷史。遇到待確認、需釐清或已排隊的結果，由後端顯示實際狀態並停止本輪操作。重試寫入時沿用後端依原事件和步驟指定的操作識別碼，避免模型改變呼叫順序就重複寫入。

**Why:** 先前的路由會優先查頻道歷史，無法直接處理設定等其他工作。改為按需讀取後，新增工具可共用驗權與重試流程，也避免模型把「等待確認」說成「已完成」。

**Led by:** claire

**Code steward:** mt-alex ( [#32](https://github.com/tino455131/2026_AISP/pull/32#pullrequestreview-6277235299)、[#33](https://github.com/tino455131/2026_AISP/pull/33#pullrequestreview-6277239440) )

## 2026-12-10 — 程式化工具呼叫採用託管執行環境

**Decision / What:** 只有明確支援的工具才可啟用 OpenAI 託管的程式化工具呼叫（PTC）。程式在託管環境執行，本機只接受已註冊的函式，與直接呼叫共用授權、來源及去重檢查。啟動驗證失敗就停止並提示原因。

**Why:** 模型可以安排資料篩選步驟，但每次取得資料或改動狀態仍須由後端核准。驗證失敗時直接切換呼叫模式，會讓實際行為偏離已測試的設定。

**Alternative rejected:** 在本機執行模型產生的 JavaScript，或在 PTC 失敗時自動改用直接呼叫。

**Led by:** claire

**Code steward:** mt-alex ( [#34](https://github.com/tino455131/2026_AISP/pull/34#pullrequestreview-6277244609) )

## 2026-12-10 — 私訊依本人及來源隔離，轉達只發送已確認內容

**Decision / What:** 用實際 DM 頻道、本人與來源範圍區分對話。只有明確指出可讀來源時才能查該處歷史。轉達時只送出真人確認過的分享文字，收件人固定，原始私訊留在私人範圍。

**Why:** 同一人可能在私訊裡討論多個專案。若把私訊併入一般頻道歷史，或沿用上一輪的查詢範圍，私人內容就可能進入不相關的問答或團隊摘要。

**Led by:** claire

**Code steward:** mt-alex ( [#35](https://github.com/tino455131/2026_AISP/pull/35#pullrequestreview-6277249712)、[#36](https://github.com/tino455131/2026_AISP/pull/36#pullrequestreview-6277255331) )

## 2026-12-10 — 確認按鈕只對本人看到的指定版本有效

**Decision / What:** 將確認與取消按鈕綁定已送達的預覽。使用者按下時，後端重新核對本人、現任角色、來源、內容及版本。缺欄位的草稿只能補充或取消，重複點擊沿用同一次確認。

**Why:** 組長確認的是畫面上的那份內容。若預覽已被取代、按鈕被轉傳，或對方只回了一句「好」，都不足以證明已同意執行目前版本。

**Alternative rejected:** 由模型判讀聊天語氣後自行設定已確認，或重新生成內容再套用。

**Led by:** claire

**Code steward:** mt-alex ( [#37](https://github.com/tino455131/2026_AISP/pull/37#pullrequestreview-6277258748) )

## 2026-12-10 — 團隊設定的兩個工具共用草稿和確認流程

**Decision / What:** 共用服務負責驗證組長、保存草稿、產生預覽與套用設定。只有草稿及套用兩個工具都通過介面檢查後才開放設定功能。一般 DM 只提供草稿工具，套用由真人確認流程觸發。

**Why:** 兩個工具若各自處理資料庫與確認規則，可能對同一份草稿作出不同判斷。兩個模組一起啟用也可避免組長拿到無法套用的預覽。

**Led by:** claire

**Code steward:** mt-alex ( [#38](https://github.com/tino455131/2026_AISP/pull/38#pullrequestreview-6277262241) )

## 2026-12-10 — 遇到同名成員或模糊期限時先釐清

**Decision / What:** 先做可離線測試的主責與期限解析。以明確提及、ID 或唯一名稱辨認成員，以指定參考時間及確認過的團隊時區解讀日期。同名、缺少時刻或夏令時間造成歧義時，回傳需要釐清的欄位。

**Why:** 直接猜測同名成員、把期限補成午夜或使用主機時區，都可能把任務指派給錯的人，或讓同一個期限在不同電腦上得到不同結果。解析完成仍需另行確認指派權限。

**Led by:** claire

**Code steward:** mt-alex ( [#41](https://github.com/tino455131/2026_AISP/pull/41#pullrequestreview-6279293488) )

## 2026-12-11 — TOOL01 只建立設定草稿，TOOL02 只套用確認過的版本

**Decision / What:**

- TOOL01 `draft_team_settings` 只接受空物件 `{}`。由後端取得組長原始私訊，呼叫一次 `team_settings_draft`，回傳待補欄位或待確認草稿。[5ce55ea](https://github.com/tino455131/2026_AISP/commit/5ce55eaafb280f43bc33db5fa69494afdf965e36)
- TOOL02 `apply_team_settings` 只傳 `draft_id` 和 `draft_version`。後端驗證現任組長的確認事件後，呼叫一次 `team_settings_apply`，回傳實際生效版本或錯誤。[625efa8](https://github.com/tino455131/2026_AISP/commit/625efa88838b5e407d62320e1bfa5347483b3d89)

**Why:** 產生草稿和改動全組設定需要不同的授權。限制工具參數，可避免模型改寫原始要求或自行宣告組長已確認。共用服務負責防止重試時重複套用設定。

**Led by:** mt-alex

**Code steward:** claire ( [#42](https://github.com/tino455131/2026_AISP/pull/42)、[#44](https://github.com/tino455131/2026_AISP/pull/44) )

## 2026-12-11 — 在規格 v1.4 分列任務清單與專案歷史查詢

**Decision / What:** 新增 TOOL10 `list_tasks`、TOOL11 `search_project_history` 及 AC27–AC34。前者依角色列出有權查看的正式任務，後者只搜尋有效、可讀的人類文字訊息，跨頻道結果以私訊交付。這次只更新規格與驗收案例。[31f0b08](https://github.com/tino455131/2026_AISP/commit/31f0b08aee84e2da1ffa34c695713138596aaf8e)

**Why:** 成員需要先找到任務 ID 才能查進度，也需要從過去的討論追溯決議。兩類查詢都應保持唯讀，翻頁或送出時仍要重驗權限，避免從結果數量推知隱藏資料。

**Led by:** mt-alex

**Code steward:** tino ( [#43](https://github.com/tino455131/2026_AISP/pull/43#pullrequestreview-6295080080) )

## 2026-12-11 — 先整合到 `claire`，驗證後再合入 `main`

**Decision / What:** 保留原始 commits 和作者，將共用功能、離線解析及 TOOL01／02 的變更整合至 `claire`，再透過 [#46](https://github.com/tino455131/2026_AISP/pull/46) 合入 `main`（[a578dcb](https://github.com/tino455131/2026_AISP/commit/a578dcbe0a8bf1f842375bcb06ae939fff272347)）。後續功能分支以 `claire` 為共同整合目標。

**Why:** 先前相依 PR 都合入各自的目標分支。例如 [#42](https://github.com/tino455131/2026_AISP/pull/42)、[#44](https://github.com/tino455131/2026_AISP/pull/44) 先進入 `feat/p13-settings-foundation`，即使 GitHub 標示已合併，從 `main` 下載仍拿不到兩個工具。整合後可在同一份程式上驗證完整設定流程。

**Alternative rejected:** 直接複製各分支的檔案或強制覆寫共用分支，容易遺失原始提交與作者紀錄。

**Led by:** claire

**Code steward:** mt-alex ( [#45](https://github.com/tino455131/2026_AISP/pull/45) )、tino ( [#46](https://github.com/tino455131/2026_AISP/pull/46#pullrequestreview-6295086873) )

## 2026-12-11 — 分清回答正在傳送、等待重試與已送達

**Decision / What:** 保留 `deliveries.state` 記錄最後一次發送結果，另用唯讀的 `dispatch_state` 顯示目前進度。當背景程序正在送出回答時，前台顯示傳送中。使用者問「我是組長嗎」時，直接比對提問者 ID 和團隊正式設定。[3b7f9b4](https://github.com/tino455131/2026_AISP/commit/3b7f9b458a289a0ca337d42dd1ffc5586eb479ed)

**Why:** 私訊處理程式和背景程序可能同時嘗試領取回答。前台沒有領到工作，可能只是另一邊已經開始處理。身分問題也有可直接核對的資料，無須讓模型從暱稱或對話推測。

**Led by:** claire

**Code steward:** mt-alex ( [#47](https://github.com/tino455131/2026_AISP/pull/47#pullrequestreview-6296501577) )

## 2026-12-11 — 設定預覽改用中文，每次先問最多兩題

**Decision / What:** 預覽列出已填內容，先詢問最多兩個缺少的欄位。資料未齊時只顯示取消，補齊後才出現「確認此版本」。新預覽採新版格式，舊訊息仍依原格式驗證。經 [#47](https://github.com/tino455131/2026_AISP/pull/47) 進入 `main`。

**Why:** 直接顯示 JSON、內部欄位與識別碼，讓組長很難核對提醒時間和收件人。舊預覽是使用者確認時看到的內容，改寫它會讓已送達的版本無法核對。

**Led by:** claire

**Code steward:** mt-alex ( [#48](https://github.com/tino455131/2026_AISP/pull/48) )

## 2026-12-14 — 同一份設定草稿可用連續短答補齊

**Decision / What:** 同一位組長在同一 DM 只有一份有效、已送達且不綁定專案來源的設定草稿時，可先回「台北」，再回「2天」。Bot 保留台北時區，將提醒設為截止前 2 天。多份候選或來源受限時仍要求指定回覆，正式設定須按下「確認此版本」才生效。[f4f4799](https://github.com/tino455131/2026_AISP/commit/f4f4799ae326eb69918a7f850c4deb8384f3a2c1)

**Why:** 原本每次都要手動回覆指定訊息，否則 Bot 會把簡短答案當成新問題。依已送達的預覽和當時提問的欄位接續，可減少反覆說明，又能避免改到其他草稿。

**Alternative rejected:** 一律選取最後建立的草稿，或把全部私訊交給模型猜測要修改哪一份。

**Open questions:** 需在實際 Discord 對話驗證快速連續回覆、撤回訊息與多份草稿並存時的行為。

**Led by:** claire

**Code steward:** mt-alex ( [#50](https://github.com/tino455131/2026_AISP/pull/50#pullrequestreview-6324095802) )

## 2026-12-14 — 用原始訊息時間與正式團隊設定解析期限

**Decision / What:** 取得完整的 Discord 成員名單、已確認套用的時區與原始事件時間後才解析主責及期限。重試沿用同一時間基準，重新檢查權限與來源版本。這次已合入 `claire`（[ca9e996](https://github.com/tino455131/2026_AISP/commit/ca9e996cd35d6f9fd134695dc6d0727de74fee2f)），尚未進入 `main`。

**Why:** 同一句「明天交」如果在午夜過後重試，不應平白多出一天。名單下載不完整、來源失效或時區未確認時也不能直接使用先前的結果。

**Led by:** claire

**Code steward:** mt-alex ( [#51](https://github.com/tino455131/2026_AISP/pull/51#pullrequestreview-6324098950) )

## 2026-12-14 — 任務提案補齊後仍須由現任組長明確指派

**Decision / What:** 頻道內補充提案時，必須明確回覆已送達的提案預覽。正式指派前重新驗證組長、原始訊息、來源、主責、期限與提案版本，再於同一筆交易內建立任務並更新提案。重播同一則指派不重複建任務。[3fb6a68](https://github.com/tino455131/2026_AISP/commit/3fb6a68905986edce4c3db2a01d4aeec3952424a)

**Why:** 提案欄位齊全只代表資訊足夠。若直接把它當成指派，模型或一般成員就可能替組長做決定。主責無法讀取來源時，任務先等組長處理，不在公開頻道揭露權限細節。

**Open questions:** [#52](https://github.com/tino455131/2026_AISP/pull/52) 先合入 `feat/p15-trusted-resolution`，隨 [#51](https://github.com/tino455131/2026_AISP/pull/51) 進入 `claire`，尚未進入 `main`。正式 TOOL04／05 仍待接入，需再驗證從提案到指派的完整流程。

**Led by:** claire

**Code steward:** mt-alex ( [#52](https://github.com/tino455131/2026_AISP/pull/52#pullrequestreview-6324090930) )

## 2026-12-21 — TOOL10 任務清單預設只列進行中與受阻

**Decision / What:** [#121](https://github.com/tino455131/2026_AISP/pull/121) 將 TOOL10 `list_tasks` 的預設從全部狀態改為只列進行中（`in_progress`）與受阻（`blocked`）的任務。使用者問「列出已完成的任務」時，模型傳入 `statuses=["completed"]`。問「列出已取消的任務」時，傳入 `statuses=["cancelled"]`。若要查兩種結案紀錄，則傳入 `statuses=["completed","cancelled"]`。

**Why:** 預設清單聚焦在仍需處理的工作，讓組長與組員更容易看見待辦和受阻項目。內部查找仍可在授權範圍內找到已結案任務，讓組長核對原紀錄，並在明確要求重新開啟時沿用原任務，避免重複建檔。

**Led by:** claire

**Code steward:** 孟廷 ( [#121 review](https://github.com/tino455131/2026_AISP/pull/121#pullrequestreview-6437861987) )

## 2026-12-21 — 回應 CP2 回饋：審查改成要求具體意見與修改循環

**Decision / What:** [PR 範本](.github/PULL_REQUEST_TEMPLATE.md) 以中英雙語列出「還沒做」和「請審查者決定」，每個待決問題都附上選項與理由。[審查規範](docs/ai-usage-guidelines.md#approval-and-follow-up) 要求每次核准至少留下一個具體問題、疑慮或建議。改到程式時，審查者要在本機跑相關測試，寫出項目與結果。純文件可在 GitHub 看差異和預覽，記下核對過的檔案或連結。規範只附一則實際審查的正面範例。

需要修改時，審查者提出 Request changes，作者逐則回覆並連到修改的 commit，或說明保留原做法的理由。審查者複查後再核准。當期 steward 在合併前留下具體意見，將姓名和審查連結填入對應決策的 Code steward 欄位。沒有對應決策時，改填[輪值審查紀錄](#code-steward-review-log)。

一般 PR 至少由一位隊友審查。若 `DECISIONS.md` 的變動僅限補填既有 Code steward 欄位或追加輪值審查紀錄，維持一人審查。新增、修改、刪除決策或對這份檔案做其他變更，都需兩位不同的隊友審查，其中一位是當期 steward。

**Why:** CP2 的 B2「PR review and code steward」得到 4/15，扣了 11 分。多數核准是空白或短評，從紀錄無法確認任何一位組員曾以 steward 身分完成兩次附有具體意見的核准。保留原始意見、作者回覆和修改紀錄，才能看出審查如何影響最後合併的內容。

**Alternative rejected:** 只統計核准次數，或在繳交前回頭補寫舊 PR 的意見，都無法證明作者當時如何處理審查意見。[Ping 在 #122 的審查](https://github.com/tino455131/2026_AISP/pull/122#pullrequestreview-6440948194)也指出，若每個 PR 都要新增一筆決策，連例行修改也會需要兩人審查。因此例行審查另行登記。

**Led by:** 孟廷

**Code steward:** ping ( [#122](https://github.com/tino455131/2026_AISP/pull/122#pullrequestreview-6481106521) )

## 2026-12-21 — 錄音改為公告後頻道內全員錄音與轉寫

**Decision / What:** 預設的直接錄音模式（`CONSENT_MODE=direct`）下，bot 先在語音頻道聊天室公告，公告發出後才開始錄，頻道裡的人都會被錄音，也都會被轉寫，不再逐一詢問同意。目前錄音由自動錄音開始（有人進語音頻道約 3 秒後），組長沒有參與；`/record` 自 2026-11-22 起沒有註冊，改回由組長用 `/record start` 開始留待下一個 PR。轉寫端改成同時接受 `agreed` 與 `included`；按了「不要錄我」的人（`declined`、`withdrawn`）仍不轉寫，錄音照樣刪除。公告發不出去，或公告發出前大家已離開、語音斷線時，這次不錄音也不轉寫；太晚才發出的公告會收回。手動 `/record start` 會回覆組長原因；自動錄音的原因只記在 bot 主機的紀錄裡，Discord 上不會有通知。公告失敗後，同一頻道在清空前不再自動重試（失敗時已經沒人就不受限），bot 會改找其他有人的語音頻道。錄音中途進來的人會收到 @ 提醒，這則提醒不靜音、會跳通知；提醒發出後才開始錄他，提醒發不出去就不錄，他重新進頻道時再試。提醒在 30 秒後自動刪除，原本的錄音公告保留，避免多人輪流進出時洗版。取代 2026-11-18「只錄有按同意的人」中的同意方式；`CONSENT_MODE=ask` 仍保留原本按同意才錄的做法。

**Why:** 會議對話少了某個人就會失去脈絡，文字紀錄也沒有逐一詢問同意。直接錄音模式在 2026-11-21（[14d77df](https://github.com/tino455131/2026_AISP/commit/14d77df)）就加進錄音端，但轉寫端沒有一起改，用預設設定開會不會產生逐字稿；這個決定當時也沒有記進這裡，此筆為事後補記。全員錄音的前提是每個人都被告知，所以公告或提醒發出前不錄那些人，發不出去就不錄；已送去轉寫的內容無法撤回，不能先錄、失敗再刪；提醒刪除前要先讓本人收到通知，靜音的 @ 不會通知到人。

**Alternative rejected:** 逐一詢問同意（`ask` 模式）：沒按的人會從逐字稿消失，摘要和任務整理失去上下文。公告失敗時照錄並在逐字稿標註：成員在錄音當下不知道自己被錄。提醒維持靜音但不刪除：沒看聊天室的人仍不知道，多人進出時也會洗版。

**Open questions:** 「不要錄我」按鈕是否保留（在 [#123](https://github.com/tino455131/2026_AISP/pull/123) 討論中）。自動錄音已決定先保留，下一個 PR 重新註冊 `/record` 並改回由組長開始。

**Led by:** ping

**Code steward:** tino ( [#123](https://github.com/tino455131/2026_AISP/pull/123#pullrequestreview-6441194807) )
