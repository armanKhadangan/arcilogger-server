"""Application settings stored in the ``settings`` table (JSON values).

:data:`DEFAULT_SETTINGS` is the single list of known keys with their shipped defaults; the seed
step writes them (``updated_by = ':seed'``) and never overwrites a value an administrator changed.
Readers fall back to the default when a row is missing, so code never depends on seeding order.

Values must be **canonical JSON** (RFC 8785 as implemented by ``arcilogger_core.canonical``):
``str``, ``int``, ``bool``, ``None``, lists and objects — **no floats**. Every settings change is
audited with ``{"old": …, "new": …}`` in the hash-chained audit log (spec 8.5), which only accepts
canonical JSON; :func:`set_setting` therefore refuses anything else (use integers such as
percentages instead of fractions).

``updated_by`` is the administrator's user name, or one of the internal authors ``:seed``,
``:system`` and ``:migration``. A ``:`` can never appear in a user name (``users.username`` check),
so a user can never be mistaken for the seed.

An administrator's value goes through :func:`validate_setting`, from the console and from the
web interface alike (``GET/PATCH /settings``, ADR-0014). A refusal is a
:class:`SettingValueError`: the console prints its Turkish text, the web interface shows its
``code`` with ``message_tr`` and ``message_en``. :data:`REAUTH_KEYS` need a recent
re-authentication in the web interface, :data:`LOCKED_KEYS` are changed on the console only;
labels and help texts are in :mod:`arcilogger_db.settings_meta`.
"""

from __future__ import annotations

import copy
import ipaddress
import re
import unicodedata
from collections.abc import Iterable, Mapping
from datetime import date
from itertools import pairwise
from typing import Any, Final

from sqlalchemy import exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from arcilogger_core.canonical import CanonicalJsonError, canonical_json
from arcilogger_core.config import EMAIL_ADDRESS
from arcilogger_db.egress import (
    EgressValueError,
    has_control_characters,
    interface_name_ok,
    validate_egresses,
)
from arcilogger_db.models import ALERT_SEVERITIES, ROLES, PrivacyNoticeAcceptance, Setting

#: Internal authors of ``settings.updated_by`` (never a valid user name).
SEED_AUTHOR: Final = ":seed"
SYSTEM_AUTHOR: Final = ":system"
MIGRATION_AUTHOR: Final = ":migration"

#: The security rules of Wave 6 (spec 11): R01-R19 except R15, which stays a 5651 Temel check
#: (``arcilogger_worker.alerts.r15``). Each has a setting ``rules.<ID>``.
SECURITY_RULE_IDS: Final = tuple(f"R{number:02d}" for number in range(1, 20) if number != 15)
#: Most entries of ``rules.internal_networks`` (contract §2.1.4: lists of at most 200).
MAX_RULE_LIST: Final = 200

