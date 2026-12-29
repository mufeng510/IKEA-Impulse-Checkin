# Register/update Windows scheduled task: IKEA mini-program daily check-in
# Usage:
#   powershell -ExecutionPolicy Bypass -File .\install_task.ps1              # install (default 11:00)
#   powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Time 09:30  # custom time
#   powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Remove      # remove task
# NOTE: keep this file ASCII-only. PowerShell 5.1 misreads UTF-8 without BOM.
#
# WHY ELEVATED: Windows UIPI blocks ALL synthetic input (mouse/keyboard) from a
# normal-privilege process while an ADMIN window is in the foreground. Running
# the task with RunLevel Highest removes that restriction. Registering a
# Highest-level task itself requires an elevated PowerShell, so this script
# self-elevates (a UAC prompt will appear) on first run.

param(
    [string]$Time = "11:00",
    [switch]$Remove,
    [switch]$NoElevate
)

$ErrorActionPreference = "Stop"
$TaskName = "IKEA_Impulse_Checkin"
$ScriptPath = Join-Path $PSScriptRoot "ikea_checkin.py"

# --- self-elevate ---
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin -and -not $NoElevate -and -not $Remove) {
    $args = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`""
    if ($Time -ne "11:00") { $args += " -Time $Time" }
    Start-Process powershell -Verb RunAs -ArgumentList $args
    exit 0
}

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
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null

$task = Get-ScheduledTask -TaskName $TaskName
Write-Host ("Created scheduled task: {0}  daily at {1}  RunLevel: {2}" -f $TaskName, $Time, $task.Principal.RunLevel)
Write-Host "Interpreter: $PythonW"
Write-Host ""
Get-ScheduledTask -TaskName $TaskName | Get-ScheduledTaskInfo | Format-List TaskName, NextRunTime, LastRunTime, LastTaskResult
