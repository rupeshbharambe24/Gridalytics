# Registers the "Gridalytics Scheduler" task for the current user (no admin needed).
#   powershell -ExecutionPolicy Bypass -File deploy\install_scheduler_task.ps1
# Remove: Unregister-ScheduledTask -TaskName 'Gridalytics Scheduler'
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$pythonw = Join-Path $repo '.venv\Scripts\pythonw.exe'
$launcher = Join-Path $repo 'deploy\run_scheduler_windows.pyw'
if (-not (Test-Path $pythonw)) { throw "Missing $pythonw - create the .venv first." }

$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$launcher`"" -WorkingDirectory $repo
# At logon, plus a 15-minute check that restarts it if it has exited (IgnoreNew = never two copies).
$triggers = @(
    (New-ScheduledTaskTrigger -AtLogOn -User $user),
    (New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 15))
)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -Priority 5  # default is 7 (background I/O), which starves startup on a busy PC
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -Force -TaskName 'Gridalytics Scheduler' -Action $action -Trigger $triggers `
    -Settings $settings -Principal $principal `
    -Description 'Collects grid demand and weather data into data/edfs.db' | Out-Null
Get-ScheduledTask -TaskName 'Gridalytics Scheduler' | Select-Object TaskName, State