#: Every known setting with its shipped default (build specification sections in comments).
DEFAULT_SETTINGS: Final[Mapping[str, Any]] = {
    # 2.3 NAT, ADR-0016 internet exits: one entry per line (direct, ISP NAT, not through the
    # FortiGate, or an internal NAT address that is no internet exit); arcilogger_db.egress.
    # Empty = one implicit double-NAT exit ("double NAT": 5651 lookups by public IP + port can
    # only return ranked candidates). Entered on site, never assumed. It replaces the Wave 2 keys
    # nat.public_ips, nat.wan_transip and lookup.port_hint (revision 0018_nat_egresses).
    "nat.egresses": {},
    # The FortiGate trandisp values a candidate search takes for addresses no exit claims (only
    # "snat" was seen in logs; verify on site).
    "nat.snat_trandisp": ["snat"],
    # 9.5 lookup tolerance (± seconds) and the maximum number of candidates returned.
    "lookup.tolerance_seconds": 60,
    "lookup.max_candidates": 100,
    # 9.3 longest FortiGate session a lookup considers: bounds the time-range scan for sessions
    # that were running at T but logged later (verify against the FortiGate session TTLs).
    "lookup.max_session_seconds": 86400,
    # 14 "5651 lookup < 5 s for a ±60 s window": the API stops a lookup after this many seconds
    # (PostgreSQL statement timeout of the remaining time) and answers 504 lookup_timeout.
    "lookup.timeout_seconds": 5,
    # 9.5 a DNS answer this old (seconds) still links a requested domain to an address.
    "lookup.dns_lookback_seconds": 3600,
    # 9.5 time-stamp the SHA-256 of every official PDF report with the configured [tsa]
    # provider (1 kontör per report with Kamu SM).
    "lookup.report_timestamp": False,
    # ADR-0016 srcmac: the srcintf names whose FortiGate srcmac may name a chain's MAC (low
    # confidence, partial evidence, never a lease; [] = off), and the most IPv4 addresses one
    # srcmac may show within an hour of the moment before it counts as a router's or switch's.
    "lookup.srcmac_interfaces": [],
    "lookup.srcmac_max_ips": 1,
    # 9.1 lease timeline: lease time per DHCP server (default 1 day; a server with shorter
    # leases, e.g. a guest network's, is entered on site: {"<server name>": seconds}) and the
    # factor (x 1.1, as an integer percentage) applied after the last evidence before an open
    # interval times out.
    "lease.default_seconds": 86400,
    "lease.server_seconds": {},
    "lease.timeout_percent": 110,
    # 2.2 "the DHCP server name contains the VLAN": dhcp60 -> 60 (first group = VLAN id).
    "dhcp.server_vlan_regex": r"^dhcp(\d+)$",
    # ADR-0016 FortiGate DHCP as lease evidence. The logid of each DHCP server event that counts
    # and its meaning (the ACK logid is documented, the RELEASE logid derived from the numbering
    # rule; verify on site); {} = FortiGate DHCP records are not used.
    "dhcp.fortigate_logids": {"0100026001": "assigned", "0100026002": "deassigned"},
    # Per logid, the dhcp_msg values its records may carry (case-insensitive); a logid without
    # an entry is not restricted.
    "dhcp.fortigate_dhcp_msgs": {"0100026001": ["Ack"]},
    # The lease time logged in the ACK ends the lease (300-8640000 s; else the times above).
    "dhcp.fortigate_use_logged_lease": True,
    # Traffic does not keep a FortiGate lease open (FortiOS most likely logs renewals).
    "dhcp.fortigate_traffic_extends": False,
    # FortiGate DHCP interfaces whose records are no lease evidence (DHCP over IPsec).
    "dhcp.fortigate_interfaces_excluded": [],
    # Set by the administrator once the record format is verified on site (DEVICE-SETUP 2.4).
    "dhcp.fortigate_format_verified": False,
    # 9.1 ARP-LOG interval of the MikroTik router's scheduler script.
    "arp.interval_seconds": 3600,
    # 9.1 ARP sightings this many seconds after a DHCP release of the same IP+MAC are stale ARP
    # cache entries, not evidence of use (0 switches the rule off; at most arp.interval_seconds).
    "arp.ignore_after_release_seconds": 300,
    # 9.1 infrastructure MAC addresses (routers etc.) excluded from IP-conflict detection.
    "devices.infrastructure_macs": [],
    # 9.2 path of an IEEE OUI listing the administrator placed on the server ("" = no vendor
    # names; ARCILOGGER does not bundle or download the registry, docs/CORRELATION.md).
    "devices.oui_file": "",
    # 9.1 the lease timeline leaves evidence younger than this (seconds) for the next run.
    "worker.leases_lag_seconds": 120,
    # 13 sessions, lockout and passwords.
    "auth.idle_minutes": 15,
    "auth.absolute_hours": 12,
    "auth.lockout_attempts": 5,
    "auth.lockout_minutes": 15,
    "auth.password_min_length": 12,
    "auth.totp_required_roles": ["admin", "auditor"],
    # 3.3 KVKK: version of the privacy notice users must accept.
    "privacy.notice_version": "1",
    # The organisation's own notice text, approved by its counsel, as plain text (Turkish; the
    # English one is optional). Empty: the web app shows its built-in draft, marked as a draft.
    # A change needs a new privacy.notice_version in the same write (check_settings_together),
    # so everyone accepts the new text again. ARCILOGGER ships no text here.
    "privacy.notice_text_tr": "",
    "privacy.notice_text_en": "",
    # 8.1 evidence packages are kept 30 days.
    "evidence.keep_days": 30,
    # 13 "rate limits on exports", 14 disk sizing: limits on evidence package requests
    # (arcilogger_api.evidence_limits; docs/KANIT-PAKETI.md). Packages share the data disk with
    # the spool and the vault, so a request is refused before it is queued when it would pass a
    # limit. Starting values, not measured facts: adjust them on site to the disk size.
    "evidence.max_unfinished_per_user": 2,
    "evidence.max_unfinished_total": 5,
    "evidence.max_requests_per_hour": 10,
    # Free space that must remain after the package and every waiting one: this percentage of
    # the data disk, at least evidence.min_free_gb GiB (integers: settings are canonical JSON).
    "evidence.min_free_percent": 10,
    "evidence.min_free_gb": 20,
    # Largest total size of exports\ (GiB).
    "evidence.exports_max_gb": 100,
    # 7.3 the database keeps less than the vault: the last 30 days of log rows (owner decision
    # 2026-11-02, Wave 5 contract G1; was 400). The worker job db.window drops older days; an
    # older day comes back from the sealed vault on request (archive reload, G4).
    "db.retention_days": 30,
    # G4: days reloaded from the vault stay this many days after their reload is ready, then
    # the window job drops them again (they bring personal data back into the database, KVKK).
    "db.reload_keep_days": 7,
    # --- Area E: alerts (spec 11 R15/R20) and their e-mail (docs/ALERTS.md, ADR-0010) ---------
    # Who gets alert e-mails and which; the SMTP connection itself is [smtp] in arcilogger.toml
    # (password: secret smtp.password). Starting values, not measured facts (ASSUMPTIONS E1-E6).
    "alerts.email_recipients": [],
    "alerts.email_min_severity": "high",
    "alerts.email_max_per_hour": 20,
    # Alerts raised within this many seconds go into one e-mail (0: each run sends at once).
    "alerts.email_digest_seconds": 300,
    "alerts.email_resolved": True,
    # Link in the e-mails; "" = https://<[collector] bind> when that is the server's own
    # address, else the worker's fallback (arcilogger_worker.alerts.notify.web_base_url).
    "alerts.web_base_url": "",
    # R15 log source silent: no alert this long after the worker or a source row started, and
    # a configured source that never sent alerts this long after its row was created.
    "alerts.r15_startup_grace_minutes": 15,
    "alerts.r15_never_seen_minutes": 60,
    # R20 system checks (every 5 minutes).
    "alerts.disk_used_percent": 80,
    "alerts.seal_overdue_hour": 9,
    "alerts.replica_stale_hours": 48,
    "alerts.parse_failure_percent": 1,
    "alerts.parse_min_messages": 1000,
    "alerts.source_clock_limit_seconds": 120,
    "alerts.job_failures": 3,
    "alerts.backup_stale_hours": 36,
    "alerts.backup_missing_hours": 48,
    # Content-filter evidence (Uyum Durumu card 7, R20-filter; Wave 4 contract 2.4, owner
    # question Q10): the ISO weekdays on which FortiGate web or DNS filter records are expected
    # (every day), whether the days of usage.holidays are left out, and the longest time (hours)
    # without such a record on expected days.
    "alerts.filter_days": [1, 2, 3, 4, 5, 6, 7],
    "alerts.filter_skip_holidays": True,
    "alerts.filter_quiet_hours": 24,
    # --- Area U: usage analytics (spec 10, docs/KULLANIM.md, ADR-0011) ------------------------
    # Starting values of spec 10.2-10.4, not measured facts (ASSUMPTIONS U1-U12). Every number
    # the rollups produce is an estimate; a changed value applies to the days rebuilt after it
    # (the last usage.auto_rebuild_days days automatically, older ones with a manual rebuild).
    # A minute counts as active with at least this much non-background traffic (bytes).
    "usage.active_bytes_threshold": 2048,
    # Sessions with less traffic in total (sent + received bytes) are background traffic.
    "usage.background_session_bytes": 2048,
    # A DNS answer this old (seconds) still names a session's destination (spec 10.2 step 3).
    "usage.dns_window_seconds": 600,
    # Logs this long (seconds) after the end of a day still count for it (sessions that run
    # over midnight), and filter logs this long before its start still name its sessions.
    "usage.session_overlap_seconds": 1800,
    # Background traffic (spec 10.3): host name patterns (a "*.x" pattern also matches "x"),
    # FortiGate application categories (only for sessions without a host name) and ports.
    # Shipped: operating system services, certificate checks and the update hosts of the two
    # supported log sources (FortiGate, MikroTik); the administrator adds the update and cloud
    # hosts of the organisation's own products (IP phone system, antivirus, …).
    "usage.background_domains": [
        "*.windowsupdate.com",
        "*.update.microsoft.com",
        "*.events.data.microsoft.com",
        "*.push.apple.com",
        "*.icloud.com",
        "*.googleapis.com",
        "ocsp*.*",
        "crl*.*",
        "*.fortiguard.net",
        "*.fortinet.net",
        "upgrade.mikrotik.com",
        "download.mikrotik.com",
    ],
    "usage.background_appcats": ["Update", "Network.Service"],
    "usage.background_ports": [53, 123, 853],
    # Work hours (ISO weekdays 1 = Monday, local time "HH:MM", end exclusive); everything else
    # and the holidays is "mesai dışı". Optional (W5-K): "breaks" [{"start", "end"}] inside the
    # day ("mola", neither work nor off hours) and "by_day" {"6": {"start", "end", "breaks"?}}
    # replacing one work day's hours (an entry without "breaks" has none).
    "usage.work_hours": {"days": [1, 2, 3, 4, 5], "start": "08:00", "end": "18:00"},
    # Holidays: "MM-DD" every year (only the fixed-date national holidays of Türkiye are
    # shipped) or "YYYY-MM-DD" once — the religious holidays move every year: the administrator
    # enters their dates.
    "usage.holidays": ["01-01", "04-23", "05-01", "05-19", "07-15", "08-30", "10-29"],
    # A newer public_suffix_list.dat placed on the server ("" = the list bundled with the
    # publicsuffixlist package); never downloaded. Private suffixes (github.io, …) only when on.
    "usage.psl_file": "",
    "usage.psl_private_suffixes": False,
    # Days (before today) the worker rebuilds by itself when what they were computed from
    # changed (device assignments, leases, late logs, these settings).
    "usage.auto_rebuild_days": 7,
    # Rollups older than this are deleted (the logs themselves stay db.retention_days).
    "usage.retention_days": 400,
    # Kept per subject and day: newest URLs and blocked attempts.
    "usage.urls_per_day": 1000,
    "usage.blocked_per_day": 5000,
    # Owner decision 2026-10-20: names for every role that may see usage. Only when this is on,
    # viewers with usage.anonymous but without usage.person see pseudonyms.
    "usage.pseudonymize_anonymous_role": False,
    # Report "notable changes": at least this change against the 7-day average, and at least
    # this much time (seconds) or volume (bytes) on one side.
    "usage.change_min_percent": 50,
    "usage.change_min_seconds": 3600,
    "usage.change_min_bytes": 1073741824,
    # --- Area R: scheduled usage reports (docs/KULLANIM-RAPORLARI.md, ADR-0012) ----------------
    # The schedules themselves are rows of report_schedules (Raporlar page, /api/v1/reports).
    # Report files in exports/usage-reports/ are deleted after this many days (the run rows and
    # their SHA-256 stay).
    "reports.keep_days": 400,
    # Attachments larger than this in total (MiB) are left out of the e-mail, which then links
    # to the download on the Raporlar page instead (many mail servers refuse ~20-25 MB).
    "reports.max_attachment_mb": 15,
    # After the worker was stopped: run a missed schedule once, for its newest occurrence
    # (false: skip occurrences more than 30 minutes late).
    "reports.catch_up": True,
    # --- Search (Arama) and live tail (Canlı Akış) (ADR-0015, docs/ARAMA.md) -----------------
    # Starting values, not measured facts: they keep one search or stream from competing with
    # ingest on the one server. Read per request (the live hub when a stream opens).
    # Longest time range of one search (days, device time).
    "search.max_days": 31,
    # Largest page a search request may ask for (the web interface asks for 100).
    "search.page_size_max": 500,
    # Time budget of one request for rows, and for its statistics (milliseconds): the scan then
    # stops and answers what it found so far (``complete: false``).
    "search.request_budget_ms": 4000,
    "search.stats_budget_ms": 8000,
    # Facets counted directly look at the newest this many matches at most.
    "search.facet_sample_rows": 100000,
    # Search, page, statistics, evidence and export requests running at once in the API (keep
    # it at the database pool size minus 2), and new searches per user and minute.
    "search.max_concurrent": 3,
    "search.runs_per_minute": 30,
    # Export: most rows of one file, most files per user and hour, longest build (seconds).
    "search.export_max_rows": 100000,
    "search.export_max_per_hour": 10,
    "search.export_budget_seconds": 120,
    # Saved searches per user (personal only).
    "search.saved_max_per_user": 100,
    # Live tail: open streams on the server and per user, lines a second shown per stream,
    # lines a second the server parses for all streams, lines kept for a resume, minutes before
    # an unattended stream stops, and lines shown at once when a stream opens.
    "live.max_streams_total": 4,
    "live.max_streams_per_user": 2,
    "live.max_lines_per_second": 100,
    "live.parse_lines_per_second": 1000,
    "live.buffer_lines": 5000,
    "live.max_minutes": 60,
    "live.backfill_lines": 50,
    # --- Security rules R01-R19 (Wave 6 contract §2.1.4, worker job rules.run) ---------------
    # Edited on Ayarlar -> Güvenlik kuralları (PUT /api/v1/rules/{id}), not on the generic
    # settings page (settings_meta.EDITED_ELSEWHERE). Starting values, not measured facts.
    # Data younger than this (seconds) is left for the next run (late rows still arrive).
    "rules.lag_seconds": 120,
    # Largest receive-time slice evaluated in one transaction (seconds).
    "rules.max_slice_seconds": 600,
    # A backlog older than this (hours) is skipped and recorded (rule_state.skipped_until).
    "rules.max_catch_up_hours": 24,
    # statement_timeout of one slice (seconds).
    "rules.statement_timeout_seconds": 20,
    # Failed slices of one rule in a row before the system alert R20-rules.
    "rules.failures_alert": 3,
    # Evidence rows (references to log rows) kept per alert.
    "rules.evidence_max": 20,
    # A rule's data status is "no_data" when none of its inputs had a row for this long (hours).
    "rules.no_data_hours": 24,
    # Device time may be this far (seconds) from receive time; bounds the partitions a rule reads.
    "rules.max_device_skew_seconds": 3600,
    # "İç adres" for every rule (RFC 1918 by default).
    "rules.internal_networks": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"],
    # statement_timeout of a "Son 24 saatte dene" trial run (seconds).
    "rules.dry_run_timeout_seconds": 30,
    # The overrides of one rule, only what differs from its registry defaults:
    # {"enabled", "severity", "window_seconds", "cooldown_seconds", "actions": {"email",
    # "webhook"}, "params": {...}}; validated by arcilogger_worker.rules.settings.
    **{f"rules.{rule}": {} for rule in SECURITY_RULE_IDS},
}


