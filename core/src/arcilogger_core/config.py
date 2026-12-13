"""ARCILOGGER configuration file (TOML).

The evidence jobs read their settings from a file, never from the database, so they keep working
when the database is down. Default location:

* Windows: ``C:\\ProgramData\\ARCILOGGER\\arcilogger.toml``
* elsewhere: ``/etc/arcilogger/arcilogger.toml``

``ARCILOGGER_CONFIG`` or ``--config`` override it. See ``deploy/windows/arcilogger.example.toml``.
Secrets (Kamu SM customer number and password) are **not** in this file; they live in the
encrypted secret store (:mod:`arcilogger_core.secretstore`).
"""

from __future__ import annotations

import ipaddress
import os
import re
import sys
import tomllib
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path, PureWindowsPath
from typing import Any, Literal
from urllib.parse import urlparse, urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

MIN_RETENTION_DAYS = 730  # two years: İnternet Toplu Kullanım Sağlayıcıları Yönetmeliği md. 4/1-b
DEFAULT_RETENTION_DAYS = 760  # two years plus a margin
#: Retention deletes in batches (#195): one stamped deletion record for about a month of days,
#: not one a day. 1 deletes each day as it expires; 180, six months, is the ceiling of KVKK's
#: periodic destruction (sahada doğrula: legal review, not a legal claim).
DEFAULT_RETENTION_BATCH_DAYS = 30
MAX_RETENTION_BATCH_DAYS = 180

KAMUSM_PRODUCTION_HOST = "zd.kamusm.gov.tr"
KAMUSM_TEST_HOST = "tzd.kamusm.gov.tr"
#: TÜRKTRUST's time-stamp server (contract T1: the host is from TÜRKTRUST's e-mail; the root path
#: stamps, confirmed with a test account on 2026-11-08).
TURKTRUST_PRODUCTION_HOST = "zd.turktrust.com.tr"
#: The roots TÜRKTRUST's time stamps chain to, shipped with the product (product owner's
#: decision of 2026-11-08: the TÜRKTRUST root is built in). "TÜRKTRUST Elektronik Sertifika Hizmet
#: Sağlayıcısı H7" (2020-03-05 to 2030-03-03): SHA-256 of the file on TÜRKTRUST's page "Kök
#: Sertifikaları Kurulumu ve İptal Listeleri", the root of the stamp the production server gave
#: a test account on 2026-11-08 (docs/turktrust.md, field results). With ``provider = "turktrust"``
#: they count as ``legal_root_fingerprints`` without being listed; the installer puts the file
#: into ``roots_dir``.
TURKTRUST_ROOT_FINGERPRINTS: tuple[str, ...] = (
    "9af399d1773a43c6f5c81831443ec5d6d2ce6a9c9e61dcad232dc1005443d413",
)


class _Model(BaseModel):
    # hide_input_in_errors: a refused value (a URL with a password in it, #204) is never repeated
    # in the error text that the console, a task's log or an answer shows.
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class SnmpCapacity(_Model):
    """A WAN line's capacity as configured, in whole Mbit/s (``capacity_mbps``, N1)."""

    down: int = Field(ge=1, le=1_000_000)
    up: int = Field(ge=1, le=1_000_000)


class SnmpConfig(_Model):
    """``[sources.snmp]``: the internet line's speed over read-only SNMPv3 (Wave 5 §6 N1).

    Only SNMPv3 with authentication and privacy (authPriv): there is no ``version`` and no
    community string (v1/v2c send it in clear text), and ``auth``/``priv`` have no "none". The
    target is always the source's own single ``address`` (``snmp_source_is_network``). The two
    keys, ``snmp.<source>.auth_key`` and ``snmp.<source>.priv_key`` (8 to 64 characters), are in
    the secret store only (``snmp_secret_missing``), never here.
    """

    enabled: bool = False
    port: int = Field(default=161, ge=1, le=65535)
    #: The SNMPv3 user name (not a secret).
    user: str = Field(default="", max_length=64)
    auth: Literal["sha1", "sha256", "sha512"] = "sha256"
    #: ``aes256`` is "sahada doğrula" (X-B3): older firmware may not offer it.
    priv: Literal["aes128", "aes256"] = "aes128"
    #: ``ifName`` of each WAN line (X-B4: the probe lists them, nothing is assumed).
    interfaces: tuple[str, ...] = Field(default=(), max_length=4)
    capacity_mbps: dict[str, SnmpCapacity] = Field(default_factory=dict)
    interval_seconds: int = Field(default=15, ge=10, le=60)

    @model_validator(mode="after")
    def _complete(self) -> SnmpConfig:
        names = [name.strip() for name in self.interfaces]
        if any(not name or len(name) > 64 for name in names) or len(set(names)) != len(names):
            raise ValueError("snmp_setting_invalid: interfaces must be distinct ifName values")
        if set(self.capacity_mbps) - set(names):
            raise ValueError("snmp_setting_invalid: capacity_mbps names an interface not listed")
        if self.enabled and (not self.user.strip() or not names):
            raise ValueError(
                "snmp_setting_invalid: an enabled SNMP needs a user and 1 to 4 interfaces"
            )
        return self


