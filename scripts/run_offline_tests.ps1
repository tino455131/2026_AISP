# 依序執行所有離線測試，最後印出總表。任何一項失敗時結束碼為 1。
# 不含 voice_bot/voice_stt（環境約數 GB，請依該資料夾的 README 另外執行）。
# -Quick 只跑單元測試、跳過 check_*.py，供開發途中使用。開 PR 前和審查時要完整執行。
[CmdletBinding()]
param([switch]$Quick)

$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $PSScriptRoot
# 需要 --guild-id 等參數並連線 Discord 的手動工具。
$manualChecks = @('check_source_access')
$failureTailLines = 40
$failureLogDirectory = Join-Path ([IO.Path]::GetTempPath()) 'aisp-offline-tests'

function Stop-WithMessage {
    param([string]$Message)

    Write-Host $Message -ForegroundColor Red
    exit 1
}

function Find-TestPython {
    foreach ($relative in @('text_bot/.venv/Scripts/python.exe', 'text_bot/.venv/bin/python')) {
        $candidate = Join-Path $repoRoot $relative
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return $candidate
        }
    }
    Stop-WithMessage '找不到 text_bot/.venv。請先依 README.md 安裝。'
}

function Find-Npm {
    # Windows 優先用 npm.cmd，避免 npm.ps1 被執行原則封鎖。
    foreach ($name in @('npm.cmd', 'npm')) {
        $command = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($command) {
            return $command.Source
        }
    }
    Stop-WithMessage '找不到 npm。請先安裝 Node.js 22.12 以上。'
}

function New-TestItem {
    param([string]$Name, [string]$Executable, [string[]]$Arguments, [string]$Directory = $repoRoot)

    [pscustomobject]@{ Name = $Name; Executable = $Executable; Arguments = $Arguments; Directory = $Directory }
}

function Invoke-TestItem {
    param([pscustomobject]$Item)

    # Windows PowerShell 5.1 會把原生程式的 stderr 當成錯誤，這裡只看結束碼。
    $ErrorActionPreference = 'Continue'
    $executable = $Item.Executable
    $arguments = $Item.Arguments
    $timer = [Diagnostics.Stopwatch]::StartNew()
    Push-Location -LiteralPath $Item.Directory
    try {
        $output = @(& $executable @arguments 2>&1 | ForEach-Object {
            # 5.1 的 stderr 空白行轉成字串會變成例外類別名稱，所以取例外訊息。
            if ($_ -is [Management.Automation.ErrorRecord]) { $_.Exception.Message } else { "$_" }
        })
        $exitCode = $LASTEXITCODE
    } finally {
        Pop-Location
    }
    [pscustomobject]@{
        Name     = $Item.Name
        Passed   = $exitCode -eq 0
        ExitCode = $exitCode
        Seconds  = $timer.Elapsed.TotalSeconds
        Output   = $output
    }
}

function Write-TestResult {
    param([pscustomobject]$Result)

    if ($Result.Passed) {
        Write-Host ('通過（{0:N1} 秒）' -f $Result.Seconds) -ForegroundColor Green
        return
    }
    Write-Host ('失敗（結束碼 {0}，{1:N1} 秒），最後 {2} 行輸出：' -f $Result.ExitCode, $Result.Seconds, $failureTailLines) -ForegroundColor Red
    $Result.Output | Select-Object -Last $failureTailLines | ForEach-Object { Write-Host "    $_" }
    # 部分檢查把失敗案例印在中段，保留完整輸出才查得到偶發失敗。
    $null = New-Item -ItemType Directory -Path $failureLogDirectory -Force
    $logName = '{0}-{1:yyyyMMdd-HHmmss}.log' -f ($Result.Name -replace '[\\/]', '_'), (Get-Date)
    $logPath = Join-Path $failureLogDirectory $logName
    [IO.File]::WriteAllLines($logPath, [string[]]$Result.Output)
    Write-Host "完整輸出：$logPath" -ForegroundColor Red
}

$python = Find-TestPython
$npm = Find-Npm
& $python -c "import importlib.util, sys; sys.exit(importlib.util.find_spec('pytest') is None)"
if ($LASTEXITCODE -ne 0) {
    Stop-WithMessage "text_bot/.venv 沒有 pytest。請在專案根目錄執行：`n  & '$python' -m pip install -e `".[test]`""
}
if (-not (Test-Path -LiteralPath (Join-Path $repoRoot 'voice_bot/node_modules') -PathType Container)) {
    Stop-WithMessage '找不到 voice_bot/node_modules。請先執行：npm --prefix voice_bot ci'
}

$checks = @(Get-ChildItem -Path (Join-Path $repoRoot 'meeting_ai') -Filter 'check_*.py' -File |
    Where-Object { $manualChecks -notcontains $_.BaseName } | Sort-Object Name)
if ($checks.Count -eq 0) {
    Stop-WithMessage '在 meeting_ai/ 找不到任何 check_*.py。'
}

$items = @(
    New-TestItem 'text_bot/test' $python @('-m', 'unittest', 'discover', '-s', 'text_bot/test', '-t', 'text_bot')
    # 必須在根目錄執行，否則 meeting_ai/openai.py 會蓋掉 openai 套件。
    New-TestItem 'meeting_ai/tests' $python @('-m', 'pytest', 'meeting_ai/tests', '-q')
    New-TestItem 'ai_demo/tests' $python @('-m', 'pytest', '-q') (Join-Path $repoRoot 'ai_demo')
    New-TestItem 'demo_data' $python @('-m', 'unittest', 'demo_data.test_demo_data')
    New-TestItem 'voice_bot' $npm @('--prefix', 'voice_bot', 'test')
    if (-not $Quick) {
        foreach ($check in $checks) {
            New-TestItem "meeting_ai.$($check.BaseName)" $python @('-m', "meeting_ai.$($check.BaseName)")
        }
    }
)

$previousConsoleEncoding = [Console]::OutputEncoding
$previousPythonEncoding = $env:PYTHONIOENCODING
$totalTimer = [Diagnostics.Stopwatch]::StartNew()
try {
    # 讓中文輸出在 Windows PowerShell 5.1 也能正確顯示。
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
    $env:PYTHONIOENCODING = 'utf-8'
    $position = 0
    $results = @(foreach ($item in $items) {
        $position++
        Write-Host ('[{0}/{1}] {2} ... ' -f $position, $items.Count, $item.Name) -NoNewline
        $result = Invoke-TestItem $item
        Write-TestResult $result
        $result
    })

    Write-Host "`n===== 總表 ====="
    foreach ($result in $results) {
        $label, $color = if ($result.Passed) { '通過', 'Green' } else { '失敗', 'Red' }
        Write-Host ('{0}  {1,7:N1} 秒  {2}' -f $label, $result.Seconds, $result.Name) -ForegroundColor $color
    }
    $failed = @($results | Where-Object { -not $_.Passed })
    Write-Host ("`n共 {0} 項：通過 {1}，失敗 {2}，總耗時 {3:N1} 分鐘。" -f
        $results.Count, ($results.Count - $failed.Count), $failed.Count, $totalTimer.Elapsed.TotalMinutes)
    if ($Quick) {
        Write-Host "快速模式：沒有執行 $($checks.Count) 支 check_*.py。開 PR 前請不加 -Quick 完整執行一次。" -ForegroundColor Yellow
    }
} finally {
    [Console]::OutputEncoding = $previousConsoleEncoding
    $env:PYTHONIOENCODING = $previousPythonEncoding
}

if ($failed.Count -gt 0) {
    exit 1
}
exit 0
