"""The web interface's own TLS certificate (``[web]``, :mod:`arcilogger_core.webtls`).

Every certificate and key is generated here, in ``tmp_path``, at test time: nothing of the kind is
in the repository. Names are the documentation's fictional ones (``arcilogger.ornek.example``,
172.20.x addresses, RFC 5737 addresses).
"""

from __future__ import annotations

import ipaddress
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from pydantic import ValidationError

from arcilogger_core.cli import main
from arcilogger_core.config import Config, WebConfig, parse_config
from arcilogger_core.webtls import (
    EXPIRY_WARNING_DAYS,
    WEB_TLS_DIR,
    check_web_tls,
    web_tls_folder,
)

#: The check runs at the real time in the command line tests, so the certificates are made around
#: it (whole seconds: certificate times have no fractions).
NOW = datetime.now(UTC).replace(microsecond=0)
NAME = "arcilogger.ornek.example"
ADDRESS = "172.20.10.37"
PEM = serialization.Encoding.PEM


def _name(text: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)])


def _ca() -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey]:
    key = ec.generate_private_key(ec.SECP256R1())
    certificate = (
        x509.CertificateBuilder()
        .subject_name(_name("Örnek A.Ş. Kurumsal CA"))
        .issuer_name(_name("Örnek A.Ş. Kurumsal CA"))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(NOW - timedelta(days=365))
        .not_valid_after(NOW + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return certificate, key


def write_pair(
    folder: Path,
    *,
    dns: tuple[str, ...] = (NAME,),
    ips: tuple[str, ...] = (ADDRESS,),
    not_before: datetime = NOW - timedelta(days=10),
    not_after: datetime = NOW + timedelta(days=365),
    server_auth: bool = True,
    rsa_key: bool = False,
    password: bytes | None = None,
    chain: bool = True,
    stem: str = "arcilogger",
) -> tuple[Path, Path, x509.Certificate]:
    """A certificate (leaf, then the issuing CA) and its private key, as an enterprise PKI
    would hand them out, written as PEM files into ``folder``."""
    ca, ca_key = _ca()
    key: rsa.RSAPrivateKey | ec.EllipticCurvePrivateKey = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        if rsa_key
        else ec.generate_private_key(ec.SECP256R1())
    )
    names: list[x509.GeneralName] = [x509.DNSName(n) for n in dns]
    names += [x509.IPAddress(ipaddress.ip_address(a)) for a in ips]
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(dns[0] if dns else "arcilogger"))
        .issuer_name(ca.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
    )
    if names:
        builder = builder.add_extension(x509.SubjectAlternativeName(names), critical=False)
    usage = ExtendedKeyUsageOID.SERVER_AUTH if server_auth else ExtendedKeyUsageOID.CLIENT_AUTH
    builder = builder.add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
    leaf = builder.sign(ca_key, hashes.SHA256())
    folder.mkdir(parents=True, exist_ok=True)
    certificate_file = folder / f"{stem}.crt.pem"
    key_file = folder / f"{stem}.key.pem"
    certificate_file.write_bytes(leaf.public_bytes(PEM) + (ca.public_bytes(PEM) if chain else b""))
    encryption: serialization.KeySerializationEncryption = (
        serialization.BestAvailableEncryption(password)
        if password
        else serialization.NoEncryption()
    )
    key_file.write_bytes(key.private_bytes(PEM, serialization.PrivateFormat.PKCS8, encryption))
    return certificate_file, key_file, leaf


def make_config(tmp_path: Path, web: str = "") -> tuple[Config, Path]:
    """A configuration file in ``tmp_path/programdata`` (its secrets_dir), with ``web`` as the
    body of its ``[web]`` table."""
    programdata = tmp_path / "programdata"
    programdata.mkdir(exist_ok=True)
    path = programdata / "arcilogger.toml"
    text = f'data_dir = "{(tmp_path / "data").as_posix()}"\nsite_name = "Örnek A.Ş."\n'
    if web:
        text += f"\n[web]\n{web}"
    path.write_text(text, encoding="utf-8")
    return parse_config(path.read_bytes(), path), path


