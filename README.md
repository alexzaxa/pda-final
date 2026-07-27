# More Than a Kiosk — Secure Browser Restaurant PDA

A persistent local-network restaurant ordering system with a phone-first waiter PDA and a dedicated PC administration panel.

## Restaurant configuration

- 27 tables
- 6 waiter/server profiles
- Full imported menu from the provided website
- Local SQLite database
- Real-time WebSocket updates
- Working numbered, printable 80 mm receipts

## Security and maintenance upgrade

This edition includes:

- Phone-side offline queue for item additions, draft edits and draft removals
- Clear saved, sending, confirmed and needs-attention queue states
- Exact cash/card/mixed payment entry with cash-received and change calculation
- Optional tip recording separated from the bill total
- Administrator approval and mandatory reasons when reopening a paid bill
- Mandatory reasons for discounts, sent-item cancellations and staff deletion
- Consistent retry keys and conflict checks for edits, deletion, splits and split payments

- Memory-hard **scrypt password hashing**
- Automatic migration of legacy PBKDF2 passwords after login
- Revocable server-side sessions
- 12-hour maximum session expiry
- 30-minute automatic idle logout
- Repeated-login protection and temporary lockouts
- Security headers and request IDs
- Administrator/waiter role enforcement
- Password reset and self-service password changes
- Session revocation when an account is disabled or reset
- Daily verified ZIP backups
- Optional Windows Scheduled Task for daily backups
- Backup retention and pre-restore safety backups
- Administrator restore interface
- Offline restore script
- SQLite quick/integrity and foreign-key checks
- Detailed database audit trail and rotating application log
- One-click readable TXT support-log export
- Local HTTPS certificate generation
- Item-level and partial-quantity payments from waiter and Register screens
- Separate cash/card payment receipts, table payment history, and audited corrections
- PC health dashboard showing database, disk, backups, sessions, failed logins, HTTPS and uptime
- API documentation disabled by default

See [SECURITY.md](SECURITY.md) for the full policy.

## Default accounts

| Role | Username | Initial password |
|---|---|---|
| Administrator | `admin` | `admin123` |
| MANOS administrator | `MANOS` | `manos12345` |
| Register/order station | `register` | `register123` |
| Waiters | `waiter1` … `waiter6` | `1234` |

The dashboard marks these as default credentials. Change them before operational use. New administrator passwords require at least 10 characters with letters and numbers.

## Register order station and waiter ready alerts

Sign in as `register` to open the restricted order-station screen. It can see submitted items and mark them as preparing, ready, or collected, but it cannot manage users, menu settings, reports, payments, or cancellations.

On each waiter phone, tap **Enable sound** once after opening the PDA. When the Register marks an item ready, only the waiter who opened that order receives the ready message, three-tone sound, and vibration where the device supports it. The waiter web app must be open or active; iPhone may suspend live connections while the app is in the background.

## Faster waiter browser workflow

- Reuse **Favorites** and **Recent** products for quicker ordering.
- Repeat the latest submitted round, including quantity and modifiers.
- Review a compact summary before sending draft items to preparation.
- See urgent tables first, with order age and ready-item counts.
- Keep ready-to-collect alerts visible until the waiter acknowledges them.
- Select exactly which items and quantities are included in each payment.
- Use the responsive waiter screen on phone, tablet or desktop browsers.

## MANOS and close without payment

The `MANOS` account has administrator dashboard access and an exclusive product-removal mode. MANOS can tap one or more unpaid products in an active order, confirm the selection, and remove only those products while the table and all remaining products stay active. Every removal records the account, table, date/time, selected products, quantity, reason, and action in the audit log. Other administrators, Register accounts, and waiters cannot remove products after they have been sent. Paid products require payment correction before removal.

Waiters also have a special table named `MANOS` at the end of their table list. This table is hidden from the administrator floor dashboard. Every product ordered on it is stored and displayed with a price and total of `0,00 €`, while the order still reaches Register for preparation. Register shows the table and its zero total but cannot take payment. After Register marks every product as collected, the waiter can close and reset the complimentary table without creating a payment record.

