param([Parameter(Mandatory=$true)][string]$OldProjectFolder)
$ErrorActionPreference = "Stop"
$Project = Split-Path -Parent $PSScriptRoot
$OldProject = (Resolve-Path $OldProjectFolder).Path
$OldDb = Join-Path $OldProject "data\restaurant.db"
$NewData = Join-Path $Project "data"
$NewDb = Join-Path $NewData "restaurant.db"
if (-not (Test-Path $OldDb)) { throw "Old database not found: $OldDb" }
Write-Host "Stop both old and new PDA servers before continuing." -ForegroundColor Yellow
$answer = Read-Host "Type UPGRADE to copy the previous database"
if ($answer -ne "UPGRADE") { throw "Upgrade cancelled." }
New-Item -ItemType Directory -Force -Path $NewData | Out-Null
if (Test-Path $NewDb) {
  $Safety = Join-Path $Project ("backups\new-folder-before-upgrade-" + (Get-Date -Format "yyyyMMdd-HHmmss") + ".db")
  New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Safety) | Out-Null
  Copy-Item $NewDb $Safety -Force
  Write-Host "Current new-folder database saved to $Safety" -ForegroundColor Yellow
}
Copy-Item $OldDb $NewDb -Force
$OldSecret = Join-Path $OldProject "data\session-secret.key"
if (Test-Path $OldSecret) { Copy-Item $OldSecret (Join-Path $NewData "session-secret.key") -Force }
$OldCerts = Join-Path $OldProject "certs"
$NewCerts = Join-Path $Project "certs"
if (Test-Path $OldCerts) {
  New-Item -ItemType Directory -Force -Path $NewCerts | Out-Null
  foreach ($CertificateFile in @("server.crt", "server.key", "restaurant-pda-ca.cer", "restaurant-pda-ca.key", "certificate-info.txt")) {
    $CertificateSource = Join-Path $OldCerts $CertificateFile
    if (Test-Path $CertificateSource) { Copy-Item $CertificateSource (Join-Path $NewCerts $CertificateFile) -Force }
  }
  Write-Host "Existing HTTPS certificate copied so installed waiter APKs keep working." -ForegroundColor Green
}
Write-Host "Previous restaurant database copied successfully." -ForegroundColor Green
Write-Host "Start START-PDA.bat. The database schema will upgrade automatically." -ForegroundColor Green
