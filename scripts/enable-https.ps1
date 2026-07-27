$ErrorActionPreference = "Stop"
$Project = Split-Path -Parent $PSScriptRoot
Set-Location $Project
$Python = Join-Path $Project ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    py -m venv .venv
}
& $Python -m pip install -r ".\requirements.txt"
& $Python ".\scripts\generate_https_certificate.py"

$Certificate = Join-Path $Project "certs\restaurant-pda-ca.cer"
try {
    Import-Certificate -FilePath $Certificate -CertStoreLocation "Cert:\CurrentUser\Root" | Out-Null
    Write-Host "Certificate trusted for the current Windows user." -ForegroundColor Green
} catch {
    Write-Warning "Could not add the certificate to the Windows trust store automatically: $($_.Exception.Message)"
}
Write-Host ""
Write-Host "HTTPS is ready. Stop and restart START-PDA.bat." -ForegroundColor Green
Write-Host "The server will use https://LOCAL-IP:8443" -ForegroundColor Yellow
Write-Host "For phones, copy certs\restaurant-pda-ca.cer to the phone and install it as a trusted CA certificate." -ForegroundColor Yellow