def web_table(certificate: Path, key: Path) -> str:
    return f"tls_certificate_file = '{certificate}'\ntls_key_file = '{key}'\n"


def codes(report: Any) -> list[tuple[str, str]]:
    return [(problem.level, problem.code) for problem in report.problems]


# -- the [web] table ------------------------------------------------------------------------------


def test_internal_ca_is_the_default(tmp_path: Path) -> None:
    config, _ = make_config(tmp_path)
    assert config.web == WebConfig()
    assert config.web.tls_certificate_file is None
    assert config.web.tls_key_file is None
    assert config.web.own_certificate is False
    report = check_web_tls(config, hosts=(NAME,), now=NOW)
    assert report.mode == "internal"
    assert report.ok
    assert report.problems == ()
    assert report.certificate is None


@pytest.mark.parametrize(
    "body",
    [
        "tls_certificate_file = 'C:/ProgramData/ARCILOGGER/web-tls/arcilogger.crt.pem'\n",
        "tls_key_file = 'C:/ProgramData/ARCILOGGER/web-tls/arcilogger.key.pem'\n",
    ],
)
def test_certificate_and_key_go_together(tmp_path: Path, body: str) -> None:
    with pytest.raises(ValidationError, match=r"tls_certificate_file.*tls_key_file"):
        make_config(tmp_path, body)


@pytest.mark.parametrize(
    "path",
    [
        "web-tls/arcilogger.crt.pem",  # relative: the services run from other folders
        'C:/ProgramData/ARCILOGGER/web-tls/a"b.pem',  # would end the Caddyfile's quoted token
        "C:/ProgramData/ARCILOGGER/web-tls/{$X}.pem",  # a Caddyfile placeholder
        "C:/ProgramData/ARCILOGGER/web-tls/a\tb.pem",  # a control character
    ],
)
def test_paths_must_be_absolute_and_plain(path: str) -> None:
    with pytest.raises(ValidationError):
        WebConfig(tls_certificate_file=Path(path), tls_key_file=Path("C:/k.pem"))
    with pytest.raises(ValidationError):
        WebConfig(tls_certificate_file=Path("C:/c.pem"), tls_key_file=Path(path))


def test_windows_and_posix_absolute_paths_are_accepted() -> None:
    for path in ("C:/ProgramData/ARCILOGGER/web-tls/a.pem", r"C:\ProgramData\x.pem"):
        web = WebConfig(tls_certificate_file=Path(path), tls_key_file=Path(path))
        assert web.own_certificate is True
    # A POSIX path is absolute where it is one (a Linux development machine), never on Windows.
    posix = Path("/etc/arcilogger/web.pem")
    if posix.is_absolute():
        assert WebConfig(tls_certificate_file=posix, tls_key_file=posix).own_certificate
    else:
        with pytest.raises(ValidationError):
            WebConfig(tls_certificate_file=posix, tls_key_file=posix)


def test_the_folder_is_next_to_the_configuration(tmp_path: Path) -> None:
    config, path = make_config(tmp_path)
    assert WEB_TLS_DIR == "web-tls"
    assert web_tls_folder(config) == path.parent / "web-tls"


# -- the check of a certificate and key the customer supplies ------------------------------------


def test_a_valid_pair_passes_and_is_described(tmp_path: Path) -> None:
    config0, _ = make_config(tmp_path)
    certificate, key, leaf = write_pair(web_tls_folder(config0))
    config, _ = make_config(tmp_path, web_table(certificate, key))
    report = check_web_tls(config, hosts=(ADDRESS, NAME), now=NOW)
    assert report.mode == "files"
    assert report.problems == ()
    assert report.ok
    assert report.certificate is not None
    assert report.certificate.sha256 == leaf.fingerprint(hashes.SHA256()).hex()
    assert report.certificate.not_after == leaf.not_valid_after_utc
    assert set(report.certificate.names) == {NAME, ADDRESS}
    document = report.as_json()
    assert document["mode"] == "files"
    assert document["ok"] is True
    assert document["certificate"]["sha256"] == report.certificate.sha256
    assert document["certificate"]["not_after"] == leaf.not_valid_after_utc.isoformat()
    json.dumps(document)  # plain JSON


