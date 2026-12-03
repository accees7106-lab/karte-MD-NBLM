# Watchdog for the karte OCR worker. The scheduled task "KarteOcrWatchdog" runs it every 5 minutes.
# ASCII only on purpose (PowerShell 5.1).
#   1. If the karte page asked for a restart (worker/restart.json on the inbox branch), restart ONLY the worker.
#   2. Otherwise, if the worker task "KarteOcrWorker" is not running, start it.
# Like status.ps1 -Restart, it stops only python worker.py and its child processes (claude -p).
# It never touches the Claude desktop app or other Claude Code sessions.
$ErrorActionPreference = 'Continue'
# Never bill the API (the check below does not call claude, but keep the same rule as run_worker.ps1).
Remove-Item Env:ANTHROPIC_API_KEY -ErrorAction SilentlyContinue
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here
$env:PYTHONIOENCODING = 'utf-8'
$env:KARTE_LOG = Join-Path $here 'ocr-worker.log'
$taskName = 'KarteOcrWorker'

function Write-WatchdogLog($text) {
    Add-Content -Path $env:KARTE_LOG -Value ("[{0}] watchdog: {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $text) -Encoding ASCII
}

function Get-WorkerProcesses {
    Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object { ($_.CommandLine -like '*worker.py*') -and ($_.CommandLine -notlike '*--watchdog*') }
}

$task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if (-not $task) { exit 0 }   # setup.ps1 has not registered the worker yet: nothing to watch

# Exit code 10 = a restart was requested from the karte page (worker.py already removed the request).
& python worker.py --watchdog 1>$null 2>$null
$requested = ($LASTEXITCODE -eq 10)

if ($requested) {
    Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    foreach ($w in @(Get-WorkerProcesses)) {
        & taskkill /PID $w.ProcessId /T /F | Out-Null
    }
    Start-Sleep -Seconds 2
    Start-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    Write-WatchdogLog 'restarted the worker (requested from the karte page)'
} elseif ($task.State -ne 'Running') {
    Start-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    Write-WatchdogLog ('the worker was not running (task state: ' + $task.State + '); started it')
}