class SourceConfig(_Model):
    """A device that sends syslog, identified by its sender IP address.

    ``address`` may also be a network (e.g. ``172.20.10.0/24`` for the access points and other
    network devices of one VLAN): each sender in it becomes its own source ``<name>-<ip>``.
    """

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    type: Literal["fortigate", "mikrotik", "generic"]
    address: str
    heartbeat_minutes: int = Field(default=15, ge=1, le=1440)
    #: Expected to send every day; a silent expected source is a gap in the manifest.
    expected: bool = True
    #: Transports the collector accepts from this sender: ``any`` (default), ``udp`` or
    #: ``tcp``. UDP source addresses can be forged inside the LAN; once the device sends over
    #: TCP 514, ``tcp`` makes the collector drop (count + alert) UDP datagrams claiming its
    #: address (docs/DEVICE-SETUP.md).
    transport: Literal["any", "udp", "tcp"] = "any"
    #: ``false`` switches a source off without removing it (ADR-0014): the firewall no longer
    #: lets the sender reach 514, ingest marks it disabled (R15 and the dashboard skip it) and
    #: the sealer's gap check no longer expects it. A message that still arrives is recorded
    #: under the source's name as before (raw logs are never dropped), and the source still
    #: counts for the licence's log-source limit (ADR-0013).
    enabled: bool = True
    #: The internet line's speed over SNMPv3 (Wave 5 §6 N1); ``None``: no SNMP.
    snmp: SnmpConfig | None = None

    @field_validator("address")
    @classmethod
    def _valid_ip(cls, value: str) -> str:
        if "/" in value:
            return str(ipaddress.ip_network(value, strict=False))
        return str(ipaddress.ip_address(value))

    @model_validator(mode="after")
    def _snmp_single_address(self) -> SourceConfig:
        if self.snmp is None or not self.snmp.enabled:
            return self
        if self.is_network:
            raise ValueError("snmp_source_is_network: SNMP is read from a single address only")
        if ipaddress.ip_address(self.address).version != 4:  # the UDP transport is IPv4 only
            raise ValueError("source_ipv6_unsupported: SNMP is read from an IPv4 address only")
        return self

    @property
    def is_network(self) -> bool:
        return "/" in self.address


class CollectorConfig(_Model):
    bind: str = "0.0.0.0"  # noqa: S104 - the server firewall limits senders
    #: ``None`` disables the listener; 0 picks a free port (tests).
    udp_port: int | None = Field(default=514, ge=0, le=65535)
    tcp_port: int | None = Field(default=514, ge=0, le=65535)
    unknown_senders: Literal["write", "drop"] = "write"
    max_message_bytes: int = Field(default=65536, ge=1024, le=1048576)
    fsync_interval_seconds: float = Field(default=1.0, gt=0, le=60)
    udp_receive_buffer_bytes: int = Field(default=8 * 1024 * 1024, ge=65536)
    status_interval_seconds: float = Field(default=10.0, gt=0)


class SealConfig(_Model):
    #: Format of every file sealed from now on (Wave 5 H1): ``xz`` (seekable xz, the default) or
    #: ``gzip``. A sealed day is never re-encoded, so days sealed before keep their format.
    compression: Literal["gzip", "xz"] = "xz"
    gzip_level: int = Field(default=9, ge=1, le=9)
    #: xz preset (H2): 0 (fast) to 9 (small).
    xz_preset: int = Field(default=6, ge=0, le=9)
    #: Threads that compress the independent 16 MiB xz streams; the bytes do not depend on it.
    xz_threads: int = Field(default=2, ge=1, le=8)
    #: A closed day is sealed only when its spool files were not written for this long.
    quiet_seconds: int = Field(default=30, ge=0)
    #: No message from an expected source for longer than this is recorded as a gap.
    gap_minutes: int = Field(default=60, ge=1)
    #: Waits between failed attempts; the last value repeats.
    retry_minutes: tuple[int, ...] = (5, 15, 60, 180, 360)
    #: A day stamped later than this after its end is marked ``stamped_late``.
    late_after_hours: int = Field(default=48, ge=1)
    #: First day of the chain before anything is sealed (default: the oldest spool day). Spool
    #: files of earlier days are not sealed; they stay in the spool and raise one ``info``
    #: alert each (test messages before go-live). Once days are sealed the chain start comes
    #: from the sealing records and never moves back; this value can then only move it forward.
    first_day: date | None = None
    #: At most this many consecutive days without any log (no raw file, no audit entry) are
    #: stamped one by one. A longer run (collector stopped, server off, clock jumped forward)
    #: is not stamped day by day: a critical alert is raised and the run is listed in the
    #: ``gaps`` of the next sealed day's manifest, which links to the last sealed day before it.
    #: Such a skip is provisional until that day is stamped: a skipped day that gets data, has
    #: not ended by the corrected clock, or no longer belongs to a long enough run is sealed
    #: normally after all.
    max_consecutive_empty_days: int = Field(default=7, ge=0, le=366)


