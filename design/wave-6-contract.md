# Wave 6 contract: security rules R01–R19, the rule engine, the rule editor and webhooks

- **Status:** final, 2026-11-12. The owner started Wave 6 on 2026-11-12 ("şimdi sen wave 6'ya
  başla direkt"). The seven owner questions of the Wave 6 plan (2026-11-09) are not answered
  yet: every one ships the default written in §0.2 and is listed in "Owner questions" (§7). A
  package implements the default and does not decide the question.
- **Scope:** spec section 11 (rules R01–R19 beside the existing R15 and R20), the roadmap's
  rule engine and webhooks, the Security page additions, and the follow-ups noted for Wave 6
  (#217, #222, #227).
- **Base:** `wave-6` starts from `main` at `b90de60e` (release 0.4.0). Every `path:line` below
  was read there. Fixes released on `main` as 0.4.x are merged into `wave-6` by the manager.
- **Release:** Wave 6 ships as **0.5.0**.
- **Language:** the contract is in English; every user-facing text is Turkish first with English
  beside it. The only wording about the law is "5651 yükümlülüklerini desteklemek için
  tasarlanmıştır" / "designed to support 5651 obligations". The security rules are **not** a
  5651 obligation and no text says they are.
- **Example world only:** Örnek A.Ş., `172.20.x`, `00:00:5E:00:53:xx`, RFC 5737 addresses,
  `*.example` host names. No customer, person, device or site name appears anywhere.

---

## 0. Rules and decisions

### 0.1 Rules that bind every package

1. **Product rules** (`CLAUDE.md`, "Product rules") apply unchanged, and so do Wave 5's rules
   0.1 items 2, 3 and 6 (`design/wave-5-contract.md` §0.1).
2. **Rules only read.** The rule engine and the rules read the parsed tables, `devices`,
   `leases`, `persons` and `settings`. They never write a parsed table, a raw spool file, a
   vault file, a manifest or a token. They write only `alerts`, `alert_evidence`,
   `rule_state` and (through the existing store) `alert_events`.
3. **No SQL from users.** A rule is Python code in the registry (§2.1.2). An administrator
   changes only the values of its parameters (numbers, lists of strings, CIDR networks), which
   are validated by the rule's schema and passed to SQL as **bound parameters**. Nothing a user
   types is placed in an SQL string. Custom rules are a non-goal (Q6).
4. **Evidence is linked, not copied.** An alert names the rows that caused it (§2.1.5) by table,
   row id and raw reference (`raw_day`, `raw_line`, `raw_offset`, `source`). The raw line is
   opened through the existing `GET /api/v1/raw` with its permission and audit. An alert's
   `details`, its e-mail and its webhook never contain a raw log line.
5. **KVKK.**
   - E-mails and webhooks carry no person names and no raw log lines (unchanged rule).
   - A person-level rule (R09, R13, R14) stores the person as `details.person_id`, never a name.
     The API adds the name only for a user with `usage.person` and audits it (§2.6.3).
   - Titles name an IP address or a device MAC, never a person.
6. **No licence state blocks a 5651 function.** R15, R20, `ip_conflict` and `new_source` stay
   in **5651 Temel** and keep working with any licence. R01–R14, R16–R19 and the webhooks are the
   new module `security_rules` (Q1 default, §0.2 D1).
7. **Ingest is never slowed down.** Rules run in the worker, in their own transactions, with a
   statement timeout, on bounded slices (§2.1.3). The ingest throughput gates of earlier waves
   stay as they are; the rule engine adds its own performance guard (§3, T-A6).
8. **"Sahada doğrula".** Every log format the repository does not confirm with a format sample
   (`tests/fixtures/format/`) is a parameter with a default, the rule carries
   `format_verified: false` (shown as "sahada doğrula" in the editor), and a test fails loudly if
   the parser stops producing what the rule reads (§0.4).
9. **Thresholds are starting values, not measured facts.** Docs and the editor say so
   ("başlangıç değeri; ağınıza göre ayarlayın").

### 0.2 Decisions

| # | Decision |
|---|---|
| D1 | **Licence (Q1 default):** a new module `security_rules` ("Güvenlik kuralları" / "Security rules") in `core/src/arcilogger_core/license/modules.py`. The worker job `rules.run` has `module="security_rules"`; the rule and webhook write endpoints answer `module_disabled` (existing code) without it. The list of rules stays readable (the editor shows the lock). Changing the decision later is a change of the module key in one registry entry. |
| D2 | **Who sees alerts (Q2 default):** unchanged — `alerts.read` / `alerts.manage` (admin only, `api/src/arcilogger_api/security.py`). The rule editor needs `settings.manage`. |
| D3 | **Person names (Q3 default):** stored as `person_id`; shown on the Security page only to `usage.person` holders, audited as `alert.person_view`. Legal review recommended in the docs. |
| D4 | **Webhook targets (Q4 default):** configured **on the server only** (`[[webhooks]]` in `arcilogger.toml`, secrets with `arcilogger-core secret set`), like the backup folder (owner decision 2026-11-09, P5). The browser lists them, shows their deliveries and has "Test gönder". External cloud targets (Teams, Slack) are allowed only when the administrator writes them into the file; nothing is configured by default. |
| D5 | **Work hours (Q5 default):** R04 and R14 read `usage.work_hours` and `usage.holidays` even without the `usage_analytics` licence: one shared setting. |
| D6 | **Custom rules (Q6 default):** not in Wave 6. Only R01–R19's parameters are editable. |
| D7 | **Sample lines (Q7 default):** without field samples the rules that read unconfirmed formats ship with `format_verified: false` (§0.4). |
| D8 | **Windows run on receive time.** A rule counts rows by `time_received` (the collector's clock), not by device time: a device clock that is minutes off (#222) does not hide or split a burst. Device time is shown in the evidence. |
| D9 | **Two kinds of rule.** `event` rules (R01–R14, R16, R18, R19) open an alert per key and never resolve it automatically; a person closes it. `condition` rules (R17) resolve their alert themselves when the condition has been absent for `clear_seconds`. |
| D10 | **One delivery table.** Webhook deliveries are rows of the existing `alert_deliveries` with `kind = 'webhook'` and `recipient = <webhook name>`; the e-mail code ignores them, the webhook job ignores the others. |
| D11 | **Rule alert e-mail.** A rule alert is e-mailed by the existing `alerts.notify` when its rule's action `email` is on **and** its severity reaches `alerts.email_min_severity` (unchanged rate limit and digest). |
| D12 | **No backfill flood.** A rule that is switched on (or runs for the first time) starts at `now − rules.lag_seconds`; it never raises alerts for older data. R11 seeds its known MACs from `devices` before its first run (§2.2.4). |

### 0.3 Non-goals of Wave 6

- Rules written by administrators, any rule language typed in the browser (Q6).
- A separate "Güvenlik" role (Q2).
- Machine learning, anomaly scores, threat-intelligence downloads (the threat list is the
  FortiGate's own, R06).
- Configuring webhook targets from the browser (Q4).
- Changing any parser's output for existing tables. A rule that needs a field the parser keeps
  only in `extra` reads it from `extra` (§2.2).

### 0.4 "Sahada doğrula" list (each has a test that fails loudly)

| Id | Assumption | Parameter | Test |
|---|---|---|---|
| V1 | FortiGate admin login logids: failed `0100032002`, successful `0100032001` (match also on `logdesc`) | `R03.fortigate_fail_logids`, `R04.fortigate_ok_logids` | `test_r03_r04_formats` reads `tests/fixtures/synthetic/` lines through the real parser and asserts the rows the rules match |
| V2 | FortiGate configuration-change logids `0100044546`, `0100044547` | `R16.fortigate_logids` | `test_r16_formats` |
| V3 | FortiGate performance statistics: `fg_event` rows with logid `0100040704`, `cpu` and `mem` in `extra` | `R17.perf_logids`, `R17.cpu_field`, `R17.mem_field` | `test_r17_formats` |
| V4 | Conserve mode is announced by an `fg_event` row whose `logdesc` contains `conserve` | `R17.conserve_phrases` | `test_r17_formats` |
| V5 | FortiGate DHCP pool exhaustion: `fg_event` `logdesc` contains `ran out of` | `R18.fortigate_phrases` | `test_r18_formats` (MikroTik `dhcp_pool_empty` is a confirmed parser family) |
| V6 | FortiGate DNS log response code in `extra["rcode"]`, NXDOMAIN value `NXDOMAIN` (also numeric `3`) | `R19.rcode_field`, `R19.nxdomain_values` | `test_r19_formats` |
| V7 | Botnet detections arrive as `fg_ips` rows with `eventtype` `botnet` | `R06.ips_eventtypes` | `test_r06_formats` |
| V8 | Teams (Workflows, Adaptive Card) and Slack (incoming webhook `{"text"}`) accept the payloads of §2.4.3 | `[[webhooks]] format` | `test_webhook_payload_shapes` pins the JSON; the doc marks both "sahada doğrula" |

Each test above builds its rows from fixture lines through `arcilogger_ingest.parsers`, then
runs the rule on them. When a parser change stops producing the field, the test fails with the
id (V1…V8) in its message.

---

## 1. Facts this contract rests on

- **Alerts** (`db/src/arcilogger_db/models.py:1330-1366`): `alerts(id, time, rule, severity,
  state, title, details JSONB, dedup_key, created_at, updated_at, resolved_at)`; partial unique
  index `uq_alerts_open_dedup_key` on open alerts. Severities `ALERT_SEVERITIES` = info, low,
  medium, high, critical. The EN title lives in `details.title_en`
  (`worker/src/arcilogger_worker/alerts/license.py:115`).
- **Store** (`worker/src/arcilogger_worker/alerts/store.py`): `open_alert(...)` opens or
  updates the active alert of a key (`:133-170`); a person's resolution is never re-opened by a
  check; every change of state is an `alert_events` row.
- **Deliveries** (`models.py:1368-1405`): `alert_deliveries(alert_id, kind, recipient, status,
  attempts, last_error, next_attempt_at, message_id, created_at, sent_at)`, unique
  `(alert_id, kind, recipient)`.
- **Events** (`models.py:1727-1775`): `alert_events.kind` is `state` or `note`, checked by the
  `shape` constraint.
- **Worker jobs** (`worker/src/arcilogger_worker/service.py:410-455`): `Job(name, fn, every=…,
  module=…)`; the alert jobs are `alerts.import`, `alerts.r15`, `alerts.system`,
  `alerts.notify`, in that order.
- **Parsed tables** (`models.py:200-620`), every one with `id, time, time_received, source,
  sender, extra, raw_day, raw_line, raw_offset`:
  - `fg_traffic` (action, policyname, srcip, srcport, srcintf, srcmac, dstip, dstport, dstintf,
    service, app, appcat, sentbyte, rcvdbyte, sentdelta, rcvddelta, is_interim, …);
  - `fg_web` and `fg_dns` (srcip, hostname/qname, cat, catdesc, action, eventtype, …);
  - `fg_app` (srcip, app, appid, appcat, apprisk, action, …);
  - `fg_ips` (srcip, dstip, attack, attackid, severity, action, eventtype, …);
  - `fg_virus` (srcip, dstip, virus, virusid, filename, url, hostname, action, eventtype, …);
  - `fg_event` (logid, subtype, level, logdesc, action, status, user_name, ui, srcip, cfgpath,
    cfgobj, cfgattr, msg);
  - `fg_dhcp`, `mt_dhcp`, `mt_arp` (ip, mac, …);
  - `mt_fw` (prefix, chain, in_if, out_if, src, sport, dst, dport, …);
  - `mt_account` (action `login` / `logout` / `login_failure`, user_name, ip, via);
  - `mt_config` (action, user_name, target, via);
  - `mt_event` (event, …; `dhcp_pool_empty` is a parser family,
    `ingest/src/arcilogger_ingest/parsers/mikrotik.py:44-46`).
- **Devices** (`models.py:810-845`): `devices(mac, first_seen, last_seen, last_ip, last_vlan,
  randomized, infrastructure, person_id, …)`, written by
  `worker/src/arcilogger_worker/correlation/devices.py:110`.
- **Raw lines:** `GET /api/v1/raw?source=&day=&line=&offset=`
  (`api/src/arcilogger_api/routers/raw.py:193`), permission `search.read` or `lookup.run`,
  audited `raw.view`.
- **Licence modules** (`core/src/arcilogger_core/license/modules.py:30-80`): `core_5651`
  (always), `usage_analytics`, `usage_reports`, `bulk_import`.
- **Settings** (`db/src/arcilogger_db/settings.py`): database settings with defaults;
  `alerts.email_min_severity` "high", `usage.work_hours`, `usage.holidays`.
- **SMTP** (`core/src/arcilogger_core/smtp.py`), **secret store**
  (`core/src/arcilogger_core/secretstore.py`), **administration agent probes**
  (`core/src/arcilogger_core/admin/probe.py`: `sntp`, `credit`, `smtp`, `replica`, `snmp`,
  `backup_mirror`).
- **Strict outbound firewall** (`deploy/windows/scripts/Set-ArciFirewall.ps1:460-580`): one
  `ARCILOGGER Out …` rule per outbound purpose.
- **Web:** Security page `web/src/pages/security/` (`security-page.tsx`, `alert-sheet.tsx`,
  `security-summary.tsx`, `alerts-model.ts`); settings pages `web/src/pages/settings/`.

---

## 2. Design

### 2.1 The rule engine (W6-A)

#### 2.1.1 Package

`worker/src/arcilogger_worker/rules/`:

| Module | Content |
|---|---|
| `model.py` | `RuleDef`, `Param`, `RuleSettings`, `Hit`, `EvidenceRef` (§2.1.2) |
| `registry.py` | `RULES: tuple[RuleDef, ...]` in id order; `rule(id)`; the import of every rule module |
| `engine.py` | `run_rules(sessions, layout, now)`: slices, transactions, dedup, evidence, `rule_state` |
| `settings.py` | reading and validating `rules.<ID>` (§2.1.4) |
| `dryrun.py` | `dry_run(session, rule_id, candidate, now)` (§2.1.6) |
| `texts.py` | names, title templates and advice of every rule (TR/EN) |
| `network.py` | R01, R02, R08, R10, R19 (W6-B) |
| `access.py` | R03, R04, R11, R12, R16 (W6-C) |
| `threats.py` | R05, R06, R07, R17, R18 (W6-D) |
| `people.py` | R09, R13, R14 (W6-E) |

Until a rule package lands, its module holds no entries. W6-A's first commit adds every module
with an empty list and `texts.py` with the 18 entries of §2.2 (names and titles fixed here), so
the rule packages only add their `RuleDef`s.

#### 2.1.2 A rule

```python
@dataclass(frozen=True)
class Param:
    key: str  # e.g. "threshold_ports"
    kind: Literal["int", "bytes", "seconds", "percent", "strings", "networks", "ints", "bool"]
    default: object
    min: int | None = None  # int / bytes / seconds / percent; list length for lists
    max: int | None = None
    label_tr: str = ""
    label_en: str = ""


@dataclass(frozen=True)
class RuleDef:
    id: str  # "R01"
    kind: Literal["event", "condition"]
    severity: str  # default severity (ALERT_SEVERITIES)
    window_seconds: int  # default window
    cooldown_seconds: int  # default cooldown
    params: tuple[Param, ...]  # rule-specific parameters
    inputs: tuple[str, ...]  # tables read, e.g. ("fg_traffic",)
    person_level: bool = False  # R09, R13, R14
    format_verified: bool = True  # False: "sahada doğrula" (§0.4)
    needs_setup: Callable[[RuleSettings], bool] | None = None  # True: idle until configured
    evaluate: Callable[[Session, RuleContext], Iterable[Hit]]
    clear_seconds: int | None = None  # condition rules only


@dataclass(frozen=True)
class Hit:
    key: str  # group value, e.g. "172.20.41.17" (dedup key R01:<key>)
    time: datetime  # receive time of the newest row of the hit
    count: int  # rows behind the hit in its window
    values: Mapping[str, object]  # the numbers the title and details show
    evidence: Sequence[EvidenceRef]  # at most rules.evidence_max, oldest first
    person_id: int | None = None  # person-level rules only
```

`RuleContext` gives the evaluating function: the validated settings, the slice
`(start, end]` (receive time), the window start `end − window_seconds`, the device-time
bounds for partition pruning (`start − rules.max_device_skew_seconds`,
`end + rules.max_device_skew_seconds`), `rules.internal_networks`, and the site time zone.

**Every query of a rule:**

- bounds `time` (device time) to the pruning bounds **and** `time_received` to the window;
- selects only the group keys that have at least one row in the slice;
- passes every parameter as a bound parameter (lists as arrays, networks as `cidr[]` with
  `<<=`);
- returns evidence rows with `id, time, time_received, source, raw_day, raw_line,
  raw_offset`.

#### 2.1.3 The job `rules.run`

- `Job("rules.run", job_rules_run, every=timedelta(seconds=60), module="security_rules")`,
  after `alerts.system` and before `alerts.notify` (the e-mail sends what the rules raised).
- **Horizon** `H = now − rules.lag_seconds` (default 120).
- **Per rule**, enabled and not `needs_setup`:
  1. Watermark `W = rule_state.watermark`. If missing or the rule was off since the last run:
     `W = H` (D12) and nothing is evaluated this run.
  2. If `H − W > rules.max_catch_up_hours` (24): `W = H − 24 h` and
     `rule_state.skipped_until` records the skipped time (shown in the editor).
  3. Slices of at most `rules.max_slice_seconds` (600) from `W` to `H`; for each slice, one
     transaction with `SET LOCAL statement_timeout = rules.statement_timeout_seconds` (20 s):
     evaluate, open or update alerts (§2.1.5), store evidence, move the watermark to the slice
     end, commit.
  4. An exception or a timeout rolls the slice back, records `rule_state.last_error` and
     `failures + 1`, and the job goes on with the next rule. After
     `rules.failures_alert` (3) consecutive failures: system alert `R20-rules` (high, key
     `R20-rules:<ID>`, "Güvenlik kuralı çalışamıyor: R01" / "Security rule cannot run: R01"),
     resolved automatically after the next successful slice.
- **No data.** After each run `rule_state.last_input_at` is the newest `time_received` among
  the rule's `inputs` (one `max(time_received)` per table with the pruning bound, cached per
  run). The API reports `data_status` (§2.6.1): `ok`, `no_data` (nothing within
  `rules.no_data_hours`, 24) or `never`.
- **Condition rules** (R17): each run also resolves the active alert of every key that had no
  hit for `clear_seconds`, with the reason code `condition_cleared`.

#### 2.1.4 Settings

Database settings (defaults in `db/src/arcilogger_db/settings.py`, area "Rules", W6-A):

| Key | Default | Meaning |
|---|---|---|
| `rules.lag_seconds` | 120 | data younger than this is left for the next run |
| `rules.max_slice_seconds` | 600 | largest slice in one transaction |
| `rules.max_catch_up_hours` | 24 | older backlog is skipped and recorded |
| `rules.statement_timeout_seconds` | 20 | per slice |
| `rules.failures_alert` | 3 | consecutive failures before `R20-rules` |
| `rules.evidence_max` | 20 | evidence rows kept per alert |
| `rules.no_data_hours` | 24 | `data_status` `no_data` after this |
| `rules.max_device_skew_seconds` | 3600 | device-time margin for partition pruning |
| `rules.internal_networks` | `["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]` | "iç adres" for every rule |
| `rules.dry_run_timeout_seconds` | 30 | §2.1.6 |
| `rules.<ID>` | `{}` | the overrides of one rule (below) |

`rules.<ID>` holds only what differs from the registry defaults:

```json
{"enabled": true, "severity": "high", "window_seconds": 300, "cooldown_seconds": 3600,
 "actions": {"email": true, "webhook": true}, "params": {"threshold": 5}}
```

- `enabled` default `true` for every rule except those whose `needs_setup` is true with the
  defaults (they are idle until configured; the editor says "Ayar gerekli" / "Needs setup").
- `actions.email` default `true` for severity high and critical, `false` below;
  `actions.webhook` default `true`.
- Validation (`rules/settings.py`): unknown keys, a severity outside `ALERT_SEVERITIES`, a
  window below 60 s or above 7 days, a cooldown above 7 days, a parameter outside its
  `min`/`max`, a list longer than 200 entries, a string longer than 200 characters, an invalid
  CIDR: error `rule_param_invalid` with `field`. A stored value that no longer validates (a
  downgrade, a hand edit) is ignored field by field with a warning in the worker log, and the
  default applies.
- The generic settings page does not list `rules.*` keys (`settings_meta.py` marks the area as
  edited elsewhere); `GET /api/v1/settings` still returns them for backups.

#### 2.1.5 Alerts and evidence of a rule

- `rule` = the rule id; `dedup_key` = `<ID>:<hit.key>`; `time` = `hit.time`; severity = the
  rule's setting.
- `title` = TR template of §2.2 with `hit.values`; `details`:

```json
{"title_en": "…", "rule_kind": "event", "key": "172.20.41.17", "count": 47,
 "values": {"ports": 47, "window_seconds": 60}, "first_time": "…", "last_time": "…",
 "actions": {"email": true, "webhook": true}, "person_id": null,
 "format_verified": true, "evidence_total": 47}
```

- **An active alert of the same key** is updated: `count` and `evidence_total` add up,
  `last_time` moves, `values` show the latest window, evidence is appended until
  `rules.evidence_max`. The title is not rewritten more often than the store already allows.
- **Cooldown:** no new alert for a key within `cooldown_seconds` after the `time` of the newest
  closed alert of that key. Hits inside the cooldown are counted on that closed alert's
  `details.after_close` (count and last time) and not shown as a new alert.
- **Evidence** table `alert_evidence` (W6-A migration, §2.5): up to `rules.evidence_max` rows per
  alert, oldest first, never updated, deleted with the alert.

#### 2.1.6 Dry run ("Son 24 saatte dene")

`dry_run(session, rule_id, candidate_settings, now)` evaluates the rule with the candidate
settings over `(now − 24 h − lag, now − lag]` in slices of `rules.max_slice_seconds`, in one
**read-only** transaction (`SET TRANSACTION READ ONLY`) with
`statement_timeout = rules.dry_run_timeout_seconds`. It returns the number of alerts that
**would** have opened (dedup and cooldown applied as if no alert existed), the first 20 keys
with their counts and first and last times, `truncated`, and `duration_ms`. It writes nothing
and opens no alert. One dry run at a time per API process (`rule_dry_run_busy`).

#### 2.1.7 Performance (T-A6)

With every rule enabled and configured (the loadgen site, §2.7), the job finishes one 60-s
slice of **10,000 messages per second** (600,000 rows, the loadgen's table mix) in **at most
20 s** on the Linux CI runner, plain PostgreSQL layout; and ingest's existing throughput gate
passes while `rules.run` runs. W6-A adds the indexes the rules need in its migration, each
measured (`EXPLAIN` in the pull request), none on a column the rules do not filter.

### 2.2 The rules

Defaults are spec section 11's. "Key" is the dedup group. Every rule's advice ("Ne yapılmalı"
/ "What to do") is in `rules/texts.py` and in the docs (§2.8). Titles are templates with the
values in braces.

#### 2.2.1 W6-B — network (`rules/network.py`)

| Id | Name (TR / EN) | Input and match | Key | Window, threshold | Sev. | Notes |
|---|---|---|---|---|---|---|
| R01 | İçeriden port taraması / Internal port scan | `fg_traffic` with `action` in `deny_actions` (`["deny"]`), `srcip` internal; optionally `mt_fw` rows whose `prefix` is in `mikrotik_prefixes` (`[]`) | srcip | 60 s; distinct `dstport` ≥ `threshold_ports` (30) **or** distinct `dstip` ≥ `threshold_hosts` (50) | high | title "İç adres {key} {ports} farklı porta / {hosts} adrese engellendi" |
| R02 | Dışarıdan tarama / External scan | `fg_traffic` `action` in `deny_actions`, `srcip` not internal, `policyname` in `policy_names` (`[]` = any) | srcip | 300 s; ≥ `threshold` (100) | medium | cooldown 1 h |
| R08 | DNS atlatma / DNS bypass | `fg_traffic` internal `srcip`, `dstport` in `ports` (`[53, 853]`), `dstip` not in `allowed_dns_servers` | srcip | 3600 s; ≥ `threshold` (20) | medium | `needs_setup` while `allowed_dns_servers` is empty |
| R10 | Proxy / VPN / Tor | `fg_web` or `fg_dns` with `catdesc` in `categories` (`["Proxy Avoidance"]`), or `fg_app` with `app` in `apps` (`["Tor"]`) or `appcat` in `appcats` (`["Proxy"]`) | srcip | 3600 s; ≥ `threshold` (1) | medium | cooldown 1 h; the category and app names are FortiGuard's (sahada doğrula for the site's FortiOS) |
| R19 | Şüpheli DNS (DGA) / Suspicious DNS (DGA) | `fg_dns` whose `extra[rcode_field]` is in `nxdomain_values` (V6) | srcip | 3600 s; > `threshold` (200) | medium | `format_verified: false` |

#### 2.2.2 W6-C — access and devices (`rules/access.py`)

| Id | Name | Input and match | Key | Window, threshold | Sev. | Notes |
|---|---|---|---|---|---|---|
| R03 | Kaba kuvvet giriş denemesi / Brute-force login | `fg_event` with `logid` in `fortigate_fail_logids` or `logdesc` in `fortigate_fail_descs` (`["Admin login failed"]`) (V1); `mt_account` with `action = 'login_failure'` | `user:<name>` and `ip:<srcip>` (two keys, each counted) | 300 s; ≥ `threshold` (5) | high | `format_verified: false` (FortiGate part) |
| R04 | Mesai dışı / beklenmeyen yerden yönetici girişi / Admin login off hours or from an unexpected address | successful logins: `fg_event` `logid` in `fortigate_ok_logids` or `logdesc` in `fortigate_ok_descs` (`["Admin login successful"]`) (V1); `mt_account` `action = 'login'` | `user:<name>` | each login; off hours by `usage.work_hours`/`usage.holidays` (D5) **or** `srcip` not in `trusted_admin_networks` (`[]` = this part off) | medium | `off_hours` param (bool, default true) switches the first part |
| R11 | Yeni cihaz / New device | a `devices` row whose `first_seen` is in the slice, `infrastructure` false, not `randomized` when `ignore_random` (true), `last_vlan` not in `ignore_vlans` (`[]`) | mac | each device | low | seeding: before the first evaluation the watermark is set (D12); devices created before it never alert |
| R12 | MAC değişimi / MAC change | `mt_arp`, `mt_dhcp` (`assigned`), `fg_dhcp`: the same `ip` seen with ≥ `threshold` (3) MAC changes; MACs in `devices.infrastructure_macs` and infrastructure devices are ignored | ip | 3600 s | medium | the existing `ip_conflict` alert (5651 Temel) stays as it is |
| R16 | Cihaz yapılandırma değişikliği / Device configuration change | `fg_event` `logid` in `fortigate_logids` (V2); every `mt_config` row | `<source>:<user>` | each change; cooldown 600 s (changes inside it are counted) | medium | `format_verified: false` (FortiGate part) |

#### 2.2.3 W6-D — threats and health (`rules/threats.py`)

| Id | Name | Input and match | Key | Window, threshold | Sev. | Notes |
|---|---|---|---|---|---|---|
| R05 | IPS saldırısı / IPS attack | `fg_ips`: `severity` in `high_severities` (`["high", "critical"]`) each; `severity` in `medium_severities` (`["medium"]`) ≥ `threshold_medium` (10) per hour | `<srcip>:<attackid>` | each / 3600 s | high | cooldown 1 h |
| R06 | Botnet / tehdit IP / Botnet or threat IP | `fg_ips` with `eventtype` in `ips_eventtypes` (`["botnet"]`, V7); `fg_traffic` with `policyname` in `threat_policy_names` (`[]`) | srcip | each | critical | `needs_setup` is false (the IPS part works alone); `format_verified: false` |
| R07 | Zararlı yazılım / Malware | every `fg_virus` row except `action` in `ignore_actions` (`[]`) | `<srcip>:<virusid>` | each | high | title: the virus name and the source address only (below) |
| R17 | Güvenlik duvarı sağlığı / Firewall health | `fg_event` perf rows (V3): CPU > `cpu_percent` (80) or memory > `mem_percent` (85) in every sample for `sustain_seconds` (600); or a conserve-mode row (V4) | source | condition; `clear_seconds` 600 | high | `kind: condition`; `format_verified: false` |
| R18 | DHCP havuzu doldu / DHCP pool exhausted | `mt_event` `event = 'dhcp_pool_empty'`; `fg_event` `logdesc` containing one of `fortigate_phrases` (V5) | `<source>:<server or interface>` | each; cooldown 3600 s | high | |

R07's title is "Zararlı yazılım: {virus} ({srcip})" / "Malware: {virus} ({srcip})". The file
name and URL stay in the evidence (raw line), not in the title or details.

#### 2.2.4 W6-E — people and usage (`rules/people.py`; `person_level: true`)

| Id | Name | Input and match | Key | Window, threshold | Sev. | Notes |
|---|---|---|---|---|---|---|
| R09 | Engelli kategori ısrarı / Repeated blocked categories | `fg_web`, `fg_dns` with `action` in `blocked_actions` (`["blocked"]`) | the person of `srcip` at the row's device time (lease attribution, `arcilogger_worker.lookup`'s attribution helper); `ip:<srcip>` when nobody is attributed | 3600 s; ≥ `threshold` (20) | low | |
| R13 | Büyük veri gönderimi / Large upload | `fg_traffic` bytes **sent**, counted as the usage rollups count them (`arcilogger_worker.usage`: final rows' `sentbyte`, interim rows' `sentdelta`, no double count) | person, else `ip:<srcip>` | > `hour_bytes` (1 GiB) per 3600 s **or** > `day_bytes` (5 GiB) per site day | medium | |
| R14 | Gece etkinliği / Night activity | `fg_traffic` from `srcip` in `user_networks` (`[]`) between `night_start` ("00:00") and `night_end` ("06:00") site time, ≥ `min_bytes` (10 MiB) | person, else `ip:<srcip>` | per night | low | `needs_setup` while `user_networks` is empty |

`details.person_id` is set; the title names the IP (`{srcip}`) only.

### 2.3 Rule editor (W6-A API, W6-F web)

`Ayarlar → Güvenlik kuralları` (route `/settings/rules`), permission `settings.manage` to
change, `alerts.read` to view.

- A table: code, name, severity, on/off, data status ("Veri geliyor" / "Son 24 saatte veri yok"
  / "Hiç veri gelmedi"), "Sahada doğrula" badge when `format_verified` is false, "Ayar gerekli"
  when `needs_setup`, the lock when `security_rules` is not licensed.
- A sheet per rule: severity, window, threshold(s), cooldown, the rule's parameters (typed
  inputs; lists one entry per line; networks validated as CIDR), actions (e-mail, webhook), the
  advice text, the "başlangıç değeri" note, "Son 24 saatte dene" and Save.
- "Son 24 saatte dene" shows: "Son 24 saatte bu ayarlarla {n} uyarı açılırdı" / "With these
  settings {n} alerts would have opened in the last 24 hours", and the first keys.
- Save writes `rules.<ID>` and the audit entry `rule.update` with `{"rule", "before",
  "after"}` (the full effective settings, no person data).

### 2.4 Webhooks (W6-H)

#### 2.4.1 Configuration (server only, D4)

```toml
[[webhooks]]
name = "siem"                     # [a-z0-9-]{1,32}, unique
url = "https://siem.ornek.example/arcilogger"   # https only
format = "generic"                # generic | teams | slack
min_severity = "high"             # ALERT_SEVERITIES
rules = []                        # [] = every rule, R15/R20 included; else the listed ids
enabled = true
timeout_seconds = 10
ca_file = ""                      # optional PEM; the system store otherwise
```

- Secret `webhook.<name>.secret` (`arcilogger-core secret set webhook.siem.secret`), 32–256
  characters, required for `generic` (HMAC), unused by `teams`/`slack` (their URL is the
  secret: the URL of a `teams`/`slack` webhook is read from `webhook.<name>.url` instead of the
  file and `url` stays empty in the file).
- Validation in `core/src/arcilogger_core/config.py` (`WebhookConfig`): https only, no user
  info in the URL, host not an IP literal in `127.0.0.0/8`/`::1`, unique names, at most 10.
- **TLS verification is always on**; there is no switch to turn it off.
- `Set-ArciFirewall.ps1` (strict outbound mode) adds one rule `ARCILOGGER Out Webhook <name>`
  per enabled webhook (TCP 443 or the URL's port, the host's resolved addresses), the same way
  as `ARCILOGGER Out SMTP`.

#### 2.4.2 Delivery

- Job `alerts.webhooks` (every 60 s, `module="security_rules"`, after `alerts.notify`): for
  every enabled webhook, queue `alert_deliveries(kind='webhook', recipient=<name>)` for each
  alert that is new since the webhook's start (opened after the first run with this webhook;
  no backfill), matches `rules` and `min_severity`, and whose rule's `actions.webhook` is not
  false (alerts of R15, R20 and the other Temel rules have no actions and count as true).