def get_setting(session: Session, key: str, default: Any = None) -> Any:
    """Value of ``key``; the shipped default (or ``default``) when the row is missing."""
    value = session.scalar(select(Setting.value).where(Setting.key == key))
    if value is not None:
        return value
    if key in DEFAULT_SETTINGS:
        return copy.deepcopy(DEFAULT_SETTINGS[key])
    return default


def get_settings(
    session: Session, *, prefix: str | None = None, keys: Iterable[str] | None = None
) -> dict[str, Any]:
    """Several settings at once (defaults merged in), filtered by ``prefix`` or ``keys``."""
    wanted = set(keys) if keys is not None else None

    def selected(key: str) -> bool:
        if wanted is not None and key not in wanted:
            return False
        return prefix is None or key.startswith(prefix)

    result = {k: copy.deepcopy(v) for k, v in DEFAULT_SETTINGS.items() if selected(k)}
    query = select(Setting.key, Setting.value)
    if prefix is not None:
        query = query.where(Setting.key.startswith(prefix, autoescape=True))
    if wanted is not None:
        query = query.where(Setting.key.in_(sorted(wanted)))
    for key, value in session.execute(query):
        result[key] = value
    return result


#: Why a value is refused (``SettingValueError.code``) -> (Turkish, English) for the web
#: interface, Turkish first; ``{…}`` are filled from the setting's rules (bounds, limits, names),
#: never from the value given, so a text never repeats what was submitted.
SETTING_ERRORS: Final[Mapping[str, tuple[str, str]]] = {
    "setting_unknown": ("Bilinmeyen ayar.", "Unknown setting."),
    "setting_type": (
        "Değer türü yanlış: {expected_tr} bekleniyor.",
        "Wrong type of value: {expected_en} expected.",
    ),
    "setting_not_canonical": (
        "Değer denetim kaydına tam olarak yazılamaz (ondalıklı sayı kullanmayın).",
        "The value cannot be recorded exactly in the audit log (do not use decimal numbers).",
    ),
    "setting_below_minimum": ("En az {low} olmalı.", "Must be at least {low}."),
    "setting_out_of_range": (
        "{low} ile {high} arasında olmalı.",
        "Must be between {low} and {high}.",
    ),
    "setting_mac_invalid": ("Geçersiz MAC adresi.", "Invalid MAC address."),
    "setting_role_unknown": (
        "Bilinmeyen rol; geçerli roller: {roles}.",
        "Unknown role; the valid roles are {roles}.",
    ),
    "setting_totp_required": (
        "{roles} rolleri için iki adımlı doğrulama (TOTP) zorunludur (şartname 13): listeye rol "
        "eklenebilir, bu roller çıkarılamaz.",
        "Two-step verification (TOTP) is mandatory for the {roles} roles (specification 13): "
        "roles may be added, these cannot be removed.",
    ),
    "setting_regex_invalid": ("Geçersiz düzenli ifade.", "Invalid regular expression."),
    "setting_regex_group": (
        "İlk grup VLAN numarasını yakalamalı, ör. ^dhcp(\\d+)$.",
        "The first group must capture the VLAN number, e.g. ^dhcp(\\d+)$.",
    ),
    "setting_lease_seconds": (
        "Her DHCP sunucusu için 60 ile 604800 saniye (7 gün) arasında bir süre gerekir.",
        "Each DHCP server needs a time between 60 and 604800 seconds (7 days).",
    ),
    "setting_arp_grace_above_interval": (
        "ARP kaydı aralığından (arp.interval_seconds) uzun olamaz.",
        "Cannot be longer than the ARP log interval (arp.interval_seconds).",
    ),
    "setting_arp_interval_below_grace": (
        "Bırakmadan sonra ARP'yi yok sayma süresinden (arp.ignore_after_release_seconds) kısa "
        "olamaz; o süreyi de kısaltın.",
        "Cannot be shorter than the time ARP is ignored after a release "
        "(arp.ignore_after_release_seconds); shorten that one too.",
    ),
    "setting_empty": ("Boş olamaz.", "Cannot be empty."),
    "setting_text_too_long": (
        "En çok {limit} karakter olabilir.",
        "At most {limit} characters are allowed.",
    ),
    "setting_text_characters": (
        "Metin kontrol karakteri ya da yön değiştiren biçim karakteri içeremez (satır sonu ve "
        "sekme kullanılabilir).",
        "The text cannot contain control characters or direction-changing format characters "
        "(line breaks and tabs are allowed).",
    ),
    # The KVKK privacy notice text (check_settings_together, PRIVACY_NOTICE_CODES).
    "setting_notice_version_required": (
        "Aydınlatma metni değiştiğinde aynı kayıtta aydınlatma metni sürümünü de "
        "(privacy.notice_version) henüz kimsenin kabul etmediği yeni bir sürüme değiştirin; "
        "böylece herkes yeni metni yeniden kabul eder.",
        "When the privacy notice text changes, change the privacy notice version "
        "(privacy.notice_version) in the same save to a new version nobody accepted yet, so that "
        "everyone accepts the new text again.",
    ),
    "setting_notice_version_used": (
        "Bu sürüm daha önce kullanıcılar tarafından kabul edildi; o kabul başka bir metin içindi. "
        "Yeni bir sürüm girin.",
        "Users already accepted this version; that acceptance was for another text. Enter a new "
        "version.",
    ),
    "setting_notice_text_tr_required": (
        "İngilizce aydınlatma metni yalnızca Türkçe metinle birlikte kaydedilebilir.",
        "The English privacy notice text can only be stored together with the Turkish one.",
    ),
    "setting_email_invalid": ("Geçersiz e-posta adresi.", "Invalid e-mail address."),
    "setting_too_many": ("En çok {limit} öğe girilebilir.", "At most {limit} items are allowed."),
    "setting_network_invalid": (
        "Her satır CIDR biçiminde bir ağ olmalı, ör. 10.0.0.0/8.",
        "Each line must be a network in CIDR form, e.g. 10.0.0.0/8.",
    ),
    "setting_severity_invalid": (
        "Önem derecesi {severities} değerlerinden biri olmalı.",
        "The severity must be one of {severities}.",
    ),
    "setting_url_invalid": (
        "https:// ile başlayan bir sunucu adresi girin, ör. https://172.20.10.5 (boş: "
        "yapılandırmadan).",
        "Enter a server address starting with https://, e.g. https://172.20.10.5 (empty: from "
        "the configuration).",
    ),
    "setting_domain_pattern_invalid": (
        "Geçersiz alan adı kalıbı (ör. *.example.com).",
        "Invalid host name pattern (e.g. *.example.com).",
    ),
    "setting_appcat_invalid": (
        "Geçersiz uygulama kategorisi (boş ya da 100 karakterden uzun).",
        "Invalid application category (empty or longer than 100 characters).",
    ),
    "setting_ports_invalid": (
        "1-65535 arası port numaraları bekleniyor.",
        "Port numbers from 1 to 65535 expected.",
    ),
    "setting_work_hours_fields": (
        "days, start ve end alanları bekleniyor (breaks ve by_day isteğe bağlı).",
        "The fields days, start and end are expected (breaks and by_day are optional).",
    ),
    "setting_work_hours_days": (
        "Günler 1 (Pazartesi) - 7 (Pazar) arası gün numaraları olmalı.",
        "The days must be day numbers from 1 (Monday) to 7 (Sunday).",
    ),
    "setting_work_hours_time": (
        "Başlangıç ve bitiş SS:DD biçiminde olmalı (ör. 08:00).",
        "Start and end must be given as HH:MM (e.g. 08:00).",
    ),
    "setting_work_hours_order": (
        "Mesai başlangıcı bitişten önce olmalı (gece vardiyası yok).",
        "Work hours must start before they end (no night shift).",
    ),
    "setting_work_hours_breaks": (
        "Molalar SS:DD biçiminde, en az 5 dakika, mesai saatleri içinde, birbiriyle çakışmayan ve "
        "günde en çok 6 tane olmalı.",
        "Breaks must be given as HH:MM, last at least 5 minutes, lie inside the work hours, not "
        "overlap, and number at most 6 a day.",
    ),
    "setting_work_hours_by_day": (
        "Gün bazında saatler yalnız çalışma günleri (1 = Pazartesi … 7 = Pazar) için, başlangıç, "
        "bitiş ve isteğe bağlı molalarla girilir.",
        "Hours per weekday are given only for work days (1 = Monday … 7 = Sunday), with start, "
        "end and optional breaks.",
    ),
    "setting_holiday_invalid": (
        "Geçersiz tarih (AA-GG ya da YYYY-AA-GG).",
        "Invalid date (MM-DD or YYYY-MM-DD).",
    ),
    # ADR-0016: FortiGate DHCP evidence, srcmac and the internet exits (arcilogger_db.egress).
    "setting_logid_invalid": (
        "logid 10 rakamdan oluşmalı ve anlamı assigned ya da deassigned olmalı (en çok 16 kayıt).",
        "A logid has 10 digits and its meaning is assigned or deassigned (at most 16 entries).",
    ),
    "setting_dhcp_msg_invalid": (
        "Her logid 10 rakamdan oluşmalı; değeri 1-8 ileti türünden (her biri 1-32 karakter, "
        "kontrol karakteri yok) oluşan bir liste olmalı.",
        "Each logid has 10 digits; its value is a list of 1-8 message types (each 1-32 "
        "characters, no control characters).",
    ),
    "setting_interface_invalid": (
        "Arayüz adı 1-35 karakter olmalı; kontrol karakteri ve baş/son boşluk içeremez.",
        "An interface name has 1-35 characters, without control characters or leading/trailing "
        "spaces.",
    ),
    "setting_trandisp_invalid": (
        "trandisp değerleri küçük harfle başlamalı (en çok 16 karakter); liste boş olamaz, en "
        "çok 8 değer.",
        "trandisp values start with a lower-case letter (at most 16 characters); the list cannot "
        "be empty, at most 8 values.",
    ),
    "setting_egress_name": (
        "Çıkış adı küçük harf, rakam ve tire içermeli (en çok 32 karakter), ör. hat-1.",
        "An exit name has lower-case letters, digits and hyphens (at most 32 characters), e.g. "
        "hat-1.",
    ),
    "setting_egress_field": (
        "Çıkışta bilinmeyen ya da eksik bir alan var; alanlar: label, mode (zorunlu), public, "
        "public_dynamic, transips, interfaces, port_preservation.",
        "An exit has an unknown or missing field; the fields are label, mode (required), public, "
        "public_dynamic, transips, interfaces, port_preservation.",
    ),
    "setting_egress_dynamic": (
        '"Genel IP değişebilir" yalnızca servis sağlayıcı NAT\'ı olan çıkışlarda seçilebilir.',
        '"Public IP may change" can only be chosen for an ISP NAT exit.',
    ),
    "setting_egress_mode": (
        "NAT türü direct, isp_nat, not_logged ya da internal olmalı.",
        "The NAT type must be direct, isp_nat, not_logged or internal.",
    ),
    "setting_egress_label": (
        "Açıklama en çok 64 karakter olabilir ve kontrol karakteri içeremez.",
        "A label has at most 64 characters and no control characters.",
    ),
    "setting_egress_address": (
        "Geçersiz adres: IPv4 adresi ya da en az /24 bir IPv4 ağı bekleniyor (ağ adresi, ör. "
        "203.0.113.208/29).",
        "Invalid address: an IPv4 address or an IPv4 network of at least /24 is expected (the "
        "network address, e.g. 203.0.113.208/29).",
    ),
    "setting_ipv6_not_supported": (
        "IPv6 adresleri bu sürümde desteklenmiyor.",
        "IPv6 addresses are not supported in this version.",
    ),
    "setting_egress_overlap": (
        "Bir genel adres ya da NAT adresi iki çıkışta birden olamaz; aynı transip yalnızca iki "
        "çıkışın arayüzleri ayrıysa kullanılabilir.",
        "A public or NAT address cannot be in two exits; the same transip is allowed only when "
        "the two exits have separate interfaces.",
    ),
    "setting_egress_direct": (
        "Doğrudan çıkış en az bir genel adres ister; transip girilmez (FortiGate genel adresi "
        "kendisi kullanır) ve port koruma 'unknown' kalır.",
        "A direct exit needs at least one public address; it has no transip (the FortiGate uses "
        "the public address itself) and port preservation stays 'unknown'.",
    ),
    "setting_egress_not_logged": (
        "FortiGate'ten geçmeyen çıkışa yalnızca genel adres ve açıklama girilir.",
        "An exit that does not pass the FortiGate has only public addresses and a label.",
    ),
    "setting_egress_internal": (
        "İnternet çıkışı olmayan NAT tanımına yalnızca NAT adresleri (en az bir), arayüzler ve "
        "açıklama girilir.",
        "An exit that is not an internet exit has only NAT addresses (at least one), interfaces "
        "and a label.",
    ),
    "setting_egress_port_preservation": (
        "Port koruma unknown, preserved ya da not_preserved olmalı.",
        "Port preservation must be unknown, preserved or not_preserved.",
    ),
    "setting_egress_catch_all": (
        "NAT adresi boş (tanımsız adresleri kapsayan) en çok bir çıkış olabilir.",
        "At most one exit may have no NAT address (the one that covers unclaimed addresses).",
    ),
    "setting_egress_public_private": (
        "Genel adres özel (RFC 1918), paylaşılan (RFC 6598) ya da ayrılmış bir adres olamaz; "
        "FortiGate'in servis sağlayıcı yönlendiricisinin arkasındaki adresini servis sağlayıcı "
        "NAT'ı çıkışının NAT adresi olarak girin.",
        "A public address cannot be a private (RFC 1918), shared (RFC 6598) or reserved address; "
        "enter the FortiGate's address behind the ISP router as the NAT address of an ISP NAT "
        "exit.",
    ),
    "setting_egress_isp_nat_direct": (
        "NAT adresi genel adresiyle aynı olan hat doğrudandır: türünü Doğrudan yapın.",
        "A line whose NAT address is its public address is direct: set its type to Direct.",
    ),
}


