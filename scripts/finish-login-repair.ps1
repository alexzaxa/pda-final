$ErrorActionPreference = "Stop"
$Project = Split-Path -Parent $PSScriptRoot
$Data = Join-Path $Project "data"
$Prepared = Join-Path $Data "restaurant-from-v1.8.1-prepared.db"
$Current = Join-Path $Data "restaurant.db"
$PreparedSecret = Join-Path $Data "session-secret-from-v1.8.1.key"
$CurrentSecret = Join-Path $Data "session-secret.key"

$Running = netstat -ano | Select-String -Pattern ':8000\s+.*LISTENING|:8443\s+.*LISTENING'
if ($Running) {
    Write-Host "Close the currently running START-PDA window first, then run this file again." -ForegroundColor Red
    Read-Host "Press Enter to close"
    exit 1
}
if (-not (Test-Path -LiteralPath $Prepared)) {
    throw "Prepared restaurant database is missing: $Prepared"
}

$BackupDirectory = Join-Path $Project "backups"
New-Item -ItemType Directory -Path $BackupDirectory -Force | Out-Null
if (Test-Path -LiteralPath $Current) {
    $Safety = Join-Path $BackupDirectory ("fresh-v1.9-before-login-repair-" + (Get-Date -Format "yyyyMMdd-HHmmss") + ".db")
    Copy-Item -LiteralPath $Current -Destination $Safety -Force
}
foreach ($Suffix in @("-wal", "-shm")) {
    $StaleFile = $Current + $Suffix
    if (Test-Path -LiteralPath $StaleFile) { Remove-Item -LiteralPath $StaleFile -Force }
}
Copy-Item -LiteralPath $Prepared -Destination $Current -Force
if (Test-Path -LiteralPath $PreparedSecret) {
    Copy-Item -LiteralPath $PreparedSecret -Destination $CurrentSecret -Force
}
Write-Host "Real restaurant database, users, passwords and HTTPS certificate restored." -ForegroundColor Green
