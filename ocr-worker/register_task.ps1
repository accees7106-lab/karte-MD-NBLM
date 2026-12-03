# Register the scheduled tasks for the karte OCR worker. Running it again is safe (-Force replaces them).
#   KarteOcrWorker   : starts run_worker.ps1 at logon (keeps the worker running)
#   KarteOcrWatchdog : runs watchdog.ps1 every 5 minutes (starts the worker if it stopped, and handles
#                      the restart button on the karte page)
# Run once in PowerShell as the normal user (no admin needed):
#   powershell -ExecutionPolicy Bypass -File .\register_task.ps1
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$script = Join-Path $here 'run_worker.ps1'
$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument ("-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"{0}`"" -f $script) `
    -WorkingDirectory $here
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName 'KarteOcrWorker' -Action $action -Trigger $trigger `
    -Settings $settings -Description 'karte handwritten note OCR worker (claude -p)' -Force
Start-ScheduledTask -TaskName 'KarteOcrWorker'

# Watchdog. "conhost --headless" keeps a console window from flashing every 5 minutes (Windows 10 1809+ / 11).
$wdScript = Join-Path $here 'watchdog.ps1'
$wdAction = New-ScheduledTaskAction -Execute 'conhost.exe' `
    -Argument ("--headless powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"{0}`"" -f $wdScript) `
    -WorkingDirectory $here
$wdEvery = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$wdLogon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$wdSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 4) `
    -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName 'KarteOcrWatchdog' -Action $wdAction -Trigger @($wdEvery, $wdLogon) `
    -Settings $wdSettings -Description 'karte OCR worker watchdog (restart button on the karte page)' -Force

Get-ScheduledTask -TaskName 'KarteOcrWorker', 'KarteOcrWatchdog' | Select-Object TaskName, State
