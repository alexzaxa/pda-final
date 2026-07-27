$ErrorActionPreference = "Stop"
$Project = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Project ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) { throw "Install the system first so .venv exists." }
Set-Location $Project
& $Python ".\scripts\maintenance_cli.py" integrity
if ($LASTEXITCODE -ne 0) { throw "Database integrity check failed." }
Write-Host "Database integrity check passed." -ForegroundColor Green
