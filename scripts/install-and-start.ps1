$ErrorActionPreference = "Stop"
$Project = Split-Path -Parent $PSScriptRoot
Set-Location $Project
$Python = ".\.venv\Scripts\python.exe"
$Created = -not (Test-Path $Python)
if ($Created) { py -m venv .venv }
$RequirementsHash = (Get-FileHash ".\requirements.txt" -Algorithm SHA256).Hash
$Stamp = ".venv\.requirements.sha256"
$InstalledHash = if (Test-Path $Stamp) { (Get-Content $Stamp -Raw).Trim() } else { "" }
if ($Created -or $InstalledHash -ne $RequirementsHash) {
    Write-Host "Installing application requirements (first run or requirements changed)..." -ForegroundColor Yellow
    & $Python -m pip install -r ".\requirements.txt"
    if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed. Check the internet connection, then run START-PDA.bat again." }
    Set-Content -Path $Stamp -Value $RequirementsHash -Encoding ascii
}
Write-Host ""
Write-Host "Starting More Than a Kiosk PDA..." -ForegroundColor Yellow
& $Python ".\app.py"