class SettingValueError(ValueError):
    """A value :func:`validate_setting` refuses for ``key``.

    ``str(exc)`` is the console's Turkish text (``arcilogger-db settings set``): it names the key
    and may repeat the value given. ``code``, ``message_tr`` and ``message_en`` are what the web
    interface shows next to the field (``PATCH /settings``: 422 ``setting_invalid`` with
    ``details[{key, code, message_tr, message_en}]``, contract 2.13); they never repeat a
    submitted value (:data:`SETTING_ERRORS`).
    """

    def __init__(self, key: str, code: str, text: str, **facts: Any) -> None:
        super().__init__(text)
        message_tr, message_en = SETTING_ERRORS[code]
        self.key = key
        self.code = code
        self.message_tr = message_tr.format(**facts)
        self.message_en = message_en.format(**facts)


def check_setting_value(key: str, value: Any) -> None:
    """:class:`SettingValueError` unless ``value`` can be stored **and audited** (canonical
    JSON)."""
    try:
        canonical_json(value)
    except CanonicalJsonError as exc:
        raise SettingValueError(
            key, "setting_not_canonical", f"setting {key}: value cannot be audited exactly: {exc}"
        ) from exc


# -- changes from the web interface (ADR-0014, contract 2.13) -------------------------------------

#: Keys whose change needs a recent re-authentication in the web interface (``PATCH /settings``,
#: ``POST /settings/{key}/reset``): sessions, passwords and privacy, how long personal data and
#: evidence copies are kept, and who gets which alert e-mails (a stolen session cannot silence
#: the alerts).
REAUTH_KEYS: Final[frozenset[str]] = frozenset(
    {key for key in DEFAULT_SETTINGS if key.startswith(("auth.", "privacy."))}
    | {
        "db.retention_days",
        "db.reload_keep_days",
        "usage.retention_days",
        "reports.keep_days",
        "evidence.keep_days",
        "usage.pseudonymize_anonymous_role",
        "alerts.email_recipients",
        "alerts.email_min_severity",
    }
)
#: Keys the web interface shows but never changes: paths of files on the server. The console
#: (``arcilogger-db settings set``) still changes them.
LOCKED_KEYS: Final[frozenset[str]] = frozenset({"devices.oui_file", "usage.psl_file"})


# -- validation of administrator changes ----------------------------------------------------------

