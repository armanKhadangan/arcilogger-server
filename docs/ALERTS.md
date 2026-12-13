# Alerts and alert e-mail

> Türkçe: [UYARILAR.md](UYARILAR.md). Decision: [adr/0010-alerts-and-email.md](adr/0010-alerts-and-email.md).
>
> ARCILOGGER is *designed to support* Law 5651 obligations ("5651 yükümlülüklerini desteklemek
> için tasarlanmıştır"); it makes no claim of legal compliance.

This document lists every alert code with its meaning, threshold and what to do, explains how to
set up the alert e-mail, what an e-mail contains and **never** contains, and the states and
notes of the **Güvenlik** (Security) page (section 8). The security rules (R01–R19) are built in
and tuned in the rule editor (new rules cannot be written); the rules, the rule editor and the
webhooks are in section 9.

## 1. How it works

- The database-free evidence tasks (sealing, verification, replica, retention, clock, credit) and
  the collector write their alerts to `D:\ARCILOGGER\state\alerts.jsonl`. Every minute the worker
  copies new lines into the `alerts` table **once** (`alerts.import`): the end of the last
  complete line is stored in the same database transaction; a torn last line waits for its line
  break. After a power cut the next alert starts on a new line: the torn fragment is skipped (and
  reported in the job's details), the alert after it is imported.
- The worker also checks by itself: R15 every minute (`alerts.r15`), the R20 system checks every
  5 minutes (`alerts.system`), and the licence check (`license.check`, every 5 minutes) raises the
  licence alerts (`R20-license…`, section 2).
- **One active alert per problem:** every rule has a dedup key (`R15:fortigate`,
  `R20-seal:2026-10-18`, `R20-disk:D:` …). While an alert is `open` or `acknowledged`, the same
  problem opens no second alert; a repeat is counted. Once the problem is gone, the check
  **resolves** the alert itself (`resolved`, `resolved_at`, `details.auto_resolved`). A check
  never re-opens an alert a person closed; a problem that persists or comes back is a new alert
  (section 8).
- The alerts are on the **Güvenlik** (Security) page of the web interface (section 8); they can
  also be listed on the server:

  ```powershell
  & "C:\Program Files\ARCILOGGER\venv\Scripts\arcilogger-worker.exe" alerts list --open
  ```

- High and critical alerts are e-mailed once `[smtp]` is set up (`alerts.notify`, section 4).

## 2. Alert codes

Every alert belongs to **5651 Temel** (5651 Core) and stays on in every licence state; the one
exception is `R20-report` (the Scheduled usage reports module, [LICENSING.md](LICENSING.md)
section 2.1). The licence alerts (`R20-license`, `R20-license-limit`, `R20-license-maintenance`)
are 5651 Temel too: they run in every licence state and only report on the licence. `R20-lease`
(Lease evidence problem) and `R20-nat` (Internet exit definition problem) are one alert per
cause; the e-mail carries the cause's one-line action below, the counts and, where there is
one, the evidence table's name or the VLAN number; the Security page also shows the details
and what to do.

| Code | Meaning | Severity | Threshold (setting) | What to do |
|---|---|---|---|---|
| `R15` | **Log source silent:** no message from an enabled, expected, configured source for longer than its heartbeat (compliance-critical). A source that never sent alerts `alerts.r15_never_seen_minutes` after its row was created. No alert within `alerts.r15_startup_grace_minutes` after the worker started, the source's row was created or its first message. Resolved as soon as the source sends again | High | `[[sources]] heartbeat_minutes` (default 15; in the example configuration's commented-out sources firewall 10, core router 15; without any source, as on a new installation, R15 watches nothing); `alerts.r15_never_seen_minutes` (60), `alerts.r15_startup_grace_minutes` (15) | Is the device on and connected, does its syslog point to ARCILOGGER ([DEVICE-SETUP.md](DEVICE-SETUP.md)); is the collector running (`Get-Service ArciCollector`) |
| `R20-seal` | A sealing attempt failed (`alerts.jsonl`), or a closed day is still not sealed the next morning (one alert per day). Resolved once the day is sealed | High (critical after 48 h) | `alerts.seal_overdue_hour` (09:00) | **Mühürleme** page, `D:\ARCILOGGER\logs\core.log`; Kamu SM connection and credit |
| `R20-seal-config` | The Seal task could not **start** sealing: no Kamu SM credentials, no root in `kamusm-roots`, `[tsa] zamane_jar` not set, the secret store key unreadable, Java or the Zamane client not trusted (`executable`: e.g. a jar copied into `zamane\` by hand after the installation; install it with the installer's `-ZamaneJar` or upload it in Ayarlar → Kamu SM and approve it, [INSTALL.md](INSTALL.md) section 7), or `secrets_dir` / `data_dir` not the installation's folders (`location`: check `arcilogger.toml` on the server). Written **once** per day and cause (the task runs every 5 minutes). Resolved after the next successful seal | High | — | Complete what is missing ([FIRST-STEPS.md](FIRST-STEPS.md) section 3, [kamusm.md](kamusm.md)) |
| `R20-seal-skip` | More than `[seal] max_consecutive_empty_days` consecutive days without any log; the days were not stamped one by one | Critical | `[seal] max_consecutive_empty_days` (7) | Collector, server clock |
| `R20-clock` | Clock offset beyond the limit or time server unreachable (`clock-check`): resolved by the next clock sample within the limit. A clock step or stray spool file seen by sealing (`R20-clock:<key>`, one alert per file or step) is **not** resolved automatically: it stays open until a person closes it | High / critical | `[clock] alert_offset_ms` (1000) | Windows Time service, NTP server (`Set-ArciTime.ps1`); for sealing's alerts the file named in the alert, which must not be deleted ([INSTALL.md](INSTALL.md) section 1) |
| `R20-verify` | The **newest** verification of a sealed day failed (scheduled, or "Doğrula" on the sealing page). Resolved when the day verifies again | Critical | — | Look into it the same day ([DENETCI-KILAVUZU.md](DENETCI-KILAVUZU.md)) |
| `R20-credit` | Kamu SM credit below the threshold (newest `credit` entry), or unreadable. Resolved by a reading at or above the threshold | High (unreadable: medium) | `[tsa] credit_alert_threshold` (500) | Buy credit ([kamusm.md](kamusm.md)) |
| `R20-replica` | A copy failed, or (`R20-replica:stale`) the replica is enabled and a sealed day has had no replica for longer than `alerts.replica_stale_hours`, counted from its seal — or from the worker's start when that is later, so switching the replica on with older sealed days leaves time for the first copies. A failed copy is resolved once a later copy succeeded and every day sealed by then has its replica; the stale alert once no day waits longer than the threshold. **Replica differs** (critical) is never resolved automatically | High / critical | `alerts.replica_stale_hours` (48) | Replica target (`[replica] target`): `& $core replica --test` |
| `R20-retention` | A deletion run was refused or left incomplete; a completed one at info level | Info … critical | `[retention]` | Deletion record, `core.log` |
| `R20-spool` | Raw logs cannot be written to disk; after recovery a second alert gives the number of lost messages | Critical | — | Data disk (free space, hardware) **at once** |
| `R20-spool-torn` | An unterminated last line was closed (no byte changed) | Medium | — | Find the cause of the power cut / crash |
| `R20-disk` | Data drive or system drive fuller than the threshold (one alert per drive); critical from 95 %. Resolved 2 points below the threshold | High / critical | `alerts.disk_used_percent` (80) | Free space or enlarge the disk; **never** delete raw logs or the vault |
| `R20-parse` | More than the threshold of a source's messages of the last hour could not be parsed (per source) | Medium | `alerts.parse_failure_percent` (1), `alerts.parse_min_messages` (1000) | The device firmware or log format may have changed ([PARSERS.md](PARSERS.md)) |
| `R20-source-clock` | **Device clock off** (per source, #222): for an enabled configured source, the median of device time minus receive time over its newest messages received in the last hour (200; for a quieter source those of the last 10 minutes, at least 10) is beyond the limit. It looks at every source, not only those sending rows lookups read. The details and the e-mail give the source's name and how many minutes it is behind or ahead, never a log line. The Sources page shows each source's clock offset. Resolves once the source's latest records are back within the limit; a source that falls silent keeps its alert (R15 reports it too) | High | `alerts.source_clock_limit_seconds` (120; verify on site) | Switch on NTP synchronisation on the device (DEVICE-SETUP.md, NTP) |
| `R20-job` | The last N runs of a worker job failed (per job). Resolved by the next successful run. Skipped runs of a module that is off in the licence (`skipped`) do not count; when the licence component cannot be loaded the job `license.check` fails and, after N failures, raises this alert ([LICENSING.md](LICENSING.md)) | High | `alerts.job_failures` (3) | `D:\ARCILOGGER\logs\worker.log`, `state\worker-status.json` |
| `R20-backup` | The last database backup failed, or the last successful one is older than `alerts.backup_stale_hours` (`state\backup\last.json`), or a dump was made but its state file could not be written; resolved by a backup that succeeds after the alert. `R20-backup:missing`: still no backup `alerts.backup_missing_hours` after the installation (medium). `R20-backup:prune`: old dumps could not be deleted (medium); resolved an hour after a later successful backup that did not report it again. `R20-backup:clock`: a new dump named earlier than one already in the folder (a clock set back; the dump is kept, medium); resolved by a later successful backup. With `[backup] enabled = false` (the worker reloads the configuration within seconds) no backup alert opens and the open ones are resolved | High / medium | `alerts.backup_stale_hours` (36), `alerts.backup_missing_hours` (48) | Backup task and backup folder ([FIRST-STEPS.md](FIRST-STEPS.md) section 10) |
| `R20-filter` | **No content filter records:** while an enabled, configured (not unknown) FortiGate source exists, no web or DNS filter record (`fg_web`, `fg_dns`) arrived in the last `alerts.filter_quiet_hours` hours, and every site day that period touches is an expected day (its weekday in `alerts.filter_days`; with `alerts.filter_skip_holidays` on, the days of `usage.holidays` are not expected); either kind is enough. The same condition as card 7 of Uyum Durumu ([COMPLIANCE-STATUS.md](COMPLIANCE-STATUS.md)). One alert (`R20-filter:none`); the e-mail gives only the number of hours, no address and no source name. Resolved by itself when a new content filter record arrives **or** when the period reaches a day that is not expected (a holiday or a day outside `alerts.filter_days`); if records still do not arrive, a new alert opens on the next expected day | High | `alerts.filter_days` (every day), `alerts.filter_skip_holidays` (on), `alerts.filter_quiet_hours` (24) | 1. Open card 7 on the Uyum Durumu page: see the last record and the expected days. 2. Check on the firewall that the policies using web and DNS filtering log, and that the records are sent to ARCILOGGER ([DEVICE-SETUP.md](DEVICE-SETUP.md); verify on site). 3. If the organisation does not work on these days, correct the expected days and the holiday setting in Settings → Application settings → Alerts and e-mail. 4. The alert closes by itself when a new content filter record arrives. |
| `R20-email` | An alert e-mail could not be sent (after 6 attempts, or a permanent 5xx refusal). **One** local alert, never e-mailed itself; resolved once an e-mail reached each recipient it names, or the failing addresses were taken out of `alerts.email_recipients` | High | — | `[smtp]`, `smtp.password`, firewall; `alerts test-email` |
| `R20-report` | A scheduled usage report could not be made, or not sent to a recipient (after 6 attempts, or a permanent 5xx refusal; [USAGE-REPORTS.md](USAGE-REPORTS.md)). One local alert; resolved once a later report reaches the recipients it names (or they are removed from every schedule) and a later report is made. It belongs to the **Scheduled usage reports** module: not raised while the module is off in the licence; when the module goes off an open alert is resolved by itself with the note "Zamanlanmış raporlar lisansta kapalı / Scheduled reports are off in the licence" | Medium | — | The run's error on the Reports page; `[smtp]`, `alerts test-email` |
| `R20-license` | **Paid modules ending or off** (the licence check, every 5 minutes, on the licence's trusted time: [LICENSING.md](LICENSING.md) section 10): `R20-license:trial-ending` the trial ends within 3 days; `R20-license:expiring` a time-limited licence ends within 14 days; `R20-license:off` the paid modules are off because of the licence state (`trial_expired`, `invalid`, `wrong_server`, `expired`, `version_not_covered`) — only while a module the trial or the licence gave is off (a licence of 5651 Temel only raises nothing). The alert names the modules; the 5651 functions keep working in every state. Resolved by itself once the licence is valid (`licensed`) or the situation changed (`license_changed`: e.g. the trial's warning when the trial is over, which opens `R20-license:off`) | High: with the default `alerts.email_min_severity` it is e-mailed, before and when the paid modules (the scheduled usage reports among them) stop, once per alert | 3 days (trial), 14 days (`valid_until`) | Settings → Licence: send the request code, upload the new `.lic` ([LICENSING.md](LICENSING.md) section 4); after a server change, a new licence (section 9) |
| `R20-license-limit` | Users (`R20-license-limit:users`: no new user can be added) or log sources (`R20-license-limit:log_sources`: logs are still collected and sealed) above the licence's limit, from the crossing's licence event (`license.limit_exceeded`) on. Resolved once the use is within the limit (`limit_ok`) | Medium | the licence's `limits` | Deactivate unused users or ask for a licence with a higher limit; a source stops counting 30 days after its last log ([LICENSING.md](LICENSING.md) section 6) |
| `R20-license-maintenance` | A valid licence whose maintenance ends within 30 days, or has ended (information: upgrades and support only; the licence and the installed version stay valid). Resolved by renewed maintenance (`maintenance_renewed`) or once the licence is no longer valid (`license_changed`) | Info | 30 days | Renew maintenance ([LICENSING.md](LICENSING.md) section 7) |
| `R20-admin` | **Browser administration problem** ([SETTINGS.md](SETTINGS.md)). By the code in its details: a request whose signature or installation does not match was refused (`signature_invalid`, `installation_mismatch`: possible tampering); the administration service ArciAdmin has not answered for more than 2 minutes, or never answered (the worker's check, from 5 minutes after the worker's start; not while the browser administration is switched off); `ApplySystem` could not get or refused its plan (`system_plan_failed`, `system_plan_invalid`) or could not bring the firewall, the time or the Zamane client in step (`system_sync_failed`); it found a log source outside the policy networks (`source_outside_policy`) or a staged Zamane client that does not match the SHA-256 of its name (`payload_mismatch`) (high); a change was rolled back (medium); rolling back failed too and manual action is needed (`rollback_failed`, critical); a change was applied, but ArciAdmin lost its write right on the configuration files and the next change fails until it is repaired (`acl_drift`, critical; most often after a console `secret set`). The alert's text is the code's own Turkish and English explanation. The 5651 functions (collection, sealing) go on. The "not answering" alert resolves by itself once the service answers again; the others stay open until someone closes them | Medium … critical | — | Settings → **Change history** and the request number; `Get-Service ArciAdmin`, Event Viewer → Windows Logs → Application, source `ARCILOGGER-Admin` ([SETTINGS.md](SETTINGS.md) section 8); for a refused request look in the audit log at who prepared it and at who can reach the server; manual action (`rollback_failed`): the steps the request shows, `versions restore <n>` with the installation's Python; for `acl_drift` the change stays: run `& "C:\Program Files\ARCILOGGER\scripts\Set-ArciVaultAcl.ps1"` or the installer again as a repair, never `versions restore`; a source outside the policy networks: the installer with `-SourceNetwork` ([SETTINGS.md](SETTINGS.md) section 6) |
| `R20-config-change` | **Significant configuration change** (a change applied or held from the browser, a Zamane client promoted by `ApplySystem`): retention switched on or its days lowered, the replica switched off or retargeted, a log source switched off or removed, production → test server, the Kamu SM credentials changed, a root or a legal fingerprint added, a Zamane client uploaded or promoted (high); SMTP or the backup switched off (medium). The text names only the section and the fields that changed (at most 10): "Configuration changed: E-mail (SMTP) (smtp.host)."; no value, no user name (section 5). It does not resolve by itself | High / medium | `admin\policy.json` `hold_hours`, `jar_hold_hours` (holds) | Look at the request under Settings → **Change history** and at who made it in the audit log (`admin.request`, `admin.system`). If no known administrator made it, act at once: stop a held change (retention, replica) with **Cancel** before its hold ends, or go back with **Revert**; change the password of the user concerned. If a known administrator made it, add a note and close it |
| `R20-lease:none:<table>` | **Lease evidence stopped** (one alert per evidence table: `fg_dhcp`, `mt_arp`, `mt_dhcp`): the FortiGate logged traffic from the internal network (10/8, 172.16/12, 192.168/16) in the last hour, but no usable row of this table arrived in its window, while rows did arrive in the 30 days before (a feed that stopped). The window is 24 hours; for `fg_dhcp`, while FortiGate leases are open, half the longest lease plus 24 hours. The `mt_dhcp` alert opens only while no ARP-LOG row arrives either. Resolves as soon as a usable row of the table arrives | High (`fg_dhcp`, `mt_arp`: their records come regularly); medium (`mt_dhcp`: RouterOS logs no renewals, a quiet period looks the same) | 24 hours; 30 days of history | Lease evidence stopped: check that this source sends its event records to syslog. Sources → the Lease evidence box; [DEVICE-SETUP.md](DEVICE-SETUP.md) section 2 |
| `R20-lease:absent` | **No lease evidence:** there is traffic from the internal network, but no usable row of any evidence table in the last 24 hours nor in the 30 days before (set-ups that send no lease evidence, where the chain ends at the internal IP). Resolves as soon as a usable row arrives | Info | — | No lease evidence: 5651 lookups end at the internal IP (installation guide section 0.1). [INSTALL.md](INSTALL.md) section 0.1 |
| `R20-lease:fortigate-refused` | **FortiGate DHCP records are not used:** while `dhcp.fortigate_logids` is not empty, some FortiGate DHCP records of the last 24 hours were not taken as lease evidence: an untrusted sender (`untrusted`), an unmapped logid (`unmapped`), an unexpected `dhcp_msg` (`unexpected_msg`), a record without the device time (`receive_time`), an invalid MAC (`bad_mac`). Excluded interfaces and IPv6 records are configuration and do not count as refused (`excluded`). The details give the count per reason, at most five values (logids, `dhcp_msg` values, source names) and `first_day` (the oldest day within the last 100 days with a record not taken); the values show on the Security page only. Resolves as soon as no record of the last 24 hours is left out with the current settings | Medium; high when fewer than 10 % of at least 10 records are usable | `dhcp.fortigate_logids`, `dhcp.fortigate_dhcp_msgs`, `dhcp.fortigate_interfaces_excluded` | FortiGate DHCP records are not used: fix what the alert names and rebuild the leases. Rebuild the leases from `first_day` to today: Settings → Application settings → 5651 lookup and lease timeline → Rebuild the leases (at most 31 days per request) |
| `R20-lease:fortigate-unconverted` | **A FortiGate DHCP event could not be turned into lease evidence:** records of the last 24 hours with a DHCP logid but without the `ip`, `mac` or `dhcp_msg` field, or `fortigate.dhcp` parse failures of the last two days. 5651 lookups for these addresses may stop at the internal IP. Resolves after 24 hours without the problem | High | `dhcp.fortigate_logids` | FortiGate DHCP records could not become lease evidence: verify the record format on site. Open the raw line in Live tail or Search ([DEVICE-SETUP.md](DEVICE-SETUP.md) section 2.4) |
| `R20-lease:fortigate-renewals-missing` | **FortiGate DHCP renewals do not appear:** the addresses of FortiGate leases that ended by timeout in the last 24 hours kept opening new sessions in the second half of the lease and after its end (at least 3 leases and at least 5 % of the FortiGate leases), the lease runs of the last 7 days saw no renewal ACK, and the record format is not verified or renewals were seen before. Resolves after 24 hours without the problem | High | `dhcp.fortigate_format_verified` | FortiGate DHCP renewals do not appear: check refused records first, then do the renewal check. [DEVICE-SETUP.md](DEVICE-SETUP.md) section 2.4 (the renewal check) |
| `R20-lease:fortigate-renewals-not-logged` | **FortiGate DHCP renewals are not logged at this installation:** the same, no renewal ACK in the last 30 days and `dhcp.fortigate_format_verified` on (the set-up accepted on site). Resolves after 24 hours without the problem or when a renewal is seen | Info | `dhcp.fortigate_format_verified` | FortiGate DHCP renewals are not logged at this installation: chains end when the lease ends (installation guide section 16). [INSTALL.md](INSTALL.md) section 16 |
| `R20-lease:fortigate-decline:<net>` | **A static device may sit in the DHCP pool:** in the last 24 hours at least two FortiGate leases of one address ended within 300 seconds of their start when the same MAC took another address of the same network (the client declined the address). The key and the title name the network (`<net>`: its VLAN number, else its subnet with `_` for `/`) and the count; the e-mail carries the VLAN number only, never the address; at most five addresses show on the Security page only. Resolves after 24 hours without the problem | High | — | A static device may sit in the DHCP pool: move it out of the pool or reserve its address. The address is in the alert's details (Security page) |
| `R20-lease:dhcp-sources-overlap:<net>` | **Two DHCP sources on one network:** within 24 hours the usable DHCP records of one configured network came from two sources (MikroTik DHCP and FortiGate DHCP, or two FortiGate VDOMs); two DHCP authorities are not supported. Resolves after 24 hours without the problem | High | — | Two DHCP sources on one network: switch off the extra DHCP server or separate the networks. [DEVICE-SETUP.md](DEVICE-SETUP.md) section 2 |
| `R20-lease:fortigate-lease-unlimited` | **The FortiGate gives unlimited leases:** usable FortiGate DHCP records of the last 24 hours with `lease=0`; these leases end after the configured time. Resolves after 24 hours without the problem | High | `lease.default_seconds`, `lease.server_seconds` | The FortiGate gives unlimited leases: set a finite lease-time on its DHCP server. [DEVICE-SETUP.md](DEVICE-SETUP.md) section 2.4 |
| `R20-lease:source-clock` | **Replaced by `R20-source-clock` (#222):** no longer opened; an open one is resolved at the next check with the reason `superseded`, and `R20-source-clock:<source>` opens for a source whose clock is still off. Former definition: **A log source's clock is off:** for an enabled source with traffic or lease records in today's or yesterday's files, the median of device time minus receive time over its newest messages received in the last hour (200; for a quieter source those of the last 10 minutes, at least 10) is beyond ±120 seconds. A clock set back or ahead by up to a day after logging on time is caught once most of those messages carry it: a busy source at the next check, one line a minute within about two checks (a clock more than a day off is stamped with the receive time: `<parser>.time` parse failures, `R20-lease:fortigate-refused`). A burst of lines a device delivers late, after a link outage, can open it for its minutes. The details give at most five source names and their offsets in seconds. Resolves as soon as no source is beyond the limit | High | 120 seconds | A log source's clock is off: switch on NTP synchronisation on the device. The device's clock settings and NTP server |
| `R20-lease:fortigate-dhcp-mac` | **One MAC address got many FortiGate addresses on one network:** in the last 24 hours one MAC got an ACK for more than 3 addresses within one source, interface and network; the details give the number of such MACs, not the MACs. Resolves after 24 hours without the problem | Medium | — | One MAC address got many FortiGate addresses on one network: check the interface setup. [DEVICE-SETUP.md](DEVICE-SETUP.md) section 2.4 |
| `R20-lease:srcmac-shared:<interface>` | **Shared MAC address on a srcmac interface:** in the last hour of traffic of an interface listed in `lookup.srcmac_interfaces`, one `srcmac` came from more IPv4 addresses than `lookup.srcmac_max_ips` (e.g. a router sits in between). Resolves after 24 hours without the problem | Medium | `lookup.srcmac_interfaces`, `lookup.srcmac_max_ips` (1) | Shared MAC address on a srcmac interface: remove the interface from the srcmac list. [DEVICE-SETUP.md](DEVICE-SETUP.md) section 2.6 |
| `R20-lease:fortigate-lease` | **Unexpected FortiGate lease time:** usable records of the last 24 hours with a `lease` below 300 seconds or above 100 days (other than 0); these leases end after the configured time. Resolves after 24 hours without the problem | Low | `dhcp.fortigate_use_logged_lease` | Unexpected FortiGate lease time: verify the unit of the lease field on site. [DEVICE-SETUP.md](DEVICE-SETUP.md) section 2.4 |
| `R20-lease:fortigate-dhcp-subnet` | **FortiGate DHCP record outside the configured networks:** the address of some usable FortiGate DHCP records of the last 24 hours lies in no configured network (Devices and people → Departments and VLANs); the chains of these addresses are shown with low confidence. The details give at most five interface names and `first_day` (the oldest day within the last 100 days with such a record). Resolves after 24 hours without the problem | Low | `dhcp.fortigate_interfaces_excluded` | FortiGate DHCP record outside the configured VLANs: add the network (even without a VLAN number) and rebuild the leases, or exclude the interface. Rebuild the leases from `first_day` to today: Settings → Application settings → 5651 lookup and lease timeline → Rebuild the leases (at most 31 days per request); [FIRST-STEPS.md](FIRST-STEPS.md) section 5 |
| `R20-lease:fortigate-unverified` | **FortiGate DHCP record format not verified on site:** FortiGate DHCP records exist in the last 7 days and `dhcp.fortigate_format_verified` is off. Resolves when the setting is on | Info | `dhcp.fortigate_format_verified` | FortiGate DHCP record format not verified on site: do the check of DEVICE-SETUP.md section 2.4. Switch the setting on once verified |
| `R20-nat:conversion-failed` | **The old NAT settings could not be converted:** the upgrade could not turn the old NAT settings (`nat.public_ips`, `nat.wan_transip`, `lookup.port_hint`) into internet exits and `nat.egresses` still holds the value the upgrade wrote. Resolves when an administrator writes `nat.egresses` | High | — | The old NAT settings could not be converted: define the internet exits. Settings → Application settings → 5651 lookup and lease timeline → Internet exits (NAT); [INSTALL.md](INSTALL.md) section 13 |
| `R20-nat:invalid` | **The internet exits setting cannot be read:** the stored `nat.egresses` value does not validate; the details give the rule's error code only, never the value. The lease alerts keep working. Resolves when the value can be read | High | — | The internet exits setting cannot be read: 5651 lookups by public IP fail; fix the setting. Settings → Application settings → 5651 lookup and lease timeline → Internet exits (NAT) |
| `R20-nat:legacy-changed` | **Old NAT settings changed during a rollback were not carried over:** an administrator's old NAT row (`nat.public_ips`, `nat.wan_transip`, `lookup.port_hint`) changed after `nat.egresses` (in the previous version after a rollback); the details give the key names. Resolves when an administrator writes `nat.egresses` | Medium | — | Old NAT settings changed during a rollback were not carried over: enter the change in the exits by hand. Settings → Application settings → 5651 lookup and lease timeline → Internet exits (NAT); [INSTALL.md](INSTALL.md) section 13 |
| `R20-nat:unmapped-transip` | **A NAT address no exit defines is in use:** while exits are configured, a `transip` that no exit claims (with a listed `trandisp`) carried at least 50 sessions in the last hour of trusted traffic. The details give the count and at most five addresses (the firewall's own addresses, each marked private/shared or public) on the Security page only. Resolves when an exit claims every such address, or after 24 hours without the problem | Medium | `nat.snat_trandisp` | A NAT address no exit defines is in use: define the line as an exit. Settings → Application settings → 5651 lookup and lease timeline → Internet exits (NAT) → "NAT addresses seen in the logs" → "Add as exit"; for NAT towards a DMZ, another VLAN, a VPN or a branch, the type "Not an internet exit" |
| `R20-db-window` | **Database window job problem** (`db.window`, daily after 01:00; the database keeps the rows of the last `db.retention_days` days and drops older days; the database rows are working copies, their sealed originals stay in the vault). `R20-db-window:none`: a run of the job failed; the failed step dropped nothing (earlier steps stay, each with its audit entry), and the days older than the window that are left stay in the database. A run that did not get the partition lock in time (a search export held it; `details.error` `PartitionLockTimeoutError`) opens the alert only when it is the `alerts.job_failures`-th (default 3) failed run in a row (counted as for `R20-job`: finished runs of the last 7 days; a run a person started ends the count); every other failure opens it at once. The worker retries the job (15 min, 30 min, … at most 4 h); the next successful run resolves the alert. `R20-db-window:reload-<number>`: an archive reload has made no progress since the previous run (one alert per reload, with its number and days): a reload stuck in `loading`, or reloads `queued` while none is loading and the queue does not move. Meanwhile the cutoff waits: nothing from that day on is dropped, so the database keeps older days. Resolved once the reload moves on or ends (or the queue before it moves) | Medium | `db.retention_days` (30, at least 7); `alerts.job_failures` (3, for a partition-lock failure) | Look at `D:\ARCILOGGER\logs\worker.log` and `state\worker-status.json`; for a reload without progress check ArciIngest (`Get-Service ArciIngest`) and `state\ingest-status.json` |
| `new-log-source` | A sender that is not in the configuration (collector) | Medium | — | If it is a known device, add it to `[[sources]]` ([DEVICE-SETUP.md](DEVICE-SETUP.md) section 4) |
| `new_source` | The database alert of the same event (ingest) | Medium | — | As above |
| `wrong-transport` | A message arrived over a transport its source does not allow; it was not recorded | High | `[[sources]] transport` | Device setting or a forged message ([DEVICE-SETUP.md](DEVICE-SETUP.md) 1.1) |
| `ip_conflict` | The same IP held by two MAC addresses at the same time ([CORRELATION.md](CORRELATION.md)) | Medium | `devices.infrastructure_macs` | Look into both devices |

## 3. Database settings

How to change them: [FIRST-STEPS.md](FIRST-STEPS.md) section 6 (`& $db settings set …`; list
values through a pipe). Settings are read when used; no restart is needed.

| Setting | Default | Range | Meaning |
|---|---|---|---|
| `alerts.email_recipients` | `[]` | at most 20 addresses | Who gets alert e-mails (empty: no e-mail) |
| `alerts.email_min_severity` | `"high"` | info … critical | Alerts of this severity and above are e-mailed |
| `alerts.email_max_per_hour` | `20` | 1–1000 | E-mails per recipient per hour; beyond it a summary |
| `alerts.email_digest_seconds` | `300` | 0–3600 | Alerts within this window go into one e-mail |
| `alerts.email_resolved` | `true` | — | Also e-mail when an alert is resolved |
| `alerts.web_base_url` | `""` | `https://…` | The link in the e-mails; empty: `https://<[collector] bind>` (when that is the server's own address), else `https://arcilogger.internal` (the installer's default server name) |
| `alerts.r15_startup_grace_minutes` | `15` | 0–1440 | R15 waits this long after the worker or a source started |
| `alerts.r15_never_seen_minutes` | `60` | 1–10080 | R15 delay for a source that never sent |
| `alerts.disk_used_percent` | `80` | 50–99 | R20-disk threshold |
| `alerts.seal_overdue_hour` | `9` | 1–23 | R20-seal when a closed day is not sealed by this hour of the next day |
| `alerts.replica_stale_hours` | `48` | 1–720 | R20-replica threshold |
| `alerts.parse_failure_percent` | `1` | 1–100 | R20-parse threshold (percent, above) |
| `alerts.parse_min_messages` | `1000` | ≥ 1 | R20-parse: least messages per hour to judge |
| `alerts.source_clock_limit_seconds` | `120` | 30–86400 | R20-source-clock: device clock limit (seconds; the median offset above it). A starting value; verify on site |
| `alerts.job_failures` | `3` | 1–100 | R20-job: failed runs in a row; R20-db-window, for a run that did not get the partition lock: failed runs in a row |
| `alerts.backup_stale_hours` | `36` | 1–720 | R20-backup: oldest acceptable last successful backup |
| `alerts.backup_missing_hours` | `48` | 1–720 | R20-backup:missing: time after the installation until the first backup |
| `alerts.filter_days` | `[1,2,3,4,5,6,7]` | 1–7 | R20-filter and Uyum Durumu card 7: the ISO weekdays on which content filter records are expected (1 = Monday, 7 = Sunday; may be empty) |
| `alerts.filter_skip_holidays` | `true` | — | R20-filter and card 7 — on: no records are expected on the days listed in `usage.holidays`; off: public holidays count as expected days |
| `alerts.filter_quiet_hours` | `24` | 6–168 | R20-filter and card 7: the longest time without a record on expected days (hours) |

## 4. Setting up the e-mail

The **Ayarlar → E-posta** (Settings → E-mail) page of the web interface brings the connection
settings below, the SMTP password, the CA file upload (into `C:\ProgramData\ARCILOGGER\smtp-ca\`)
and the alert e-mail settings together on one page; switching it on or changing the server sends
a trial e-mail first, and there is a **Send test e-mail** button ([SETTINGS.md](SETTINGS.md)). The
console path:

1. **Connection** in `C:\ProgramData\ARCILOGGER\arcilogger.toml` (nothing is sent while
   `[smtp] enabled` is `false`):

   ```toml
   [smtp]
   enabled = true
   host = "<SMTP server>"
   port = 587                    # 587 + starttls (recommended) or 465 + ssl
   security = "starttls"         # "starttls" | "ssl" | "none" (only a relay on this server)
   username = "<user>"           # remove the line when the server needs no authentication
   from_address = "<sender address>"
   timeout_seconds = 30
   # ca_file = 'C:\ProgramData\ARCILOGGER\smtp-ca.pem'   # a company CA; default: system store
   ```

   With `starttls` and `ssl` the server certificate is **always** verified; there is no switch to
   turn that off. The worker loads a changed `[smtp]` by itself within seconds (on a version
   before this one: `Restart-Service ArciWorker`).
2. **Password** only in the encrypted secret store (asked on the console, never on the command
   line):

   ```powershell
   & $core secret set smtp.password
   ```

3. **Recipients** (a list value goes through a pipe):

   ```powershell
   '["<e-mail address>"]' | & $db settings set alerts.email_recipients - --by <your user name>
   ```

4. **Test** (also works with `[smtp] enabled = false`; the password is never printed):

   ```powershell
   & "C:\Program Files\ARCILOGGER\venv\Scripts\arcilogger-worker.exe" alerts test-email --to <e-mail address>
   ```

   It prints "Gönderildi / sent" or the SMTP error (e.g. `recipient refused: 550 …`, `timeout`).
5. **Firewall, strict outbound mode:** with `-StrictOutbound`, `Set-ArciFirewall.ps1` adds the
   outbound rule to the `[smtp]` server itself (when `enabled = true` and `host` is set; the
   section's `port`, default 587) on every run, installations and upgrades included. It resolves
   a host name **when it runs**: run the script again when the provider's addresses change:

   ```powershell
   powershell -ExecutionPolicy Bypass -File "C:\Program Files\ARCILOGGER\scripts\Set-ArciFirewall.ps1"
   ```

   Another mail server can be allowed with `-SmtpServer <server:port>`, which is remembered
   ([INSTALL.md](INSTALL.md) section 12). To forget it, pass it empty with `-Command` (Windows
   PowerShell 5.1 drops an empty argument after `-File`):

   ```powershell
   powershell -ExecutionPolicy Bypass -Command "& 'C:\Program Files\ARCILOGGER\scripts\Set-ArciFirewall.ps1' -SmtpServer ''"
   ```

   Without a rule, e-mail attempts fail and `R20-email` opens.

## 5. What an e-mail contains, and never contains

**No log content leaves the server** (specification 0): an e-mail is made only of fixed Turkish
and English texts and a **few shape-checked facts** from the alert's details:

- rule code and name, severity, time (Europe/Istanbul), source name (the configured name, or a name
  with an IP address in it as below), one short sentence (day, threshold, count, drive letter, job
  name, licence state and module names, a configuration section and the names of its changed
  fields, or one of the IP addresses below), what to do (one line), the ARCILOGGER web address
  (the only link);
- an **IP address** only in these cases: a new sender's IP address (`new-log-source`, `new_source`);
  the sender address of a message refused for its transport (`wrong-transport`: an address of a
  configured source — its address or one inside its network —, though the message may come from a
  sender forging it); the conflicting IP address of an IP conflict (`ip_conflict`); and inside a
  source name: the name of a sender inside a configured network, or of a sender that is not
  configured, holds its IP address (`ap-<address>`, `unknown-<address>`; in the subject line
  too);
- Turkish first, then English; plain text and simple HTML (inline styles, no images or external
  resources).

An e-mail **never** contains a raw log line, a person's name, a device owner's name, an IP-to-person
link, a MAC address, an error text, a file path, the licensee, the server id, a password or any
other secret. An alert's title and details are never copied into an e-mail. The details are in
ARCILOGGER (`alerts list`).

## 6. Delivery

- One e-mail per recipient; one refusing address does not affect the others.
- Alerts within `alerts.email_digest_seconds` go into one e-mail (most severe first, at most 50
  listed, the rest counted).
- Temporary failures (connection, timeout, TLS, authentication, 4xx) are retried after 1, 5, 15,
  60, 180 minutes; after 6 attempts, or on a permanent refusal (5xx), those alerts are not
  e-mailed and **one** `R20-email` alert is opened.
- A crash between sending and recording repeats that e-mail **at most once**.
- Beyond the hourly limit alerts are `suppressed`; the first e-mail the limit allows says how many
  (and of which rules) were not sent.
- Only alerts whose problem was last seen within the last 24 hours are e-mailed — when it began,
  a repeated line in `alerts.jsonl`, or a check that finds it again (recorded at most once an
  hour, `details.seen_at`): the first import of old `alerts.jsonl` lines never mails history,
  and a problem that is still going on is e-mailed even when it began earlier (after a database
  or worker outage, or when the e-mail is set up later).

## 7. To verify on site

- SMTP server, port and security type ([ASSUMPTIONS.md](ASSUMPTIONS.md) A8, E1–E6); `ca_file` if
  the server uses a company CA.
- If the mail provider is outside the company: an e-mail holds source names, days, counts and,
  where needed, one IP address per alert (a new sender, a sender refused for its transport, an IP
  conflict, a source whose name holds its address; section 5) — one e-mail can list several alerts
  (section 6) —, no log content; review it with the lawyer for KVKK.
- That the firewall policies log web and DNS filter events and send them to ARCILOGGER
  (`R20-filter`, Uyum Durumu card 7; [DEVICE-SETUP.md](DEVICE-SETUP.md)).

## 8. The Security page: states, notes, who changes them

Alerts are on the **Güvenlik** (Security) page of the web interface: the list (filters for state,
severity and rule; search in the title, the rule code and the source name), the detail and the
**security summary** (open alerts per severity, the number being investigated, the mean time to
close over the last 30 days). The **Panel** (dashboard) box "Açık güvenlik uyarıları" shows the
five newest active alerts.

| State (code) | Meaning |
|---|---|
| **Yeni** (`open`) | Opened by a check, nobody has taken it yet |
| **İnceleniyor** (`acknowledged`) | Someone is on it; the alert stays active, the same problem opens no second alert, and the check closes it by itself once the problem is gone |
| **Kapandı** (`resolved`) | The problem is fixed — closed by a person or by the check itself ("closed automatically" mark) |
| **Yanlış alarm** (`dismissed`) | Not a real problem |

Allowed changes: Yeni → İnceleniyor, Kapandı or Yanlış alarm; İnceleniyor → any of the other
three; Kapandı ↔ Yanlış alarm; Kapandı or Yanlış alarm → Yeni (**re-open**). A closed alert
cannot go straight to İnceleniyor: re-open it first.

- **Who changes them:** in this release only the **administrator** sees and changes alerts
  (`alerts.read`, `alerts.manage`; [roles.md](roles.md)). The auditor sees the sealing, credit
  and clock boxes of the dashboard, not the alerts.
- **Notes:** a note can be added in any state (1–2000 characters, line breaks allowed), also
  together with a change of state. Notes are never edited or deleted; a correction is a new note.
  A note may hold personal data (KVKK): write only what is needed, factually.
- **Timeline:** every change of state and every note is recorded with who made it and when. The
  checks' automatic closing and re-opening appear as `system` with a reason code (e.g.
  `messages_again`: the source sends again; `condition_cleared`, `below_threshold`,
  `credit_ok`, `job_ok`, `backup_ok`, `verified_again`, `sealed`, `email_sent`,
  `lease_rebuild`, `conflict_found_again`; the licence alerts: `licensed`, `license_changed`,
  `limit_ok`, `maintenance_renewed`).
- **Audit log:** every change of state is written as `alert.state` (previous and new state),
  every note as `alert.note`. The audit log holds **only the length** of a note, never its text;
  notes never go into an e-mail either.
- **Closing while the problem persists:** a dedup key is unique among **active** (Yeni,
  İnceleniyor) alerts only. If you set an alert to Kapandı or Yanlış alarm while its problem is
  still there, the check's next run (R15 every minute, R20 every five minutes) opens a **new
  alert**, and high and critical alerts are e-mailed again. The alert you closed can then not be
  re-opened ("An active alert covers the same problem (#…)"): continue with the new one. So set
  an alert to **İnceleniyor** while you work on the problem; the check closes it by itself once
  the problem is fixed. The licence alerts are the exception (`R20-license`, `R20-license-limit`,
  `R20-license-maintenance`): a licence situation can last for good (a site that runs 5651 Temel
  only), so an alert a person closed is not raised (or e-mailed) again for the same situation,
  only for the next one (another licence state, a new crossing of the limit, other dates); the
  Güvenlik page says so next to the buttons of a licence alert.
- **Alerts that never close by themselves** (`R20-spool`, replica differs, `R20-seal-skip`,
  `R20-spool-torn`, `R20-retention`, `new-log-source`, `new_source`, `wrong-transport`): after
  looking into them, add the cause as a note and set Kapandı or Yanlış alarm. `ip_conflict`
  stays open when the conflict is real; it closes by itself (Yeni or İnceleniyor) only when a
  rebuild of its day no longer finds the conflict after late evidence.
- **Detail:** the alert's details (fields that look like secrets are hidden, e-mail addresses
  shown as `a***@firma.com.tr` — also inside texts such as an SMTP reply, and in the alert's
  title and summary; `R20-email` and `R20-report` name the recipient), what to do (step by step,
  the same advice as section 2) and the e-mail deliveries (masked recipient, status, attempts).
  The full addresses are in the setting `alerts.email_recipients` and among the schedule's
  recipients on the Raporlar page.
- **Assignment:** an alert can be given to an active user who may read alerts (`alerts.read`), or
  to nobody ("Atanan"; changing it takes `alerts.manage`). The select lists the users; without
  the right to see the user list (`users.manage`) you can only choose yourself or "Kimseye
  atanmadı". Assigning to a user who cannot read alerts is refused ("Bu kullanıcıya uyarı
  atanamaz." / "Alerts cannot be assigned to this user."). An assignment is an event in the
  timeline and the audit entry `alert.assign`. The list has an **Atanan** (assignee) column and
  a **Bana atananlar** (assigned to me) filter.
- **Evidence:** a security rule's alert has a **Kanıt** (evidence) tab with the records behind it:
  device time, record type, source and receive time. Of the most records any one window held,
  the first `rules.evidence_max` (default 20) are kept, and the tab says so ("Bir pencerede en çok
  … kayıt; ilk … tanesi kanıt olarak saklanır."). The alert keeps references to the rows, never
  their content. **Ham satırı aç** (open the raw line) opens it in the raw-line view: it needs the
  search or 5651 lookup right (`search.read` or `lookup.run`), and every opening is audited as
  `raw.view`. Evidence from the device inventory has no raw line.
- **Person (R09, R13, R14):** the "Kişi: …" (person) line of a person-level alert is shown only
  to users with the right to see personal data (`usage.person`), and written to the audit log
  (`alert.person_view`) before it is shown; a note under the line says so (section 9, KVKK).
- **The last 30 days:** below the security summary, the alerts opened in the last 30 days per day
  and severity (with a table view), and the 10 rules and 10 keys (an address, a MAC or a user
  name; never a person's name) with the most alerts in the last 7 days. Clicking a rule filters
  the list by it.
- **Mean time to close:** the mean time from opening to the last closing (a change from Yeni or
  İnceleniyor to Kapandı or Yanlış alarm; switching between Kapandı and Yanlış alarm is no
  closing) of the alerts that are closed now and were last closed within the last 30 days
  (closed by a person or by a check). Alerts closed before this release have no timeline and do
  not count.

## 9. Security rules (R01–R19)

> These rules belong to the **Security rules** licence module ([LICENSING.md](LICENSING.md)); the
> log-source and system alerts (`R15`, `R20-*`) stay in 5651 Temel and never switch off with any
> licence state. The security rules are not a 5651 obligation; they help you see suspicious
> events on the network.

The rules run in the worker once a minute, holding back the last two minutes (for late lines), and
only **read** the parsed tables and the device inventory; they never change a raw log line, the
vault or a seal. Windows count by **receive time** (a device with a wrong clock does not hide a
scan; `R20-source-clock` reports the wrong clock, section 2). A rule switched on for the first time
raises no alert for older data; it counts from then on.

- **Thresholds are starting values**, not measured facts: adjust them to your network.
- **Alert and evidence:** every alert keeps the rows that raised it as evidence (table, row and
  raw-line reference); the raw line opens with Ham satırı aç (open the raw line), with its
  permission and an audit entry (the Kanıt tab, section 8). An alert's details, its e-mail and its
  webhook notification never contain a raw log line.
- **Deduplication and cooldown:** while an alert of the same key (e.g. the same source address)
  is active, no new alert opens; the alert's count is the highest count seen in one window (it
  is not added up across runs). After an alert is closed, events within
  the cooldown open no new alert; they are counted on the closed alert.
- **Trial run ("Son 24 saatte dene", try on the last 24 hours):** a rule's new settings can be
  tried on the last 24 hours of data before they are saved. The trial evaluates the rule in the
  same slices as the live run, applies deduplication and the cooldown as if no alert existed, and
  gives the number of alerts that would have opened and the first 20 keys (with their counts and
  first and last times). It runs in a read-only transaction: it writes nothing and opens no
  alert. If it does not finish within `rules.dry_run_timeout_seconds` (30 seconds by default) it
  stops; shorten the window or the lists and try again.
- **"Sahada doğrula" (verify on site):** the rules that read a log format the repository has no
  format sample of (FortiGate admin login, configuration change, performance, botnet, DNS
  response code) are marked "sahada doğrula"; the logids and texts they read are settings.
  Compare them with a real line of the site's device ([DEVICE-SETUP.md](DEVICE-SETUP.md)).
- **KVKK:** R09, R13 and R14 are person-level: the alert keeps the person by number only, and the
  title shows the address. The person's name is shown on the Security page only to users with
  the person permission (`usage.person`), after it has been written to the audit log
  (`alert.person_view`); e-mails and webhooks carry no person names. As these rules can be seen as
  monitoring employees, **legal review is recommended**; review your privacy notice and internal
  rules.

### Rule editor: Settings → Güvenlik kuralları (Security rules)

**Settings → Güvenlik kuralları** (`/settings/rules`) shows each rule on one row: code, name,
severity, state (On / Off / Needs setup) and data status (**Data arriving**, **No data in the
last 24 hours**, **No data ever**: whether rows arrived in the tables the rule reads in the last
24 hours). The notes column carries **Verify on site** (the log format it reads has not been
verified with a sample line), **Needs setup** (the rule does not run until its required
parameter is entered: R08, R14) and **Person level** (R09, R13, R14). Every user who can see
alerts (`alerts.read`) sees the page; only users with the settings permission
(`settings.manage`) change the rules. Without the Security rules module in the licence the rules
show as **Locked** and cannot be changed; the 5651 Temel alerts (R15, R20) keep working.

A row opens the rule's form: whether the rule is on, severity, window (60 seconds to 7 days),
cooldown (at most 7 days), the rule's parameters (one value per line in lists; networks checked
as CIDR; bytes in MiB, times of day as HH:MM), actions (**Send e-mail**, **Send to webhooks**),
the "What to do" text, **Back to defaults**, **Try on the last 24 hours** and **Save**. The
trial's result reads "With these settings {n} alerts would have opened in the last 24 hours",
with the first keys; if the settings change after the trial, the page asks you to try again.
Save writes the `rules.<ID>` setting and adds `rule.update` to the audit log with the settings
before and after (no person data). A rule that is switched on looks only at data that arrives
after that.

**Webhooks:** the alerts of a rule with **Send to webhooks** on also go to the webhooks defined
on the server ([INSTALL.md](INSTALL.md) section 7.3); a notification carries no person name and
no raw log line.

### R01 Internal port scan (high)

- **Catches:** an internal address blocked on **30** different ports or **50** different
  addresses within 1 minute (`fg_traffic`, `action` = `deny`). MikroTik firewall lines can count
  too (the log prefixes given in `mikrotik_prefixes`).
- **Cooldown:** 1 hour. **Data:** FortiGate traffic logs; logging of denied traffic must be on.
- **What to do:** Find the device of the address with a 5651 lookup; check it for malware or an
  unauthorised scanning tool and take it off the network if need be.

### R02 External scan (medium)

- **Catches:** **100** blocked connections of an external address within 5 minutes;
  `policy_names` can limit it to some policies (empty: all).
- **Cooldown:** 1 hour. **Data:** FortiGate traffic logs (denied traffic).
- **What to do:** Look at the target ports of the blocked connections and close any service left
  open. For a scan that goes on, you can block the address on the firewall.

### R03 Brute-force login (high, verify on site)

- **Catches:** **5** failed admin logins within 5 minutes: FortiGate (`logid` `0100032002` or
  `logdesc` "Admin login failed") and MikroTik ("login failure"). Each line counts both for the
  account (`user:<name>`) and for the source address (`ip:<address>`).
- **Cooldown:** 1 hour. **Data:** FortiGate event logs (admin login), the MikroTik `account`
  topic.
- **What to do:** Check the address and the account the attempts came from; change the password
  of a real account and allow the management interface from the management network only.

### R04 Admin login off hours or from an unexpected address (medium, verify on site)

- **Catches:** every successful admin login (FortiGate `0100032001` or "Admin login successful";
  MikroTik "logged in") outside work hours (`usage.work_hours` and `usage.holidays`; a lunch break
  counts as work time; no usage analytics licence needed), or from an address outside
  `trusted_admin_networks` (this part is off while the list is empty). Work hours are judged on
  the login's own time.
- **Data:** FortiGate event logs, the MikroTik `account` topic.
- **What to do:** Have the account's owner confirm the login; if it was not theirs, change the
  account's password and review the device's configuration changes.

### R05 IPS attack (high)

- **Catches:** every IPS attack of high or critical severity; **10** of medium severity within 1
  hour (`fg_ips`). Key: the source address and the attack id.
- **Cooldown:** 1 hour. **Data:** FortiGate IPS logs.
- **What to do:** Make sure the target system is up to date and that the attack was blocked; if
  it was not, review the IPS profile and the target's patches.

### R06 Botnet or threat IP (critical, verify on site)

- **Catches:** the FortiGate's botnet detection (`fg_ips`, `eventtype` `botnet`) and, optionally,
  traffic caught by a threat IP policy (`threat_policy_names`).
- **Cooldown:** 1 hour. **Data:** FortiGate IPS logs (botnet detection on).
- **What to do:** Find the address's device with a 5651 lookup, take it off the network and scan
  it for malware; change the device's passwords.

### R07 Malware (high)

- **Catches:** every antivirus record (`fg_virus`; except the actions in `ignore_actions`). The
  title holds only the virus name and the source address; the file name and address stay in the
  evidence line.
- **Cooldown:** 1 hour. **Data:** FortiGate antivirus logs.
- **What to do:** Make sure the file was blocked and run a full scan on the device. The file's
  name and address are in the evidence line (open the raw line).

### R08 DNS bypass (medium, needs setup)

- **Catches:** **20** connections of an internal address to DNS servers that are not allowed
  (ports 53 and 853) within 1 hour; connections the firewall blocked count too (a blocked
  attempt is still an attempt).
- **Needs setup:** the rule does not run while `allowed_dns_servers` (the organisation's DNS
  servers) is empty.
- **Cooldown:** 1 hour. **Data:** FortiGate traffic logs.
- **What to do:** Check the device's DNS setting and its browser's secure DNS (DoH/DoT) setting;
  consider closing ports 53 and 853 to outside DNS servers on the firewall.

### R09 Repeated blocked categories (low, person-level)

- **Catches:** **20** requests of a person to blocked categories within 1 hour (`fg_web`,
  `fg_dns`, `action` = `blocked`). The person-level rules (R09, R13, R14) sum the rows per
  address and minute; a minute belongs to whoever held the address (by DHCP lease) at its first
  instant, as in the usage reports. An address attributed to nobody is its own key.
- **Cooldown:** 1 hour. **Data:** FortiGate web filter and DNS filter logs.
- **What to do:** See whether the requests came from an application or a person and act under
  your organisation's rules. Person names are shown to authorised roles only.

### R10 Proxy / VPN / Tor (medium)

- **Catches:** the "Proxy Avoidance" category (web or DNS filter), the Tor application or the
  Proxy application category; **1** record within 1 hour is enough. Category and application
  names are FortiGuard's: verify them on site for your FortiOS version.
- **Cooldown:** 1 hour. **Data:** FortiGate web filter, DNS filter and application control logs.
- **What to do:** This use can get around the filter and the logs; find the device, act under
  your organisation's rules and block the application or category.

### R11 New device (low)

- **Catches:** every device the device inventory has just learnt (from a DHCP or ARP record);
  infrastructure devices, random (private) MAC addresses (`ignore_random`) and the VLANs in
  `ignore_vlans` excepted. Devices known before the rule was switched on raise no alert.
- **Data:** DHCP and ARP evidence (MikroTik DHCP, ARP-LOG or FortiGate DHCP).
- **What to do:** Check whether the device is known; if it is, assign it to a person on the
  Devices page, if not, find where it is connected.

### R12 MAC change (medium)

- **Catches:** one IP address changing its MAC address **3** times within 1 hour (ARP-LOG,
  MikroTik DHCP assignment or FortiGate DHCP Ack); infrastructure MAC addresses
  (`devices.infrastructure_macs`) are ignored. The `ip_conflict` alert of 5651 Temel runs as
  well.
- **Cooldown:** 1 hour. **Data:** DHCP and ARP evidence.
- **What to do:** Find the devices that use the address in turn; it may be an address conflict, a
  wrong static address or ARP poisoning.

### R13 Large upload (medium, person-level)

- **Catches:** more than **1 GiB** **sent** by a person (or an address) within 1 hour, or more
  than **5 GiB** in one site day; counted as the usage reports count (the final records' sent
  bytes, the interim records' differences, no double count). The hour is the share of the
  records **received** in the last hour as the site day counts them: each record counts what its
  session sent since the session's previous record (yesterday's records as yesterday counts them).
- **Cooldown:** 1 hour. **Data:** FortiGate traffic logs.
- **What to do:** Check the target of the upload and whether it is a known backup or sync; if
  not, look into a possible data leak.

### R14 Night activity (low, person-level, needs setup)

- **Catches:** at least **10 MiB** of traffic at night (site time 00:00–06:00) from an address in
  the user networks (`user_networks`).
- **Needs setup:** the rule does not run while `user_networks` is empty.
- **Cooldown:** 6 hours. **Data:** FortiGate traffic logs.
- **What to do:** Check for an update or backup that runs at night; if there is none, look into
  the device and the target of the traffic.

### R16 Device configuration change (medium, verify on site)

- **Catches:** every configuration change: FortiGate (`logid` `0100044546`, `0100044547`) and
  MikroTik ("… changed/added/removed by <user>"). Key: the source and the user.
- **Cooldown:** 10 minutes; changes within it are counted on the same alert. **Data:** FortiGate
  event logs (configuration change), the MikroTik `system` topic.
- **What to do:** Make sure the change was planned; if not, compare it with the device's
  configuration backup and change the account's password.

### R17 Firewall health (high, verify on site)

- **Catches:** CPU above 80 % or memory above 85 % in every sample of the FortiGate's
  performance statistics (`logid` `0100040704`, fields `cpu` and `mem`) for 10 minutes, or a
  conserve mode record. This is a **condition** rule: when the condition has not been seen for 10
  minutes, the alert closes by itself (`condition_cleared`).
- **Data:** FortiGate system event logs (performance statistics).
- **What to do:** Look at the device's CPU and memory use, its session count and the features
  turned on; conserve mode drops traffic or lets it through unchecked.

### R18 DHCP pool exhausted (high)

- **Catches:** the MikroTik record "failed to give out IP address … pool … is empty" (a confirmed
  parser family) and a FortiGate record whose `logdesc` contains "ran out of" (verify on site).
  Key: the source and the server or interface.
- **Cooldown:** 1 hour. **Data:** the MikroTik `dhcp` topic, FortiGate DHCP events.
- **What to do:** Enlarge the pool or shorten the lease time; find any unknown devices that fill
  it.

### R19 Suspicious DNS (DGA) (medium, verify on site)

- **Catches:** more than **200** "no such name" (NXDOMAIN) DNS answers to one address within 1
  hour; the response code is read from the FortiGate DNS log's `rcode` field (`NXDOMAIN` or `3`).
- **Cooldown:** 1 hour. **Data:** FortiGate DNS filter logs (answers included).
- **What to do:** Many queries for names that do not exist can be a sign of malware; find the
  device and scan it.

The load generator writes a fictional attack scenario for every rule (`--scenario`,
`tools/loadgen/README.md` in the repository); the demo and the tests use it.
