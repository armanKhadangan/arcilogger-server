# ARCILOGGER operations manual

> Türkçe (primary): [ISLETIM.md](ISLETIM.md). Installation: [INSTALL.md](INSTALL.md); first steps
> after the installation: [FIRST-STEPS.md](FIRST-STEPS.md).
>
> ARCILOGGER is **designed to support 5651 obligations** ("5651 yükümlülüklerini desteklemek için
> tasarlanmıştır"); it does not claim legal compliance. Ask a lawyer about the retention period,
> the record keeping and what happens to the records of the old server when the server changes.

This document brings the routine work after the installation together: what runs by itself, what
the administrator looks at every day, week, month and year, where an alert is explained, how the
server is replaced and how an installation moves from a Windows 11 PC to Windows Server. It does
not copy the details: every step links the section of the guide it rests on. Where a linked
section and this document differ, the linked section applies.

The commands run on the server in an **elevated Windows PowerShell** window; the ARCILOGGER
programs are not on `PATH`. Once per window ([FIRST-STEPS.md](FIRST-STEPS.md) section 0):

```powershell
$arci   = "C:\Program Files\ARCILOGGER\venv\Scripts"
$cfg    = "C:\ProgramData\ARCILOGGER\arcilogger.toml"
$core   = "$arci\arcilogger-core.exe"
$db     = "$arci\arcilogger-db.exe"
$worker = "$arci\arcilogger-worker.exe"
```

The data folder in this document is `D:\ARCILOGGER`; on a computer without a `D:` drive the
installer uses `C:\ARCILOGGER` ([INSTALL.md](INSTALL.md) section 17, "Single disk").

## 1. What runs by itself: the scheduled tasks

The installer puts these tasks into the `\ARCILOGGER\` folder of Task Scheduler. The times are the
server's clock; a missed run is made as soon as possible once the server is on
([ARCHITECTURE.md](ARCHITECTURE.md), "Scheduled tasks"). The state of every task shows in the web
interface under **Sistem → Scheduled tasks** ([COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md)
section 4.6).

| Task | When | What it does | Where to see the result |
|---|---|---|---|
| `Seal` | Every day from 00:10, every 5 minutes; ends at once when no day is waiting | Compresses, hashes and chains the closed days, gets the time stamp and verifies it | The Mühürleme (sealing) page, `& $core status`, `D:\ARCILOGGER\logs\core.log` ([FIRST-STEPS.md](FIRST-STEPS.md) section 3) |
| `ClockCheck` | Hourly, from 00:05 | Measures the offset of the server clock | Uyum Durumu card 6 ([COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md) section 2.6) |
| `CrlFetch` | Every day 00:30 | Downloads, verifies and stores the revocation lists (CRLs) of the time-stamp certificates | `& $core crl status` ([TIME-STAMPING.md](TIME-STAMPING.md) section 4.1) |
| `Replica` | Hourly, from 00:40 | Copies the sealed days to the second location (`[replica] target`) and verifies the hashes; when set, also copies the dumps to the NAS | Uyum Durumu card 9, Settings → Backup ([BACKUP.md](BACKUP.md) section 4.1) |
| `VerifyDaily` | Every day 01:00 | Verifies the last two sealed days and the chain | Uyum Durumu cards 2 and 3 |
| `Backup` | Every day 01:40 | Dumps the database, checks the dump, deletes old dumps by the retention rule | `D:\ARCILOGGER\state\backup\last.json` ([BACKUP.md](BACKUP.md) section 2) |
| `Retention` | Every day 02:00 | Deletes the days past the retention period, with a deletion record; does nothing while retention is off (the default) | Uyum Durumu card 4 ([COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md) section 2.4) |
| `Renew` | Every day 02:30 | Re-stamps the stamps whose certificate is about to expire; one run takes at most one stamp | `D:\ARCILOGGER\state\renewal\renewal.json` ([TIME-STAMPING.md](TIME-STAMPING.md) section 3) |
| `VerifyWeekly` | Every Sunday 03:00 | Verifies the last 90 days | Sistem → Scheduled tasks |
| `VerifyMonthly` | The 1st of every month, 04:00 | Verifies the whole chain with the raw data; the result is sealed into the next manifest | Uyum Durumu card 3 ([COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md) section 2.3) |
| `Credit` | Every day 06:00 | Queries the Kamu SM credit, alerts below the threshold; while the provider is not `zamane` the Sistem page shows the task as "Kullanılmıyor" (not used) | Uyum Durumu card 5 ([COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md) section 2.5) |
| `Requests` | On event 4111, and every 5 minutes | Runs the jobs requested in the web interface (credit query, stamp test, replica test) | The page that made the request ([SETTINGS.md](SETTINGS.md) section 3) |
| `ApplySystem` | On event 4101, and every 5 minutes | Brings the firewall's syslog rules and the Windows Time sources in step with the configuration | Sistem → Scheduled tasks; `R20-admin` when it cannot ([SETTINGS.md](SETTINGS.md) section 8) |

The worker service runs jobs of its own too; for example the database window job `db.window`
runs every night after 01:00, before the backup ([BACKUP.md](BACKUP.md) section 2). The last
result of the tasks in Task Scheduler, on the server:

```powershell
Get-ScheduledTask -TaskPath \ARCILOGGER\ | Get-ScheduledTaskInfo | Format-Table TaskName, LastRunTime, LastTaskResult, NextRunTime
```

## 2. Every day

The full list and the detail of each check are in [FIRST-STEPS.md](FIRST-STEPS.md) section 9. In
short:

1. The **Uyum Durumu** (compliance status) page: each of the ten cards says what it checks and
   what to do when it shows **Sorun** (problem) or **Dikkat** (attention)
   ([COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md) section 2).
2. The **Panel** and the **Güvenlik** (security) page: review the new alerts; set an alert you are
   working on to **İnceleniyor** (investigating): an alert closed while the problem persists is
   replaced by a new one ([FIRST-STEPS.md](FIRST-STEPS.md) section 7, [ALERTS.md](ALERTS.md)
   section 8).
3. The **Mühürleme** (sealing) page: is yesterday "verified", is there a red "test stamp" warning
   or a legal-validity banner ([TIME-STAMPING.md](TIME-STAMPING.md) section 5)?
4. The **Kaynaklar** (sources) page: is every expected source "Etkin" (active)? Check the device
   and the connection of a source shown as "Sessiz" (silent) or "Hiç mesaj gelmedi" (no message
   yet).
5. **Nightly backup:** `"ok": true` and today's date in `last.json`
   ([BACKUP.md](BACKUP.md) section 2).

The alerts `R15`, `R20-seal`, `R20-seal-config`, `R20-seal-skip`, `R20-clock`, `R20-verify`,
`R20-spool` and `R20-disk` need attention **the same day** ([FIRST-STEPS.md](FIRST-STEPS.md)
section 9). With e-mail set up, high and critical alerts arrive by e-mail too; if none arrive,
look for an `R20-email` alert ([ALERTS.md](ALERTS.md) section 4). The same checks on the server:

```powershell
& $core status                         # pending_days, last_sealed_day, legal_grade, credit
Get-Service Arci* | Format-Table Name, Status
& $worker alerts list --open           # open alerts
Get-Content D:\ARCILOGGER\state\backup\last.json
Get-Volume D | Format-Table DriveLetter, SizeRemaining, Size
```

When a member of the Administrators group logs on to the server, the **ARCILOGGER Durum** status
window opens by itself and shows the services, the log flow, the last seal and the free space of
the data disk without the web interface ([INSTALL.md](INSTALL.md) section 12.1).

## 3. Every week

- **Weekly verification:** the result of the `VerifyWeekly` task (Sunday 03:00), under Sistem →
  Scheduled tasks or with the `Get-ScheduledTask` command above
  ([FIRST-STEPS.md](FIRST-STEPS.md) section 9).
- **Credit:** with Kamu SM, `& $core credit` or **Kontör sorgula** (query credit) on the
  Mühürleme page; the remaining credit and the estimated days are on Uyum Durumu card 5
  ([COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md) section 2.5). ARCILOGGER does not query the
  TÜRKTRUST balance: watch it on TÜRKTRUST's portal ([turktrust.md](turktrust.md) section 7).
- **Disk:** the free space and the disk forecast of the Sistem page
  ([COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md) section 4.2; also section 7).
- **Copy of the dumps off the server:** the dumps lie on the same disk as the database. With
  **Settings → Backup → Yedeklerin NAS kopyası** (`[backup] mirror_target`) set, the Replica task
  copies new dumps by itself; check its result on the same page. Without it, copy the dumps with
  their sidecar files once a week to an external disk or to a separate share on a NAS, and record
  the SHA-256 of every copy off the server ([BACKUP.md](BACKUP.md) sections 4 and 4.1).

## 4. Every month and every three months

- **Every month:** the result of the `VerifyMonthly` task (the 1st, 04:00): the whole chain
  verified with the raw data ([FIRST-STEPS.md](FIRST-STEPS.md) section 9).
- **Evidence packages** are kept on the server for 30 days, stored official reports are never
  deleted ([BACKUP.md](BACKUP.md) section 1): download a package you built for a request within
  that time and file it with the request.
- **Every three months: restore drill.** Restore the newest dump copy kept off the server into a
  trial database, count a few tables, drop the trial database and write down the result
  ([BACKUP.md](BACKUP.md) section 6). The drill does not touch the live database.

## 5. Every year, and what expires

| What | When | Where to see it | What to do |
|---|---|---|---|
| The dates of the religious holidays (`usage.holidays`) | Every year, once the new year's dates are known | The holiday list of the **Usage analytics** group under **Settings → Application settings** ([SETTINGS.md](SETTINGS.md) section 1) | ARCILOGGER ships only the fixed-date public holidays; add the days of Ramazan and Kurban Bayramı every year as `YYYY-MM-DD` ([USAGE.md](USAGE.md) section 2.5). The list sets the off-hours of the usage analytics, the work hours of rule `R04` ([ALERTS.md](ALERTS.md) section 9) and (with `alerts.filter_skip_holidays` on) the days on which content filter records are expected, i.e. Uyum Durumu card 7 and the `R20-filter` alert ([SETTINGS.md](SETTINGS.md) section 1, [COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md) section 2.7) |
| The licence's maintenance period | The end of the yearly maintenance; `R20-license-maintenance` warns 30 days ahead | Settings → Licence; Sistem → Version and upgrade | When maintenance ends the licence stays valid, but releases published after the maintenance date do not switch the paid modules on ([LICENSING.md](LICENSING.md) sections 5 and 7). The end of a time-limited licence is announced 14 days ahead by `R20-license` |
| The expiry of the time-stamp (TSA) certificate | Uyum Durumu card 5 shows **Dikkat** 180 days before the certificate expires | Uyum Durumu card 5, the day's detail on the Mühürleme page | The `Renew` task re-stamps the stamps by itself `[tsa] renew_before_days` (180) days before the expiry; check that it runs and see what would be renewed with `& $core renew --dry-run`. Stamps not renewed raise `R20-renewal` and `R20-cert` ([TIME-STAMPING.md](TIME-STAMPING.md) sections 3 and 6) |
| Kamu SM credit | `R20-credit` when the remaining credit falls to `[tsa] credit_alert_threshold` (500) | Uyum Durumu card 5 (remaining credit, estimated days) | Credit is bought on `zdportal.kamusm.gov.tr`; at least 10,000 credits are sold and credit does not expire ([kamusm.md](kamusm.md) section 1). It is used by one stamp a day plus the deletion records and the renewals ([kamusm.md](kamusm.md) section 2, [TIME-STAMPING.md](TIME-STAMPING.md) section 3.1). ARCILOGGER cannot watch a TÜRKTRUST balance; when it runs out, sealing fails and `R20-seal` opens ([turktrust.md](turktrust.md) section 7) |
| The root certificate of the web interface (Caddy CA) | About 10 years after the installation ([INSTALL.md](INSTALL.md) section 8) | The root certificate file `C:\ProgramData\ARCILOGGER\caddy-root.crt` | Note its expiry after the installation: `([System.Security.Cryptography.X509Certificates.X509Certificate2]::new("C:\ProgramData\ARCILOGGER\caddy-root.crt")).NotAfter`. Caddy renews the intermediate and leaf certificates itself; these guides describe no procedure to renew the root |
| The retention period | Two years (730 days) after the installation | Uyum Durumu card 4 | Retention is off by default; once days older than `[retention] days` pile up in the vault, the card shows **Dikkat**. Switching retention on and setting the period (at least 730 days) is the owner's decision; review it with your lawyer ([COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md) section 2.4, section 7 of this document) |
| The lock table of a database with TimescaleDB | Once a year | The number of tables against `max_locks_per_transaction` | [BACKUP.md](BACKUP.md) sections 7 and 8: as the number of tables grows, the nightly dump can fail with `out of shared memory` |

## 6. Updates, and after a change

**The ARCILOGGER release.** ARCILOGGER downloads no updates: a new release is installed from a new
offline bundle with the steps of [INSTALL.md](INSTALL.md) section 13. The installed version, its
release date and the licence's maintenance period are in the **Sistem → Version and upgrade**
block.

- Before: is the bundle's release date within the licence's maintenance period
  ([LICENSING.md](LICENSING.md) section 7)? Choose a maintenance window: the collector stops while
  the program files are replaced, and logs arriving over UDP meanwhile are lost. Do not start
  while the nightly backup (01:40) runs ([INSTALL.md](INSTALL.md) section 13).
- After: check the new version and the services on the Sistem page, and the Uyum Durumu cards.
  The pre-upgrade dumps (`D:\ARCILOGGER\backups\db`) are never deleted by themselves; delete old
  ones by hand ([INSTALL.md](INSTALL.md) section 13). The way back: `-Rollback` in the same
  section.

**Windows updates.** Updates must be installed; general internet access (Windows Update) is opened
only in a maintenance window ([INSTALL.md](INSTALL.md) section 0). In strict outbound firewall
mode switch it off with `-StrictOutbound:$false` for the maintenance ([INSTALL.md](INSTALL.md)
section 12). UDP syslog arriving during a restart is lost: restart by hand, at an hour with little
log traffic. The settings for desktop Windows 11: [INSTALL.md](INSTALL.md) section 17.

**After a configuration change.** When `arcilogger.toml`, `secret.key` or the Caddy CA folder
(`caddy\`) changed, renew the encrypted offline copy and confirm it with **Yapılandırma yedeğini
aldım** on Uyum Durumu card 10 ([BACKUP.md](BACKUP.md) section 3). Which change needs a restart of
the services: [FIRST-STEPS.md](FIRST-STEPS.md) section 4, [SETTINGS.md](SETTINGS.md) section 2.

## 7. Disk, retention and the database window

- **Disk full:** above 80 % on the data or the system disk (`alerts.disk_used_percent`) `R20-disk`
  opens; the Sistem page forecasts when the disk fills at this rate. On a full disk the raw logs
  cannot be written (`R20-spool`). Do **not** delete raw logs or the vault to make room; grow the
  disk or move other files ([COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md) section 4.2).
- **Room for the backup:** the nightly dump does not start when the free space is below
  `[backup] min_free_gb` (10 GB) plus the size of the newest dump; the dumps take room for about
  30 dumps ([BACKUP.md](BACKUP.md) section 2).
- **Raw logs and the vault:** while retention is off no day is deleted. When it is on, the
  `Retention` task deletes the days older than `[retention] days` (default 760, at least 730)
  with a deletion record; Settings → Retention shows the number of days it will delete beforehand
  and asks for a typed confirmation ([COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md) section 2.4,
  [SETTINGS.md](SETTINGS.md) section 1).
- **The database window:** parsed records stay in the database for `db.retention_days` (30) days;
  when an older day is needed, the 5651 lookup and Arama (search) reload it from the archive. The
  raw records in the sealed vault are not affected ([SETTINGS.md](SETTINGS.md) section 1, the
  "Database" group; [BACKUP.md](BACKUP.md) section 1).
- **A single-disk computer:** raw logs, vault, database and dumps share the disk of Windows;
  switch the replica on and copy the dumps off the server ([INSTALL.md](INSTALL.md) section 17).

## 8. Alerts: what they mean, where to look

Every alert shows on the **Güvenlik** page with its detail, which says step by step what to do.
The meaning, severity, thresholds and actions of the codes are in [ALERTS.md](ALERTS.md)
section 2; the security rules (R01–R19) in section 9, the short table in
[FIRST-STEPS.md](FIRST-STEPS.md) section 9, the legal-validity banner in
[TIME-STAMPING.md](TIME-STAMPING.md) section 5. This table groups the codes by area and says where
to look first; read their meaning there.

| Area | Codes | Where to look first |
|---|---|---|
| Log collection and sources | `R15`, `new-log-source`, `wrong-transport`, `R20-parse`, `R20-source-clock`, `R20-snmp`, `R20-spool`, `R20-spool-torn` | The Kaynaklar page; [DEVICE-SETUP.md](DEVICE-SETUP.md) section 4; Uyum Durumu card 1 |
| Sealing, verification and clock | `R20-seal`, `R20-seal-config`, `R20-seal-skip`, `R20-verify`, `R20-clock` | The Mühürleme page, `& $core status`, `D:\ARCILOGGER\logs\core.log`; [FIRST-STEPS.md](FIRST-STEPS.md) section 3; Uyum Durumu cards 2, 3 and 6 |
| Time stamps: credit, certificate, re-stamping, CRLs | `R20-credit`, `R20-renewal`, `R20-cert`, `R20-crl` | Uyum Durumu card 5; [TIME-STAMPING.md](TIME-STAMPING.md) sections 3, 4 and 6 |
| Second copy and backup | `R20-replica`, `R20-backup` | Uyum Durumu cards 9 and 10; [BACKUP.md](BACKUP.md) sections 2, 4.1 and 7 |
| Retention, database and disk | `R20-retention`, `R20-db-window`, `R20-disk` | Uyum Durumu card 4; the Sistem page; section 7 of this document |
| Lease evidence, internet exits, content filter | `R20-lease`, `R20-nat`, `R20-filter` | Sources → Lease evidence; Uyum Durumu cards 7 and 8; [ALERTS.md](ALERTS.md) section 2 |
| Notifications | `R20-email`, `R20-webhook`, `R20-report` | [ALERTS.md](ALERTS.md) sections 4 and 6; [INSTALL.md](INSTALL.md) section 7.3; the Raporlar page ([FIRST-STEPS.md](FIRST-STEPS.md) section 14) |
| Services and browser administration | `R20-job`, `R20-rules`, `R20-admin`, `R20-config-change` | `D:\ARCILOGGER\logs\worker.log`; [SETTINGS.md](SETTINGS.md) section 8; the change history page |
| Licence | `R20-license`, `R20-license-limit`, `R20-license-maintenance` | Settings → Licence; [LICENSING.md](LICENSING.md) sections 5 and 6. No licence state switches a 5651 function off |
| Security rules | `R01`–`R14`, `R16`–`R19` | [ALERTS.md](ALERTS.md) section 9; Settings → Security rules |

Alerts the checks cannot resolve by themselves (e.g. `R20-spool`, the retention task's alerts)
are closed by hand after the review, with the cause as a note ([FIRST-STEPS.md](FIRST-STEPS.md)
section 7, [COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md) section 2.4).

## 9. Server change

New hardware, a reinstalled Windows or a new virtual machine is a server change. ARCILOGGER has no
single command for it; the change is made from existing parts: the installation on the new server
([INSTALL.md](INSTALL.md)), the offline copy ([BACKUP.md](BACKUP.md) section 3), the restore of
the database into a new database and the installation order after a disaster
([BACKUP.md](BACKUP.md) section 5), and the licence reissued for the new server
([LICENSING.md](LICENSING.md) section 9). **This procedure as a whole is not rehearsed in the
field**; the installation order after a disaster is marked "to verify on site" as well
([BACKUP.md](BACKUP.md) section 8). Make the first change on a trial server first and write down
the result and the times; do not switch off or wipe the old server until the new one is accepted.

### 9.1 Beforehand

1. **Licence.** The licence is bound to the server ID: a new server, a reinstalled Windows or a new
   mainboard gives a new server ID. On the new server the state becomes `wrong_server`, the paid
   modules switch off, the 5651 functions keep running; there is no grace period
   ([LICENSING.md](LICENSING.md) sections 9 and 5). Plan the change with the licensor; send the new
   server's request code right after the installation (section 9.3).
2. **Is the offline copy current?** `arcilogger.toml`, `secret.key`, the Caddy CA folder
   (`caddy\`) and optionally `secrets.json` ([BACKUP.md](BACKUP.md) section 3); with Kamu SM also
   the `kamusm-roots` folder ([BACKUP.md](BACKUP.md) section 1, table). Without `secret.key` every
   user must set up two-step verification again and the credentials must be entered again
   ([FIRST-STEPS.md](FIRST-STEPS.md) section 10).
3. **Is the replica current?** The installation order after a disaster brings the vault back from
   the replica; Uyum Durumu card 9 must show the last days copied and verified
   ([COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md) section 2.9). The replica copies only the sealed
   day folders (`vault\YYYY\MM\DD`); the renewal records (`vault\renewals`) and the deletion
   records (`vault\deletions`) are not on it. While the old server runs, take them from there
   (section 9.2).
4. **Time stamps.** With Kamu SM the new server needs Java 8 and the Zamane client
   ([INSTALL.md](INSTALL.md) sections 3 and 5). Credentials not carried over in `secrets.json` are
   entered again on the new server ([BACKUP.md](BACKUP.md) section 3).
5. **Address.** If the new server takes the old one's IP address, nothing changes on the devices.
   If not, the devices' syslog target must be changed to the new address
   ([DEVICE-SETUP.md](DEVICE-SETUP.md) sections 2.1 and 3). The installer asks for the admin PC's
   address on the new server as well ([INSTALL.md](INSTALL.md) section 7.1).
6. **Cut-over.** Once the last day is sealed and copied to the replica on the old server (Seal
   from 00:10, Replica hourly), take a last database dump (`& $db backup run`), copy it off the
   server and record its SHA-256 ([BACKUP.md](BACKUP.md) section 4). Logs that reach the old server
   after this moment stay only there: these guides describe no way to merge the raw records of one
   day from two servers. Switch the devices to the new server as soon as you can.

### 9.2 On the new server

The order is the installation order after a disaster of [BACKUP.md](BACKUP.md) section 5; the
notes here add to it.

1. Prepare Windows, the data disk, the network and the clock; install the prerequisites
   ([INSTALL.md](INSTALL.md) sections 0–3).
2. Copy `arcilogger.toml`, `secret.key` (and `secrets.json` if you have it) and the `caddy\`
   folder from the offline medium into `C:\ProgramData\ARCILOGGER\`; with Kamu SM the
   `kamusm-roots` folder too. Before you run the installer, check two values in the copied
   `arcilogger.toml`:
   - `data_dir`: must be the data folder on the new server. With a configuration present the
     installer takes the data folder from `data_dir`, refuses a `-DataRoot` that differs from it
     and writes the folder it chose into the record `C:\ProgramData\ARCILOGGER\data-root.txt`; the
     services and tasks refuse a `data_dir` that differs from that record
     ([INSTALL.md](INSTALL.md) section 7.2; [SETTINGS.md](SETTINGS.md) section 5). Do not copy
     `data-root.txt` from the old server.
   - `[collector] bind`: must be the new server's address (the collector listens on it).
3. Bring the vault back into `D:\ARCILOGGER\vault`: the whole `vault` folder of the old server
   while it runs (with the renewal and deletion records), otherwise the day folders of the
   replica. While the old server runs, copy the sealing states (`D:\ARCILOGGER\state\seal`) and the
   stored revocation lists (`D:\ARCILOGGER\state\crl`) to the same places too. To count a day as
   sealed, sealing looks at its state file in `state\seal` besides the manifest in the vault.
   Without these files it takes up every vault day again on its next run: it finishes a day whose
   stamp verifies without a new stamp, but deletes a stamp that does not verify and tries to seal
   the day again. The Seal task runs a few minutes after the installation; so `state\seal` and
   the root certificates (with Kamu SM `kamusm-roots`; if test-stamped days exist from the pilot,
   their root too, [FIRST-STEPS.md](FIRST-STEPS.md) section 3) must be in place **before** the
   installation. Sealed files are made read-only when they are sealed
   ([ADR-0003](adr/0003-integrity-on-windows.md)); the rights of the copies on the new server are
   not rehearsed (section 9.4).
4. Run the installer ([INSTALL.md](INSTALL.md) section 7). It keeps an existing key and
   configuration ([BACKUP.md](BACKUP.md) section 5).
5. Restore the old server's last database dump into a new database and switch ARCILOGGER to it
   ([BACKUP.md](BACKUP.md) section 5, steps 1–3). Users, roles, 5651 lookups, persons and the audit
   log exist only in the database and its dumps ([BACKUP.md](BACKUP.md) section 1).

### 9.3 After the cut-over

1. **Licence:** get the new server's request code (Settings → Licence → **Etkinleştirme**, or
   `& $db license request-code --config $cfg`), send it to the licensor and install the `.lic`
   file you receive ([LICENSING.md](LICENSING.md) section 4). The old server's licence is revoked
   in a later release ([LICENSING.md](LICENSING.md) section 9).
2. **Chain:** `& $core verify --all --deep` (the monthly verification's command) must verify the
   whole chain with the raw data; look at `pending_days` and `last_sealed_day` in the output of
   `& $core status` ([FIRST-STEPS.md](FIRST-STEPS.md) section 9).
3. **Uyum Durumu:** all ten cards; card 3 (chain), card 9 (replica) and card 10 (backups) in
   particular ([COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md) section 2).
4. **Devices:** every source must show "Etkin" on the Kaynaklar page; a device's first test is in
   [DEVICE-SETUP.md](DEVICE-SETUP.md) section 4.
5. **Admin PCs:** if the root certificate fingerprint printed at the end of the installation is
   the old one, nothing changes on the admin PCs; otherwise install the root certificate again
   ([INSTALL.md](INSTALL.md) section 8).
6. **Trial lookup:** a 5651 lookup for an old day ([FIRST-STEPS.md](FIRST-STEPS.md) section 8);
   days older than the database window are reloaded from the archive.
7. **Offline copy:** if the new server's `arcilogger.toml` changed, take a new copy and confirm it
   on card 10 ([BACKUP.md](BACKUP.md) section 3).
8. **The old server:** leave it untouched until the new one is accepted. Removing it with its
   records ([INSTALL.md](INSTALL.md) section 14.1) is the owner's decision; review it with your
   lawyer with regard to the retention obligation.

### 9.4 Not rehearsed in the field

- The order of this section as a whole; the installation order after a disaster
  ([BACKUP.md](BACKUP.md) section 8).
- Copying the vault and the `state\seal` folder from the old server, and the rights of the copied
  files; the first Seal run on a vault brought back without its sealing states.
- The first run of the Replica task on the new server (its copy states are in `state\replica`).
- Whether the installer keeps the copied Caddy CA folder (the root certificate fingerprint check of
  section 9.3).
- What becomes of the logs that reach the old server after the cut-over (section 9.1, step 6).

## 10. From a Windows 11 PC to Windows Server

ARCILOGGER also runs on a Windows 11 Pro PC dedicated to it; the same bundle and the same installer
install on Windows Server ([INSTALL.md](INSTALL.md) sections 0 and 17). Moving from a Windows 11 PC
to Windows Server is the server change of section 9: a new server ID, hence `wrong_server` and a
new licence file. **This move is not rehearsed in the field**; everything in section 9.4 applies
here too. The differences:

1. **Data folder.** On a Windows 11 PC without a `D:` drive the data folder is `C:\ARCILOGGER`
   ([INSTALL.md](INSTALL.md) section 17, "Single disk"); on Windows Server a separate data disk
   `D:` is recommended ([INSTALL.md](INSTALL.md) sections 0 and 1). Change `data_dir` in the copied
   `arcilogger.toml` to the new folder (for example `data_dir = "D:/ARCILOGGER"`) and copy the vault
   and the `state\seal` folder under it, into the same subfolders (section 9.2, steps 2 and 3). Do
   not copy `data-root.txt`.
2. **Antivirus.** On Windows Server Defender's real-time scanning is on; set the exclusions the
   installation guide describes on the new server too ([INSTALL.md](INSTALL.md) section 2,
   step 4).
3. **The old PC.** On desktop Windows the installer changes the sleep and hibernation settings and
   keeps the previous values; the removal restores them ([INSTALL.md](INSTALL.md) sections 17 and
   14). Before the PC goes to other work, see step 8 of section 9.3.
4. **BitLocker.** With device encryption on Windows 11, the disk does not open without the
   recovery key after a mainboard, TPM or BIOS change ([INSTALL.md](INSTALL.md) section 17): if you
   will take anything from the old PC's disk, keep the recovery key at hand until the move is done.

## 11. To verify on site

- Server change and the move from Windows 11 to Windows Server: sections 9.4 and 10.
- Backup and restore: [BACKUP.md](BACKUP.md) section 8.
- Uyum Durumu and the Sistem page: [COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md) section 6.
- Installation: [INSTALL.md](INSTALL.md) section 16.
- Time-stamp providers: [TIME-STAMPING.md](TIME-STAMPING.md) section 8.
