# Register/update Windows scheduled task: IKEA mini-program daily check-in
# Usage:
#   powershell -ExecutionPolicy Bypass -File .\install_task.ps1              # install (default 11:00)
#   powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Time 09:30  # custom time
#   powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Remove      # remove task
# NOTE: keep this file ASCII-only. PowerShell 5.1 misreads UTF-8 without BOM.

param(
    [string]$Time = "11:00",
    [switch]$Remove
)

$ErrorActionPreference = "Stop"
$TaskName = "IKEA_Impulse_Checkin"
$ScriptPath = Join-Path $PSScriptRoot "ikea_checkin.py"

if ($Remove) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed scheduled task: $TaskName"
    } else {
        Write-Host "Task $TaskName does not exist"
    }
    exit 0
}

if (-not (Test-Path $ScriptPath)) { throw "Script not found: $ScriptPath" }

$py = (Get-Command python -ErrorAction Stop).Source
$pyDir = Split-Path -Parent $py
$PythonW = Join-Path $pyDir "pythonw.exe"
if (-not (Test-Path $PythonW)) { $PythonW = $py }

$action = New-ScheduledTaskAction -Execute $PythonW -Argument ('"{0}" --auto' -f $ScriptPath) -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -Daily -At $Time
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null

Write-Host "Created scheduled task: $TaskName  daily at $Time"
Write-Host "Interpreter: $PythonW"
Write-Host ""
Get-ScheduledTask -TaskName $TaskName | Get-ScheduledTaskInfo | Format-List TaskName, NextRunTime, LastRunTime, LastTaskResult
