$TaskName = "More Than a Kiosk PDA Daily Backup"
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
Write-Host "Daily backup task removed." -ForegroundColor Green
