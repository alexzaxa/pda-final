# Security and Maintenance

## Session security

- Sessions are random, revocable server-side tokens stored only as SHA-256 hashes.
- Maximum session lifetime: 12 hours by default.
- Automatic idle logout: 30 minutes by default.
- Other sessions are revoked when an account is disabled or its password is reset.
- Administrators can revoke every other active device from **Security & Maintenance**.

Environment overrides:

```powershell
$env:PDA_SESSION_HOURS="10"
$env:PDA_SESSION_IDLE_MINUTES="20"
```

## Passwords

- New and changed passwords are hashed with scrypt.
- Legacy PBKDF2 hashes are accepted and upgraded after a successful login.
- Administrator passwords must contain at least 10 characters, including letters and numbers.
- Waiter PINs/passwords must contain at least 4 characters.
- The health dashboard warns while initial/default credentials are still active.

## Login protection

The default policy blocks a username after five failures and applies a temporary 15-minute lock. A separate, higher 25-failure threshold protects each source IP without allowing one device to cheaply lock every staff account. Forwarding headers are ignored unless trusted-proxy support is deliberately added in a future deployment.

```powershell
$env:PDA_LOGIN_MAX_FAILURES="5"
$env:PDA_LOGIN_WINDOW_MINUTES="10"
$env:PDA_LOGIN_LOCK_MINUTES="15"
```

## HTTPS

Run:

```powershell
.\scripts\enable-https.ps1
```

This generates a certificate specifically for the current restaurant PC and its current LAN IP addresses. Restart `START-PDA.bat`; the server will then use port `8443` automatically.

Do not distribute `certs\server.key`. It is the server's private key. Install `certs\restaurant-pda-ca.cer` as trusted only on restaurant-owned devices.

Regenerate the certificate after a permanent LAN IP or computer-name change.

## Backups

The running server checks every five minutes whether the daily automatic backup and integrity check have been completed. The default backup hour is 03:00. If the server starts later, the missed daily maintenance runs after startup.

Install an additional Windows Scheduled Task:

```powershell
.\scripts\install-daily-backup-task.ps1
```

The scheduled task skips itself when a successful backup already exists for that date. Thirty backups are retained by default.

```powershell
$env:PDA_BACKUP_HOUR="3"
$env:PDA_BACKUP_RETENTION="30"
```

## Restore

Preferred method: **Admin → Security & Maintenance → Restore**. It requires the administrator password, verifies the selected database, creates a pre-restore safety backup, performs the restore, and logs out every device.

Offline method: stop the server and run:

```powershell
.\scripts\restore.ps1 -BackupFile ".\backups\restaurant-pda-....zip"
```

## Network exposure

- Keep the Windows network profile set to **Private**.
- Use `scripts\allow-firewall.ps1`; it opens ports only on Private profiles.
- Do not configure router port forwarding.
- Do not place the server directly on the public internet.

## Support log export

Administrators can download a diagnostic TXT report from **Security & Maintenance → Export all logs (.txt)**. The report includes system health, SQLite integrity results, record counts, backup and maintenance history, retained login attempts, the database audit trail, and all rotating application logs.

The export deliberately excludes passwords, password hashes, session tokens, the session secret, and HTTPS private keys. It may contain staff names, table/order references, IP addresses, and technical error details, so share it only with trusted technical support.

## Waiter/server profile deletion

Waiter/server deletion uses a soft-delete model. Deleted profiles are disabled, hidden from login and staff management, and all sessions are revoked. Historical orders, receipts, payments, and audit records continue to reference the original profile for accountability. A profile with an active order cannot be deleted until the order is transferred or closed.
