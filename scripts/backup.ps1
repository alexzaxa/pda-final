param([string]$Reason = "manual-script")
$ErrorActionPreference = "Stop"
$Project = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Project ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) { throw "Install the system first so .venv exists." }
Set-Location $Project
& $Python ".\scripts\maintenance_cli.py" backup --reason $Reason
if ($LASTEXITCODE -ne 0) { throw "Backup failed." }
Write-Host "Verified ZIP backup completed." -ForegroundColor Green
