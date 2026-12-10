# P15 離線成員與期限解析：操作與 expected

本次只完成獨立解析元件。輸入已拆出的主責／期限文字、成員快照、已確認時區投影與固定參考時間；不判斷整句話是否為組長指派、不接 Bot、不呼叫模型或 Discord、不讀寫 DB，也不註冊新 tool。P13 兩個正式 tool 尚未齊備，因此本輪不宣稱完成 P15 正式接入或 Phase 2。

## 先跑一次

在 repo 根目錄執行（PowerShell，使用現有 venv）：

```powershell
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_task_resolution
$LASTEXITCODE
```

預期 `ok: true`、`offline: true`、16 項 checks 全部 `true`，exit code `0`。false／exit1 表示 smoke 失敗，stdin 非法資料回 `INVALID_INPUT`／exit2；指令選項錯誤由 argparse 顯示 usage／exit2。不需 key、連網或重啟 Bot。

沒有 venv 時可先 `py -3 -m venv text_bot/.venv`；此元件只用 Python 3.11+ 標準庫。Windows 若缺 IANA timezone data，先在該 venv 安裝 `tzdata`：

```powershell
& .\text_bot\.venv\Scripts\python.exe -m pip install tzdata
```

## 查看單一情境

```powershell
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_task_resolution --case resolved
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_task_resolution --case duplicate_owner
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_task_resolution --case missing_time
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_task_resolution --case ambiguous_date
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_task_resolution --case missing_timezone
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_task_resolution --case dst_gap
& .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_task_resolution --case dst_fold
```

| case | 預期 result |
|---|---|
| resolved | owner_user_id=`31`；due_at=`2026-12-11T07:00:00.000Z`，local_due_at=`2026-12-11T15:00:00+08:00` |
| duplicate_owner | status=`needs_clarification`，owner.reason_code=`OWNER_AMBIGUOUS`；候選31／33，不任選 |
| missing_time | deadline.reason_code=`TIME_REQUIRED`，due_at=null |
| ambiguous_date | deadline.reason_code=`AMBIGUOUS_DATE`，不猜是哪一個星期五 |
| missing_timezone | deadline.reason_code=`TIMEZONE_REQUIRED`，不採系統時區 |
| dst_gap | `NONEXISTENT_LOCAL_TIME`，不平移成03:30 |
| dst_fold | `AMBIGUOUS_LOCAL_TIME`，due_at=null，提供兩個含 offset／UTC 的候選 |

這些範例都應 exit0，代表成功回傳預期解析／釐清結果，不表示可以建立任務。內建固定 now 為 `2026-12-09T18:00:00Z`；台北當地已是12月10日，所以「明天下午三點」是12月11日，不受你執行當天日期影響。

## 自行改輸入

先從內建案例取得可改的合成資料，再修改欄位、透過 UTF-8 stdin 傳入：

```powershell
$p15Example = & .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_task_resolution --case resolved | ConvertFrom-Json
$p15Input = $p15Example.input
$p15Input.owner_reference = '小明'
$p15Input.deadline_text = '下週五前'
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$p15Input | ConvertTo-Json -Depth 8 | & .\text_bot\.venv\Scripts\python.exe -m meeting_ai.check_task_resolution --stdin
$LASTEXITCODE
```

預期 owner 為 `OWNER_AMBIGUOUS`，deadline 為 `TIME_REQUIRED`，整體 `needs_clarification`、due_at=null、exit0。把 owner_reference 改成 `<@31>`、期限改成 `2026-12-18 15:00`，則應 resolved、due_at=`2026-12-18T07:00:00.000Z`。

`settings`／`roster_complete` 是本機測試輸入，不是可提交給正式 Bot 的授權。stdin adapter 沒有暴露成 Discord／HTTP／model tool 入口；不能用自行填寫的「已確認版本」或成員名單繞過正式驗證。

## 支援與釐清規則

