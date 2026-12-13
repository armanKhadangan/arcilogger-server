# ARCILOGGER — Mimari / Architecture

> Durum: sürüm 0.5.2 (MVP, Wave 0–6, 0.3.0'ın eklentileri, 0.3.1–0.3.3'ün TÜRKTRUST ve kurulum düzeltmeleri, 0.4.0'ın kolay kurulumu, 0.4.1'in düzeltmeleri, 0.5.0'ın güvenlik kuralları, 0.5.1'in düzeltmeleri ve 0.5.2'nin düzeltmeleri) — M1 (toplayıcı, mühürleme, doğrulama, replika, saklama) ve M2/M3'ün
> temel parçaları: FortiGate/MikroTik ayrıştırıcılarıyla ingest, kira zaman çizelgesi, 5651 sorgusu
> ve resmi PDF rapor, kanıt paketi; ayrıca kimlik doğrulama/TOTP/denetim kaydı (M6'dan) ve Windows
> kurulum programı (M7'den). Bu belge hedef mimariyi anlatır; her bölümün hangi aşamada (M1–M7)
> geldiği ve bugün neyin çalıştığı belirtilmiştir (depodaki `README.md`, "Durum"; sunucuda:
> [ILK-ADIMLAR.md](ILK-ADIMLAR.md) bölüm 7, "Bu sürümün sınırları").

## Özet (TR)

- ARCILOGGER **tek bir Windows sunucuda** çalışır (Windows Server 2022/2025 önerilir).
- **Kullanıcılara istemci kurulmaz.** Yönetici, denetçi ve İK kullanıcıları ARCILOGGER'a yalnızca
  **web tarayıcısından** bağlanır (`https://<sunucu adresi>`). Çalışan bilgisayarlarına ajan da
  kurulmaz: bütün kayıtlar ağ cihazlarından (FortiGate, MikroTik) syslog ile gelir.
- Ham loglar önce değiştirilmeden diske yazılır (delil), her gece sıkıştırılır, SHA-256 ile
  özetlenir, önceki güne zincirlenir ve **Kamu SM zaman damgası** ile mühürlenir.
- Mühürleme; veritabanı veya web arayüzü çalışmasa bile Windows Görev Zamanlayıcı ile çalışır.
- 5651 sorgusunda iç IP adresinden MAC adresine, cihaza ve kişiye giden adım DHCP sunucusunun
  kira kayıtlarına dayanır: MikroTik yönlendiricinin ya da FortiGate'in DHCP sunucusunun
  kayıtları (ikisi farklı ağlara hizmet ediyorsa ikisi birlikte); MikroTik'teki isteğe bağlı
  saatlik `ARP-LOG` betiği statik IP'li cihazları ekler. FortiGate oturum kaydının srcmac alanı
  hiçbir zaman kira kanıtı değildir. Genel IP sorguları tanımlı internet çıkışlarına göre
  çözülür (birden çok hat desteklenir; [CORRELATION.md](CORRELATION.md) bölüm 1 ve 3,
  [ADR-0016](adr/0016-fortigate-dhcp-and-internet-exits.md)).
- Sunucu ayarları **tarayıcıdan** değişir ([AYARLAR.md](AYARLAR.md)): API yalnızca imzalı bir istek
  bırakır; yapılandırmayı ayrı bir hizmet (ArciAdmin) yazar, güvenlik duvarını ve saati SYSTEM
  görevi ApplySystem kendi türettiği değerlerle günceller. Bir ayar değişikliği mühürlemeyi
  hiçbir zaman durdurmaz.
- **Uyum Durumu** sayfası kayıt toplama, mühürleme ve yedeklemenin on teknik denetimini (ve
  bunların PDF'ini), **Sistem** sayfası sunucunun kaynaklarını, hizmetlerini, zamanlanmış
  görevlerini ve saatini gösterir. İkisi de yalnızca okur: hiçbir cihaza ve Kamu SM'ye soru sormaz
  ([UYUM-DURUMU.md](UYUM-DURUMU.md)). Kartlar teknik denetimdir, hukuki değerlendirme değil.

## Summary (EN)

ARCILOGGER is a **single Windows server**. People use it **only through a web browser**; nothing is
installed on user PCs and no agent runs on employee computers — all data arrives as syslog from the
network devices. Raw logs are written unchanged first, then sealed nightly (gzip, SHA-256 chain,
Kamu SM qualified time stamp). The evidence path does not depend on the database or the web stack.
The 5651 lookup ties an internal IP to a MAC, a device and a person through the DHCP server's
lease records — MikroTik or FortiGate DHCP (both, when they serve different networks) — plus the
optional MikroTik `ARP-LOG` script for static devices; the srcmac field of FortiGate session
records is never lease evidence, and public addresses are resolved through the configured
internet exits (several lines supported; ADR-0016).
The server's settings change from the browser through a separate administration service and a
SYSTEM task that derives the firewall and time settings itself (ADR-0014); a settings change never
stops collection or sealing.
Two read-only pages report on the server itself: Uyum Durumu (ten technical checks of collection,
sealing and backups, with a PDF; not a legal assessment) and Sistem (resources, services,
scheduled tasks, clock); neither asks a device or Kamu SM (ADR-0017).

## Deployment model

| Item | Choice |
|---|---|
| Server OS | Windows Server 2022 or 2025 Standard (recommended); Windows 11 Pro on a dedicated machine also works |
| Placement | A dedicated server (recommended; not on the device that holds the replica) in the network the devices send syslog to (untagged switch port), on a UPS |
| Address | A static address of the site (`-ServerAddress`); time from the site's local time source (`-NtpServer`, `[clock] ntp_server`), else `time.ume.tubitak.gov.tr` |
| Organisation | Name, time source and admin PC entered at installation, no defaults ([KURULUM.md](KURULUM.md) §7.1); log sources in `arcilogger.toml`; departments and VLANs entered by the administrator on the Cihazlar ve Kişiler page (with FortiGate DHCP, every network it serves); internet exits in Ayarlar → Uygulama ayarları; no VLAN plan shipped |
| Sizing | Recommended at least 4 cores, 16 GB RAM; `C:` ≥ 100 GB system, `D:` ≥ 1 TB NTFS data disk, RAID 1 recommended |
| Users | Any current browser (Edge, Chrome, Firefox) on the admin PC (`-AdminAddress`) |
| Client software | **None** |

## Components

Windows services (automatic start, restart on failure, each under its own virtual service account
`NT SERVICE\<name>` with only the folder rights it needs):

| Service | Program | Purpose | Listens on | Milestone |
|---|---|---|---|---|
| `ArciCollector` | `arcilogger_collector` (Python) | Receives syslog, writes the raw spool **first** | UDP/TCP 514 (and TLS 6514, optional) on the server address (`[collector] bind`) | M1 |
| `ArciIngest` | `arcilogger_ingest` | Tails the spool (or the sealed vault copy), parses, loads PostgreSQL | — | MVP (M2) |
| `ArciApi` | `arcilogger_api` (FastAPI, Uvicorn) | HTTP API for the web interface: auth/TOTP, users, audit log, 5651 lookup + PDF report, evidence packages, seals, devices and persons, alerts (state workflow, notes), the dashboard summary, Arama (search), Canlı Akış (the live tail of the spool) and Kaynaklar (source health), Uyum Durumu (the ten compliance checks and their PDF) and Sistem (server resources and health; [below](#uyum-durumu-and-sistem)) | 127.0.0.1:8000 | MVP; Wave 2; Wave 4; more pages M4–M6 |
| `ArciWorker` | `arcilogger_worker` | Today: lease timeline (from MikroTik or FortiGate DHCP records and MikroTik `ARP-LOG`; [CORRELATION.md](CORRELATION.md) section 1, [ADR-0016](adr/0016-fortigate-dhcp-and-internet-exits.md)), devices and IP conflicts, partitions, evidence purge, audit import, alerts (import of `alerts.jsonl`, R15/R20 checks including the lease-evidence and internet-exit checks `R20-lease` and `R20-nat`, alert e-mail; ADR-0010), usage rollups (`usage.*` jobs, estimated time per person/site/category; ADR-0011, docs/USAGE.md), the licence check (`license.check`, ADR-0013), the daily disk sample of the Sistem page (`system.sample`, Wave 4), the security rules R01–R19 (`rules.run`, once a minute; [ALERTS.md](ALERTS.md) section 9) and the alert webhooks (`alerts.webhooks`; Wave 6). Later: NAT index | — | MVP (M3); M4–M5 |
| `ArciWeb` | Caddy | HTTPS (internal CA, or the organisation's own certificate: `[web]`), serves the web interface, proxies `/api` | server address:443 | MVP (installer) |
| `ArciAdmin` | `arcilogger_core.admin` (Python) | The administration agent of the browser administration ([ADR-0014](adr/0014-browser-administration.md)): checks the API's signed requests in `admin\inbox` again and applies them (the only writer of `arcilogger.toml` and `secrets.json`), keeps the versions, follows the services reloading, writes signed task requests (Seal now, credit query, tests) | — (no listener, no database) | Wave 1 |
| `postgresql-x64-16` | PostgreSQL 16 (operator-installed); TimescaleDB optional, otherwise native daily partitions (monthly ones before Wave 5; [ADR-0005](adr/0005-database-and-mvp-contracts.md)) | Derived, rebuildable data, plus users, lookups and the audit log | 127.0.0.1:5432 | MVP (M2) |

Scheduled tasks (Task Scheduler folder `\ARCILOGGER\`, "run as soon as possible after a missed
start" — the Windows equivalent of systemd's `Persistent=true`), running `arcilogger-core` (the
database backup runs `arcilogger-db`):

| Task | When | Purpose | Milestone |
|---|---|---|---|
| `Seal` | daily 00:10 | Compress, hash, manifest, chain, time stamp (Kamu SM or TÜRKTRUST), verify, lock, replica | M1 |
| `Verify` | daily; weekly (Sun 03:00, 90 days); monthly (1st, 04:00, full chain) | Chain verification | M1 |
| `Retention` | daily 02:00 (disabled by default) | Delete days older than retention, sealed deletion record | M1 |
| `Replica` | after `Seal`, retry daily | Copy the vault day to the replica share (`[replica] target`, e.g. a NAS) and verify hashes | M1 |
| `Credit` | daily 06:00 | Kamu SM credit query (TÜRKTRUST offers none) | M1 |
| `CrlFetch` | daily 00:30 | Download the certificate revocation lists, store the verified ones byte for byte in `state\crl\` ([TIME-STAMPING.md](TIME-STAMPING.md) section 4) | Wave 5 |
| `Renew` | daily 02:30 | Re-stamp the stamps whose TSA certificate comes due, one renewal record in `vault\renewals\` (section 3 of the same guide) | Wave 5 |
| `ClockCheck` | hourly | Clock offset against `[clock] ntp_server` (else only `[clock] fallback_server`) | M1 |
| `Backup` | daily 01:40 | `pg_dump` of the database into `backups\scheduled\`, check, retention (needs PostgreSQL, not part of the evidence path; [ADR-0009](adr/0009-database-backup.md)) | M7 |
| `Requests` | on event 4111, and every 5 minutes | The task requests of the browser administration (credit query, time-stamp test, replica test), signed by ArciAdmin; LOCAL SERVICE like the other evidence tasks | Wave 1 |
| `ApplySystem` | on event 4101, and every 5 minutes | **SYSTEM** (the named exception): brings the firewall's syslog rules (and, in strict outbound mode, its outbound rules), Windows Time and the promotion of known Zamane clients in step with the validated configuration; it takes no input from a request (`Sync-ArciSystem.ps1`) | Wave 1 |

`Seal` also starts on event 4110 (**Şimdi mühürle** on the Sealing page). The events come from the
Application log source `ARCILOGGER-Admin`; an event only wakes a task, the signed request file is
the authority ([SECURITY.md](SECURITY.md) section 14).

**Evidence path independence:** collector → spool → `arcilogger-core` (Task Scheduler) → Kamu SM.
None of these need PostgreSQL, the API, the worker or Caddy, nor the licence, nor the browser
administration: with ArciAdmin stopped or `-DisableBrowserAdministration`, collection and sealing
go on, and a settings change never stops them (the services reload the configuration and keep the
previous one when a new one does not load).

**Browser administration** ([ADR-0014](adr/0014-browser-administration.md),
[SETTINGS.md](SETTINGS.md)): browser → ArciApi (validates, signs, writes `admin\inbox`) →
ArciAdmin (checks again, writes the configuration, keeps a version) → the services reload
(`configwatch`: collector and ingest ≤ 5 s for `[[sources]]`, the API and the worker within a
few seconds) → Event 4101 → ApplySystem (firewall, time, Zamane clients). The programs the tasks
run are checked by `arcilogger_core.execpolicy`.

The Python services run `venv\Scripts\python.exe -I -X utf8 -u -m arcilogger_<package> …` and the
tasks `python.exe -I -m …` (isolated: no `PYTHON*` environment variable can load other code into
them; ADR-0013).

## Licensing (where the licence is checked)

ARCILOGGER is licensed offline ([ADR-0013](adr/0013-offline-licensing.md),
[LICENSING.md](LICENSING.md)): a signed licence file (Ed25519 over the canonical JSON of its
payload, public keys in the code) lists the paid modules — `usage_analytics`, `usage_reports`,
`bulk_import`, `security_rules` — beside `core_5651` (5651 Temel), which is on in every state. No
check ever leaves the server. The decision lives in one place, `arcilogger_core.license`
(`state.evaluate`, the trusted time `trusted_time.trusted_now`, the server id `fingerprint`), read
through `arcilogger_db.licensing.load_status` and, on every shared path, through the guard
`arcilogger_db.license_guard.safe_status` (any failure → 5651 Temel only, no users limit). It is
checked in exactly these places:

| Where | What |
|---|---|
| `ArciApi` | `require_module` on the routers `/usage`, `/reports`, `/imports`, on `GET /activity/devices` and on saving or trying a security rule and testing a webhook (`PUT /rules/{id}`, `POST /rules/{id}/dry-run`, `POST /webhooks/{name}/test`) (403 `module_not_licensed`; status cached 30 s); the users limit on `POST /users` and on re-enabling a user (409 `license_limit`); `GET/POST/DELETE /license` (the licence page) |
| `ArciWorker` | the gate of the paid jobs (`usage.*` rollups, the thread `activity.tick`, `reports.run_due`, `rules.run`, `alerts.webhooks`; skipped, status cached 60 s); the job `license.check` every 5 minutes (state changes and limit crossings audited, the licence alerts `R20-license…`, `state\license-status.json` for the installer) |
| `arcilogger-db license …`, `arcilogger-api create-admin`, `arcilogger-worker usage rebuild` | the licence commands; the users limit of the recovery command; the one gated worker command |
| Installer | the maintenance rule before any change (advisory: the bundle's `release_date` against `maintenance_until`), `-LicenseFile`, the request code at the end; it gates nothing by module |
| Web | the licence page (Ayarlar → Lisans), banners, lock marks and locked pages, from `GET /license` (the API decides) |

**Never touched by licensing:** the collector, ingest, the core evidence modules (sealing, chain,
retention, replica, clock check, credit, time stamps, evidence packages and the standalone
verifier) and every scheduled task never import the licence code, and no licence mark goes into
raw logs, sealed days, evidence packages or the 5651 report. The evidence path stays independent
of the database and of the licence.

## Data flow

```
FortiGate ─┐
MikroTik core ─┤ syslog UDP/TCP 514      ┌──────────────────────────────────────────────┐
switches, APs ─┘ ───────────────────────► │ ArciCollector                                │
                                          │  1. append raw line to                       │
                                          │     D:\ARCILOGGER\spool\<source>\<day>.log   │
                                          │     (receive time + sender IP + original)    │
                                          └──────────────┬───────────────────────────────┘
                                                         │ (file is the durable queue)
                        ┌────────────────────────────────┴───────────────┐
                        ▼                                                ▼
         ArciIngest (tail with saved offset)              Task Scheduler 00:10 → arcilogger-core seal
          parse → PostgreSQL (TimescaleDB optional)        gzip -n, SHA-256, manifest (JCS), chain,
                        │                                  Kamu SM stamp (only the hash leaves),
                        ▼                                  verify, read-only + NTFS ACL,
         ArciWorker: leases, NAT index, usage,             copy to the WORM replica
         detections, reports, e-mail                                     │
                        │                                                ▼
                        ▼                                  D:\ARCILOGGER\vault\YYYY\MM\DD\…
         ArciApi ◄── Caddy (HTTPS 443) ◄── browser on the admin PC
```

**Canlı Akış (live tail)** reads the raw spool, not the database
([ADR-0015](adr/0015-search-live-sources.md), `arcilogger_api.live`): one reader per API process
(the hub) follows today's spool files of the folders the open streams want — at most 1 MiB a file
every 0.5 s, a file far behind skipped with its lines counted — lists `spool\` every 5 s (new
`unknown-<ip>` folders appear at once), parses with ingest's own `prepare_line` within a budget
and keeps the newest lines with their exact raw references (folder, day, line, byte offset; the
raw-line view opens them). It never writes and never keeps a file open between polls, so it is
never in the sealer's way, and it works while ingest lags or is stopped: the database is needed
only for sign-in, the stream's session check every 30 s and an optional line-number anchor
(`ingest_offsets`). A stream is opened with `POST /api/v1/live/streams` (JSON refusals, audited
`live.open`) and read with `GET /api/v1/live/streams/{id}` (server-sent events; the request's
database session is closed before the body streams); each stream has its own rate limit and
queue and ends after `live.max_minutes`. **Caddy** compresses every answer except
`/api/v1/live/*` (compression would hold events back) and has no `flush_interval`, so a closed
browser tab also ends the stream; `arcilogger-api serve` stops within 5 s
(`timeout_graceful_shutdown`) even with streams open.

**Arama and Kaynaklar** read the database: searches are read-only, under a statement deadline
and a time budget, scanning time windows newest first; their statistics, and Kaynaklar's hours,
come from the exact hourly summary table `search_counts` that ingest writes in the transaction
that loads the rows (counted directly where it is not complete yet). Kaynaklar's state of a
source is the rule of R15 and the Panel (newest of what ingest loaded and what the collector
received); its "Son satırlar" tab reads the spool like the live tail and is audited (`raw.tail`).

## Uyum Durumu and Sistem

Two pages of the web interface report on the server itself
([ADR-0017](adr/0017-compliance-and-system-pages.md); what each card and block shows:
[UYUM-DURUMU.md](UYUM-DURUMU.md) / [COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md)). They **only
read** what the services and tasks already write: files under `state\` and `admin\`, the vault,
the database and the active alerts. They never ask a device or Kamu SM, never download or install
anything, have no table or migration of their own, and are 5651 Temel (no licence module gates
them). Neither shows data about log subjects (no client or sender address, no person, no device
host name, no replica target), so opening them is not audited.

| Page | API (`ArciApi`) | Reads | Permission |
|---|---|---|---|
| **Uyum Durumu** (`/compliance`) | `GET /api/v1/compliance` (the ten cards, kept 30 s per API process), `GET /api/v1/compliance/report.pdf` (the Uyum Durumu Raporu), `POST /api/v1/compliance/config-backup` (`arcilogger_api.compliance`) | the vault and the seal, verify, credit, clock and backup state through the Sealing page's `sealinfo` and the Panel's helpers; `search_counts`, `fg_web`, `fg_dns`, `sources`, `job_runs`; the active alerts (a plain `SELECT`, never a lock on the worker's rows); the configuration file's SHA-256 and the newest `compliance.config_backup_confirm` in the audit log | `compliance.read` (administrator, auditor); the backup confirmation `settings.manage` |
| **Sistem** (`/system`) | `GET /api/v1/system`, `GET /api/v1/system/disk` (`arcilogger_api.system`), `GET /api/v1/system/health` (`arcilogger_api.system_health`) | `arcilogger_core.hostinfo`; the drives of the `R20-disk` check; `state\system-history.json`; database and table sizes (kept 5 min); the collector, ingest and worker status files; ArciAdmin's heartbeat and ApplySystem's status (`admin\`); the evidence files of the scheduled tasks; `job_runs`; `state\clock\` | `system.read` (administrator) |

- **One computation, two outputs.** `arcilogger_api.compliance.cards.compute_status` computes the
  ten cards fully worded in Turkish and English; the page shows the server's text and the PDF
  prints the same. The Uyum Durumu Raporu is rendered in ArciApi with reportlab and the shared
  fonts and styles of `arcilogger_worker.pdf`, on request: it is not stored and not time-stamped;
  its SHA-256 goes into the audit entry `compliance.report_export` and the `X-Arci-Sha256` header.
  The configuration backup confirmation is the audit entry `compliance.config_backup_confirm`
  with the configuration's SHA-256, not a table row.
- **Content-filter evidence** (`arcilogger_worker.compliance_filter`) is shared by card 7 and the
  worker's alert check `R20-filter` (severity high; `alerts.filter_days`,
  `alerts.filter_skip_holidays`, `alerts.filter_quiet_hours`). The API may import the worker,
  never the reverse.
- **`hostinfo`.** `arcilogger_core.hostinfo` reads processor time, memory and uptime with the
  Python standard library only: on Windows `kernel32` through `ctypes` (`GetSystemTimes`,
  `GlobalMemoryStatusEx`, `GetTickCount64`), on Linux `/proc/stat`, `/proc/meminfo` and
  `/proc/uptime`; anything else gives no value. The figures are the whole machine's, never a
  process's. Processor use is the difference of two readings: each API process keeps its previous
  reading, so its first request has no percentage yet (the page shows "ölçülüyor"). No `psutil`: no
  new third-party package in the offline bundle.
- **Disk history.** The worker job `system.sample` (daily after 00:30, 5651 Temel) appends one
  sample a day of the data drive and, when it is another device, the system drive (drive label,
  total and used bytes; nothing else) to `state\system-history.json` (`Layout.system_history`,
  `{"schema": 1, "days": [...]}`), replaces an entry of the same day, keeps the newest 120 days and
  writes the file atomically under the existing rights of `state\`. ArciApi reads it for the disk
  forecast of the Sistem page and the Panel's disk card (`arcilogger_api.system.forecast`: linear
  over the newest 30 samples, shown from 7). The file is not evidence: deleting it loses only the
  forecast.
- **Health without asking Windows.** ArciCollector, ArciIngest and ArciWorker are judged by their
  status files (fresh within 2 minutes), ArciApi by answering, ArciAdmin by its heartbeat,
  ApplySystem by its status file, the scheduled tasks by the files they leave (Retention and
  Requests leave none ArciApi can read: "not observable"), the worker jobs by
  `state\worker-status.json` and bounded index probes of `job_runs`. No Service Control Manager or
  Task Scheduler query, no new rights. Sender addresses from the status files are never returned:
  senders that are not a configured source are only counted.
- **First-run wizard** (`/settings/setup`, administrators): a guided checklist in the web app
  that opens the existing Ayarlar pages. Each step's state is derived from `GET /admin/config`,
  `GET /admin/status`, the request history and `GET /sources`; nothing is stored and it has no
  API of its own.

## Directories

| Path | Content |
|---|---|
| `C:\Program Files\ARCILOGGER\` | Program: Python runtime, wheels, web build, Caddy, service wrapper |
| `C:\ProgramData\ARCILOGGER\` | `arcilogger.toml` (example: `deploy/windows/arcilogger.example.toml`), `data-root.txt` (the data root the installer recorded), `secret.key` + `secrets.json`, `kamusm-roots\`, `smtp-ca\`, `zamane\` (`web\` uploaded clients waiting, `approved\` promoted ones), `install\` (installer state) |
| `C:\ProgramData\ARCILOGGER\admin\` | Browser administration: `policy.json` (the installer's limits, administrators only), `keys\`, `inbox\`, `versions\`, `status\`, `journal\`, `system\` (ApplySystem's status, `jars.json`) |
| `D:\ARCILOGGER\spool\<source>\<YYYY-MM-DD>.log` | Today's raw files (append-only) |
| `D:\ARCILOGGER\vault\<YYYY>\<MM>\<DD>\` | Sealed days: `<source>.log.gz`, `audit.jsonl.gz`, `manifest-<date>.json`, `.zd` token |
| `D:\ARCILOGGER\vault\renewals\`, `vault\deletions\` | Re-stamping and sealed deletion records |
| `D:\ARCILOGGER\exports\` | Evidence packages `ARCILOGGER-kanit-*.zip` (kept `evidence.keep_days`, 30 days; the purge touches only these) |
| `D:\ARCILOGGER\exports\reports\` | Stored official 5651 reports (`ARCILOGGER-5651-rapor-<id>.pdf` and `.zd`), rendered once and served unchanged; **not purged** (no retention job yet, [RAPOR.md](RAPOR.md)) |
| `D:\ARCILOGGER\state\` | Status files of the services, alerts, per-day job state; `license-status.json` (the licence state for the installer, never trusted by the product); `system-history.json` (the daily disk samples of `system.sample`, the newest 120 days, for the disk forecast); `requests\` (signed task requests and their results) |
| `D:\ARCILOGGER\logs\`, `backups\` | Service logs (rotated); database dumps: `backups\db\` before upgrades, `backups\scheduled\` nightly ([YEDEKLEME.md](YEDEKLEME.md)) |
| `D:\ARCILOGGER\db\` | PostgreSQL data directory |

## The original Linux design, mapped to Windows

| Original spec (Debian) | Windows design | Decision |
|---|---|---|
| rsyslog + disk-assisted queue + omfwd | Own collector service; the spool file is the queue | [ADR-0002](adr/0002-own-syslog-collector.md) |
| systemd timers (`Persistent=true`) | Task Scheduler (`StartWhenAvailable`) | [ADR-0001](adr/0001-windows-server-browser-only.md) |
| systemd services + sandboxing | Windows services under virtual service accounts, least-privilege ACLs | ADR-0001 |
| `chattr +i` | Read-only attribute + NTFS deny-write/delete ACL + WORM replica (e.g. on a NAS); tampering is detected by the hash chain and time stamps | [ADR-0003](adr/0003-integrity-on-windows.md) |
| chrony | Windows Time service (w32time) to the local time source (`[clock] ntp_server`) + ARCILOGGER's own SNTP offset probe | ADR-0001 |
| nftables | Windows Defender Firewall inbound and outbound allow-lists | ADR-0001 |
| auditd on the vault | Object-access auditing (SACL) on the vault → Windows Security log | ADR-0003 |
| `/proc` `hidepid` for the Zamane password | Zamane runs under its own service account; other users cannot read its command line, administrators can (residual risk, documented) | ADR-0001 |
| Docker Compose in production | None; native services. Docker is used only for development | ADR-0001 |
| `install.sh` | Offline bundle + `Install-Arcilogger.ps1` (+ optional `ARCILOGGER-Setup.exe`, Inno Setup) — shipped in the MVP | [ADR-0007](adr/0007-windows-installer.md) |
| WeasyPrint (needs Pango/GTK) | reportlab (pure Python, BSD; bundled fonts; byte-identical PDFs for the same inputs, [RAPOR.md](RAPOR.md)) | [ADR-0005](adr/0005-database-and-mvp-contracts.md) decision 9 |

## Rules for code that must run on Windows

- Raw and sealed files are opened in **binary mode**; lines end with `\n`; no text-mode newline
  translation, ever. `.gitattributes` keeps fixtures byte-exact on Windows checkouts.
- Paths come from configuration and are handled with `pathlib`; no hard-coded separators.
- Time zones come from `zoneinfo` + the `tzdata` package (Windows has no IANA database);
  the machine's local time zone is never used.
- The collector opens today's spool file with shared read access so ingest can tail it; sealing
  only touches **closed** days, so no file is ever renamed while open.
- Services must survive Windows Update reboots: everything restarts automatically and the
  collector flushes before acknowledging TCP frames.

## Technology

| Layer | Choice |
|---|---|
| Python | 3.12 (bundled runtime on the server), uv workspace: `core`, `db`, `collector`, `ingest`, `api`, `worker` |
| Quality | ruff, mypy `--strict`, pytest + hypothesis; CI on Windows and Linux |
| Database | PostgreSQL 16; TimescaleDB optional (`[database] timescale = auto\|require\|off`), otherwise native daily partitions (monthly ones before Wave 5); SQLAlchemy 2, Alembic, psycopg 3 ([ADR-0005](adr/0005-database-and-mvp-contracts.md)) |
| API | FastAPI, Pydantic v2; PDF reports with reportlab |
| Web | React 18.3, TypeScript (strict), Vite 7, Tailwind CSS 4, Radix UI, TanStack Query/Table/Virtual, Recharts, react-i18next; Vitest, Playwright + axe |
| Web server | Caddy (HTTPS with an internal CA, or the organisation's own certificate) |
| Time stamping | Kamu SM Zamane console client (Java 8) by default; generic RFC 3161 client (development) and a mock TSA (tests and demos, never legal); a native Kamu SM client is planned behind a flag ([kamusm.md](kamusm.md)) |
| Installer | Offline bundle, WinSW services under virtual accounts, Caddy, PowerShell scripts ([ADR-0007](adr/0007-windows-installer.md)) |
| Evidence verifier | `verify.py`, one file, Python standard library only ([ADR-0006](adr/0006-standalone-verifier.md)) |