#: Smallest (and largest) accepted value of integer settings; other integers must be >= 0.
#: The ``auth.*`` bounds keep the spec 13 protections in force (a session idle timeout, an
#: absolute session limit, an account lockout, passwords of at least 12 characters): a typing
#: error or a careless value cannot switch them off. The upper bounds are conservative choices,
#: not spec values; widen them in code after an owner decision.
INTEGER_RANGES: Final[Mapping[str, tuple[int, int | None]]] = {
    "lookup.tolerance_seconds": (0, 3600),
    "lookup.max_candidates": (1, 10_000),
    "lookup.timeout_seconds": (1, 300),
    "lookup.srcmac_max_ips": (1, 16),
    # #126: the days a 5651 lookup reads (arcilogger_worker.lookup.days) grow with the tolerance
    # and the longest session (both before and after the moment), the DNS look-back and the
    # longest lease timeout or ARP grace (lease or ARP interval x percent). These bounds keep
    # them within one archive reload (14 days, archive_reload_too_large) for every accepted
    # value: 2 x (1 h + 2 d + 1 min) + 7 d x 125 % stays under 13 days, which touch at most 14
    # site days (worker/tests/test_lookup_reach.py). 7 days is FortiOS's default lease-time
    # (DEVICE-SETUP.md section 2.4), and each server of lease.server_seconds has the same bounds.
    "lookup.max_session_seconds": (60, 172_800),
    "lookup.dns_lookback_seconds": (0, 604_800),
    "lease.default_seconds": (60, 604_800),
    "lease.timeout_percent": (100, 125),
    "arp.interval_seconds": (60, 604_800),
    "worker.leases_lag_seconds": (0, 86400),
    "auth.idle_minutes": (1, 120),
    "auth.absolute_hours": (1, 24),
    "auth.lockout_attempts": (1, 20),
    "auth.lockout_minutes": (1, 1440),
    "auth.password_min_length": (12, 128),
    "evidence.keep_days": (1, None),
    "evidence.max_unfinished_per_user": (1, None),
    "evidence.max_unfinished_total": (1, None),
    "evidence.max_requests_per_hour": (1, None),
    "evidence.min_free_percent": (0, 99),
    "evidence.exports_max_gb": (1, None),
    # G1: at least a week; the window job never drops a day that is not sealed yet anyway.
    "db.retention_days": (7, None),
    "db.reload_keep_days": (1, 30),
    # Area E (alerts): a value that would switch a check or the e-mail off is not accepted.
    "alerts.email_max_per_hour": (1, 1000),
    "alerts.email_digest_seconds": (0, 3600),
    "alerts.r15_startup_grace_minutes": (0, 1440),
    "alerts.r15_never_seen_minutes": (1, 10_080),
    "alerts.disk_used_percent": (50, 99),
    "alerts.seal_overdue_hour": (1, 23),
    "alerts.replica_stale_hours": (1, 720),
    "alerts.parse_failure_percent": (1, 100),
    "alerts.parse_min_messages": (1, None),
    "alerts.source_clock_limit_seconds": (30, 86_400),
    "alerts.job_failures": (1, 100),
    "alerts.backup_stale_hours": (1, 720),
    "alerts.backup_missing_hours": (1, 720),
    "alerts.filter_quiet_hours": (6, 168),
    # Area U (usage analytics).
    "usage.active_bytes_threshold": (1, 1_000_000_000),
    "usage.background_session_bytes": (0, 1_000_000_000),
    "usage.dns_window_seconds": (0, 86_400),
    "usage.session_overlap_seconds": (0, 86_400),
    "usage.auto_rebuild_days": (0, 62),
    "usage.retention_days": (1, None),
    "usage.urls_per_day": (0, 100_000),
    "usage.blocked_per_day": (0, 100_000),
    "usage.change_min_percent": (1, 10_000),
    # Area R (usage reports).
    "reports.keep_days": (1, None),
    "reports.max_attachment_mb": (1, 100),
    # Search and live tail (ADR-0015): no value switches a limit or a budget off.
    "search.max_days": (1, 92),
    "search.page_size_max": (50, 1000),
    "search.request_budget_ms": (500, 30_000),
    "search.stats_budget_ms": (1000, 60_000),
    "search.facet_sample_rows": (1000, 1_000_000),
    "search.max_concurrent": (1, 10),
    "search.runs_per_minute": (1, 600),
    "search.export_max_rows": (1, 1_000_000),
    "search.export_max_per_hour": (1, 100),
    "search.export_budget_seconds": (10, 900),
    "search.saved_max_per_user": (1, 1000),
    "live.max_streams_total": (1, 20),
    "live.max_streams_per_user": (1, 10),
    "live.max_lines_per_second": (10, 500),
    "live.parse_lines_per_second": (50, 10_000),
    "live.buffer_lines": (500, 50_000),
    "live.max_minutes": (5, 480),
    "live.backfill_lines": (0, 200),
    # Security rules (Wave 6 §2.1.4): conservative bounds, not spec values; none switches the
    # engine's limits off.
    "rules.lag_seconds": (30, 3600),
    "rules.max_slice_seconds": (60, 3600),
    "rules.max_catch_up_hours": (1, 168),
    "rules.statement_timeout_seconds": (1, 300),
    "rules.failures_alert": (1, 100),
    "rules.evidence_max": (1, 100),
    "rules.no_data_hours": (1, 720),
    "rules.max_device_skew_seconds": (0, 86_400),
    "rules.dry_run_timeout_seconds": (5, 300),
}
#: The bounds of each server's lease time in ``lease.server_seconds``: those of
#: ``lease.default_seconds`` (#126, above).
LEASE_SERVER_SECONDS: Final = INTEGER_RANGES["lease.default_seconds"]
#: Area E: most addresses ``alerts.email_recipients`` may list.
MAX_EMAIL_RECIPIENTS: Final = 20
#: Area E: the alert severities, lowest first (``alerts.email_min_severity``).
ALERT_SEVERITY_ORDER: Final = ALERT_SEVERITIES
_EMAIL = re.compile(EMAIL_ADDRESS)
_WEB_URL = re.compile(
    r"^https://[A-Za-z0-9.\-\[\]:]{1,255}(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~/-]*)?$"
)
#: Roles a setting may name (``users.role``; :data:`arcilogger_db.models.ROLES`).
_ROLES: Final = ROLES
#: Roles for which spec 13 makes the second factor mandatory: ``auth.totp_required_roles`` may
#: add roles, never drop these.
TOTP_MANDATORY_ROLES: Final = ("admin", "auditor")
_MAC_DIGITS = re.compile(r"^[0-9a-f]{12}$")
_TYPE_NAMES: Final[Mapping[type, str]] = {
    bool: "true/false",
    int: "tam sayı",
    str: "metin",
    list: "liste",
    dict: "nesne",
    float: "ondalıklı sayı",
    type(None): "null",
}
#: The English names of :data:`_TYPE_NAMES` (``SettingValueError.message_en``).
_TYPE_NAMES_EN: Final[Mapping[type, str]] = {
    bool: "true/false",
    int: "an integer",
    str: "a text",
    list: "a list",
    dict: "an object",
}