- Send: `POST` with `Content-Type: application/json; charset=utf-8`, `User-Agent:
  ARCILOGGER/<version>`, through `[network] https_proxy` when set; 2xx = `sent`.
- Retry: 4xx except 408/429 is permanent; everything else is retried after 1, 5, 15, 60
  minutes and then hourly until 24 h after the first attempt; then `failed`.
- A failed delivery (permanent or after 24 h) opens `R20-webhook` (high, key
  `R20-webhook:<name>`, "Webhook teslim edilemiyor: {name}" / "Webhook cannot deliver:
  {name}"), resolved by the next `sent` delivery of that webhook. `R20-webhook` itself is
  never sent to the failing webhook.
- `last_error`: status code and at most 300 characters of the reply, without the URL's query,
  the secret or any header value.

#### 2.4.3 Payloads (no person names, no raw lines)

`generic`:

```json
{"product": "ARCILOGGER", "version": "0.5.0", "site": "<alerts.web_base_url host>",
 "alert": {"id": 412, "rule": "R01", "severity": "high", "state": "open",
           "title_tr": "…", "title_en": "…", "time": "2026-11-12T09:41:07+03:00",
           "count": 47, "url": "https://…/security?alert=412"}}
```

Headers `X-Arcilogger-Timestamp: <unix seconds>` and `X-Arcilogger-Signature:
sha256=<hex HMAC-SHA256 of "<timestamp>.<body>">` with the secret.

`slack`: `{"text": "[ARCILOGGER] <SEVERITY TR> — <title_tr> (<url>)"}`.

`teams`: `{"type": "message", "attachments": [{"contentType":
"application/vnd.microsoft.card.adaptive", "content": {"type": "AdaptiveCard", "version":
"1.4", "body": [{"type": "TextBlock", "text": "<severity> — <title_tr>", "wrap": true},
{"type": "TextBlock", "text": "<title_en>", "wrap": true, "isSubtle": true}], "actions":
[{"type": "Action.OpenUrl", "title": "Aç / Open", "url": "<url>"}]}}]}`.

Both `slack` and `teams` are "sahada doğrula" (V8).

#### 2.4.4 Test and API

- Administration agent probe kind `webhook` (`core/src/arcilogger_core/admin/probe.py`): sends a
  test payload (`"rule": "TEST"`, "ARCILOGGER deneme bildirimi" / "ARCILOGGER test
  notification") to one configured webhook; result `ok` with the status code, or
  `webhook_test_failed` with the error text of §2.4.2.
- `GET /api/v1/webhooks` (`alerts.read`): name, format, host (never the path or query),
  min_severity, rules, enabled, last delivery (time, status), counts of the last 7 days.
- `GET /api/v1/webhooks/{name}/deliveries?limit=50` (`alerts.read`).
- `POST /api/v1/webhooks/{name}/test` (`settings.manage`, module `security_rules`): queues the
  probe through `admin_requests` as the SMTP trial does; the web polls the request.

### 2.5 Schema (W6-A, one migration `v0024_rules`)

- `rule_state(rule text PK, watermark timestamptz, last_run_at timestamptz, last_input_at
  timestamptz, last_error text, failures int NOT NULL DEFAULT 0, skipped_until timestamptz,
  alerts_opened bigint NOT NULL DEFAULT 0, updated_at timestamptz)`.
- `alert_evidence(alert_id bigint FK alerts ON DELETE CASCADE, n smallint, tbl text, row_id
  bigint, time timestamptz, time_received timestamptz, source text, raw_day date, raw_line
  int, raw_offset bigint, PRIMARY KEY (alert_id, n))`; `tbl` checked against the parsed tables
  and `devices`.
- `alerts.assignee_id bigint NULL FK users ON DELETE SET NULL`, index
  `ix_alerts_assignee_state (assignee_id, state)`.
- `alert_events.kind` adds `assign` (`from_state`/`to_state` NULL, `text` = the new assignee's
  user name or NULL for "nobody"); the `shape` constraint is extended.
- `ALERT_DELIVERY_KINDS` adds `webhook`.
- The indexes the rules need (§2.1.7), each justified in the pull request.
- Downgrade drops exactly these.

### 2.6 API (W6-A unless noted)

#### 2.6.1 Rules

- `GET /api/v1/rules` (`alerts.read`):

```json
{"module_enabled": true,
 "rules": [{"id": "R01", "name_tr": "…", "name_en": "…", "kind": "event",
            "inputs": ["fg_traffic"], "person_level": false, "format_verified": true,
            "needs_setup": false, "data_status": "ok", "last_input_at": "…",
            "last_run_at": "…", "last_error": null, "skipped_until": null,
            "defaults": {…}, "settings": {…}, "params": [{"key": "threshold_ports",
            "kind": "int", "min": 1, "max": 65535, "label_tr": "…", "label_en": "…"}],
            "advice_tr": "…", "advice_en": "…"}]}
```

- `PUT /api/v1/rules/{id}` (`settings.manage`, module): body = `rules.<ID>` shape; answers the
  rule as above. Errors `rule_not_found` (404), `rule_param_invalid` (422, `field`),
  `module_disabled` (existing).
- `POST /api/v1/rules/{id}/dry-run` (`settings.manage`, module): body = candidate settings;
  answer `{"would_open": 3, "keys": [{"key", "count", "first_time", "last_time"}],
  "truncated": false, "duration_ms": 812}`. Errors `rule_param_invalid`,
  `rule_dry_run_busy` (409), `rule_dry_run_timeout` (504).

#### 2.6.2 Alerts (additions)

- `GET /api/v1/alerts?assignee=me|none|<user id>` filter; each alert gains `assignee`
  (`{"id", "username"}` or null) and `evidence_total`.
- `POST /api/v1/alerts/{id}/assign` (`alerts.manage`) `{"user_id": 7 | null}`: only users with
  `alerts.read`; writes an `assign` event and the audit `alert.assign`. Error
  `alert_assignee_invalid` (422).
- `GET /api/v1/alerts/{id}/evidence` (`alerts.read`): the evidence rows with
  `raw: {"source", "day", "line", "offset"}` for `/raw`; no line content.
- `GET /api/v1/alerts/summary` gains `by_day` (the last 30 site days, counts per severity) and
  `top_rules`, `top_keys` (the 10 largest of the last 7 days).

#### 2.6.3 Person names (D3)

`GET /api/v1/alerts/{id}` adds `person: {"id", "name"}` only for a user with `usage.person`
and only for an alert of a person-level rule; each such answer writes `alert.person_view`
(`{"alert_id", "person_id"}`) before it is returned.

#### 2.6.4 Error texts

| Code | TR | EN |
|---|---|---|
| `rule_not_found` | Böyle bir güvenlik kuralı yok. | No such security rule. |
| `rule_param_invalid` | Kural ayarı geçersiz: {field}. | Invalid rule setting: {field}. |
| `rule_dry_run_busy` | Başka bir deneme sürüyor; bitince tekrar deneyin. | Another trial run is in progress; try again when it has finished. |
| `rule_dry_run_timeout` | Deneme {n} sn içinde bitmedi; pencereyi ya da listeleri küçültün. | The trial run did not finish within {n} s; shorten the window or the lists. |
| `alert_assignee_invalid` | Bu kullanıcıya uyarı atanamaz. | Alerts cannot be assigned to this user. |
| `webhook_not_found` | Böyle bir webhook yok. | No such webhook. |
| `webhook_not_ready` | Bu webhook gönderime hazır değil; durumuna bakın. | This webhook is not ready to send; see its state. |
| `webhook_test_failed` | Deneme bildirimi gönderilemedi: {error} | The test notification could not be sent: {error} |

### 2.7 Load generator scenarios (W6-I)

`tools/loadgen/arcilogger_loadgen.py --scenario <name>[,<name>…]` adds fictional attack traffic
to the normal site: `port-scan` (R01), `external-scan` (R02), `brute-force` (R03),
`off-hours-admin` (R04), `ips` (R05), `botnet` (R06), `malware` (R07), `dns-bypass` (R08),
`blocked-category` (R09), `tor` (R10), `new-device` (R11), `mac-flap` (R12), `big-upload`
(R13), `night` (R14), `config-change` (R16), `fw-health` (R17), `pool-empty` (R18), `dga` (R19),
`all`. Every scenario line is synthetic, from the example world, in the formats of
`tests/fixtures/` (synthetic where no format sample exists, README says so). The perf guard
(§2.1.7) and the demo use `all`.

### 2.8 Docs (W6-I)

- `docs/UYARILAR.md` / `docs/ALERTS.md`: a section per rule (what it catches, default
  thresholds, data it needs, "Ne yapılmalı" / "What to do", "sahada doğrula" where it applies),
  the rule editor, the dry run, assignment, evidence links.
- `docs/DEVICE-SETUP.md`: FortiGate settings that send IPS, antivirus, application control,
  admin login, configuration change and performance logs to syslog; MikroTik `account`,
  `system` topics. Every command is marked with the FortiOS / RouterOS version it was written
  for and "sahada doğrula" where the repository has no format sample.
- `docs/KURULUM.md` / `docs/INSTALL.md`: `[[webhooks]]`, the secret, the firewall rule, "Test
  gönder".
- `docs/LISANS.md` / `docs/LICENSING.md`: the `security_rules` module (what stays in Temel).
- KVKK note for R09, R13, R14 with the legal-review recommendation.

---

## 3. Tests (the minimum; packages add more)

| Id | Package | Test |
|---|---|---|
| T-A1 | W6-A | `test_rules_registry_complete`: every id R01–R14, R16–R19 is in the registry exactly once, has TR/EN name, title, advice, at least one input, and a positive and a negative case in `worker/tests/rules/cases.py`; fails naming the missing id |
| T-A2 | W6-A | watermark: a slice is evaluated once; a failing slice rolls back and is evaluated again; D12 (no alert for data older than the switch-on) |
| T-A3 | W6-A | dedup, cooldown, `after_close`, evidence cap, the condition kind's auto-resolve |
| T-A4 | W6-A | settings validation (every error with its `field`), a stored invalid value falls back to the default |
| T-A5 | W6-A | dry run = live run on the same data; dry run writes nothing (row counts before/after) |
| T-A6 | W6-A | perf guard §2.1.7 (`perf` marker) |
| T-A7 | W6-A | bound parameters: values with quotes, semicolons and `%` in every list parameter change nothing but the match |
| T-A8 | W6-A | API: permissions, module lock, audit `rule.update` before/after, assignment, evidence, `alert.person_view` |
| T-R  | W6-B…E | per rule: positive case (alert with the right key, count, evidence refs that `/raw` can open), negative case just below the threshold, the cooldown case; §0.4 format tests |
| T-H1 | W6-H | delivery: queue, success, retry schedule, permanent 4xx, 24-h failure → `R20-webhook`, resolution; no backfill |
| T-H2 | W6-H | payloads pinned (`test_webhook_payload_shapes`), HMAC verified with a fixed secret and timestamp; no person name, no raw line, no secret in any payload or `last_error` |
| T-H3 | W6-H | config validation (https only, names, limits); TLS verification cannot be switched off |
| T-H4 | W6-H | firewall: `ARCILOGGER Out Webhook <name>` in strict mode (Windows CI) |
| T-F  | W6-F | unit tests of the editor model and the alert additions, axe on every new screen, e2e with the captured samples |
| T-I  | W6-I | every scenario produces the lines its rule fires on (the loadgen test runs the rule) |

---

## 4. Work packages

### 4.1 Branch, gate and ownership rules

- Start from `origin/wave-6`, open the pull request into `wave-6`.
- `CLAUDE.md`'s gates before every push; API or schema changes regenerate the API contract and
  the samples.
- One owner per file (§4.3). A rule package edits only its rule module, its tests and its
  cases in `worker/tests/rules/cases.py` (append-only, one block per package).

### 4.2 Coupling points

- **Day 1 of W6-A** (first pull request, merged first): `model.py`, `registry.py`, `texts.py`,
  the empty rule modules, `cases.py` with the shape of a case, the migration `v0024_rules`, the
  settings keys, and `RuleContext`. The rule packages start from the contract and rebase on
  this when it lands.
- W6-F works from §2.6's JSON with mocks until W6-A's API lands, then from the captured
  samples.
- W6-H needs `ALERT_DELIVERY_KINDS` `webhook` (W6-A day 1) and the module key (W6-A day 1).

### 4.3 File ownership (main files; the issues list every file)

| Package | Owns |
|---|---|
| W6-A | `worker/.../rules/{model,registry,engine,settings,dryrun,texts}.py`, `worker/.../service.py` (the `rules.run` job), `db/.../models.py` (the §2.5 hunks), `db/.../migrations/v0024_rules.py`, `db/.../settings.py` and `settings_meta.py` (the `rules.*` hunks), `core/.../license/modules.py` (the module entry), `api/.../routers/rules.py` (new), `api/.../routers/alerts.py` (the §2.6.2 hunks), `worker/.../alerts/store.py` (assignment), `worker/tests/rules/` (framework and `cases.py` shape) |
| W6-B | `worker/.../rules/network.py`, its tests and cases |
| W6-C | `worker/.../rules/access.py`, its tests and cases |
| W6-D | `worker/.../rules/threats.py`, its tests and cases |
| W6-E | `worker/.../rules/people.py`, its tests and cases |
| W6-F | `web/src/pages/settings/rules/` (new), `web/src/pages/security/` (the additions), the webhooks view, nav, locale keys, hooks, e2e mocks |
| W6-H | `worker/.../alerts/webhooks.py` (new), `worker/.../alerts/notify.py` (D11 hunk), `worker/.../service.py` (the `alerts.webhooks` job hunk), `core/.../config.py` (`WebhookConfig`), `core/.../admin/probe.py` (`webhook`), `api/.../routers/webhooks.py` (new), `deploy/windows/scripts/Set-ArciFirewall.ps1` (webhook rules), `deploy/windows/arcilogger.example.toml` |
| W6-I | `tools/loadgen/`, `docs/UYARILAR.md`, `docs/ALERTS.md`, `docs/DEVICE-SETUP.md`, the §2.8 hunks of the install and licence docs |

### 4.4 The packages and owners

| Package | Owner | Issue title |
|---|---|---|
| W6-A | Tayfun (`tayfunglytltd`) | Rule engine, schema, settings, rules API, assignment and evidence (Öncelik: ilk) |
| W6-B | info (`infoglytltd`) | Network rules R01, R02, R08, R10, R19 |
| W6-C | Saray (`sarayglytltd`) | Access and device rules R03, R04, R11, R12, R16 |
| W6-D | arman-glyt (`armanglytltd`) | Threat and health rules R05, R06, R07, R17, R18 |
| W6-E | arman-glyt (`armanglytltd`), after W6-D | People rules R09, R13, R14 |
| W6-F | Gülşah (`gulsahglytltd`) | Web: rule editor, Security page additions, webhooks view |
| W6-H | info (`infoglytltd`), after W6-B | Webhooks back end |
| W6-I | Saray (`sarayglytltd`), after W6-C | Load generator scenarios and docs |
| Follow-ups | #217 info after W6-H; #222 Tayfun after W6-A; #227 Gülşah after W6-F | as written on the issues |

### 4.5 Merge order

1. W6-A day 1 (framework, schema, settings, module).
2. Rule packages W6-B, W6-C, W6-D in any order; W6-E after W6-D.
3. W6-A rest (API, dry run, assignment, evidence, perf guard) — may merge before or between 2.
4. W6-H after W6-A day 1.
5. W6-F parts as their back end lands.
6. W6-I last (docs describe the merged behaviour; the loadgen scenarios may merge earlier).
7. The manager: version 0.5.0, CHANGELOG, `wave-6` → `main`.

---

## 5. Implementation notes

- A rule's SQL is written with SQLAlchemy Core (`select`, `func.count(distinct(...))`,
  `literal` never with user values), like `worker/src/arcilogger_worker/usage/`.
- Internal / external: `srcip <<= ANY(:internal_networks::cidr[])`.
- Site time (R04, R14): `arcilogger_core.timeutil` site zone; the work-hours helper of
  `arcilogger_worker.usage` (W5-K) decides work / break / off — breaks count as work hours for
  R04 (an admin login during lunch is not "mesai dışı").
- The person of an address (R09, R13, R14) comes from the existing attribution, at the row's
  device time; no new attribution code.
- Never log a parameter list or an evidence value at INFO; the worker log names the rule, the
  slice and the counts.

---

## 6. Manager clarifications

(Answers to questions on the issues are appended here.)

- **C1 — an alert's `count` is the largest window count, not a sum** (#262). A hit's `count`
  is the rows of its window. With slices shorter than the window, adding hits up counts the
  same rows again on every run. An active alert's `count` and `evidence_total` therefore take
  the largest value any of its hits reported ("en yüksek pencere sayısı / most in one window").
  The stored evidence stays de-duplicated and capped at `rules.evidence_max`, and `last_time`
  and `values` move as before. §2.1.5's "counts add up" is replaced by this. It lands in W6-A's
  dry-run PR, before any API or UI shows a count. A closed alert's `after_close.count` (cooldown)
  follows the same rule: the largest window count, never a sum (#270; lands with the rules API).
- **C2 — the rules' receive-time indexes, migration `0026_rules_time_received`** (#278,
  W6-A-7). Measured on the slice alone, no index paid; with a window filled behind the slice (as
  in production), `(time_received)` on `fg_traffic`, `fg_dns`, `fg_web` and `fg_app` took the 18
  rules from 30.7 s to 21.3 s at 10 minutes behind, with ingest's gate unchanged. `0024_rules`
  is merged and is not edited; `0025` is W6-H's request kind (C10); `0027` holds R13's and
  R14's running totals (#280). An upgrade builds the four indexes over every existing row with
  the services stopped (CHANGELOG).
- **C3 — `rules.evidence_max`:** a rule may return up to 100 evidence rows (the setting's
  maximum) or read the setting itself; the engine keeps the configured number, oldest first.
- **C4 — defaults the tables leave open** (#253, #254): cooldown 3600 s for R01, R03, R08,
  R12 and R19; 0 s for R04 and R11; the per-row rules R04, R11 and R16 have a window of 60 s
  (the minimum: they read their slice). R08 counts a DNS connection to a server that is not
  allowed whatever its `action` (an attempt that was blocked is still an attempt). R19's
  `rcode_field` is a `strings` parameter with exactly one entry.
- **C5 — R04's off hours** are judged on the login's device `time`; windows and slices stay on
  `time_received` (D8).
- **C6 — R14** uses only `night_start`/`night_end` (§2.2.4); D5's mention of R14 does not make
  it read `usage.work_hours` or `usage.holidays`. Both are `seconds` after site midnight
  (defaults 0 and 21 600); the rule editor (W6-F) shows and edits them as HH:MM.
- **C7 — the person of an address** (R09, R13, R14): rows are summed per address and minute of
  device time, and a minute belongs to whoever held the address at its first instant, as in the
  usage rollups.
- **C8 — the case writer** (`worker/tests/rules/test_rules_cases.py`) keeps a row's named
  `source`, and gives a `devices` row `created_at` = its receive time and `first_seen` =
  `last_seen` = its device time. Cooldown cases use `RuleCase.closed_before`.
- **C9 — webhooks** (#266):
  - "24 h after the first attempt" counts from the delivery row's `created_at`.
  - A webhook removed or switched off fails its queued rows and resolves its `R20-webhook`.
    Switched on again, it sends nothing from before.
  - Only alerts opened in the last 24 h are queued.
  - A missing secret or Teams/Slack URL is retried like an unreachable target. `GET
    /api/v1/webhooks` shows it at once: per webhook a `ready` boolean and a reason code
    (`secret_missing`, `url_missing`), never a value.
  - `R20-webhook` has its own entry in the alert catalogue (`alerts/texts.py`).
  - The reason codes are `null` when `ready` is true, otherwise `disabled`, `secret_missing` or
    `url_missing`.
- **C10 — the webhook test and the firewall rule** (#266, #260):
  - The test runs on the worker channel, as the test e-mail does, not as an administration agent
    probe: request kind `worker.webhook_test` (`params.name`), sent by the worker with its own
    secret store. §2.4.4's probe kind `webhook` is replaced by this.
  - The kind needs migration `0025` (W6-H): `ck_admin_requests_kind` is dropped and created again
    with `worker.webhook_test`; the downgrade deletes those rows and restores the old list.
  - `POST /api/v1/webhooks/{name}/test` refuses before queueing: 404 `webhook_not_found`, 409
    `webhook_not_ready` (`details.reason`) when `ready` is false, and the test e-mail's rate limit.
    It answers the queued request; the web polls it as it polls the test e-mail.
  - The request's `result` is `{"ok", "status", "error_text"}`: `status` is the HTTP status code
    or `null` when no reply came (timeout, DNS, TLS); `error_text` follows §2.4.2's `last_error`
    rule and is `null` on success. Its `code` is `webhook_test_failed` on failure. Audit
    `webhook.test` with `{name, ok, status}`, never the URL.
  - Until W6-F's webhook types land, `web/src/lib/api-types.test.ts` lists the six webhook
    schemas in `UNUSED_SCHEMAS` (granted to W6-H, marked with #260, removed by #260).
  - Firewall rule `ARCILOGGER Out Webhook <name>` (T-H4): built in `Set-ArciFirewall.ps1`, in
    `systemplan.py` (`_outbound`) and in the rule-name pattern of `ArciInstall.psm1`. A `generic`
    webhook gives the host and port of `url`. A `teams`/`slack` URL is read from the secret store
    (`arcilogger-core secret get webhook.<name>.url` in the script, the agent's secret store in
    `systemplan.py`); only its host and port are kept, in memory, and the URL is never logged or
    written. A URL that cannot be read gives no rule and one warning naming the webhook, not the
    URL.
- **C11 — the SNMP test before saving** (#217, Wave 5 §6 N5):
  - `POST /api/v1/admin/config/sources/snmp-test` (`settings.manage`, recent re-authentication,
    one a minute per user) takes one source's add or update body and answers 202 with a queued
    `config.apply` of `sources` with `options.probe_only: true`; for an existing source an empty
    key uses the stored one.
  - The agent validates and probes with the decrypted keys of the request and writes nothing: no
    secret store, no `arcilogger.toml`, no `versions/`, no applied journal lines. The keys travel
    as `secret_set` does and are dropped after the probe.
  - Success ends in `succeeded` (no new state) with `result = {"probe_only": true, "interfaces":
    [{"name", "oper_status", "speed_mbps"}]}`, bounded as W5-N-9; failure is `probe_failed`, with
    the list whenever the walk succeeded. The API never turns a probe-only request into
    `active`. Audit `admin.probe` with the source name and outcome, never a value.
  - The SNMP form offers the interfaces as a pick list and falls back to typed names (W6-H's
    owner builds it, with a grant for the SNMP form in `web/src/pages/settings/`:
    `source-snmp.tsx`, `snmp-model.ts`, `sources-page.tsx`).
- **C12 — the live tail's Linux bound follows CI's interpreter** (#191). CI's Linux job runs uv's
  managed Python 3.12.16 since 2026-11-07, not the runner's 3.12.3: the gauge became 8 to 11 %
  faster on the same CPU and the event loop's figure in gauge lines rose with it, while its time a
  line stayed. 3 of 89 readings on 3.12.16 failed `LOOP_GAUGE_LINES` 6.8 (0 of 42 on 3.12.3), so
  ubuntu-latest's value is 7.4, fitted to the 89: the costliest passes by 5.2 %, a path 40 %
  costlier fails on 81 of them, 20 % costlier on 48. `CI_READINGS`' Linux rows are those
  readings, with their CPU models. windows-latest is unchanged.
- **C13 — a device clock that is minutes off** (#222):
  - A source's typical offset is the median of its newest rows received in the last hour
    (`source_clock_samples`, at least 10 rows); ingest does not change.
  - `GET /api/v1/sources` gives `clock_offset_seconds` (negative: behind) and `clock_rows`;
    `/system/health` the sources beyond the limit; `/live` the sources too late for "Şu an".
  - The alert is the system alert `R20-source-clock:<source>` (free, 5651 Temel), one per
    source, above `alerts.source_clock_limit_seconds` (default 120, 30-86,400, "sahada
    doğrula"); it resolves when the offset is back within the limit. It replaces
    `R20-lease:source-clock`: an open one is resolved as `superseded`, and its catalogue entry
    stays for old alerts. The look-up's own D28 tolerance is unchanged; D8 is unchanged.

---

## 7. Owner questions (the defaults ship)

| # | Question | Default (§0.2) |
|---|---|---|
| Q1 | R01–R19 in 5651 Temel, or a separate paid module? | separate module `security_rules`; R15, R20 stay free |
| Q2 | Only Yönetici sees alerts, or a separate "Güvenlik" role? | only Yönetici |
| Q3 | Person names on the Security page for R09, R13, R14? | only for `usage.person`, audited; legal review |
| Q4 | Webhook targets set in the browser or on the server only? External cloud (Teams, Slack)? | server only; cloud only when the administrator writes it |
| Q5 | R04, R14 use the usage module's work hours even without its licence? | yes |
| Q6 | Custom rules in Wave 6? | no |
| Q7 | Anonymised sample lines from the site's FortiGate (IPS, AV, app control, admin login, config change, pool empty, perf)? | without them the rules of §0.4 ship "sahada doğrula" |

---

## Deviations

### W6-A (2026-11-12, day-1 pull request, #243)

- **W6-A-1: the device-time pruning bounds reach the whole window.** §2.1.2 gives the lower
  bound as `start − rules.max_device_skew_seconds`. A window longer than the slice (R08's
  3600 s against the 600-s slice) also counts rows received before `start`, and such a row may be
  up to the skew earlier in device time: the bound `start − skew` would drop it and count less
  than the window holds. `RuleContext.time_low` is `min(start, window_start) − skew`
  (`time_high` stays `end + skew`); `test_the_context_reads_the_whole_window` pins it.
- **W6-A-2: `alert_evidence` of a `devices` row.** §2.5 lists the columns, and `devices` as an
  allowed `tbl`, but a device has no `id` and no raw line (it is keyed by MAC, R11). Only
  `alert_id`, `n` and `tbl` are `NOT NULL`; the check `ck_alert_evidence_raw_ref` requires
  `row_id`, both times, `source` and the three raw-reference columns for every table but
  `devices`, whose evidence keeps `time` (the first sighting) only. Also `n >= 1`.
- **W6-A-3: the generic settings page and `rules.*`.** `settings_meta.EDITED_ELSEWHERE`
  (`rules.`) keeps the keys off the generic page and `PATCH /settings` refuses them as keys it
  does not show (`setting_unknown`), so only the rules API writes them. `GET /settings` returning
  them "for backups" (§2.1.4) needs a field in its answer that the web types would follow (W6-F):
  it comes with the rules API pull request, not on day 1. On the console,
  `arcilogger-db settings set rules.<ID>` accepts any object (a hand edit, which the worker reads
  field by field as §2.1.4 says); `rules.internal_networks` is checked as CIDR networks there
  (`setting_network_invalid`, new code), the numeric keys against bounds in `INTEGER_RANGES`.
- **W6-A-4: `ruff format` and this contract.** ruff 0.17 formats the Python block of §2.1.2;
  `ruff format --check .` failed on `wave-6` because of it. The day-1 pull request applies the
  formatter's whitespace-only change to that block; no word of the contract changed.

### W6-A (engine pull request, #243)

- **W6-A-5: a slice is at most the rule's window long.** §2.1.2 has a rule count the window
  that ends with its slice (`(end − window_seconds, end]`), and §2.1.3 cuts the backlog into
  slices of up to `rules.max_slice_seconds` (600). With a window shorter than the slice, a
  rule would see only the last window of each slice: R01's 60-s window would miss a scan in
  the first nine minutes of a 600-s slice, and the 24-h dry run in 600-s slices would answer
  differently from the minute-by-minute live run. The engine (and the dry run that follows)
  therefore cut slices of `min(rules.max_slice_seconds, window_seconds)` (`engine.step`), so
  every moment of a backlog falls into the window of some slice end. In steady state (a run a
  minute) the slices are a minute long anyway. `test_a_backlog_puts_every_moment_into_a_window`
  pins it.

### W6-A (API pull request, #243)

- **W6-A-3, completed.** `GET /settings` answers the `rules.*` keys in the new list
  `elsewhere` (`key`, `value`, `is_default`, `updated_by`, `updated_at`), apart from the groups
  of the generic page, which the web does not show. The field has a default, so the web types
  carry it as optional and the generic page's tests need no change.
- **W6-A-6: the licence code of the rule writes.** §2.6.1 names `module_disabled`
  ("existing code"). The existing code of every paid route is `module_not_licensed` (403,
  `arcilogger_api.licensing.require_module`), so `PUT /rules/{id}` and the dry run answer that
  code. `GET /rules` stays readable and says `module_enabled`.

### W6-C (#245): R11 matches the device's insert time, not `first_seen`

- **Contract:** §2.2.2 R11, "a `devices` row whose `first_seen` is in the slice".
- **Implemented:** a `devices` row whose `created_at` (the server's insert time) is in the slice; `first_seen` is shown in the alert's values.
- **Why:** `first_seen` is the **device time** of the first DHCP or ARP sighting. The lease jobs write the row later, after their own lag. A device whose row is inserted after `rules.run` moved its watermark past that `first_seen` would never alert. `created_at` is written once, at the insert, by the server's clock. That fits D8 (receive time, not device time) and D12 (devices that existed when the rule started never alert, with no extra seeding).
- **Limit:** a lease-job transaction that runs longer than `rules.lag_seconds` (120 s) can commit rows with a `created_at` behind the watermark. The default lag covers the normal job; a full rebuild of old days creates no new devices worth an alert.

### W6-H (#249, pull request #266)

- **W6-H-1: `webhook_test_failed` names the reason in the request's result.** §2.6.4 gives the
  text "Deneme bildirimi gönderilemedi: {error}". "Test gönder" is a worker-channel request
  (`worker.webhook_test`, as the test e-mail; manager's answer 1 on #266), and a request's
  outcome code takes fixed texts from `core/admin/messages.py`, as `smtp_test_failed` does. The
  message is "Deneme bildirimi gönderilemedi." / "The test notification could not be sent.", and
  the reason (§2.4.2: the status code and the cleaned reply) is `result.error_text` of the
  request, `{ok, status, error_text}` (manager's answer of 2026-11-15 19:08 on #266). The page
  shows both (W6-F).
- **W6-H-2: a new revision `0025_admin_webhook_test`.** `admin_requests.kind` is checked by the
  database (`ck_admin_requests_kind`, frozen in `0015_admin_requests`), so the new worker-channel
  kind needs a revision; it only widens that check (the downgrade deletes the
  `worker.webhook_test` rows first). The manager fixed the numbers on #266: `0025` is this
  kind, and the rules' indexes of C2 take `0026` with down-revision `0025`.
- **W6-H-3: the webhook secrets on the console.** §2.4.1 has the administrator run
  `arcilogger-core secret set webhook.<name>.secret`; the CLI accepted only a fixed list of
  names, so it now also takes `webhook.<name>.secret` and `webhook.<name>.url`. `secret get`
  reads `webhook.<name>.url` into a pipe (recorded like `postgres.superuser`) for
  `Set-ArciFirewall.ps1` (manager's answer 3 on #266, option a); the HMAC secret stays
  write-only.

### W6-A (performance guard pull request, #278)

- **W6-A-7: C2 reversed by measurement. The rules get receive-time indexes, revision
  `0026_rules_time_received`.** C2 said "no index migration" after the guard's slice alone, where
  every row lies inside every window and no index can help. In production the slice is always the
  newest 60 s of a filled window. A rule finds the rows of its slice and window by `time_received`
  (D8), and its device-time bounds are the window plus twice `rules.max_device_skew_seconds` wide
  (3 h with the defaults). With only `time` indexed (the primary key), that step read every row in
  those bounds. Measured with the guard's mix (10,000 messages per second) and 0, 5 and 10 minutes
  behind the slice, plain PostgreSQL 16:

  | rule | 0 min | 5 min | 10 min | rows read 0 / 5 / 10 min |
  |---|---|---|---|---|
  | R01 | 0.04 s | 0.11 s | 0.22 s | 318,296 / 963,783 / 1,768,494 |
  | R02 | 0.03 s | 0.17 s | 0.33 s | 173,868 / 1,389,303 / 2,546,814 |
  | R09 | 0.14 s | 0.56 s | 0.89 s | 851,650 / 5,112,546 / 9,374,106 |
  | R10 | 0.07 s | 0.47 s | 1.21 s | 743,578 / 5,089,230 / 9,330,553 |
  | R13 (#280) | 2.15 s | 10.16 s | 18.74 s | 1,272,864 / 7,642,116 / 14,012,592 |
  | R14 (#280) | 0.92 s | 4.52 s | 8.89 s | 636,432 / 3,821,052 / 7,006,296 |

  The other 12 rules stay at or under 0.21 s. With an index on `time_received` of `fg_traffic`,
  `fg_dns`, `fg_web` and `fg_app`, at 10 minutes:

  | rule | without | with the index | rows read without / with |
  |---|---|---|---|
  | R01 | 0.18 s | 0.05 s | 1,768,494 / 319,096 |
  | R02 | 0.30 s | 0.06 s | 2,546,814 / 959,670 |
  | R09 | 0.86 s | 0.42 s | 9,374,106 / 3,406,890 |
  | R10 | 1.17 s | 0.45 s | 9,331,225 / 5,092,218 |
  | R13 | 18.76 s | 13.22 s | 14,012,592 / 8,915,592 |
  | R14 | 8.70 s | 6.40 s | 7,006,296 / 4,457,796 |
  | all 18 rules | 30.7 s | 21.3 s | |

  - **On the slice alone** (the guard) the job takes 4.6 s with the indexes, against 4.8 s
    without; R01 and R02 stay at 0.05 s and 0.03 s.
  - **Ingest's throughput gate** (20,000 lines) gave 5,421–5,575 lines/s without the indexes and
    5,315–5,777 with them (5,656–5,971 on the migrated test template): within the spread of its
    runs. The Windows throughput guards in CI give the final word.
  - The other parsed tables are small or read through their own indexes, so they get none.
    R09 and R10 stay under the line of about 1 s per 10 minutes behind the slice, so W6-B gets no
    issue (manager, #278).

### #217 (W6-H follow-up, "Bağlantıyı dene"; manager's C11 on #217)

- **#217-1: the tested source's SNMP is switched off in the probe-only candidate.** An enabled
  `[sources.snmp]` needs 1 to 4 interfaces (`SnmpConfig`), but the test exists to list them before
  any is chosen. With `options.probe_only` the API sends the source's op with
  `snmp.enabled = false` (as typed otherwise), and the rules probe that table regardless of
  `enabled` (with its user and both keys required, and a recent re-authentication). The op is sent
  even when nothing changed, as `config.apply` needs one. Nothing of it is written.
- **#217-2: the journal and the audit.** The agent's journal line of a test has the new state
  `probe` and the source's name (`JournalLine.source`); the worker writes `admin.probe` with
  `log_source` and `ok` (the key `source` of the audit details already names the journal file).
  Success has no result in the journal, only in the request status
  (`{"probe_only": true, "interfaces": [...]}`).

### W6-E (2026-11-15, #280: R13's and R14's running totals)

- **W6-E-1: a bucket's first and last receive time may name a log that no longer counts.** R13's
  day and R14's nights are kept per address, minute of device time and minute of receive time
  (`rule_traffic_totals`, revision `0027_rule_traffic_totals`), and each slice adds what the
  sessions it touches change. Bytes and log counts are exact: a session is counted again as of
  the slice start and as of its end, so a late log that changes the increment of a log counted
  before is taken into account (the "counter case": a late interim log with the final log's
  counters makes the final log count 0). The first and last receive time of a bucket are a
  minimum and a maximum and cannot be taken back: a bucket whose other logs still count may keep
  the time of a log that counts 0 now (manager's answer 3 on #280). A hit's time is the newest
  counted log of the subject, and a hit needs a counted log in the slice, newer than any log a
  late log can zero, so it stays exact (pinned by
  `test_a_late_log_that_zeroes_a_counted_log`); what can lag, by less than the receive minute
  the logs share, is the first receive time R14 compares with the night's end.
- **W6-E-2: R13's hour counts each log as the site day counts it.** §2.2.4 has R13 compare the
  bytes sent in the window with `hour_bytes`. A log's bytes are its counter less the previous log
  of its session; the hour read only saw a previous log received after `window_start −
  usage.session_overlap_seconds`, the day sees one received after `day_start − overlap`. So
  when a session's consecutive logs were more than the window and the overlap apart, the hour
  counted the later log's whole counter, bytes from before the hour included. The hour is now
  the bytes of the logs received in the window as their site day counts them (yesterday's logs
  as yesterday counts them), summed from the kept minutes of receive time
  (`rule_traffic_totals.received`) and the window's partial first minute, so a run reads its
  slice and one partial minute, not the hour (manager's answer 2 on #280: key by receive
  minute). It differs from the old hour only for such sessions, and only by leaving out bytes
  sent before the hour; it is pinned by `test_the_hour_is_the_days_increments_received_in_it`.
  This meaning of the hour was the default of the question asked on #280, accepted by the
  manager on #286; keeping the old hour exactly would have needed the buckets keyed by the
  previous log's receive minute too.
- **W6-E-3: what a run of R13 and R14 reads.** The day's and the nights' totals read only the
  slice: its logs and the other logs of their sessions, and the kept buckets of its addresses.
  The hour evidence of R13's hit addresses (each address's oldest counted logs received in the
  window, as before) reads at most these addresses' own rows of the window (manager's answer on
  #286): per hit address, the device minutes its kept buckets name for the counted logs received
  up to the minute of its 100th log, each range through `ix_fg_traffic_srcip_time`. The buckets
  hold every counted log, a late one too, so the evidence is the same as one read of the window
  (pinned by `test_the_hour_is_the_days_increments_received_in_it`). The first evidence of an
  address newly over `day_bytes` or a night's `bytes` reads its period once and is kept after
  that (W6-E's kept evidence lists). With 0, 5 and 10 minutes of the guard's traffic behind the
  slice, a kept run of R13 took 1.15 s, 3.08 s and 2.83 s: the step from 0 to 5 minutes is the
  hour evidence of 43 addresses newly over `hour_bytes` (1 at 0 minutes), and it does not grow
  further with the minutes behind.

### #328 (the worker's status file, 2026-11-19; manager's decision on #328)

- **The worker's status file is replaced atomically, not fsynced.** The wave-5 contract made
  ingest's status file non-durable (#124 stage 2) and left the others: "The collector's and the
  worker's status writes stay as they are: no stop path waits on them, and nothing was
  measured." The worker's is now measured: under the activity guard's load (2,000 lines/s) on a
  Windows runner, the fsync of `state/worker-status.json` took up to 0.531 s, one after every
  turn of the worker's loop that ran a job (#347's figures). `write_status` now writes through
  `fsutil.replace_text` (moved there from `arcilogger_ingest.status`, its behaviour unchanged:
  `.<name>.tmp` renamed over the file, LF, no fsync; for monitoring reports only, never for
  evidence). After a crash the file may be empty or hold part of a write; `/system/health` reads
  its jobs as if it were missing, without an error
  (`api/tests/test_system_health.py::test_a_worker_status_a_crash_left_empty_or_half_reads_as_missing`),
  and the next turn writes it again. 5651 asks nothing of the file. The collector's status write
  stays as it is, still unmeasured.

### C5 (sales-readiness audit: the raw-log gap of an upgrade, 2026-12-13)

- **Card 1 gets a fifth fact, `maintenance`** ("Son bakım kesintisi" / "Last maintenance gap";
  Wave 4 contract 2.3.3 lists four). Every upgrade, repair and rollback stops the collector while
  the program files and the rights are replaced, and UDP sent meanwhile is lost. The installer
  appends each stop request (right before `Stop-Service ArciCollector`) and the collector's own
  `listening_since` after the start to `<data root>\state\collector-maintenance.jsonl` (schema 1,
  one line per `stop` / `start`, UTC with milliseconds, a `run` id per installer run; written as
  it happens, so a failed run that swaps back or a run that is cut off keeps its lines). The fact
  shows the newest run ("—" without one, an open stop as "…" with the reason, "kayıt okunamadı"
  for an unreadable file); it never changes the card's tone or reason. Only the installer's three
  modes write the file: a crash, a power cut or a restart by hand is never shown as maintenance.
  A collector that does not report `listening_since` within 30 s of its start leaves the stop
  open with a warning. The collector's status file gains `listening_since` (microseconds, site
  time); the API response models are unchanged (one more element in `facts`).

### #365 (the rule engine's catch-up, 2026-12-14)

- - **W6-A-8: a catch-up evaluates several slices in one transaction.** §2.1.3 step 3 gives every
  slice a transaction of its own. A rule that is behind (after an outage of the worker or the
  database) paid seven round trips per slice for it beyond its own statements: the pool's
  connection check, BEGIN, the statement timeout, the state row `FOR UPDATE`, the lookup of
  `R20-rules:<ID>`, the watermark's `UPDATE` and COMMIT; R01, R04, R11 and R16 (60-s windows, so
  60-s slices) made 20 such transactions of every 20 minutes behind. `engine.run_rule` now
  evaluates up to `BATCH_SLICES` (50) slices in one transaction, each in a savepoint of its own
  (`SAVEPOINT` and `RELEASE`, two round trips), and a transaction that has run `BATCH_SECONDS` (5
  s) commits before its next slice. The statement timeout is set and then the state row locked
  once per transaction, the watermark written once; `R20-rules:<ID>` is looked up after the first
  good slice of each transaction only (only a failing run opens it, and a failing run evaluates no
  further slice). Before each slice the session's objects are expired, so a slice reads what a
  session of its own read. A failing slice rolls back its savepoint alone: the slices before it
  are committed, the failure is recorded as before (`last_error`, `failures`, `R20-rules` after
  `rules.failures_alert`), and the next run evaluates it again. The end of the run (the newest
  input, a condition's cleared keys) stays a transaction of its own. A savepoint takes a
  subtransaction id only when its slice writes, so a catch-up of quiet slices stays well below the
  64 PostgreSQL keeps per transaction in shared memory (past them other sessions' visibility
  checks get slower, never wrong); 5 s bounds how long the console waits for an alert row a
  catch-up has locked. Only the grouping into transactions changes:
  `worker/tests/rules/test_rules_catch_up.py` runs the engine and the engine of before (one
  transaction per slice, kept in the test) over the same backlog, with batches of 50 and of 3 and
  with a slice failing first and midway, and compares every alert, evidence row, alert event and
  `rule_state` row and the job's counts; it pins two round trips per slice beyond the rule's own
  statements. Two differences remain. When a transaction itself fails (the connection is lost),
  its good slices are lost with it and evaluated again by the next run, with that run's moment as
  their alerts' `created_at`; one transaction per slice lost only the slice in progress. And
  `alerts.updated_at`, the database's `now()` of the last write, is the start of the slices'
  transaction, up to 5 s and one slice earlier than the slice's own transaction would have given;
  no job reads it, the alert list shows it and can sort by it. Measured on empty tables, every
  rule 20 minutes behind (108 slices): 1,100 round trips before, 608 after (the engine's
  statements, BEGIN, COMMIT, ROLLBACK and the pool's connection checks). In
  `test_the_service_picks_up_a_weekend_backlog` (220 ticks) the profile's `select.select` calls
  went from 340,267 to 234,277 and `rules.run` from 344.5 s to 324.7 s; the test alone, run back
  to back on the same machine, took 378.9 s before and 339.6 s after. What remains is the rules'
  own statements, about 9 ms per slice under that load (R01, measured alone: 7.6 ms per slice, of
  which planning and execution on the server 0.8 ms; most of the rest is Python building the
  statement and its cache key).
