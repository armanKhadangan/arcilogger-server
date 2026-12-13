"""The web interface's own HTTPS certificate (``[web]``, Windows service ``ArciWeb``).

By default Caddy issues ARCILOGGER's certificates from its internal CA (``tls internal``) and the
users' PCs trust its root certificate. An organisation with its own PKI can give Caddy a
certificate and key instead (``[web] tls_certificate_file`` / ``tls_key_file``). The installer
asks :func:`check_web_tls` (``arcilogger-core web-tls-check``) before it writes them into
ArciWeb's service definition and refuses an error, so Caddy never starts with a pair it cannot
serve or one the browsers would refuse anyway:

* the files lie in the folder ``web-tls`` next to the configuration file (:func:`web_tls_folder`),
  the one folder whose rights the installer keeps to administrators, SYSTEM and ArciWeb (read);
* the certificate file is PEM, leaf first (intermediates may follow); the key file holds an
  unencrypted PEM private key (Caddy reads it unattended at every start) of that leaf;
* the leaf is valid now and allows server authentication when it lists extended key usages;
* at least one of the server's names (``--host``: ``-ServerAddress``, ``-ServerName``) is among the
  leaf's subject alternative names. A name it lacks is a warning: the browser warns there, and
  Caddy answers a client without a name it knows (an IP address the certificate lacks) from its
  internal CA. ``localhost`` is never asked of the certificate.

A leaf that expires within :data:`EXPIRY_WARNING_DAYS` days is a warning. Messages are
"Türkçe [English]"; the certificate's own text (names) is quoted, never a key.
"""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.x509.oid import ExtendedKeyUsageOID

from arcilogger_core.config import Config

#: The folder of the certificate and key, next to the configuration file.
WEB_TLS_DIR = "web-tls"
#: A certificate that expires within this many days is reported (warning).
EXPIRY_WARNING_DAYS = 30

_KEY_BLOCK = re.compile(
    rb"-----BEGIN ((?:[A-Z]+ )*PRIVATE KEY)-----\r?\n.*?-----END \1-----", re.DOTALL
)

Level = Literal["error", "warning"]


@dataclass(frozen=True)
class WebTlsProblem:
    """One finding: ``error`` refuses the pair, ``warning`` is reported."""

    level: Level
    code: str
    message: str


@dataclass(frozen=True)
class WebTlsCertificate:
    """What the installer prints and pins of the leaf certificate."""

    subject: str
    issuer: str
    not_before: datetime
    not_after: datetime
    #: SHA-256 of the leaf (DER), lower-case hex: the installer's HTTPS check accepts exactly it.
    sha256: str
    #: The DNS and IP subject alternative names.
    names: tuple[str, ...]


@dataclass(frozen=True)
class WebTlsReport:
    mode: Literal["internal", "files"]
    problems: tuple[WebTlsProblem, ...]
    certificate: WebTlsCertificate | None

    @property
    def ok(self) -> bool:
        return not any(problem.level == "error" for problem in self.problems)

    def as_json(self) -> dict[str, Any]:
        certificate = None
        if self.certificate is not None:
            leaf = self.certificate
            certificate = {
                "subject": leaf.subject,
                "issuer": leaf.issuer,
                "not_before": leaf.not_before.isoformat(),
                "not_after": leaf.not_after.isoformat(),
                "sha256": leaf.sha256,
                "names": list(leaf.names),
            }
        return {
            "mode": self.mode,
            "ok": self.ok,
            "problems": [
                {"level": p.level, "code": p.code, "message": p.message} for p in self.problems
            ],
            "certificate": certificate,
        }


def web_tls_folder(config: Config) -> Path:
    """``web-tls`` next to the configuration file (``C:\\ProgramData\\ARCILOGGER\\web-tls``)."""
    return config.secrets_dir / WEB_TLS_DIR