#: Integer settings that may not be longer than another one -> the key that bounds them, with the
#: codes of :data:`SETTING_ERRORS` for a change of either key: the lease timeline ignores ARP
#: sightings after a release for at most one ARP interval (CORRELATION §1), so a longer grace would
#: stop the lease job on every run.
AT_MOST_SETTINGS: Final[Mapping[str, tuple[str, str, str]]] = {
    "arp.ignore_after_release_seconds": (
        "arp.interval_seconds",
        "setting_arp_grace_above_interval",
        "setting_arp_interval_below_grace",
    ),
}
_RULE_KEYS: Final = frozenset(
    set(AT_MOST_SETTINGS) | {bound for bound, *_ in AT_MOST_SETTINGS.values()}
)
#: pg_advisory_xact_lock key ("ARCISETR" as a signed 64-bit integer) of the rules between keys.
RULES_LOCK_KEY: Final = int.from_bytes(b"ARCISETR", "big") - 2**63
#: The KVKK notice (finding E3): its version, the organisation's own text in Turkish and English
#: (plain text, at most this many characters each) and the codes of the rules between them
#: (:func:`_check_privacy_notice`).
PRIVACY_VERSION_KEY: Final = "privacy.notice_version"
PRIVACY_NOTICE_TEXT_KEYS: Final = ("privacy.notice_text_tr", "privacy.notice_text_en")
PRIVACY_NOTICE_TEXT_MAX: Final = 20_000
PRIVACY_NOTICE_CODES: Final = (
    "setting_notice_version_required",
    "setting_notice_version_used",
    "setting_notice_text_tr_required",
)
#: Bidirectional embedding, override and isolate characters and the direction marks: they can
#: make a text read differently from what is stored ("Trojan source"); a notice needs none.
_DIRECTION_CHARACTERS: Final = frozenset(
    "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)


def check_settings_together(session: Session, values: Mapping[str, Any]) -> list[SettingValueError]:
    """The rules between keys (:data:`AT_MOST_SETTINGS`, and those of the privacy notice:
    :func:`_check_privacy_notice`) that the validated ``values`` of one write break together with
    the stored settings: one :class:`SettingValueError` for each key of a broken rule that
    ``values`` changes, an empty list when none. A key ``values`` does not change counts with its
    stored value (or the shipped default); one that is not an integer (written around the
    validator) breaks no rule here.

    A write that changes a key of a rule first takes :data:`RULES_LOCK_KEY` for the rest of the
    caller's transaction, so two writes of the two keys at once (each would pass against the
    other's old value) are checked one after the other."""
    errors: list[SettingValueError] = _check_privacy_notice(session, values)
    if any(key in values for key in _RULE_KEYS):
        session.execute(select(func.pg_advisory_xact_lock(RULES_LOCK_KEY)))
    for key, (bound, key_code, bound_code) in AT_MOST_SETTINGS.items():
        if key not in values and bound not in values:
            continue
        value = values[key] if key in values else get_setting(session, key)
        limit = values[bound] if bound in values else get_setting(session, bound)
        if not (_integer(value) and _integer(limit)) or value <= limit:
            continue
        if key in values:
            errors.append(SettingValueError(key, key_code, f"{key}: en çok {bound} kadar olabilir"))
        if bound in values:
            errors.append(
                SettingValueError(bound, bound_code, f"{bound}: en az {key} kadar olmalı")
            )
    return errors


def _integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _version_accepted(session: Session, version: Any) -> bool:
    """Some user accepted the privacy notice of ``version`` (``privacy_notice_acceptances``)."""
    return bool(
        session.scalar(select(exists().where(PrivacyNoticeAcceptance.version == str(version))))
    )


def _check_privacy_notice(session: Session, values: Mapping[str, Any]) -> list[SettingValueError]:
    """The rules of the KVKK notice text (sales-readiness finding E3), for a write of ``values``:

    * a change of ``privacy.notice_version`` may not take a version some user already accepted
      (``setting_notice_version_used``): that acceptance was of the text of its time;
    * a change of a notice text (:data:`PRIVACY_NOTICE_TEXT_KEYS`, also back to empty, the
      built-in draft) needs ``privacy.notice_version`` in the same write, as a new version (above)
      or as the version in force while nobody accepted it (``setting_notice_version_required``),
      so nobody's acceptance counts for a text they did not see;
    * the English text never stands without the Turkish one (``setting_notice_text_tr_required``).

    ``PATCH /settings`` writes its keys one after the other with the others as ``values``: once
    a key is written it equals its stored value and counts as unchanged, so the order of the
    keys does not matter. A single console change of a text (``arcilogger-db settings set``) has
    no version beside it and is refused: the text is changed on the web page.
    """
    errors: list[SettingValueError] = []
    if PRIVACY_VERSION_KEY not in values and not any(
        key in values for key in PRIVACY_NOTICE_TEXT_KEYS
    ):
        return errors  # no key of the notice: nothing to read
    stored_version = get_setting(session, PRIVACY_VERSION_KEY)
    version_changes = (
        PRIVACY_VERSION_KEY in values and values[PRIVACY_VERSION_KEY] != stored_version
    )
    if version_changes and _version_accepted(session, values[PRIVACY_VERSION_KEY]):
        errors.append(
            SettingValueError(
                PRIVACY_VERSION_KEY,
                "setting_notice_version_used",
                f"{PRIVACY_VERSION_KEY}: bu sürüm daha önce kabul edildi; yeni bir sürüm girin",
            )
        )
    texts_changed = [
        key
        for key in PRIVACY_NOTICE_TEXT_KEYS
        if key in values and values[key] != get_setting(session, key)
    ]
    if texts_changed and (
        PRIVACY_VERSION_KEY not in values
        or (not version_changes and _version_accepted(session, stored_version))
    ):
        errors.extend(
            SettingValueError(
                key,
                "setting_notice_version_required",
                f"{key}: metin değiştiğinde {PRIVACY_VERSION_KEY} de aynı kayıtta yeni bir "
                "sürüme değiştirilmeli",
            )
            for key in texts_changed
        )
    turkish, english = (
        values[key] if key in values else get_setting(session, key)
        for key in PRIVACY_NOTICE_TEXT_KEYS
    )
    if english and not turkish:
        errors.extend(
            SettingValueError(
                key,
                "setting_notice_text_tr_required",
                f"{key}: İngilizce metin yalnızca Türkçe metinle birlikte kaydedilebilir",
            )
            for key in PRIVACY_NOTICE_TEXT_KEYS
            if key in values
        )
    return errors


def _mac(key: str, value: Any) -> str:
    digits = re.sub(r"[:.\-]", "", value.strip()).lower() if isinstance(value, str) else ""
    if not _MAC_DIGITS.match(digits):
        raise SettingValueError(key, "setting_mac_invalid", f"{key}: geçersiz MAC adresi {value!r}")
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def validate_setting(key: str, value: Any) -> Any:
    """The value an administrator may store for ``key``, normalised; :class:`SettingValueError`
    (a ``ValueError``) otherwise.

    Only known keys (:data:`DEFAULT_SETTINGS`) are accepted, with the JSON type of their
    default (a ``bool`` is not an integer), within :data:`INTEGER_RANGES`; addresses are checked
    and written in canonical form (the internet exits' addresses as :mod:`arcilogger_db.egress`
    writes them, MAC addresses ``aa:bb:cc:dd:ee:ff``), so a typing error cannot stop the lookups
    that read them.
    """
    if key not in DEFAULT_SETTINGS:
        raise SettingValueError(key, "setting_unknown", f"bilinmeyen ayar: {key}")
    default = DEFAULT_SETTINGS[key]
    kind = type(default)
    if type(value) is not kind:
        raise SettingValueError(
            key,
            "setting_type",
            f"{key}: {_TYPE_NAMES[kind]} bekleniyor (varsayılan "
            f"{canonical_json(default).decode()}), verilen: "
            f"{_TYPE_NAMES.get(type(value), 'başka')}",
            expected_tr=_TYPE_NAMES[kind],
            expected_en=_TYPE_NAMES_EN[kind],
        )
    check_setting_value(key, value)
    if isinstance(value, int) and not isinstance(value, bool):
        low, high = INTEGER_RANGES.get(key, (0, None))
        if value < low or (high is not None and value > high):
            upper = "" if high is None else f", en çok {high}"
            code = "setting_below_minimum" if high is None else "setting_out_of_range"
            raise SettingValueError(
                key, code, f"{key}: en az {low}{upper} olmalı", low=low, high=high
            )
    if key == "devices.infrastructure_macs":
        return _unique([_mac(key, item) for item in value])
    if key == "auth.totp_required_roles":
        unknown = [item for item in value if item not in _ROLES]
        if unknown:
            raise SettingValueError(
                key,
                "setting_role_unknown",
                f"{key}: bilinmeyen rol {unknown} (geçerli: {', '.join(_ROLES)})",
                roles=", ".join(_ROLES),
            )
        missing = [role for role in TOTP_MANDATORY_ROLES if role not in value]
        if missing:
            raise SettingValueError(
                key,
                "setting_totp_required",
                f"{key}: {', '.join(missing)} rolü için iki adımlı doğrulama (TOTP) zorunludur "
                "(şartname 13); listeye rol eklenebilir, bu roller çıkarılamaz",
                roles=", ".join(TOTP_MANDATORY_ROLES),
            )
        return _unique(value)
    if key == "dhcp.server_vlan_regex":
        try:
            pattern = re.compile(value)
        except re.error as exc:
            raise SettingValueError(
                key, "setting_regex_invalid", f"{key}: geçersiz düzenli ifade: {exc}"
            ) from exc
        if pattern.groups < 1:
            raise SettingValueError(
                key,
                "setting_regex_group",
                f"{key}: ilk grup VLAN numarasını yakalamalı, örn. ^dhcp(\\d+)$",
            )
    if key == "lease.server_seconds":
        low, high = LEASE_SERVER_SECONDS
        for server, seconds in value.items():
            if type(seconds) is not int or seconds < low:
                raise SettingValueError(
                    key,
                    "setting_lease_seconds",
                    f"{key}: {server!r} için en az {low} saniye gerekir",
                )
            if high is not None and seconds > high:
                raise SettingValueError(
                    key,
                    "setting_lease_seconds",
                    f"{key}: {server!r} için en çok {high} saniye girilebilir",
                )
    if key == "privacy.notice_version" and not value.strip():
        raise SettingValueError(key, "setting_empty", f"{key}: boş olamaz")
    if key in PRIVACY_NOTICE_TEXT_KEYS:
        return _notice_text(key, value)
    if key == "nat.egresses":
        try:
            return validate_egresses(value)
        except EgressValueError as exc:
            raise SettingValueError(key, exc.code, str(exc), **exc.facts) from exc
    if key in _FORTIGATE_KEYS:
        return _validate_fortigate_setting(key, value)
    if key.startswith("alerts."):
        return _validate_alert_setting(key, value)
    if key.startswith("usage."):
        return _validate_usage_setting(key, value)
    if key == "rules.internal_networks":
        return _networks(key, value)
    return value


def _notice_text(key: str, value: str) -> str:
    """A KVKK notice text as stored: plain text (never markup: the web app shows it as text),
    Windows and old Mac line ends as ``\\n``, trimmed; at most :data:`PRIVACY_NOTICE_TEXT_MAX`
    characters, no control characters but line breaks and tabs, no direction-changing format
    characters (:data:`_DIRECTION_CHARACTERS`)."""
    text = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text) > PRIVACY_NOTICE_TEXT_MAX:
        raise SettingValueError(
            key,
            "setting_text_too_long",
            f"{key}: en çok {PRIVACY_NOTICE_TEXT_MAX} karakter olabilir",
            limit=PRIVACY_NOTICE_TEXT_MAX,
        )
    if any(
        char in _DIRECTION_CHARACTERS
        or (unicodedata.category(char) in ("Cc", "Cs") and char not in "\n\t")
        for char in text
    ):
        raise SettingValueError(
            key,
            "setting_text_characters",
            f"{key}: kontrol karakteri ya da yön değiştiren biçim karakteri içeremez (satır sonu "
            "ve sekme kullanılabilir)",
        )
    return text