class TsaConfig(_Model):
    provider: Literal["mock", "rfc3161", "zamane", "turktrust"] = "mock"
    #: Time-stamp server URL (Zamane: address passed to the console client).
    url: str = f"http://{KAMUSM_TEST_HOST}"
    port: int = Field(default=80, ge=1, le=65535)
    digest: Literal["sha256", "sha512"] = "sha256"
    timeout_seconds: int = Field(default=60, ge=5, le=600)
    #: Java 8 command for the Zamane console client, e.g. ["C:/Program Files/.../java.exe"].
    java: tuple[str, ...] = ("java",)
    zamane_jar: Path | None = None
    #: "-CC" also checks the server certificate signature (Kamu SM documentation).
    zamane_verify_flag: Literal["-c", "-CC"] = "-CC"
    #: How the credit is read from the client output — verify on the test server.
    credit_regex: str = r"(?i)(?:kontör|kontor|credit)\D{0,40}?(\d+)"
    credit_alert_threshold: int = Field(default=500, ge=0)
    #: Stamp tests a site day from the browser (0.4.0 D5); the policy's ``tsa_test_per_day``
    #: stays the administrator's ceiling, and the smaller of the two applies.
    tests_per_day: int = Field(default=10, ge=0, le=20)
    #: Directory with the pinned root certificates (PEM/DER) the verifier trusts.
    roots_dir: Path | None = None
    #: SHA-256 fingerprints of the Kamu SM root certificates whose stamps count as "legal grade"
    #: (compare them with the values Kamu SM publishes before entering them). A day is shown as
    #: legal grade only when its time stamp verifies **and** chains to one of these roots **and**
    #: the day was stamped by the Kamu SM production server. Empty (the default): no day is
    #: shown as legal grade.
    legal_root_fingerprints: tuple[str, ...] = ()
    #: RFC 3161 2.3: the TSA certificate's extended key usage must be critical. K6 in
    #: docs/kamusm.md: set false only after the Kamu SM certificate profile is confirmed to
    #: mark it non-critical; the choice is sealed into every manifest.
    require_critical_eku: bool = True
    #: Re-stamping (W5-A): a token whose TSA certificate expires within this many days is
    #: renewed.
    renew_before_days: int = Field(default=180, ge=30, le=730)
    #: Revocation lists (W5-B, D7): where ``CrlFetch`` downloads them from. Empty (the default):
    #: the http/https distribution points named in the pinned certificates. Each is an http or
    #: https URL without a user name or password.
    crl_urls: tuple[str, ...] = Field(default=(), max_length=20)
    #: An issuer's newest revocation list fetched longer ago than this is stale (C22).
    crl_max_age_days: int = Field(default=7, ge=1, le=60)
    #: Lets ``provider = "turktrust"`` use a plain ``http://`` URL. The user name and password
    #: then cross the network in clear text, so it is off by default and only meaningful for
    #: ``turktrust`` (§2.4).
    allow_plain_http: bool = False

    @field_validator("crl_urls")
    @classmethod
    def _crl_urls(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for value in values:
            parts = urlsplit(value)
            if parts.username is not None or parts.password is not None:
                # Not repeated: the value carries the password.
                raise ValueError("no user name or password in a revocation list URL")
            try:
                port = parts.port
            except ValueError:  # not a number, or out of range
                port = -1
            if parts.scheme not in ("http", "https") or not parts.hostname or port == -1:
                raise ValueError(f"not an http or https URL: {value!r}")
        return values

    @field_validator("url")
    @classmethod
    def _url(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.username is not None or parts.password is not None:
            # Every provider (#204): the account goes into the secret store, and the URL reaches
            # logs, errors and repr(). Not repeated here, since it carries the password.
            raise ValueError(
                "tsa.url kullanıcı adı ya da parola içeremez; hesap gizli depoya girilir "
                "[tsa.url cannot carry a user name or password; the account goes into the "
                "secret store]"
            )
        return value

    @model_validator(mode="after")
    def _turktrust_https(self) -> TsaConfig:
        if self.provider != "turktrust":
            return self
        scheme = urlsplit(self.url).scheme
        if scheme == "http" and not self.allow_plain_http:
            raise ValueError(
                "provider turktrust needs an https:// url: over http:// the TÜRKTRUST user name "
                "and password travel in clear text (set tsa.allow_plain_http = true to accept it)"
            )
        if scheme not in ("http", "https"):
            raise ValueError("provider turktrust needs an https:// url")
        return self

    @model_validator(mode="before")
    @classmethod
    def _turktrust_roots(cls, data: Any) -> Any:
        """``provider = "turktrust"`` trusts TÜRKTRUST's built-in roots as legal roots
        (:data:`TURKTRUST_ROOT_FINGERPRINTS`); the file's own list is kept as it is."""
        if not isinstance(data, Mapping) or data.get("provider") != "turktrust":
            return data
        listed = data.get("legal_root_fingerprints", ())
        if not isinstance(listed, (list, tuple)):
            return data  # the field validator refuses it
        return {**data, "legal_root_fingerprints": (*listed, *TURKTRUST_ROOT_FINGERPRINTS)}

    @field_validator("legal_root_fingerprints")
    @classmethod
    def _fingerprints(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        normalized = []
        for value in values:
            text = value.replace(":", "").replace(" ", "").lower()
            if len(text) != 64 or any(c not in "0123456789abcdef" for c in text):
                raise ValueError(f"not a SHA-256 fingerprint: {value!r}")
            normalized.append(text)
        return tuple(dict.fromkeys(normalized))

    @property
    def host(self) -> str:
        return urlparse(self.url).hostname or ""

    @property
    def legal_grade(self) -> bool:
        """Whether the configuration points at a production server whose stamps count as legal
        grade: Kamu SM's (Zamane client, zd.kamusm.gov.tr), or TÜRKTRUST's (zd.turktrust.com.tr)
        while the product constant
        :data:`arcilogger_core.tsa.turktrust.TURKTRUST_LEGAL_GRADE` is true (D12). This is only
        what the site **claims**: a day counts as legal grade when its verified token also
        chains to a root of ``legal_root_fingerprints``
        (:func:`arcilogger_core.tsa.verify.confirmed_legal_grade`)."""
        if self.provider == "zamane":
            return self.host == KAMUSM_PRODUCTION_HOST
        if self.provider == "turktrust":
            # Imported here: arcilogger_core.tsa imports this module.
            from arcilogger_core.tsa.turktrust import TURKTRUST_LEGAL_GRADE

            return TURKTRUST_LEGAL_GRADE and self.host == TURKTRUST_PRODUCTION_HOST
        return False


class NetworkConfig(_Model):
    #: Outbound HTTP proxy for the time-stamp server and the revocation lists:
    #: ``http://host:port`` (a numeric port, no user name or password), or empty for a direct
    #: connection.
    https_proxy: str = ""

    @field_validator("https_proxy")
    @classmethod
    def _proxy(cls, value: str) -> str:
        if not value:
            return value
        parts = urlsplit(value)
        try:
            port = parts.port
        except ValueError:  # not a number, or out of range
            port = None
        if (
            parts.scheme != "http"
            or not parts.hostname
            or port is None
            or parts.username is not None
            or parts.password is not None
            or parts.path not in ("", "/")
            or parts.query
            or parts.fragment
        ):
            # Not repeated: a refused value may carry a password.
            raise ValueError("https_proxy must be http://host:port (no credentials)")
        return value


class RetentionConfig(_Model):
    enabled: bool = False
    days: int = Field(default=DEFAULT_RETENTION_DAYS, ge=MIN_RETENTION_DAYS)
    #: A run deletes only once the oldest expired day has been expired this many days, and then
    #: every expired day in one record (:func:`arcilogger_core.retention.due_day`).
    batch_days: int = Field(default=DEFAULT_RETENTION_BATCH_DAYS, ge=1, le=MAX_RETENTION_BATCH_DAYS)


def replica_target_text(target: Path | str) -> str:
    """``replica.target`` as the configuration shows and compares it, the same text on every
    platform. A UNC target (``\\\\host\\share[\\folder]``, also written ``//host/share``) is
    given with backslashes and without a trailing separator: ``str()`` of a Windows path ends a
    share root with one (``\\\\NAS-01\\worm\\``) while a POSIX path keeps the text as typed, so
    the value read back from the file would no longer be the one the operator saved, and an op
    whose ``expect`` is that value would conflict. Any other path is ``str(target)``."""
    text = str(target)
    path = PureWindowsPath(text)
    host, _, share = path.drive[2:].partition("\\")
    if not path.drive.startswith("\\\\") or host in ("", "?", ".") or not share:
        return text
    return str(path).rstrip("\\")


class ReplicaConfig(_Model):
    enabled: bool = False
    #: Mounted share or UNC path, e.g. "\\\\NAS-01\\arcilogger-worm". As JSON (the settings
    #: page, an op's ``expect``) it is :func:`replica_target_text`.
    target: Path | None = None
    #: User for an SMB (UNC) target, e.g. "NAS-01\\arcireplica"; its password is the stored
    #: secret ``replica.password``. The Replica task runs as LOCAL SERVICE, which reaches the
    #: network anonymously, so a share for "the replica user only" needs this.
    user: str | None = Field(default=None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def _target_when_enabled(self) -> ReplicaConfig:
        if self.enabled and self.target is None:
            raise ValueError("replica.target is required when replica.enabled = true")
        return self

    @field_serializer("target", when_used="json-unless-none")
    def _target_json(self, target: Path) -> str:
        return replica_target_text(target)

    @property
    def target_text(self) -> str | None:
        """``target`` as :func:`replica_target_text` gives it (None: not set)."""
        return None if self.target is None else replica_target_text(self.target)


class ClockConfig(_Model):
    #: The local time source (usually the core router); the installer asks for it
    #: (``-NtpServer``). Empty: none is set, the clock check and ``Set-ArciTime.ps1`` use only
    #: ``fallback_server`` and the pre-flight check warns (:func:`setup_problems`).
    ntp_server: str = Field(default="", max_length=253)
    fallback_server: str = Field(default="time.ume.tubitak.gov.tr", max_length=253)
    ntp_port: int = Field(default=123, ge=1, le=65535)
    alert_offset_ms: int = Field(default=1000, ge=1)

    @field_validator("ntp_server", "fallback_server")
    @classmethod
    def _server(cls, value: str) -> str:
        text = value.strip()
        if any(c.isspace() for c in text):
            raise ValueError(f"not a host name or address: {value!r}")
        return text

    @property
    def servers(self) -> tuple[str, ...]:
        """The time servers to ask, in this order: the local source when set, then the
        fallback (when set)."""
        return tuple(server for server in (self.ntp_server, self.fallback_server) if server)


class DatabaseConfig(_Model):
    """PostgreSQL connection (used by ingest, worker and API — never by the evidence jobs).

    The password is **not** here: it lives in the encrypted secret store under
    ``database.password`` (``arcilogger-core secret set database.password``). Without it the
    connection is attempted without a password (e.g. a local trust or SSPI setup).
    """

    host: str = "127.0.0.1"
    port: int = Field(default=5432, ge=1, le=65535)
    name: str = Field(default="arcilogger", pattern=r"^[A-Za-z0-9_-]{1,63}$")
    user: str = Field(default="arcilogger", pattern=r"^[A-Za-z0-9_.-]{1,63}$")
    #: libpq ``sslmode``; ``None`` keeps the libpq default (the server is on 127.0.0.1).
    sslmode: Literal["disable", "allow", "prefer", "require", "verify-ca", "verify-full"] | None = (
        None
    )
    connect_timeout_seconds: int = Field(default=10, ge=1, le=300)
    pool_size: int = Field(default=5, ge=1, le=50)
    #: TimescaleDB during migration: ``auto`` uses it when installed, ``require`` fails without
    #: it, ``off`` keeps plain tables even when it is installed.
    timescale: Literal["auto", "require", "off"] = "auto"


class ApiConfig(_Model):
    """HTTP API (Windows service ``ArciApi``); Caddy terminates HTTPS in front of it."""

    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    #: ``Secure`` flag on cookies; only switch off for local development over plain HTTP.
    secure_cookies: bool = True
    #: Proxies whose ``X-Forwarded-For`` is trusted (Caddy on the same machine).
    forwarded_allow_ips: str = "127.0.0.1"


class IngestConfig(_Model):
    """Ingest service (spec 7.2: batch COPY every 500 ms or 5,000 rows)."""

    batch_rows: int = Field(default=5000, ge=1, le=1_000_000)
    batch_seconds: float = Field(default=0.5, gt=0, le=60)
    #: How often the spool files are checked for new lines.
    poll_seconds: float = Field(default=0.5, gt=0, le=60)
    #: Parse worker processes (0 = parse in the service process). Measured on the 4-vCPU
    #: development VM with the real parsers (docs/INGEST.md, repeated runs): about 4,700-5,300
    #: lines/s with 0 and 7,400-10,500 with 2 (bench mix; 7,200-7,900 with the load-generator
    #: mix). 2 is about 1.7x faster than 0; verify on the server.
    workers: int = Field(default=2, ge=0, le=16)


class WorkerConfig(_Model):
    """Worker service (lease timeline, NAT index, … ; spec 9.1: incremental every minute)."""

    interval_seconds: int = Field(default=60, ge=5, le=3600)


#: Characters a ``[web]`` path may not hold: Caddy reads the path inside a quoted token of the
#: Caddyfile (``"``), expands ``{…}`` there, and a control character is never part of a file name.
_WEB_PATH_FORBIDDEN = re.compile(r'["{}\x00-\x1f\x7f]')


class WebConfig(_Model):
    """The web interface's HTTPS certificate (Windows service ``ArciWeb``, Caddy).

    Without both keys (the default) Caddy issues the certificates from its own internal CA
    (``tls internal``), whose root certificate is installed on the users' PCs. With both keys
    Caddy serves the organisation's own certificate (e.g. from its enterprise PKI): PEM files,
    the certificate first and its intermediates after it, and an unencrypted private key. They
    belong in the folder ``web-tls`` next to this file (``C:\\ProgramData\\ARCILOGGER\\web-tls``),
    which only administrators, SYSTEM and ArciWeb can read. The installer checks them
    (``arcilogger-core web-tls-check``, :mod:`arcilogger_core.webtls`) and writes them into
    ArciWeb's service definition, so a change of these keys needs the installer again; a renewed
    certificate written over the same files needs only ``Restart-Service ArciWeb``.
    """

    tls_certificate_file: Path | None = None
    tls_key_file: Path | None = None

    @field_validator("tls_certificate_file", "tls_key_file")
    @classmethod
    def _plain_absolute(cls, value: Path | None) -> Path | None:
        if value is None:
            return value
        text = str(value)
        if _WEB_PATH_FORBIDDEN.search(text):
            raise ValueError('a [web] path may not contain ", {, } or control characters')
        if not (value.is_absolute() or PureWindowsPath(text).is_absolute()):
            raise ValueError(
                "a [web] path must be absolute, e.g. C:/ProgramData/ARCILOGGER/web-tls/…"
            )
        return value

    @model_validator(mode="after")
    def _both_or_neither(self) -> WebConfig:
        if (self.tls_certificate_file is None) != (self.tls_key_file is None):
            raise ValueError(
                "web.tls_certificate_file and web.tls_key_file are set together (or neither: "
                "Caddy's internal CA)"
            )
        return self

    @property
    def own_certificate(self) -> bool:
        """Whether Caddy serves the organisation's certificate instead of its internal CA's."""
        return self.tls_certificate_file is not None


# -- Scheduled database backup (area B, ADR-0009) -------------------------------------------------


class BackupConfig(_Model):
    """Scheduled database backup: the ``\\ARCILOGGER\\Backup`` task runs ``arcilogger-db backup
    run`` daily (ADR-0009). Never needed by the evidence jobs."""

    enabled: bool = True
    #: Folder of the scheduled dumps; a relative path is below ``data_dir``. The installer sets
    #: the rights (Backup task writes, the services cannot read) on the default folder only.
    dir: Path = Path("backups/scheduled")
    #: Retention: the newest dump of each of the last N days, ISO weeks and months that have one.
    keep_daily: int = Field(default=14, ge=1, le=3660)
    keep_weekly: int = Field(default=8, ge=0, le=520)
    keep_monthly: int = Field(default=12, ge=0, le=1200)
    #: Full paths of the PostgreSQL tools; empty: the bin folder of the PostgreSQL service, then
    #: the newest ``C:\\Program Files\\PostgreSQL\\<version>\\bin``, then ``PATH``.
    pg_dump: str = ""
    pg_restore: str = ""
    #: A run is refused (alert ``R20-backup``) while the backup folder's disk has less free space
    #: than this plus the size of the newest dump: a dump must never fill the evidence disk.
    min_free_gb: int = Field(default=10, ge=0, le=100_000)
    #: A second copy of every dump on a share of the replica's NAS, e.g.
    #: ``\\\\NAS-01\\arcilogger-yedek`` (Wave 5 addendum C, C6): a share or folder of its own on
    #: the same host as ``replica.target``, never inside the replica's (often WORM) folder. The
    #: Replica task copies the dumps there with the replica's user and keeps the same dumps as
    #: this folder. ``None``: no copy.
    mirror_target: Path | None = None

    @field_serializer("mirror_target", when_used="json-unless-none")
    def _mirror_json(self, target: Path) -> str:
        return replica_target_text(target)

    @property
    def mirror_text(self) -> str | None:
        """``mirror_target`` as :func:`replica_target_text` gives it (None: no copy)."""
        return None if self.mirror_target is None else replica_target_text(self.mirror_target)


# --- Area E: alert e-mail (docs/ALERTS.md, ADR-0010) ---------------------------------------------

#: An e-mail address as the alert e-mail accepts it (``local@domain.tld``, no display name).
EMAIL_ADDRESS = r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$"
_HOST = r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$"


class SmtpConfig(_Model):
    """The SMTP server the worker sends alert e-mails through (``arcilogger-worker`` job
    ``alerts.notify``). Who receives what is a database setting (``alerts.email_*``).

    The password is **not** here: it lives in the encrypted secret store under
    ``smtp.password`` (``arcilogger-core secret set smtp.password``). The server certificate is
    always verified for ``starttls`` and ``ssl`` (the system trust store, or ``ca_file``).
    ``none`` sends in plain text: only for a relay on this server or a trusted segment.
    """

    enabled: bool = False
    host: str | None = Field(default=None, pattern=_HOST)
    port: int = Field(default=587, ge=1, le=65535)
    security: Literal["starttls", "ssl", "none"] = "starttls"
    username: str | None = Field(default=None, min_length=1, max_length=256)
    from_address: str | None = Field(default=None, pattern=EMAIL_ADDRESS, max_length=254)
    timeout_seconds: int = Field(default=30, ge=1, le=300)
    #: PEM file with the certificate(s) to trust instead of the system store (a company CA).
    ca_file: Path | None = None

    @model_validator(mode="after")
    def _complete_when_enabled(self) -> SmtpConfig:
        if self.enabled and (self.host is None or self.from_address is None):
            raise ValueError("smtp.host and smtp.from_address are required when smtp.enabled")
        return self


#: The alert severities, lowest first (``arcilogger_db.models.ALERT_SEVERITIES``; this package
#: does not import the database one).
WebhookSeverity = Literal["info", "low", "medium", "high", "critical"]
#: Most webhooks of one server (Wave 6 contract §2.4.1).
WEBHOOK_MAX = 10
#: Lengths of a ``generic`` webhook's HMAC secret (``webhook.<name>.secret``).
WEBHOOK_SECRET_LENGTHS = range(32, 257)
_WEBHOOK_NAME = r"^[a-z0-9-]{1,32}$"
#: The stored secrets of the webhooks (``arcilogger-core secret set``): ``webhook.<name>.secret``
#: (a ``generic`` webhook's HMAC secret) and ``webhook.<name>.url`` (a Teams or Slack URL).
WEBHOOK_SECRET_NAME = re.compile(r"webhook\.[a-z0-9-]{1,32}\.(secret|url)")
#: A rule id as alerts carry it: ``R01`` … ``R19``, ``R15``, ``R20-email``, ``R20-webhook`` …
_RULE_ID = r"^R[0-9]{2}(-[a-z0-9-]{1,32})?$"


def webhook_url_problem(url: str) -> str | None:
    """Why ``url`` cannot be a webhook's target, or ``None`` (contract §2.4.1): ``https://``
    only, no user name or password in it, and not a loopback address. The text never repeats
    the URL: its path or query may be the target's only secret (Teams, Slack)."""
    parts = urlsplit(url)
    try:
        _ = parts.port  # raises for a port that is not a number from 1 to 65535
    except ValueError:
        return "the port is not a number from 1 to 65535"
    if parts.scheme != "https":
        return "only https:// is allowed"
    if not parts.hostname:
        return "the URL names no host"
    if parts.username is not None or parts.password is not None:
        return "the URL must not contain a user name or password"
    try:
        address = ipaddress.ip_address(parts.hostname)
    except ValueError:
        return None
    mapped = getattr(address, "ipv4_mapped", None)
    if address.is_loopback or (mapped is not None and mapped.is_loopback):
        return "a loopback address is not a webhook target"
    return None


def webhook_host_port(url: str) -> tuple[str, int] | None:
    """The host and port a webhook's URL reaches (443 unless the URL names one), or ``None`` for
    a URL that is not a webhook target (:func:`webhook_url_problem`): what the strict outbound
    rule ``ARCILOGGER Out Webhook <name>`` opens, never the URL's path or query."""
    if webhook_url_problem(url) is not None:
        return None
    parts = urlsplit(url)
    return str(parts.hostname), parts.port or 443


class WebhookConfig(_Model):
    """One target of the alert webhooks (``[[webhooks]]``; worker job ``alerts.webhooks``,
    Wave 6 contract §2.4), set **on the server only** (decision D4).

    ``generic`` posts the alert signed with HMAC-SHA256; its secret lives in the encrypted
    secret store under :attr:`secret_name` (32-256 characters). For ``teams`` and ``slack`` the
    URL itself is the secret: it is stored under :attr:`url_name` and ``url`` stays empty here.
    The server certificate is always verified (the system trust store, or ``ca_file``); there
    is no switch to turn that off.
    """

    name: str = Field(pattern=_WEBHOOK_NAME)
    url: str = Field(default="", max_length=2048)
    format: Literal["generic", "teams", "slack"] = "generic"
    min_severity: WebhookSeverity = "high"
    #: Empty: every rule (R15 and R20 included); else only the listed rule ids.
    rules: tuple[str, ...] = ()
    enabled: bool = True
    timeout_seconds: int = Field(default=10, ge=1, le=60)
    #: PEM file with the certificate(s) to trust instead of the system store (a company CA).
    ca_file: Path | None = None

    @field_validator("ca_file", mode="before")
    @classmethod
    def _no_ca_file(cls, value: Any) -> Any:
        return None if value == "" else value

    @field_validator("rules")
    @classmethod
    def _rule_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not re.fullmatch(_RULE_ID, rule) for rule in value):
            raise ValueError("webhook rules must be rule ids such as R01 or R20-email")
        if len(set(value)) != len(value):
            raise ValueError("webhook rules must not repeat a rule id")
        return value

    @model_validator(mode="after")
    def _target(self) -> WebhookConfig:
        if self.format != "generic":
            if self.url:
                raise ValueError(
                    f"the URL of a {self.format} webhook is a secret: store it with "
                    f"arcilogger-core secret set {self.url_name} and leave url empty"
                )
            return self
        problem = webhook_url_problem(self.url) if self.url else "url is required"
        if problem is not None:
            raise ValueError(f"webhooks.{self.name}.url: {problem}")
        return self

    @property
    def secret_name(self) -> str:
        """The secret store name of a ``generic`` webhook's HMAC secret."""
        return f"webhook.{self.name}.secret"

    @property
    def url_name(self) -> str:
        """The secret store name of a ``teams`` or ``slack`` webhook's URL."""
        return f"webhook.{self.name}.url"


class Config(_Model):
    #: The organisation that runs ARCILOGGER, shown in reports, e-mails, evidence packages and
    #: the web. Required for production (the installer asks for it, ``-SiteName``) but empty by
    #: default: a consumer that finds it empty leaves the name out (:attr:`site_name_set`).
    site_name: str = Field(default="", max_length=200)
    data_dir: Path
    #: Holds ``secret.key`` and ``secrets.json``; defaults to the config file's directory.
    secrets_dir: Path
    #: Empty on a new installation (the example's are commented out): every sender is then
    #: unknown (``unknown-<ip>``, or dropped: ``[collector] unknown_senders``) and
    #: :func:`setup_problems` warns.
    sources: tuple[SourceConfig, ...] = ()
    collector: CollectorConfig = CollectorConfig()
    seal: SealConfig = SealConfig()
    tsa: TsaConfig = TsaConfig()
    retention: RetentionConfig = RetentionConfig()
    replica: ReplicaConfig = ReplicaConfig()
    clock: ClockConfig = ClockConfig()
    network: NetworkConfig = NetworkConfig()
    database: DatabaseConfig = DatabaseConfig()
    api: ApiConfig = ApiConfig()
    ingest: IngestConfig = IngestConfig()
    worker: WorkerConfig = WorkerConfig()
    web: WebConfig = WebConfig()
    backup: BackupConfig = BackupConfig()
    smtp: SmtpConfig = SmtpConfig()
    webhooks: tuple[WebhookConfig, ...] = ()

    @field_validator("site_name")
    @classmethod
    def _site_name(cls, value: str) -> str:
        # One line of text: it goes into sentences, PDF headers and e-mail subjects.
        text = value.strip()
        if any(unicodedata.category(c) in {"Cc", "Cf", "Zl", "Zp"} for c in text):
            raise ValueError("site_name must be a single line without control characters")
        return text

    @property
    def site_name_set(self) -> bool:
        """Whether the organisation name is configured (:func:`setup_problems` reports it)."""
        return bool(self.site_name)

    @property
    def admin_dir(self) -> Path:
        """The browser administration's folder (ADR-0014): ``admin`` next to the secret store,
        ``C:\\ProgramData\\ARCILOGGER\\admin`` on the server. Not a key of its own (an older
        version would refuse the key after a rollback), but it follows ``secrets_dir``, which
        the administration agent can write. A reader that must not be pointed at other guard
        rails (``policy.json``, the Zamane records of :mod:`arcilogger_core.execpolicy`) takes
        them from the folder of its fixed ``--config`` path instead
        (``execpolicy.TrustAnchors``)."""
        return self.secrets_dir / "admin"

    @model_validator(mode="after")
    def _unique_sources(self) -> Config:
        names = [source.name for source in self.sources]
        addresses = [source.address for source in self.sources]
        if len(set(names)) != len(names):
            raise ValueError("source names must be unique")
        if len(set(addresses)) != len(addresses):
            raise ValueError("source addresses must be unique")
        if any(name.startswith("unknown-") for name in names):
            raise ValueError("source names starting with 'unknown-' are reserved")
        return self

    @model_validator(mode="after")
    def _webhooks(self) -> Config:
        names = [webhook.name for webhook in self.webhooks]
        if len(set(names)) != len(names):
            raise ValueError("webhook names must be unique")
        if len(names) > WEBHOOK_MAX:
            raise ValueError(f"at most {WEBHOOK_MAX} webhooks")
        return self

    def source_for(self, address: str) -> SourceConfig | None:
        """The source configured for exactly this sender address."""
        return next((s for s in self.sources if s.address == address), None)

    def source_config_for(self, address: str) -> SourceConfig | None:
        """The source a sender belongs to: exact address first, then the first matching
        network."""
        exact = self.source_for(address)
        if exact is not None:
            return exact
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return None
        for source in self.sources:
            if source.is_network and ip in ipaddress.ip_network(source.address):
                return source
        return None

    def source_name_for(self, address: str) -> str | None:
        """Spool name for a sender: exact address first, then the first matching network."""
        source = self.source_config_for(address)
        if source is None:
            return None
        if not source.is_network:
            return source.name
        # IPv6 ':' and zone '%' are not allowed in Windows folder names.
        ip = str(ipaddress.ip_address(address))
        return f"{source.name}-" + ip.replace(":", "-").replace("%", "-")


@dataclass(frozen=True)
class SetupProblem:
    """A setup value of a production configuration that is missing (``error``: the installation
    is not complete) or advisable (``warning``). ``message`` is "Türkçe [English]"."""

    level: Literal["error", "warning"]
    key: str
    message: str


def setup_problems(config: Config) -> list[SetupProblem]:
    """What a production configuration still lacks (``arcilogger-core config-check``, the
    installer's pre-flight check). Development and test configurations may lack these; every
    consumer of the configuration copes with the empty values."""
    problems = []
    if not config.site_name_set:
        problems.append(
            SetupProblem(
                "error",
                "site_name",
                "Kuruluş adı (site_name) ayarlanmamış: raporlar, e-postalar ve kanıt paketleri "
                "kuruluş adı olmadan oluşturulur; kurulumda -SiteName ile girin [the "
                "organisation name (site_name) is not set: reports, e-mails and evidence "
                "packages are made without it; enter it with -SiteName]",
            )
        )
    if not config.clock.servers:
        problems.append(
            SetupProblem(
                "error",
                "clock.fallback_server",
                "Saat sunucusu ayarlanmamış: clock.ntp_server ve clock.fallback_server boş "
                "[no time server is set: clock.ntp_server and clock.fallback_server are empty]",
            )
        )
    elif not config.clock.ntp_server:
        problems.append(
            SetupProblem(
                "warning",
                "clock.ntp_server",
                "Yerel saat kaynağı (clock.ntp_server) ayarlanmamış: saat yalnızca yedek "
                f"sunucuyla ({config.clock.fallback_server}) eşitlenir; kurulumda -NtpServer ile "
                "girin [no local time source (clock.ntp_server) is set: the clock follows only "
                f"the fallback server ({config.clock.fallback_server}); enter it with -NtpServer]",
            )
        )
    if not config.sources:
        # A valid state (a new installation starts with none), but no device is recorded as a
        # source: the firewall opens 514 to no sender and R15 watches nothing.
        problems.append(
            SetupProblem(
                "warning",
                "sources",
                "Log kaynağı ([[sources]]) tanımlanmamış: güvenlik duvarınızın ve ana "
                "yönlendiricinizin [[sources]] kayıtlarını arcilogger.toml dosyasına ekleyin "
                "(docs/DEVICE-SETUP.md bölüm 4); o zamana kadar kurulumun güvenlik duvarı 514'ü "
                "hiçbir göndericiye açmaz ve sessiz kaynak uyarısı (R15) hiçbir kaynağı izlemez "
                "[no log source ([[sources]]) is configured: add the [[sources]] of your firewall "
                "and core router to arcilogger.toml (docs/DEVICE-SETUP.md section 4); until then "
                "the installer's firewall opens 514 to no sender and the silent-source alert "
                "(R15) watches no source]",
            )
        )
    return problems


def default_config_path() -> Path:
    override = os.environ.get("ARCILOGGER_CONFIG")
    if override:
        return Path(override)
    if sys.platform == "win32":
        path = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "ARCILOGGER"
    else:
        path = Path("/etc/arcilogger")
    return path / "arcilogger.toml"


# -- the installation's own folders (ADR-0014, Day 0 note D0-2) -----------------------------------

#: The installer's record of the data root, next to the configuration file
#: (``C:\\ProgramData\\ARCILOGGER\\data-root.txt``): one line, the absolute path of ``data_dir``.
#: The installer writes it before the administration agent may create files in that folder;
#: every service and task reads it.
DATA_ROOT_RECORD = "data-root.txt"


class ConfigLocationError(ValueError):
    """``secrets_dir`` or ``data_dir`` is not the installation's own folder, or the record that
    says which folder it is cannot be used: the configuration is not used
    (:func:`check_fixed_location`). ``key`` is the key, ``configured`` its value, ``expected``
    the installation's folder (None when the record cannot tell it; ``record_problem`` then
    says why); ``data_root`` the data root known to be the installation's, where an alert about
    it may go (None when none is known: the configured ``data_dir`` is not trusted for it)."""

    def __init__(
        self,
        key: str,
        configured: Path,
        expected: Path | None,
        *,
        data_root: Path | None,
        record_problem: str | None = None,
    ) -> None:
        if expected is None:
            text = (
                f"{key} ({configured}) denetlenemedi: kurulum kaydı {DATA_ROOT_RECORD} "
                f"kullanılamıyor ({record_problem}); yapılandırma kullanılmadı [{key} "
                f"({configured}) cannot be checked: the installation record {DATA_ROOT_RECORD} "
                f"is unusable ({record_problem}); the configuration was not used]"
            )
        else:
            text = (
                f"{key} ({configured}) kurulumun klasörü ({expected}) değil; yapılandırma "
                f"kullanılmadı [{key} ({configured}) is not the installation's folder "
                f"({expected}); the configuration was not used]"
            )
        super().__init__(text)
        self.key = key
        self.configured = configured
        self.expected = expected
        self.data_root = data_root
        self.record_problem = record_problem


def _absolute(path: Path) -> Path:
    """``path`` made absolute without following links: the configured text itself must name
    the installation's folder."""
    return Path(os.path.abspath(path))  # noqa: PTH100 - lexical on purpose


def _same_folder(first: Path, second: Path) -> bool:
    return os.path.normcase(_absolute(first)) == os.path.normcase(_absolute(second))


def recorded_data_root(config_path: Path) -> Path | None:
    """The data root the installer recorded next to ``config_path`` (:data:`DATA_ROOT_RECORD`),
    or None without a record (an installation older than ADR-0014, a development machine):
    then ``data_dir`` is not checked. A record that exists but cannot be read, is not UTF-8 or
    is not one line with an absolute path raises ``OSError`` or ``ValueError``: it fails
    closed, never as if it were missing."""
    try:
        text = (config_path.parent / DATA_ROOT_RECORD).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as exc:  # saved as UTF-16 by Notepad, say
        raise ValueError("not UTF-8") from exc
    lines = text.lstrip("\ufeff").strip().splitlines()
    if len(lines) != 1 or not Path(lines[0].strip()).is_absolute():
        raise ValueError("not one line with an absolute path")
    return Path(lines[0].strip())


def check_fixed_location(config: Config, config_path: Path) -> None:
    """Refuse a configuration that moves the installation's folders (Day 0 note D0-2).

    The administration agent can write ``arcilogger.toml``, and ``secrets_dir`` chooses the
    secret store, ``data_dir`` the spool, the vault and the task requests. The browser never
    changes either key, so every runner (the evidence tasks, ApplySystem, the API, the worker)
    calls this right after :func:`load_config` with its own fixed ``--config`` path (or
    :func:`default_config_path`), never with a value read from the file:

    * ``secrets_dir`` must be the folder of ``config_path`` (its default);
    * ``data_dir`` must be the data root the installer recorded (:func:`recorded_data_root`),
      when there is a record; a record that cannot be used refuses the configuration too.

    Raises :class:`ConfigLocationError` (a ``ValueError``). Its ``data_root`` is the recorded
    root, or None without a usable record: an unchecked ``data_dir`` never receives an alert."""
    try:
        root = recorded_data_root(config_path)
    except (OSError, ValueError) as exc:
        problem = (exc.strerror or type(exc).__name__) if isinstance(exc, OSError) else str(exc)
        raise ConfigLocationError(
            "data_dir", config.data_dir, None, data_root=None, record_problem=problem
        ) from exc
    if root is not None and not _same_folder(config.data_dir, root):
        raise ConfigLocationError("data_dir", config.data_dir, root, data_root=root)
    if not _same_folder(config.secrets_dir, config_path.parent):
        raise ConfigLocationError(
            "secrets_dir", config.secrets_dir, _absolute(config_path.parent), data_root=root
        )


def parse_config(data: bytes, path: Path) -> Config:
    """Validate the bytes of the configuration file at ``path`` (``secrets_dir`` defaults to
    its folder). :func:`load_config` and the live reload (:mod:`arcilogger_core.configwatch`)
    share it, so a reloaded file means exactly what it means at start-up."""
    raw = tomllib.loads(data.decode("utf-8"))
    raw.setdefault("secrets_dir", str(path.parent))
    return Config.model_validate(raw)


def load_config(path: Path | None = None) -> Config:
    """Read and validate the configuration file."""
    config_path = path or default_config_path()
    return parse_config(config_path.read_bytes(), config_path)