def test_an_rsa_key_and_a_certificate_without_chain_pass(tmp_path: Path) -> None:
    config0, _ = make_config(tmp_path)
    certificate, key, _ = write_pair(web_tls_folder(config0), rsa_key=True, chain=False)
    config, _ = make_config(tmp_path, web_table(certificate, key))
    assert check_web_tls(config, hosts=(NAME,), now=NOW).problems == ()


def test_files_outside_the_web_tls_folder_are_refused(tmp_path: Path) -> None:
    certificate, key, _ = write_pair(tmp_path / "elsewhere")
    config, _ = make_config(tmp_path, web_table(certificate, key))
    report = check_web_tls(config, hosts=(NAME,), now=NOW)
    assert not report.ok
    assert ("error", "web_tls_outside_folder") in codes(report)
    message = next(p.message for p in report.problems if p.code == "web_tls_outside_folder")
    assert "web-tls" in message
    assert "[" in message, "Türkçe [English]"


def test_missing_files_are_refused(tmp_path: Path) -> None:
    config0, _ = make_config(tmp_path)
    folder = web_tls_folder(config0)
    config, _ = make_config(tmp_path, web_table(folder / "yok.crt.pem", folder / "yok.key.pem"))
    report = check_web_tls(config, hosts=(NAME,), now=NOW)
    assert codes(report) == [("error", "web_tls_unreadable"), ("error", "web_tls_unreadable")]


def test_a_file_that_is_not_pem_is_refused(tmp_path: Path) -> None:
    config0, _ = make_config(tmp_path)
    certificate, key, _ = write_pair(web_tls_folder(config0))
    certificate.write_bytes(b"not a certificate\n")
    config, _ = make_config(tmp_path, web_table(certificate, key))
    assert ("error", "web_tls_certificate_invalid") in codes(
        check_web_tls(config, hosts=(NAME,), now=NOW)
    )
    write_pair(web_tls_folder(config0))  # a good certificate again
    key.write_bytes(certificate.read_bytes())  # a certificate where the key should be
    config, _ = make_config(tmp_path, web_table(certificate, key))
    assert ("error", "web_tls_key_invalid") in codes(check_web_tls(config, hosts=(NAME,), now=NOW))


def test_an_encrypted_key_is_refused(tmp_path: Path) -> None:
    """Caddy reads the key unattended at every start: it must not need a password."""
    config0, _ = make_config(tmp_path)
    certificate, key, _ = write_pair(web_tls_folder(config0), password=b"orn3k-parola")
    config, _ = make_config(tmp_path, web_table(certificate, key))
    assert codes(check_web_tls(config, hosts=(NAME,), now=NOW)) == [
        ("error", "web_tls_key_encrypted")
    ]


def test_a_key_of_another_certificate_is_refused(tmp_path: Path) -> None:
    config0, _ = make_config(tmp_path)
    folder = web_tls_folder(config0)
    certificate, _, _ = write_pair(folder, stem="one")
    _, other_key, _ = write_pair(folder, stem="two")
    config, _ = make_config(tmp_path, web_table(certificate, other_key))
    assert codes(check_web_tls(config, hosts=(NAME,), now=NOW)) == [
        ("error", "web_tls_key_mismatch")
    ]


def test_a_key_after_the_certificate_in_one_file_is_found(tmp_path: Path) -> None:
    """Some tools write the certificate and the key into one PEM file."""
    config0, _ = make_config(tmp_path)
    certificate, key, _ = write_pair(web_tls_folder(config0))
    key.write_bytes(certificate.read_bytes() + key.read_bytes())
    config, _ = make_config(tmp_path, web_table(certificate, key))
    assert check_web_tls(config, hosts=(NAME,), now=NOW).problems == ()