## Register new-order alerts

Each genuinely new waiter submission sends a real-time Register-only notification containing the table, waiter, order time, and new-item count. Register devices include sound enable/disable, volume, optional repeat-until-acknowledged, Test Sound, and Acknowledge Order controls. Notifications are not replayed after refresh or reconnection.

For iPhone, open the Register page in Safari, use **Share → Add to Home Screen**, launch it from the new icon, then tap **Test Sound & Notifications** and choose **Allow**. Also check **iPhone Settings → Notifications** for the installed PDA web app. Sound continues in another browser tab once enabled, and a system notification is displayed when the Register page is in the background. iOS can suspend a local web page and its live connection while the phone is locked; waking a fully suspended iPhone requires internet-backed Apple Web Push or a native iOS application, so a continuously locked-screen alert cannot be guaranteed by this local-only PDA server.

## Fixed table layout

Table cards are always displayed in permanent table-number order. Status changes, payments, closures, refreshes, restarts, and activity do not move a table card.

## Start on Windows

Extract the project and double-click:

```text
START-PDA.bat
```

Or run:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\scripts\install-and-start.ps1
```

The launcher creates `.venv`, installs requirements only on first run or when `requirements.txt` changes, initializes/migrates the database and prints the correct LAN addresses.

Without HTTPS configured:

```text
Admin:   http://127.0.0.1:8000/admin
Phones:  http://YOUR-PC-IP:8000
```

After HTTPS is enabled:

```text
Admin:   https://127.0.0.1:8443/admin
Phones:  https://YOUR-PC-IP:8443
```


## Upgrade from the previous PDA version

To preserve tables, users, menu changes, orders, receipts and reports from your previous folder:

1. Stop the old PDA server.
2. Extract this new project into a separate folder.
3. Run from the new folder:

```powershell
.\scripts\upgrade-from-previous.ps1 -OldProjectFolder "C:\path\to\old\more-than-kiosk-pda"
```

4. Start `START-PDA.bat`. Database migrations run automatically. Existing browser sessions are intentionally invalidated, so every device signs in again.

## Windows Firewall

Run PowerShell as Administrator:

```powershell
.\scripts\allow-firewall.ps1
```

This permits TCP ports 8000 and 8443 only on Windows **Private** networks. Do not add router port forwarding.

## Enable HTTPS

Run:

```powershell
.\scripts\enable-https.ps1
```

Restart `START-PDA.bat`. The launcher detects the certificate and switches automatically to HTTPS port 8443.

The script creates the certificate on the restaurant PC, so its IP address is included correctly. Copy `certs\restaurant-pda-ca.cer` to restaurant-owned phones and install it as a trusted certificate to remove the self-signed warning.

## Security & Maintenance dashboard

Open:

```text
Admin → Security & Maintenance
```

It provides:

- Live health status
- Database quick check and foreign-key status
- Database/WAL/log size
- Free disk space
- Server uptime
- Active sessions
- Failed-login count
- Default-password warnings
- HTTPS state
- Last backup and complete backup list
- Manual backup button
- Restore buttons
- Logout-all-other-devices button
- Administrator password change
- Full support-log export for troubleshooting

## Automatic backups

The server performs a verified daily backup when it is running. Default time: 03:00. A missed run starts after the server next becomes available.

For an extra Windows-level schedule:

```powershell
.\scripts\install-daily-backup-task.ps1
```

Remove it with:

```powershell
.\scripts\remove-daily-backup-task.ps1
```

Manual backup:

```powershell
.\scripts\backup.ps1
```

Backups are stored as ZIP files in `backups`. Each archive contains a consistent SQLite snapshot and a manifest and is checked before completion. Session secrets and HTTPS private keys are deliberately excluded.

## Restore

Preferred online method:

1. Open **Admin → Security & Maintenance**.
2. Select **Restore** next to a successful backup.
3. Confirm and enter the administrator password.
4. The system creates a safety backup, validates and restores the selected database, then logs out all devices.

Offline method:

1. Stop `START-PDA.bat`.
2. Run:

```powershell
.\scripts\restore.ps1 -BackupFile ".\backups\restaurant-pda-YYYYMMDD-HHMMSS.zip"
```

## Integrity check

From the dashboard, press **Database check**, or run:

```powershell
.\scripts\integrity-check.ps1
```

## Logs and audit history

- Runtime log: `logs\restaurant-pda.log`
- Rotating log history: `logs\restaurant-pda.log.1` etc.
- Database audit log: visible in **Reports**, including logins, failed logins, password changes, order operations, backups, integrity checks, restores and session revocation.
- Downloadable support report: **Admin → Security & Maintenance → Export all logs (.txt)**. It combines health details, integrity status, maintenance events, login attempts, the audit trail, and all rotating application logs. Passwords, secret keys and session tokens are excluded.

## Tests

```powershell
.\.venv\Scripts\python.exe .\tests\smoke_test.py
```

The automated tests verify the full restaurant workflow, item and split payments, printer settings, financial edge-case guards, security headers, scrypt storage, server-side sessions, login lockout, database integrity, secret-free backups, restore, forced re-login and persistence.

Thermal printers receive ESC/POS RAW order tickets. Windows virtual printers such as Microsoft Print to PDF are intentionally excluded from automatic printing; use **Download PDF test** in Admin → Printer to generate a valid PDF preview.

## Folder structure

```text
app.py                              FastAPI backend, security, database, API and WebSockets
data/menu_seed.json                 Complete imported menu
certs/                              Locally generated HTTPS files
backups/                            Verified ZIP backups
logs/                               Rotating application logs
templates/                          Login, waiter, PC admin and receipt pages
static/css/app.css                  Waiter/shared design
static/css/admin-desktop.css        PC-only admin and health dashboard
static/js/                          Waiter/admin clients and session handling
scripts/install-and-start.ps1       Installer and launcher
scripts/upgrade-from-previous.ps1   Preserve an existing PDA database
scripts/allow-firewall.ps1          Private-network firewall rules
scripts/enable-https.ps1            Local HTTPS setup
scripts/install-daily-backup-task.ps1 Windows backup schedule
scripts/backup.ps1                  Manual/scheduled backup
scripts/restore.ps1                 Verified offline restore
scripts/integrity-check.ps1         Database verification
tests/smoke_test.py                 End-to-end and security test
SECURITY.md                         Security and maintenance guide
```

## Receipt note

The included receipt is an operational restaurant order/payment receipt. Legally certified Greek fiscal receipts require integration with an AADE-certified fiscal mechanism or provider.

## Excel export of all orders

From the desktop administrator panel, open **Reports** or **Ιστορικό** and select **Export all orders to Excel**.

The generated `.xlsx` workbook contains:

- `Summary` — totals and order-status counts
- `Orders` — every active, closed, cancelled, and merged order
- `Order Items` — products, quantities, prices, extras, notes, and kitchen status
- Coffee products include required tap choices for `Χωρίς ζάχαρη`, `50% ζάχαρη`, or `Με ζάχαρη`; other menu sections are unchanged.
- `Payments` — cash/card payments, collector, and voided state
- `Bill Splits` — split amounts and payment status

The export is generated from the database at download time and is restricted to administrator accounts.


## Deleting waiter/server profiles

Open **Admin → Waiters & Users** and select **Delete server**. The profile is removed from login and staff management, and its sessions are revoked. Historical orders, receipts and audit records remain intact. A server with active tables/orders must first have those orders transferred or closed.

## Excel Summary formatting correction

The Summary worksheet now formats order and status counts as whole numbers. Only subtotal, discount, net value and payment cells use euro currency formatting.