def _inside(path: Path, folder: Path) -> bool:
    absolute = os.path.normcase(os.path.abspath(path.parent))  # noqa: PTH100 - lexical on purpose
    return absolute == os.path.normcase(os.path.abspath(folder))  # noqa: PTH100


def _names(leaf: x509.Certificate) -> tuple[str, ...]:
    try:
        extension = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    except x509.ExtensionNotFound:
        return ()
    dns = extension.value.get_values_for_type(x509.DNSName)
    ips = extension.value.get_values_for_type(x509.IPAddress)
    return (*dns, *(str(ip) for ip in ips))


def _covers(names: Sequence[str], host: str) -> bool:
    """RFC 6125 6.4: an address matches an IP name, a name a DNS name case-insensitively, a
    ``*`` left-most label standing for exactly one label."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    for name in names:
        try:
            listed = ipaddress.ip_address(name)
        except ValueError:
            listed = None
        if address is not None or listed is not None:
            if address is not None and address == listed:
                return True
            continue
        wanted, pattern = host.lower().rstrip("."), name.lower().rstrip(".")
        if wanted == pattern:
            return True
        if pattern.startswith("*.") and "." in wanted:
            label, _, rest = wanted.partition(".")
            if label and rest == pattern[2:]:
                return True
    return False


def _server_auth(leaf: x509.Certificate) -> bool:
    try:
        usages = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    except x509.ExtensionNotFound:
        return True  # no restriction
    return (
        ExtendedKeyUsageOID.SERVER_AUTH in usages
        or ExtendedKeyUsageOID.ANY_EXTENDED_KEY_USAGE in usages
    )


def _spki(key: Any) -> bytes:
    return bytes(
        key.public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )


def check_web_tls(config: Config, hosts: Sequence[str], now: datetime) -> WebTlsReport:
    """Check ``[web]``'s certificate and key for the server names ``hosts`` at ``now``."""
    web = config.web
    if web.tls_certificate_file is None or web.tls_key_file is None:
        return WebTlsReport("internal", (), None)
    problems: list[WebTlsProblem] = []

    def problem(level: Level, code: str, turkish: str, english: str) -> None:
        problems.append(WebTlsProblem(level, code, f"{turkish} [{english}]"))

    def report(leaf: WebTlsCertificate | None = None) -> WebTlsReport:
        return WebTlsReport("files", tuple(problems), leaf)

    folder = web_tls_folder(config)
    contents: dict[str, bytes] = {}
    for key, path in (
        ("tls_certificate_file", web.tls_certificate_file),
        ("tls_key_file", web.tls_key_file),
    ):
        if not _inside(path, folder):
            problem(
                "error",
                "web_tls_outside_folder",
                f"web.{key} ({path}) {folder} klasöründe değil: yalnızca bu klasörün izinlerini "
                "kurulum yöneticilere, SYSTEM'e ve ArciWeb'e sınırlar",
                f"web.{key} ({path}) is not in {folder}: the installer keeps the rights of that "
                "folder only to administrators, SYSTEM and ArciWeb",
            )
            continue
        try:
            contents[key] = path.read_bytes()
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            problem(
                "error",
                "web_tls_unreadable",
                f"web.{key} okunamadı: {path} ({reason})",
                f"web.{key} cannot be read: {path} ({reason})",
            )
    if len(contents) < 2:
        return report()

    try:
        chain = x509.load_pem_x509_certificates(contents["tls_certificate_file"])
    except ValueError:
        chain = []
    if not chain:
        problem(
            "error",
            "web_tls_certificate_invalid",
            "web.tls_certificate_file PEM biçiminde bir sertifika içermiyor (önce sunucu "
            "sertifikası, ardından ara sertifikalar)",
            "web.tls_certificate_file holds no PEM certificate (the server certificate first, "
            "then the intermediates)",
        )
    block = _KEY_BLOCK.search(contents["tls_key_file"])
    private_key: Any = None
    if block is not None and b"ENCRYPTED" in block.group(0):
        problem(
            "error",
            "web_tls_key_encrypted",
            "web.tls_key_file parolayla şifrelenmiş: Caddy anahtarı her başlangıçta parolasız "
            "okur; şifresiz PEM olarak dışa aktarın",
            "web.tls_key_file is encrypted with a password: Caddy reads the key unattended at "
            "every start; export it as an unencrypted PEM",
        )
        return report()
    if block is not None:
        try:
            private_key = serialization.load_pem_private_key(block.group(0), password=None)
        except (TypeError, ValueError):
            private_key = None
    if private_key is None:
        problem(
            "error",
            "web_tls_key_invalid",
            "web.tls_key_file PEM biçiminde bir özel anahtar içermiyor",
            "web.tls_key_file holds no PEM private key",
        )
    if not chain or private_key is None:
        return report()

    leaf = chain[0]
    names = _names(leaf)
    described = WebTlsCertificate(
        subject=leaf.subject.rfc4514_string(),
        issuer=leaf.issuer.rfc4514_string(),
        not_before=leaf.not_valid_before_utc,
        not_after=leaf.not_valid_after_utc,
        sha256=leaf.fingerprint(hashes.SHA256()).hex(),
        names=names,
    )
    if _spki(private_key.public_key()) != _spki(leaf.public_key()):
        problem(
            "error",
            "web_tls_key_mismatch",
            "web.tls_key_file bu sertifikanın anahtarı değil (dosyadaki ilk sertifika sunucu "
            "sertifikası olmalı)",
            "web.tls_key_file is not the key of this certificate (the first certificate in the "
            "file must be the server certificate)",
        )
    if now < described.not_before:
        problem(
            "error",
            "web_tls_not_yet_valid",
            f"Sertifika henüz geçerli değil: {described.not_before.isoformat()} tarihinden sonra "
            "geçerli (sunucunun saatini de denetleyin)",
            f"the certificate is not valid yet: valid from {described.not_before.isoformat()} "
            "(check the server's clock too)",
        )
    elif now >= described.not_after:
        problem(
            "error",
            "web_tls_expired",
            f"Sertifikanın süresi {described.not_after.isoformat()} tarihinde doldu: yenilenmiş "
            "sertifikayı aynı dosyalara yazın",
            f"the certificate expired on {described.not_after.isoformat()}: write the renewed "
            "certificate into the same files",
        )
    elif described.not_after - now < timedelta(days=EXPIRY_WARNING_DAYS):
        days = (described.not_after - now).days
        problem(
            "warning",
            "web_tls_expires_soon",
            f"Sertifikanın süresi {days} gün içinde doluyor ({described.not_after.isoformat()}): "
            "yenileyin",
            f"the certificate expires within {days} days ({described.not_after.isoformat()}): "
            "renew it",
        )
    if not _server_auth(leaf):
        problem(
            "error",
            "web_tls_not_server_auth",
            "Sertifika sunucu kimlik doğrulamasına (serverAuth) izin vermiyor",
            "the certificate does not allow server authentication (serverAuth)",
        )
    wanted = [host for host in dict.fromkeys(hosts) if host and host.lower() != "localhost"]
    missing = [host for host in wanted if not _covers(names, host)]
    if wanted and len(missing) == len(wanted):
        listed = ", ".join(names) or "-"
        problem(
            "error",
            "web_tls_no_name_covered",
            f"Sertifika sunucunun adlarından hiçbirini ({', '.join(wanted)}) içermiyor; "
            f"sertifikadaki adlar: {listed}",
            f"the certificate names none of the server's names ({', '.join(wanted)}); "
            f"its names: {listed}",
        )
    else:
        for host in missing:
            problem(
                "warning",
                "web_tls_name_not_covered",
                f"Sertifika {host} adını içermiyor: tarayıcı bu adreste uyarır; sertifikadaki "
                "adlardan birini kullanın",
                f"the certificate does not name {host}: the browser warns at that address; use "
                "one of the certificate's names",
            )
    return report(described)
