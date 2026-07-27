param([Parameter(Mandatory=$true)][string]$BackupFile)
$ErrorActionPreference = "Stop"
$Project = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Project ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) { throw "Install the system first so .venv exists." }
if (-not (Test-Path $BackupFile)) { throw "Backup not found: $BackupFile" }
Write-Host "IMPORTANT: Stop START-PDA.bat before continuing with offline restore." -ForegroundColor Yellow
$answer = Read-Host "Type RESTORE to continue"
if ($answer -ne "RESTORE") { throw "Restore cancelled." }
Set-Location $Project
& $Python ".\scripts\offline_restore.py" $BackupFile
if ($LASTEXITCODE -ne 0) { throw "Restore failed." }
Write-Host "Restore complete. Start the PDA server and sign in again." -ForegroundColor Green
