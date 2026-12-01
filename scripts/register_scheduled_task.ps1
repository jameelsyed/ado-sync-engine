<#
.SYNOPSIS
  Creates (or replaces) a Windows scheduled task that runs the sync. No administrator rights needed.
  The task runs as you, only while you are signed in, on weekdays, every hour for 14 hours from 06:00.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\register_scheduled_task.ps1
  powershell -ExecutionPolicy Bypass -File scripts\register_scheduled_task.ps1 -StartAt 07:00 -EveryMinutes 30
.NOTES
  Remove it later with:  Unregister-ScheduledTask -TaskName "adosync" -Confirm:$false
#>
param(
    [string]$TaskName = "adosync",
    [string]$Client = "",                  # empty means every enabled client
    [string]$EnvFile = (Join-Path $env:USERPROFILE ".adosync.env"),   # where your tokens live
    [string]$StartAt = "06:00",
    [int]$EveryMinutes = 60,
    [int]$HoursPerDay = 14
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Script = Join-Path $PSScriptRoot "run_sync.ps1"

$argument = "-NoProfile -ExecutionPolicy Bypass -File `"$Script`""
if ($Client) { $argument += " -Client `"$Client`"" }
$argument += " -EnvFile `"$EnvFile`""
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $argument -WorkingDirectory $Root

# Weekdays at the start time, repeating through the working day.
$days = "Monday", "Tuesday", "Wednesday", "Thursday", "Friday"
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At ([datetime]$StartAt)
$repeat = New-ScheduledTaskTrigger -Once -At ([datetime]$StartAt) `
    -RepetitionInterval (New-TimeSpan -Minutes $EveryMinutes) -RepetitionDuration (New-TimeSpan -Hours $HoursPerDay)
$trigger.Repetition = $repeat.Repetition

# A missed run starts when the laptop is back, overlapping runs are ignored, and a run is stopped after 30 minutes.
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description "Copies tagged work items and comments from client Azure DevOps to Axia (adosync)." -Force | Out-Null

Write-Host "Task '$TaskName' created. It runs on weekdays at $StartAt, then every $EveryMinutes minutes for $HoursPerDay hours."
Write-Host "Try it now:        Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "See the result:    Get-ScheduledTaskInfo -TaskName '$TaskName'   (LastTaskResult 0 means success)"
Write-Host "Token file used:   $EnvFile"
Write-Host "Logs are in:       $(Join-Path $Root 'logs')"