def _networks(key: str, value: list[Any]) -> list[str]:
    """IPv4 or IPv6 networks in CIDR form (``10.0.0.0/8``; no host bits), duplicates dropped,
    at most :data:`MAX_RULE_LIST`. ``rules.<ID>`` objects are checked by the worker's
    ``arcilogger_worker.rules.settings`` (the rules API); a hand edit the worker cannot use is
    ignored there field by field."""
    networks = []
    for item in value:
        try:
            if not isinstance(item, str) or len(item) > 64:
                raise ValueError(item)
            networks.append(str(ipaddress.ip_network(item.strip(), strict=True)))
        except ValueError:
            raise SettingValueError(
                key, "setting_network_invalid", f"{key}: geçersiz ağ {item!r} (ör. 10.0.0.0/8)"
            ) from None
    networks = _unique(networks)
    if len(networks) > MAX_RULE_LIST:
        raise SettingValueError(
            key, "setting_too_many", f"{key}: en çok {MAX_RULE_LIST} ağ", limit=MAX_RULE_LIST
        )
    return networks


def email_addresses(
    key: str, value: Iterable[Any], *, limit: int = MAX_EMAIL_RECIPIENTS
) -> list[str]:
    """E-mail recipients as stored: trimmed, the domain lower-case, duplicates dropped, at most
    ``limit``; :class:`SettingValueError` naming ``key`` for anything that is not an address.
    Shared by
    ``alerts.email_recipients`` and the recipients of a report schedule (area R)."""
    addresses = []
    for item in value:
        address = item.strip() if isinstance(item, str) else ""
        if not _EMAIL.match(address) or len(address) > 254:
            raise SettingValueError(
                key, "setting_email_invalid", f"{key}: geçersiz e-posta adresi {item!r}"
            )
        local, _, domain = address.partition("@")
        addresses.append(f"{local}@{domain.lower()}")
    addresses = _unique(addresses)
    if len(addresses) > limit:
        raise SettingValueError(
            key, "setting_too_many", f"{key}: en çok {limit} adres", limit=limit
        )
    return addresses


def _validate_alert_setting(key: str, value: Any) -> Any:
    """Area E: e-mail addresses, the severity name and the web address of the alert e-mail;
    the content filter's expected weekdays."""
    if key == "alerts.email_recipients":
        return email_addresses(key, value)
    if key == "alerts.email_min_severity":
        if value not in ALERT_SEVERITY_ORDER:
            severities = ", ".join(ALERT_SEVERITY_ORDER)
            raise SettingValueError(
                key,
                "setting_severity_invalid",
                f"{key}: {severities} değerlerinden biri olmalı",
                severities=severities,
            )
        return value
    if key == "alerts.web_base_url":
        url = value.strip().rstrip("/")
        if url and not _WEB_URL.match(url):
            raise SettingValueError(
                key,
                "setting_url_invalid",
                f"{key}: https:// ile başlayan sunucu adresi bekleniyor, ör. "
                "https://10.0.0.10 (boş: yapılandırmadan)",
            )
        return url
    if key == "alerts.filter_days":
        if any(type(day) is not int or not 1 <= day <= 7 for day in value):
            raise SettingValueError(
                key,
                "setting_work_hours_days",
                f"{key}: 1 (Pazartesi) - 7 (Pazar) arası gün numaraları olmalı",
            )
        return sorted(set(value))
    return value


#: ADR-0016: a FortiGate logid (10 ASCII digits) and the two meanings a mapped logid may have.
_LOGID = re.compile(r"[0-9]{10}")
LOGID_MEANINGS: Final = ("assigned", "deassigned")
#: ADR-0016: a FortiGate ``trandisp`` value of ``nat.snat_trandisp``.
_TRANDISP = re.compile(r"[a-z][a-z0-9+_-]{0,15}")
#: ADR-0016: most entries of the logid maps, of a dhcp_msg list, of an interface list and of
#: ``nat.snat_trandisp``; longest dhcp_msg value (FortiGate DHCP records, interface names).
MAX_LOGIDS: Final = 16
MAX_DHCP_MSGS: Final = 8
MAX_DHCP_MSG_LENGTH: Final = 32
MAX_INTERFACE_LIST: Final = 32
MAX_TRANDISP: Final = 8
_FORTIGATE_KEYS: Final = frozenset(
    {
        "dhcp.fortigate_logids",
        "dhcp.fortigate_dhcp_msgs",
        "dhcp.fortigate_interfaces_excluded",
        "lookup.srcmac_interfaces",
        "nat.snat_trandisp",
    }
)


def _validate_fortigate_setting(key: str, value: Any) -> Any:
    """ADR-0016: the FortiGate DHCP logid maps, the interface lists and the NAT types."""
    if key == "dhcp.fortigate_logids":
        if len(value) > MAX_LOGIDS or any(
            not _LOGID.fullmatch(logid) or meaning not in LOGID_MEANINGS
            for logid, meaning in value.items()
        ):
            raise SettingValueError(
                key,
                "setting_logid_invalid",
                f"{key}: logid 10 rakam, anlamı assigned ya da deassigned olmalı (en çok "
                f"{MAX_LOGIDS} kayıt)",
            )
        return dict(value)
    if key == "dhcp.fortigate_dhcp_msgs":
        messages = {logid: _dhcp_msgs(items) for logid, items in value.items()}
        if (
            len(messages) > MAX_LOGIDS
            or any(not _LOGID.fullmatch(logid) for logid in messages)
            or any(items is None for items in messages.values())
        ):
            raise SettingValueError(
                key,
                "setting_dhcp_msg_invalid",
                f"{key}: her logid 10 rakam, değeri 1-{MAX_DHCP_MSGS} ileti türünden (her biri "
                f"1-{MAX_DHCP_MSG_LENGTH} karakter) oluşan bir liste olmalı (en çok {MAX_LOGIDS} "
                "kayıt)",
            )
        return messages
    if key in ("dhcp.fortigate_interfaces_excluded", "lookup.srcmac_interfaces"):
        for item in value:
            if not interface_name_ok(item):
                raise SettingValueError(
                    key, "setting_interface_invalid", f"{key}: geçersiz arayüz adı {item!r}"
                )
        names = _unique(value)
        if len(names) > MAX_INTERFACE_LIST:
            raise SettingValueError(
                key,
                "setting_too_many",
                f"{key}: en çok {MAX_INTERFACE_LIST} arayüz",
                limit=MAX_INTERFACE_LIST,
            )
        return names
    if key == "nat.snat_trandisp":
        values = _unique(value) if all(isinstance(item, str) for item in value) else []
        if not 1 <= len(values) <= MAX_TRANDISP or not all(
            _TRANDISP.fullmatch(item) for item in values
        ):
            raise SettingValueError(
                key,
                "setting_trandisp_invalid",
                f"{key}: 1-{MAX_TRANDISP} değer, her biri küçük harfle başlayan en çok 16 "
                "karakter (ör. snat)",
            )
        return values
    return value


def _dhcp_msgs(items: Any) -> list[str] | None:
    """A dhcp_msg list without its case-insensitive repeats (the first spelling kept); ``None``
    when it is not 1-8 texts of 1-32 characters without control characters."""
    if not isinstance(items, list) or not all(
        isinstance(item, str)
        and 1 <= len(item) <= MAX_DHCP_MSG_LENGTH
        and not has_control_characters(item)
        for item in items
    ):
        return None
    kept: dict[str, str] = {}
    for item in items:
        kept.setdefault(item.lower(), item)  # as the lease job compares: lower(dhcp_msg)
    return list(kept.values()) if 1 <= len(kept) <= MAX_DHCP_MSGS else None


