# 2026_AISP

Discord 團隊助理提供文字記錄、語音與文字會議摘要，以及私人 AI 問答。第一次使用，從下方安裝與啟動開始。

| 要做什麼 | 去哪裡看 |
|---|---|
| 安裝、設定、啟動 | [本頁的快速開始](#從專案根目錄設定與啟動) |
| 操作 Discord Bot、查已知限制 | [Team Bot 使用說明](team_bot/README.md) |
| 開發 AI tool、用假資料測試 | [AI 團隊接手指南](docs/ai_team_guide.md) |
| 撰寫和審查 AI 輔助的 PR | [AI 使用規範](docs/ai-usage-guidelines.md) |
| 串接與設定會議摘要器 | [摘要器介面](meeting_ai/README.md) |
| 查詢 SQL 方法、資料表及授權規則 | [SQLite API](SQL_API_README.md) · [資料表](docs/database_schema.md) · [Discord 授權讀取](docs/ai_memory_api.md) |
| 了解程式與資料流 | [系統流程圖](docs/SystemWorkflow.html) |
| 查模組的操作與測試 | [文字 Bot](text_bot/README.md) · [語音 Bot](voice_bot/README.md) · [語音轉寫](voice_bot/voice_stt/README.md) · [AI demo](ai_demo/README.md) |
| 查需求或準備展示 | [專案規格](spec.md) · [Demo 劇本](Demo_Script.md) |

## 從專案根目錄設定與啟動

需要 Python 3.11 和 Node.js 22.12 以上。以下指令都在專案根目錄執行。兩個 Python 虛擬環境各自安裝所需套件，並共用同一份根目錄 .env。

升級既有專案時，請依下方指令在新路徑建立虛擬環境。若有自訂 `STT_PYTHON` 或 `READER_PYTHON`，請確認指向新位置。

### 1-1. 一鍵安裝 (注意: 套件大小約 6 GB)

先安裝 Python 3.11 與 Node.js 22.12 以上（含 npm），再執行對應的安裝腳本。腳本會先列出將安裝的套件與磁碟空間估算，再請你確認。輸入 Y 才會安裝兩個 Python 虛擬環境和語音 Bot 的 Node.js 套件。輸入 N 或直接按 Enter 會取消。只想查看安裝內容時，PowerShell 命令加上 `-Plan`，Bash 命令則加上 `--plan`。

| 作業系統 | 使用的終端機 | 從專案根目錄執行 |
|---|---|---|
| Windows x86-64 | PowerShell | `.\SETUP_Windows.ps1` |
| macOS | Terminal | `bash SETUP_macOS` |
| Linux（glibc）或 WSL | Bash | `bash SETUP_Linux` |

若 PowerShell 的執行原則封鎖腳本，可用以下命令只對本次執行放行。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\SETUP_Windows.ps1
```

估算依作業系統與 CPU 架構而異，已計入安裝暫存。一鍵腳本會安裝語音轉寫套件。預設的 [Breeze-ASR-25 模型](https://huggingface.co/SoybeanMilk/faster-whisper-Breeze-ASR-25/tree/main) 到首次使用本機轉寫時才下載，另需約 3.1 GB。Windows 若出現 CTranslate2 載入 DLL 的錯誤，請確認已安裝 [Microsoft Visual C++ Redistributable x64](https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist)。

安裝後再編輯根目錄的 `.env`。腳本會保留既有設定，並檢查本機的 Python 與 Node.js 版本。

### 1-2. 手動安裝

#### Windows PowerShell

```powershell
if (!(Test-Path .env)) { Copy-Item .env.example .env }
py -3.11 -m venv text_bot/.venv
py -3.11 -m venv voice_bot/voice_stt/.venv
./text_bot/.venv/Scripts/python.exe -m pip install -r text_bot/requirements.txt -e ".[test]"
./voice_bot/voice_stt/.venv/Scripts/python.exe -m pip install -r voice_bot/voice_stt/requirements.txt -e .
npm.cmd --prefix voice_bot ci
```

#### macOS Terminal／Linux Bash

```sh
[ -f .env ] || cp .env.example .env
python3.11 -m venv text_bot/.venv
python3.11 -m venv voice_bot/voice_stt/.venv
./text_bot/.venv/bin/python -m pip install -r text_bot/requirements.txt -e ".[test]"
./voice_bot/voice_stt/.venv/bin/python -m pip install -r voice_bot/voice_stt/requirements.txt -e .
npm --prefix voice_bot ci
```

Linux 若使用 NVIDIA GPU 和 Python 環境內的 cuBLAS／cuDNN，請在啟動語音 Bot 或手動轉寫的終端機設定程式庫路徑。CPU 使用者可略過，GPU 驅動程式由作業系統管理。詳見 [faster-whisper 的 Linux GPU 說明](https://github.com/SYSTRAN/faster-whisper#gpu)。

```bash
cuda_libs="$(./voice_bot/voice_stt/.venv/bin/python -c 'from pathlib import Path; import nvidia.cublas, nvidia.cudnn; print(":".join(str(Path(package.__path__[0]) / "lib") for package in (nvidia.cublas, nvidia.cudnn)))')"
export LD_LIBRARY_PATH="$cuda_libs${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
```

### 2. `.env`填寫設定

| 欄位 | 用途 |
|---|---|
| `TEXT_BOT_TOKEN` | 文字 Bot 的 Discord Token。只有單獨跑 `text_bot/bot.py` 時才用。 |
| `VOICE_BOT_TOKEN` | 語音 Bot 的 Discord Token，也用於查看逐字稿與摘要。合併版（`team_bot`）的語音、指令、文字記錄都用這個帳號。 |
| `DISCORD_GUILD_ID` | 兩個 Bot 共用的 Discord 伺服器 ID。 |
| `BOT_DB` | 選填，預設為 `data/messages.sqlite3`。相對路徑以根目錄為準。 |
| `OPENAI_API_KEY` | 使用 `/ask` 或選擇 OpenAI 摘要、轉寫時需要。 |
| `MEETING_SUMMARIZER` | 預設 `simple`。其他摘要器見 [meeting_ai](meeting_ai/README.md#內建的實作)。 |
| `MEETING_SUMMARY_MODEL` | OpenAI 摘要和 `/ask` 使用的模型，預設為 `gpt-6-luna`。 |

其他錄音與路徑選項見 [.env.example](.env.example)。環境變數優先於 .env。已有舊設定者，從各 Bot 原本的 .env 將 `DISCORD_TOKEN` 分別填入兩個新欄位，並確認兩個 Bot 使用同一個伺服器 ID。既有資料庫可用 `BOT_DB` 指定，路徑解析見 [SQLite API](SQL_API_README.md#安裝與路徑)。

### 執行

依 [Team Bot 的 Discord 權限](team_bot/README.md#discord-權限)設定 `VOICE_BOT_TOKEN` 對應的應用程式。確認根目錄 `.env` 已填好 `VOICE_BOT_TOKEN` 和 `DISCORD_GUILD_ID`，再執行。

```sh
node team_bot/start.mjs
```

在 Discord 用 `/help` 查看目前註冊的指令。要分開啟動或測試元件，請使用上方文件索引。

## 測試

完成安裝後，在專案根目錄用 PowerShell 執行全部離線測試。測試使用假資料和暫時的資料庫，不會連線 Discord 或呼叫 OpenAI。

```powershell
.\scripts\run_offline_tests.ps1
```

若 PowerShell 的執行原則封鎖腳本，可改用以下命令。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\run_offline_tests.ps1
```

腳本會依序執行下表各項，失敗時顯示該項最後幾行輸出和完整記錄檔的路徑，並繼續執行。最後的總表列出每項的結果和耗時。只要有一項失敗，結束碼就不是 0。

完整執行約需 10 分鐘，依電腦而異。大部分時間花在 `check_*.py`，其中最慢的 `check_task_semantic` 約 50 秒。

開發途中可以加 `-Quick`，只跑前 5 項單元測試，跳過所有 `check_*.py`，不到 1 分鐘。

```powershell
.\scripts\run_offline_tests.ps1 -Quick
```

快速模式只供自己開發時使用。開 PR 前和審查時都要不加 `-Quick` 完整執行一次，審查意見也要寫明跑的是哪一種。

**`main` 目前有已知的失敗。** 看到以下項目失敗，不代表安裝有問題。這些項目修好之前，腳本仍會照實回報失敗。

| 項目 | 何時失敗 | 原因 |
|---|---|---|
| `voice_bot` | 在 Node.js 22.23 會出現，在 26.13 沒有出現 | `meeting_summary.test.js` 有 4 項被取消（cancelled） |
| `meeting_ai.check_request_validation` | 目前測過的 Windows 電腦上固定出現 | `production_independent_checks_really_overlap` 的 10 ms 模擬延遲太短 |
| `meeting_ai.check_task_nl_assign_bypass` | 偶爾 | `concurrent_same_event_writes_once`：同一事件同時處理兩次時，任務已建立，回覆卻說沒有建立 |

| 部分 | 測什麼 | 單獨執行（從根目錄） |
|---|---|---|
| `text_bot/test` | 文字 Bot 事件、頻道權限、訊息與逐字稿存取、SQLite API、程式進入點 | `python -m unittest discover -s text_bot/test -t text_bot` |
| `meeting_ai/tests` | 會議與頻道摘要、`/ask`、逐字稿檢視 | `python -m pytest meeting_ai/tests` |
| `ai_demo/tests` | 終端機 AI demo 與任務追蹤 | `cd ai_demo` 後執行 `python -m pytest` |
| `demo_data` | 假資料庫的產生與讀取 | `python -m unittest demo_data.test_demo_data` |
| `voice_bot/test` | 語音 Bot 的指令、回覆、確認與訊息投遞（Node.js） | `npm --prefix voice_bot test` |
| `meeting_ai/check_*.py` | 任務、會議摘要、設定、權限、排程等完整流程，每支各自執行 | `python -m meeting_ai.check_task_semantic` |

- 表中的 `python` 指 `text_bot/.venv` 的 Python。在 Windows 是 `./text_bot/.venv/Scripts/python.exe`，在 macOS／Linux 是 `./text_bot/.venv/bin/python`。
- `meeting_ai/tests` 一定要在根目錄執行。在 `meeting_ai` 資料夾內執行時，`meeting_ai/openai.py` 會蓋掉 `openai` 套件而失敗。
- 目前只有 Windows 版腳本。macOS／Linux 請依上表逐項執行。
- 腳本跳過 `check_source_access`。它需要 `--guild-id` 等參數，是手動工具。
- 腳本不含語音轉寫測試，因為環境有好幾 GB。需要時見[語音轉寫說明](voice_bot/voice_stt/README.md)。
- 若出現「沒有 pytest」，代表環境是用舊版安裝方式建立的，請重跑一鍵腳本，或補裝一次。

```powershell
./text_bot/.venv/Scripts/python.exe -m pip install -e ".[test]"
```
