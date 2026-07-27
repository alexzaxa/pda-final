# Run once as the Windows user who operates the restaurant PDA.
$ErrorActionPreference = "Stop"
$Project = Split-Path -Parent $PSScriptRoot
$PowerShell = (Get-Command powershell.exe).Source
$Script = Join-Path $PSScriptRoot "backup.ps1"
$TaskName = "More Than a Kiosk PDA Daily Backup"
$Action = New-ScheduledTaskAction -Execute $PowerShell -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$Script`" -Reason scheduled-task"
$Trigger = New-ScheduledTaskTrigger -Daily -At 3:00AM
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -ExecutionTimeLimit (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Description "Creates a verified daily ZIP backup of the restaurant PDA database." -Force | Out-Null
Write-Host "Daily backup task installed for 03:00. Missed runs start when the PC becomes available." -ForegroundColor Green