@pytest.mark.parametrize(
    ("not_before", "not_after", "expected"),
    [
        (NOW - timedelta(days=400), NOW - timedelta(seconds=1), ("error", "web_tls_expired")),
        (NOW + timedelta(days=1), NOW + timedelta(days=400), ("error", "web_tls_not_yet_valid")),
        (
            NOW - timedelta(days=300),
            NOW + timedelta(days=EXPIRY_WARNING_DAYS - 1),
            ("warning", "web_tls_expires_soon"),
        ),
    ],
)
def test_validity_period(
    tmp_path: Path, not_before: datetime, not_after: datetime, expected: tuple[str, str]
) -> None:
    config0, _ = make_config(tmp_path)
    certificate, key, _ = write_pair(
        web_tls_folder(config0), not_before=not_before, not_after=not_after
    )
    config, _ = make_config(tmp_path, web_table(certificate, key))
    report = check_web_tls(config, hosts=(NAME,), now=NOW)
    assert codes(report) == [expected]
    assert report.ok is (expected[0] == "warning")


def test_a_certificate_without_server_authentication_is_refused(tmp_path: Path) -> None:
    config0, _ = make_config(tmp_path)
    certificate, key, _ = write_pair(web_tls_folder(config0), server_auth=False)
    config, _ = make_config(tmp_path, web_table(certificate, key))
    assert codes(check_web_tls(config, hosts=(NAME,), now=NOW)) == [
        ("error", "web_tls_not_server_auth")
    ]


def test_host_names_are_compared_with_the_certificate_names(tmp_path: Path) -> None:
    config0, _ = make_config(tmp_path)
    certificate, key, _ = write_pair(
        web_tls_folder(config0), dns=("*.ornek.example",), ips=("192.0.2.10",)
    )
    config, _ = make_config(tmp_path, web_table(certificate, key))
    # A wildcard covers one label, case-insensitively; an address only as an IP name.
    for covered in ("ARCILOGGER.ornek.example", "192.0.2.10"):
        assert check_web_tls(config, hosts=(covered,), now=NOW).problems == (), covered
    # One address the certificate does not name: the browser warns there, the others work.
    report = check_web_tls(config, hosts=(ADDRESS, NAME), now=NOW)
    assert codes(report) == [("warning", "web_tls_name_not_covered")]
    assert ADDRESS in report.problems[0].message
    assert report.ok
    # None of the server's addresses: the certificate belongs to another server.
    for hosts in (("a.b.ornek.example",), ("ornek.example", ADDRESS)):
        report = check_web_tls(config, hosts=hosts, now=NOW)
        assert ("error", "web_tls_no_name_covered") in codes(report), hosts
        assert not report.ok
    # localhost is the server's own name for itself; it is never asked of a certificate.
    assert check_web_tls(config, hosts=("localhost", NAME), now=NOW).problems == ()


# -- arcilogger-core web-tls-check ----------------------------------------------------------------


def test_cli_reports_the_internal_ca(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, path = make_config(tmp_path)
    assert main(["--config", str(path), "web-tls-check", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report == {"mode": "internal", "ok": True, "problems": [], "certificate": None}
    assert main(["--config", str(path), "web-tls-check"]) == 0
    assert "tls internal" in capsys.readouterr().out


def test_cli_checks_the_own_certificate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config0, _ = make_config(tmp_path)
    certificate, key, leaf = write_pair(web_tls_folder(config0), ips=())
    _, path = make_config(tmp_path, web_table(certificate, key))
    arguments = ["--config", str(path), "web-tls-check", "--host", ADDRESS, "--host", NAME]
    assert main([*arguments, "--json"]) == 0, "a warning alone keeps 0"
    report = json.loads(capsys.readouterr().out)
    assert report["mode"] == "files"
    assert report["certificate"]["sha256"] == leaf.fingerprint(hashes.SHA256()).hex()
    assert [(p["level"], p["code"]) for p in report["problems"]] == [
        ("warning", "web_tls_name_not_covered")
    ]
    assert main(arguments) == 0
    out = capsys.readouterr().out
    assert "UYARI [WARNING]" in out
    assert NAME in out
    certificate.write_bytes(b"")
    assert main([*arguments, "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert main(arguments) == 1
    assert "HATA [ERROR]" in capsys.readouterr().out