| 輸入 | 行為 |
|---|---|
| `<@ID>`、`<@!ID>`、裸 ID／@數字 | mention 精確匹配本 guild 快照中的 active human；數字若命中另一人的名稱欄位則先釐清，即使只找到一個名稱候選也不直接選中 |
| username／display_name／nickname，可帶一個前綴 @ | NFC＋casefold 後精確比對；跨欄位同名一律釐清，不用模糊搜尋或優先順序挑人 |
| 完整名單未驗證、離隊或 Bot | 不選主責；只有完整快照中的符合者才列候選，同名最多顯示十筆並標記是否還有更多 |
| @everyone／@here | 不是單一主責，不因成員有同名暱稱而選中他 |
| `2026-12-18 15:00`、`2026/12/18 15:00:30`、`2026年12月18日下午三點半` | 明確年／月／日＋時刻，依已確認 IANA timezone 解讀 |
| 今天／明天／後天＋時刻 | 以固定 now 在已確認 timezone 的當地日期為準 |
| 本週／這週／下週＋一到日＋時刻 | 使用日曆週，不是當日起七天；下週日（當日非週日）或週日說下週一～六，因週日起算／週一起算會差一週，先釐清日期。兩種解讀一致的下週五仍可解析 |
| 僅日期、星期五、月底、缺年日期 | 缺時間或有日期歧義，不猜23:59、當年、下一個工作日 |
| `三點`／`3:00`／`9:30`，未說上午／下午 | AM_PM_REQUIRED；無時段前綴的冒號形式需兩位阿拉伯數字小時，如 `03:00` 明確採24小時制。`下午3:00` 可解析，`三:00` 不支援 |
| 晚上12點／晚上1點／上午12點，或凌晨11點等衝突時段 | 先釐清，不把晚上1點猜成13:00或隔日01:00；明確凌晨12點=00:00，中午／下午12點=12:00 |
| DST gap／fold | gap 不平移；fold 只列仍在未來的明確瞬間，即使只剩一個也先確認；全部已過期則拒絕，不挑 fold=0 |
| 有 Z／offset 的完整 ISO | 明示唯一瞬間，換算成專案 timezone 並同時顯示當地時間；不把它當成無 offset 的當地時刻。`-00:00` 未知 offset 拒絕 |
| 已過期或等於 now | DEADLINE_NOT_FUTURE；不自動往後移一週／一年 |
| 其他自由語法 | 回 unsupported／needs_clarification，不讓一般日期 parser 猜值 |

本週／這週保守採週一起算，若期限已過期就拒絕，不自行滾到下一週；週日說本週一～六也不改成下一週的未來日期。

時區名稱以可用 IANA key 的精確大小寫比對，`America`／`Asia/taipei` 不當作有效時區，另拒絕跟隨主機的 `localtime`／`posixrules` 及 `Factory`。ISO offset 輸入目前接受到整秒，不接受小數秒；輸出 due_at 仍沿用 DB 的 `.000Z` 格式，不能把輸出直接當成所有支援語法的 round-trip 保證。

## 程式對接與驗證界線

`meeting_ai/task_resolution.py`：

- `resolve_owner(reference, roster)` 回 OwnerResolution。
- `resolve_deadline(text, settings=..., now=...)` 回 DeadlineResolution，保留 reference_at／settings_version／basis。
- `resolve_task_fields(owner_reference, deadline_text, roster=..., settings=..., now=...)` 合併結果，要求 roster／settings 同 guild。只在兩者 resolved 時整體 resolved。

後續 adapter 必須從已驗證、完整的當前 guild 成員名單及正式 confirmed settings 取得這些投影，並在正式寫入前重驗當前身分／角色、settings version、來源及指派證據。這些 dataclass 不是授權 token；resolved 不證明指派意圖、工作內容、來源權限或真人確認。否定句／提議／問句應由未來意圖層先分流，不能只截取其中的名字與日期就建任務。

重播時須沿用原事件固定的參考時間與設定版本，不可把每次重試當下的系統時間重新當作「明天」的基準。尚未對正式事件持久化或接入此規則，是本輪離線範圍與後續 adapter 的分界。

函式收到超長／非字串欄位、錯 guild 或無效參考時間時會 raise ValueError，未來 adapter 需映射成安全輸入錯誤；不是所有錯誤都屬於可選候選的 needs_clarification。

本輪不修改 P13 TOOL01／02、既有 registry／runtime／DB。新增本機細項測試依既有偏好不推送；使用者仍可在乾淨 checkout 執行上述公開 smoke。維護者本機可跑：

```powershell
$env:PYTHONPATH = "$PWD;$PWD\text_bot;$PWD\voice_bot\voice_stt"
& .\text_bot\.venv\Scripts\python.exe -m pytest tests/test_task_resolution.py -q
```

最終測試數量與 Claude review 結果見 [精簡報告](p15-offline-resolution-report.md)。