#: Area U: a host name pattern of ``usage.background_domains`` (``fnmatch`` wildcards ``*``
#: and ``?``, lower case, at most 253 characters).
_DOMAIN_PATTERN = re.compile(r"^[a-z0-9*?._-]{1,253}$")
_HHMM = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
_HOLIDAY = re.compile(r"^(?:(\d{4})-)?(\d{2})-(\d{2})$")
#: Area U: most entries of the list settings (a typing error cannot slow every rollup down).
MAX_USAGE_LIST: Final = 500


def _validate_usage_setting(key: str, value: Any) -> Any:
    """Area U: patterns, application categories, ports, work hours and holidays."""
    if key == "usage.background_domains":
        patterns = []
        for item in value:
            pattern = item.strip().lower().rstrip(".") if isinstance(item, str) else ""
            if not _DOMAIN_PATTERN.match(pattern) or pattern.strip("*?.") == "":
                raise SettingValueError(
                    key,
                    "setting_domain_pattern_invalid",
                    f"{key}: geçersiz alan adı kalıbı {item!r} (ör. *.example.com)",
                )
            patterns.append(pattern)
        return _limited(key, _unique(patterns))
    if key == "usage.background_appcats":
        names = []
        for item in value:
            name = item.strip() if isinstance(item, str) else ""
            if not name or len(name) > 100:
                raise SettingValueError(
                    key, "setting_appcat_invalid", f"{key}: geçersiz uygulama kategorisi {item!r}"
                )
            names.append(name)
        return _limited(key, _unique(names))
    if key == "usage.background_ports":
        if any(type(item) is not int or not 1 <= item <= 65535 for item in value):
            raise SettingValueError(
                key, "setting_ports_invalid", f"{key}: 1-65535 arası port numaraları bekleniyor"
            )
        return _limited(key, sorted(set(value)))
    if key == "usage.work_hours":
        return _work_hours(key, value)
    if key == "usage.holidays":
        days = []
        for item in value:
            day = item.strip() if isinstance(item, str) else ""
            if not _valid_holiday(day):
                raise SettingValueError(
                    key,
                    "setting_holiday_invalid",
                    f"{key}: geçersiz tarih {item!r} (AA-GG ya da YYYY-AA-GG)",
                )
            days.append(day)
        return _limited(key, sorted(set(days)))
    if key == "usage.psl_file":
        return value.strip()
    return value


def _limited(key: str, items: list[Any]) -> list[Any]:
    if len(items) > MAX_USAGE_LIST:
        raise SettingValueError(
            key, "setting_too_many", f"{key}: en çok {MAX_USAGE_LIST} öğe", limit=MAX_USAGE_LIST
        )
    return items


def _valid_holiday(text: str) -> bool:
    match = _HOLIDAY.match(text)
    if match is None:
        return False
    year = int(match.group(1)) if match.group(1) else 2000  # a leap year: 02-29 is a date
    try:
        date(year, int(match.group(2)), int(match.group(3)))
    except ValueError:
        return False
    return True


#: Breaks of one day of ``usage.work_hours`` (contract W5 §6 K1): at most this many, each at
#: least this many minutes, inside the day's hours and not overlapping.
WORK_BREAKS_MAX: Final = 6
WORK_BREAK_MIN_MINUTES: Final = 5
_WORK_HOURS_FIELDS: Final = frozenset({"days", "start", "end"})
_WORK_HOURS_OPTIONAL: Final = frozenset({"breaks", "by_day"})


def _minutes_of(text: str) -> int:
    return int(text[:2]) * 60 + int(text[3:])


def _work_window(key: str, start: Any, end: Any) -> tuple[str, str]:
    """``start`` and ``end`` of a day of work hours, checked (HH:MM, start before end)."""
    if not isinstance(start, str) or not isinstance(end, str):
        raise SettingValueError(
            key, "setting_work_hours_time", f"{key}: start ve end SS:DD biçiminde olmalı"
        )
    if not _HHMM.match(start) or not _HHMM.match(end):
        raise SettingValueError(
            key,
            "setting_work_hours_time",
            f"{key}: start ve end SS:DD biçiminde olmalı (ör. 08:00)",
        )
    if start >= end:
        raise SettingValueError(
            key,
            "setting_work_hours_order",
            f"{key}: mesai başlangıcı bitişten önce olmalı (gece vardiyası yok)",
        )
    return start, end


def _work_breaks(key: str, value: Any, start: str, end: str) -> list[dict[str, str]]:
    """The breaks of a day whose hours are ``[start, end)``, sorted (K1)."""

    def refuse(reason: str) -> SettingValueError:
        return SettingValueError(key, "setting_work_hours_breaks", f"{key}: {reason}")

    if not isinstance(value, list):
        raise refuse("breaks bir liste olmalı")
    if len(value) > WORK_BREAKS_MAX:
        raise refuse(f"bir günde en çok {WORK_BREAKS_MAX} mola")
    breaks: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, dict) or set(item) != {"start", "end"}:
            raise refuse("her mola için start ve end alanları bekleniyor")
        first, last = item["start"], item["end"]
        if not (
            isinstance(first, str)
            and isinstance(last, str)
            and _HHMM.match(first)
            and _HHMM.match(last)
        ):
            raise refuse("mola başlangıç ve bitişi SS:DD biçiminde olmalı (ör. 12:30)")
        if _minutes_of(last) - _minutes_of(first) < WORK_BREAK_MIN_MINUTES:
            raise refuse(f"mola {first}-{last} en az {WORK_BREAK_MIN_MINUTES} dakika olmalı")
        if first < start or last > end:
            raise refuse(f"mola {first}-{last} mesai saatleri ({start}-{end}) içinde olmalı")
        breaks.append({"start": first, "end": last})
    breaks.sort(key=lambda item: item["start"])
    for before, after in pairwise(breaks):
        if after["start"] < before["end"]:
            raise refuse(
                f"molalar çakışıyor: {before['start']}-{before['end']} ve "
                f"{after['start']}-{after['end']}"
            )
    return breaks


def _work_by_day(key: str, value: Any, days: set[int]) -> dict[str, dict[str, Any]]:
    """Hours of single weekdays that replace the general ones (K1); work days only."""

    def refuse(reason: str) -> SettingValueError:
        return SettingValueError(key, "setting_work_hours_by_day", f"{key}: {reason}")

    if not isinstance(value, dict):
        raise refuse("by_day gün numarasından saatlere bir eşleme olmalı")
    result: dict[str, dict[str, Any]] = {}
    for weekday, entry in value.items():
        if weekday not in {str(day) for day in range(1, 8)} or int(weekday) not in days:
            raise refuse(f"by_day anahtarı {weekday!r} bir çalışma günü (days) olmalı")
        if (
            not isinstance(entry, dict)
            or not {"start", "end"} <= set(entry)
            or not set(entry) <= {"start", "end", "breaks"}
        ):
            raise refuse(f"by_day[{weekday}]: start, end ve isteğe bağlı breaks bekleniyor")
        start, end = _work_window(key, entry["start"], entry["end"])
        day: dict[str, Any] = {"start": start, "end": end}
        breaks = _work_breaks(key, entry.get("breaks", []), start, end)
        if breaks:
            day["breaks"] = breaks
        result[weekday] = day
    return dict(sorted(result.items()))


def _work_hours(key: str, value: dict[str, Any]) -> dict[str, Any]:
    """``usage.work_hours``: days, hours, and the optional ``breaks`` and ``by_day`` of W5-K.

    The stored form leaves an empty ``breaks`` or ``by_day`` out, so a value without them keeps
    the three fields it had before Wave 5.
    """
    fields = set(value)
    if not fields >= _WORK_HOURS_FIELDS or fields - _WORK_HOURS_FIELDS - _WORK_HOURS_OPTIONAL:
        raise SettingValueError(
            key,
            "setting_work_hours_fields",
            f"{key}: days, start ve end alanları bekleniyor (breaks ve by_day isteğe bağlı)",
        )
    days = value["days"]
    if not isinstance(days, list) or any(type(d) is not int or not 1 <= d <= 7 for d in days):
        raise SettingValueError(
            key,
            "setting_work_hours_days",
            f"{key}: days 1 (Pazartesi) - 7 (Pazar) arası gün numaraları olmalı",
        )
    start, end = _work_window(key, value["start"], value["end"])
    result: dict[str, Any] = {"days": sorted(set(days)), "start": start, "end": end}
    breaks = _work_breaks(key, value.get("breaks", []), start, end)
    if breaks:
        result["breaks"] = breaks
    by_day = _work_by_day(key, value.get("by_day", {}), set(days))
    if by_day:
        result["by_day"] = by_day
    return result


def set_setting(session: Session, key: str, value: Any, *, updated_by: str) -> None:
    """Insert or replace a setting (the caller commits and writes the audit entry).

    Raises ``ValueError`` for values that are not canonical JSON (e.g. floats).
    """
    if not updated_by:
        raise ValueError("updated_by is required")
    check_setting_value(key, value)
    statement = insert(Setting).values(key=key, value=value, updated_by=updated_by)
    session.execute(
        statement.on_conflict_do_update(
            index_elements=[Setting.key],
            set_={
                "value": statement.excluded.value,
                "updated_by": updated_by,
                "updated_at": func.now(),
            },
        )
    )
