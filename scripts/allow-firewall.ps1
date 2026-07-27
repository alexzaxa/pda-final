# Run as Administrator. Restricts both HTTP and HTTPS to Windows Private network profiles.
$rules = @(
  @{ Name = "More Than a Kiosk PDA HTTP 8000"; Port = 8000 },
  @{ Name = "More Than a Kiosk PDA HTTPS 8443"; Port = 8443 }
)
foreach ($item in $rules) {
  if (Get-NetFirewallRule -DisplayName $item.Name -ErrorAction SilentlyContinue) {
    Remove-NetFirewallRule -DisplayName $item.Name
  }
  New-NetFirewallRule -DisplayName $item.Name -Direction Inbound -Action Allow -Protocol TCP -LocalPort $item.Port -Profile Private | Out-Null
}
Write-Host "Firewall rules added for TCP 8000 and 8443 on Private networks only." -ForegroundColor Green
