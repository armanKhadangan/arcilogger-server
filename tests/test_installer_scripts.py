"""Windows installer: component manifest, PowerShell scripts, service definitions, Caddy.

The PowerShell checks run with every PowerShell found: Windows PowerShell 5.1 (``powershell``, the
production engine on Windows Server) and PowerShell 7 (``pwsh``, also on Linux CI runners).
``ARCILOGGER_PWSH`` may point at a pwsh binary. Without any PowerShell those tests are skipped,
except with ``ARCILOGGER_REQUIRE_PWSH=1`` (the installer workflow), where that is a failure.

``ARCILOGGER_CADDY`` pointing at a Caddy binary enables the Caddyfile tests against the real server
(the installer workflow downloads the pinned version and checks its SHA-256 first).
``ARCILOGGER_ISCC`` may point at Inno Setup's ``ISCC.exe`` (Windows) for the compile check of the
setup script.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import http.server
import importlib.util
import inspect
import io
import json
import os
import re
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any, Literal, NoReturn

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from uvicorn.middleware.proxy_headers import _TrustedHosts  # what ArciApi trusts (cli.py)

from arcilogger_api.compliance.cards import last_maintenance
from arcilogger_core import cli, sealedfile, timeutil
from arcilogger_core.admin.contract import (
    AdminPolicy,
    DocumentError,
    Event,
    JarsFile,
    SystemJournalLine,
    SystemPlan,
    SystemStatus,
    parse_document,
)
from arcilogger_core.config import TURKTRUST_ROOT_FINGERPRINTS, ApiConfig, load_config
from arcilogger_core.fsutil import atomic_write_bytes
from arcilogger_core.layout import Layout
from arcilogger_core.rawlog import format_line
from arcilogger_core.secretstore import KAMUSM_CUSTOMER, KAMUSM_PASSWORD, SecretStore
from arcilogger_core.selftest import ROWS as SELFTEST_ROWS

REPO = Path(__file__).parents[1]
WINDOWS = REPO / "deploy" / "windows"
INSTALLER = WINDOWS / "installer"
SERVICES = WINDOWS / "services"
CADDYFILE = WINDOWS / "caddy" / "Caddyfile"
#: TÜRKTRUST's H7 root, shipped in the bundle's roots\ and installed into kamusm-roots\ (0.3.1).
TURKTRUST_H7_FILE = "TURKTRUST_Elektronik_Sertifika_Hizmet_Saglayicisi_h7.crt"
COMPONENTS = INSTALLER / "components.json"
MODULE = INSTALLER / "ArciInstall.psm1"
INSTALL_SCRIPT = INSTALLER / "Install-Arcilogger.ps1"

#: The interpreter flags of every Python service (contract 9.6): isolated (-I: no PYTHON*
#: variable, no user site-packages), with -X utf8 -u for the PYTHONUTF8 / PYTHONUNBUFFERED that
#: -I ignores.
ISOLATED_SERVICE_FLAGS = "-I -X utf8 -u -m "
#: Python service -> (package run with -m, command line of its console-script launcher).
SERVICE_MODULES = {
    "ArciCollector": ("arcilogger_collector", 'run --config "{{CONFIG}}"'),
    "ArciIngest": ("arcilogger_ingest", 'run --config "{{CONFIG}}"'),
    "ArciWorker": ("arcilogger_worker", 'run --config "{{CONFIG}}"'),
    "ArciApi": ("arcilogger_api", 'serve --config "{{CONFIG}}"'),
}
#: The administration agent of the browser administration (ADR-0014): a module of the core
#: package, run like the other Python services.
ADMIN_SERVICE = ("arcilogger_core.admin", 'serve --config "{{CONFIG}}"')
SERVICE_ENTRY_POINTS = {
    **{
        name: ("python.exe", f"{ISOLATED_SERVICE_FLAGS}{module} {arguments}")
        for name, (module, arguments) in {**SERVICE_MODULES, "ArciAdmin": ADMIN_SERVICE}.items()
    },
    "ArciWeb": (
        "caddy.exe",
        'run --config "{{INSTALL_DIR}}\\caddy\\Caddyfile" --adapter caddyfile',
    ),
}
# Every element documented for WinSW v2.12.0 (doc/xmlConfigFile.md and
# doc/loggingAndErrorReporting.md of that release).
WINSW_ELEMENTS = {
    "id", "name", "description", "executable", "arguments", "startarguments", "stopexecutable",
    "stoparguments", "startmode", "delayedAutoStart", "depend", "logpath", "log", "onfailure",
    "resetfailure", "stoptimeout", "env", "interactive", "beeponshutdown", "download",
    "securityDescriptor", "serviceaccount", "workingdirectory", "priority",
    "stopparentprocessfirst", "waithint", "sleeptime", "extensions",
}  # fmt: skip
WELL_KNOWN = {"system": "S-1-5-18", "local_service": "S-1-5-19", "admins": "S-1-5-32-544"}
USERS_SID = "S-1-5-32-545"
#: OWNER RIGHTS: an entry for it replaces the implicit rights (read and change the permissions)
#: of whoever owns the path.
OWNER_RIGHTS_SID = "S-1-3-4"
TRUSTED_INSTALLER_SID = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
#: Accounts every Windows can name that stand in for a service in the ACL tests of state\crl
#: and state\renewal: NETWORK SERVICE and Guests. The plan gives neither anything, and the
#: administrator running the tests is a member of neither.
STAND_IN_SERVICES = ("S-1-5-20", "S-1-5-32-546")
BOM = b"\xef\xbb\xbf"
#: The organisation name and the admin PC of the fictional example network: the installer has
#: no default for either (product decisions D1, D3), so the dry runs pass them unless a test
#: checks what happens without them.
SITE_NAME = "Örnek A.Ş."
ADMIN_ADDRESS = "172.20.10.37"


def with_example_sources(text: str) -> str:
    """The example configuration with its commented-out [[sources]] (the fictional example
    network) switched on, as docs/DEVICE-SETUP.md tells an administrator: the "#" in front of
    those lines removed ("# " lines stay comments). The example itself configures none."""
    start = text.index("# --- Log sources")
    end = text.index("\n[collector]\n")
    return text[:start] + re.sub(r"(?m)^#(?=[^ \n]|$)", "", text[start:end]) + text[end:]


# --- helpers -------------------------------------------------------------------------------------


def _powershells() -> list[str]:
    found: list[str] = []
    if sys.platform == "win32" and (windows_ps := shutil.which("powershell")):
        found.append(windows_ps)
    override = os.environ.get("ARCILOGGER_PWSH")
    pwsh = override if override and Path(override).is_file() else shutil.which("pwsh")
    if pwsh:
        found.append(pwsh)
    return found


ENGINES = _powershells()


def _engine_id(engine: str | None) -> str:
    return Path(engine).stem.lower() if engine else "none"


ENGINE_PARAMS: list[str | None] = [*ENGINES] if ENGINES else [None]


@pytest.fixture(params=ENGINE_PARAMS, ids=_engine_id)
def engine(request: pytest.FixtureRequest) -> str:
    value: str | None = request.param
    if value is None:
        if os.environ.get("ARCILOGGER_REQUIRE_PWSH") == "1":
            pytest.fail("PowerShell is required (ARCILOGGER_REQUIRE_PWSH=1) but none was found")
        # The only test of the installer's restore against a real TimescaleDB runs in the Linux
        # job (ARCILOGGER_EXPECT_TIMESCALE=1): there it must not go quiet for want of pwsh.
        callspec = getattr(request.node, "callspec", None)
        if (
            os.environ.get("ARCILOGGER_EXPECT_TIMESCALE") == "1"
            and callspec is not None
            and callspec.params.get("server") == "timescaledb"
        ):
            pytest.fail("PowerShell is required for the TimescaleDB variant (EXPECT_TIMESCALE=1)")
        pytest.skip("no PowerShell available")
    return value


def is_windows_powershell(engine: str) -> bool:
    """Windows PowerShell 5.1 (powershell.exe), as opposed to PowerShell 7 (pwsh)."""
    return Path(engine).stem.lower() == "powershell"


def windows_powershell_module_path(value: str) -> str:
    """PSModulePath without PowerShell 7's module folders, as pwsh gives it to powershell.exe.

    pwsh removes its user, system and ``$PSHOME`` module folders only from a powershell.exe it
    starts itself; a program it started (pytest in a GitHub Actions step with ``shell: pwsh``)
    passes its PSModulePath on unchanged (about_PSModulePath, "Starting Windows PowerShell from
    PowerShell 7"). Windows PowerShell 5.1 then finds the PowerShell 7 copies of its own modules
    first and cannot load them ("The 'ConvertTo-SecureString' command was found in the module
    'Microsoft.PowerShell.Security', but the module could not be loaded"; Get-Acl too). Here every
    ``...\\PowerShell\\Modules`` folder goes (the tests need none of them) and the ``Modules``
    folder of every PowerShell 7 installation (the folder next to pwsh.dll).
    Initialize-ArciModulePath removes them in the installer scripts as well; the tests that
    start Windows PowerShell with them on purpose check that.
    """
    kept = []
    for entry in value.split(os.pathsep):
        folder = entry.strip().rstrip("\\/")
        if not folder:
            continue
        path = Path(folder)
        if path.name.lower() == "modules" and path.parent.name.lower() == "powershell":
            continue
        if (path.parent / "pwsh.dll").is_file():
            continue
        kept.append(entry.strip())
    return os.pathsep.join(kept)


def _set_variable(env: dict[str, str], name: str, value: str | None) -> None:
    """Environment names are case-insensitive on Windows (os.environ holds them upper-case)."""
    if sys.platform == "win32":
        for key in [k for k in env if k.upper() == name.upper()]:
            del env[key]
    if value is None:
        env.pop(name, None)
    else:
        env[name] = value


def powershell_environment(engine: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    _set_variable(env, "POWERSHELL_TELEMETRY_OPTOUT", "1")
    _set_variable(env, "POWERSHELL_UPDATECHECK", "Off")
    if is_windows_powershell(engine):
        inherited = next((v for k, v in env.items() if k.upper() == "PSMODULEPATH"), "")
        # Nothing left: Windows PowerShell builds its default module path itself.
        _set_variable(env, "PSModulePath", windows_powershell_module_path(inherited) or None)
    for name, value in (extra or {}).items():
        _set_variable(env, name, value)
    return env


def run_powershell(
    engine: str,
    script: Path,
    *args: str,
    timeout: int = 600,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    command = [engine, "-NoProfile", "-NonInteractive"]
    if sys.platform == "win32":
        command += ["-ExecutionPolicy", "Bypass"]
    command += ["-File", str(script), *args]
    env = powershell_environment(engine, env_extra)
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        env=env,
    )


def write_script(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8-sig")
    return path


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_sums(root: Path) -> None:
    lines = []
    for file in sorted(p for p in root.rglob("*") if p.is_file() and p.name != "SHA256SUMS"):
        lines.append(f"{sha256_bytes(file.read_bytes())}  {file.relative_to(root).as_posix()}")
    (root / "SHA256SUMS").write_bytes(("\n".join(lines) + "\n").encode())


def service_sid(name: str) -> str:
    digest = hashlib.sha1(name.upper().encode("utf-16-le")).digest()  # noqa: S324 - Windows' own derivation
    return "S-1-5-80-" + "-".join(str(part) for part in struct.unpack("<5I", digest))


def scram_verifier(password: str, salt: bytes, iterations: int = 4096) -> str:
    """Reference implementation (RFC 5802 / RFC 7677) for the PowerShell one."""
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", "sha256").digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", "sha256").digest()

    def b64(data: bytes) -> str:
        return base64.b64encode(data).decode()

    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


# --- components.json -----------------------------------------------------------------------------


def _components() -> list[dict[str, Any]]:
    data: dict[str, Any] = json.loads(COMPONENTS.read_text(encoding="utf-8"))
    components: list[dict[str, Any]] = data["components"]
    return components


def _is_placeholder(value: str) -> bool:
    return len(set(value)) <= 2 or value in "0123456789abcdef" * 4 or value == value[:16] * 4


def test_components_schema() -> None:
    data = json.loads(COMPONENTS.read_text(encoding="utf-8"))
    roles = set(data["roles"])
    assert roles == {"bundled", "operator"}
    names = [c["name"] for c in data["components"]]
    assert len(names) == len(set(names))
    checksums = [c["sha256"] for c in data["components"] if c["sha256"]]
    assert len(checksums) == len(set(checksums)), "two components share one checksum"
    for component in data["components"]:
        name = component["name"]
        assert component["role"] in roles, name
        for field in ("title", "version", "licence", "sha256_source"):
            assert isinstance(component[field], str), (name, field)
            assert component[field].strip(), (name, field)
        for field in ("licence_url", "download_page"):
            assert component[field].startswith("https://"), (name, field)
        url = component["url"]
        assert url is None or url.startswith("https://"), name
        sha256 = component["sha256"]
        if sha256 is None:
            assert component["verified_on"] is None, name
            assert component["sha256_source"].startswith("Not "), f"{name}: say why not"
        else:
            assert re.fullmatch(r"[0-9a-f]{64}", sha256), name
            assert not _is_placeholder(sha256), name
            assert url is not None, f"{name}: a checksum without a download URL"
            date.fromisoformat(component["verified_on"])
            assert component["file"] in url.replace("%2B", "+"), name
        sha512 = component.get("vendor_sha512")
        assert sha512 is None or re.fullmatch(r"[0-9a-f]{128}", sha512), name
        vendor_sums = component.get("vendor_checksum_url")
        assert vendor_sums is None or vendor_sums.startswith("https://"), name
        licence_sha256 = component["licence_sha256"]
        if licence_sha256 is not None:
            assert re.fullmatch(r"[0-9a-f]{64}", licence_sha256), name
            assert not _is_placeholder(licence_sha256), name
            # A checksum only makes sense for a file that cannot change: a tag, never a branch.
            assert not re.search(r"/(main|master|[A-Z0-9_]+_STABLE)/", component["licence_url"]), (
                name
            )


def test_bundled_components_carry_verified_licence_texts() -> None:
    """MIT and Apache-2.0 require the licence text with every copy (WinSW is installed 5 times)."""
    for component in _components():
        if component["role"] == "bundled":
            assert component["licence_sha256"], component["name"]
    build = (INSTALLER / "Build-ArciBundle.ps1").read_text(encoding="utf-8-sig")
    assert "function Get-VerifiedLicence" in build
    assert "licence_sha256" in build
    assert "'licenses/' + $licence.FileName" in build
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    assert "'installer', 'scripts', 'tasks', 'desktop', 'config', 'docs', 'licenses'" in script
    assert "THIRD-PARTY-NOTICES.txt" in script


def test_bundle_notices_cover_every_shipped_python_and_npm_package() -> None:
    """THIRD-PARTY-NOTICES.txt names every shipped package, not only components.json: the build
    runs tools/release/third_party_notices.py (tests/test_third_party_notices.py) with the shipped
    Python over the third-party wheels of wheels\\deps and the npm packages the web interface is
    built from, after both exist, and appends its section to the notices; the licence texts land
    in the bundle's licenses\\ folder, which SHA256SUMS, Setup and the installer carry whole."""
    build = (INSTALLER / "Build-ArciBundle.ps1").read_text(encoding="utf-8-sig")
    start = build.index(
        "Invoke-ArciExe -FilePath $buildPython -ArgumentList @(\n    '-I', (Join-Path"
    )
    call = build[start : build.index(")\n", build.index("'--output'", start)) + 1]
    assert "(Join-Path $RepoRoot 'tools\\release\\third_party_notices.py')" in call
    for argument in (
        "'--wheels', $depWheels",  # the third-party wheels only, not wheels\arcilogger
        "'--uv-lock', (Join-Path $RepoRoot 'uv.lock')",
        "'--npm-lock', (Join-Path $RepoRoot 'web\\package-lock.json')",
        "'--node-modules', (Join-Path $RepoRoot 'web\\node_modules')",
        "'--licenses', (Join-Path $stage 'licenses')",
        "'--output', $packageNotices",
    ):
        assert argument in call, argument
    assert "$depWheels = Join-Path $wheels 'deps'" in build
    downloaded = build.index("'--dest', $depWheels")
    web_built = build.index("Invoke-ArciExe -FilePath 'npm' -ArgumentList @('run', 'build')")
    appended = build.index(
        "[void]$notices.Append([System.IO.File]::ReadAllText($packageNotices, "
        "[System.Text.Encoding]::UTF8))"
    )
    components = build.index("foreach ($component in $catalog.components) {\n    [void]$notices")
    written = build.index("Write-ArciUtf8File -Path (Join-Path $stage 'THIRD-PARTY-NOTICES.txt')")
    sums = build.index("$sums = @(Get-StageFiles")
    assert downloaded < web_built < start < components < appended < written < sums
    # Every file of the stage, licenses\python\ and licenses\npm\ included, is in SHA256SUMS.
    stage_files = _function(build, "Get-StageFiles")
    assert "Get-ChildItem -LiteralPath $stageRoot -Recurse -File" in stage_files
    # Setup copies the whole bundle; the installer copies licenses\ with its subfolders.
    iss = (INSTALLER / "ARCILOGGER.iss").read_text(encoding="utf-8-sig")
    assert 'Source: "{#BundleDir}\\*"; DestDir: "{tmp}\\bundle"; Flags: recursesubdirs' in iss
    support = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    support = support[support.index("Invoke-Step 'support.copy'") :]
    support = support[: support.index("Invoke-Step 'version.write'")]
    assert "Copy-Item -LiteralPath $source -Destination $InstallDir -Recurse -Force" in support


def test_bundled_postgresql_is_pinned_on_first_download() -> None:
    """0.4.0 P1: EDB's PostgreSQL 16 binaries archive (no installer). EDB publishes no checksum, so
    the release job pins it on its first download (-PinComponent); until then the build leaves it
    out and setup uses an operator-installed PostgreSQL 16. The build checks the layout (S1) and
    packs only the server folders."""
    postgres = next(c for c in _components() if c["name"] == "postgresql_binaries")
    assert postgres["version"].startswith("16.")
    assert postgres["url"] == (
        "https://get.enterprisedb.com/postgresql/"
        f"postgresql-{postgres['version']}-5-windows-x64-binaries.zip"
    )
    assert postgres["file"] in postgres["url"]
    assert postgres["licence_url"].endswith(
        f"/REL_{postgres['version'].replace('.', '_')}/COPYRIGHT"
    )
    assert set(postgres["layout"]) >= {
        "pgsql/bin/initdb.exe", "pgsql/bin/pg_ctl.exe", "pgsql/bin/psql.exe",
        "pgsql/bin/pg_dump.exe", "pgsql/bin/pg_restore.exe",
        "pgsql/share/extension/pg_trgm.control",
    }  # fmt: skip
    assert postgres["keep"] == ["pgsql/bin", "pgsql/lib", "pgsql/share"]
    # pinned by the release job's first download; every later build refuses another file
    assert re.fullmatch(r"[0-9a-f]{64}", postgres["sha256"])
    assert postgres["verified_on"] == "2026-11-08"
    assert "workflow_dispatch run 42522270612" in postgres["sha256_source"]
    build = (INSTALLER / "Build-ArciBundle.ps1").read_text(encoding="utf-8-sig")
    assert "[string[]]$PinComponent = @()," in build
    assert "function Get-PinnedComponent" in build
    assert "Write-Host ('PIN {0} {1} {2}' -f $name, $sha256, $url)" in build
    assert "elseif (-not $component.required) {" in build
    packed = build[build.index("function New-PostgresServerZip") :]
    packed = packed[: packed.index("\n}")]
    assert "foreach ($path in @($Component.layout))" in packed
    assert "throw (" in packed
    workflow = (REPO / ".github" / "workflows" / "installer.yml").read_text(encoding="utf-8")
    assert "PIN_COMPONENTS: ${{ inputs.pin_components }}" in workflow
    assert "-PinComponent $pins" in workflow
    assert "if ($pin -notmatch '^[a-z0-9_]+$')" in workflow


_DOWNLOAD_SCRIPT = r"""
Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
$script:calls = New-Object System.Collections.Generic.List[string]
$script:answers = @()
function Write-ArciInfo([string]$Text) { $script:calls.Add('info') }
function Start-Sleep { param([int]$Seconds) $script:calls.Add('sleep ' + $Seconds) }
function Invoke-WebRequest {
    param([string]$Uri, [string]$OutFile, [switch]$UseBasicParsing)
    $script:calls.Add('get')
    $next = $script:answers[0]
    $script:answers = @($script:answers | Select-Object -Skip 1)
    if ($next -eq 'ok') { [System.IO.File]::WriteAllText($OutFile, 'data'); return }
    [System.IO.File]::WriteAllText($OutFile, 'half')
    $exception = New-Object System.Exception ('simulated ' + $next)
    if ($next -ne 'none') {
        # as both editions carry it: the HTTP answer in Response.StatusCode
        $response = [pscustomobject]@{ StatusCode = [int]$next }
        $exception | Add-Member -NotePropertyName Response -NotePropertyValue $response
    }
    throw $exception
}
@@FUNCTION@@
$report = [ordered]@{}
foreach ($case in @(
        @{ name = 'retried'; answers = @('504', '502', 'ok') },
        @{ name = 'refused'; answers = @('404') },
        @{ name = 'given-up'; answers = @('504', '504', '504', '504') },
        @{ name = 'dropped'; answers = @('none', 'ok') })) {
    $script:calls.Clear()
    $script:answers = $case.answers
    $out = Join-Path $PSScriptRoot ($case.name + '.bin')
    $failure = $null
    try { Save-ArciDownload -Url 'https://example.invalid/file.zip' -OutFile $out }
    catch { $failure = $_.Exception.Message }
    $file = $null
    if (Test-Path -LiteralPath $out) { $file = [System.IO.File]::ReadAllText($out) }
    $report[$case.name] = [ordered]@{
        calls = $script:calls.ToArray(); error = $failure; file = $file
    }
}
$report | ConvertTo-Json -Depth 4
"""


def test_bundle_downloads_retry_a_passing_server_error(engine: str, tmp_path: Path) -> None:
    """Two 0.4.0 release builds stopped on GitHub answering 504 to a release download: a server
    error or a dropped connection is tried again (10, 30, 90 s), a 4xx answer stops at once, and
    after the last wait the error goes to the build as before. The SHA-256 checks stay with the
    callers, so a retry never lets another file in."""
    build = (INSTALLER / "Build-ArciBundle.ps1").read_text(encoding="utf-8-sig")
    function = _function(build, "Save-ArciDownload")
    assert build.count("Invoke-WebRequest -Uri") == 1, "every download goes through the helper"
    assert build.count("Save-ArciDownload -Url $url -OutFile $partial") == 3
    script = write_script(
        tmp_path / "download.ps1", _DOWNLOAD_SCRIPT.replace("@@FUNCTION@@", function + "\n}")
    )
    result = run_powershell(engine, script)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    retried = ["get", "info", "sleep 10", "get", "info", "sleep 30", "get"]
    assert report["retried"]["calls"] == retried
    assert report["retried"]["error"] is None
    assert report["retried"]["file"] == "data", "the half file of a failed try is gone"
    assert report["refused"]["calls"] == ["get"], "a 404 is not tried again"
    assert report["refused"]["error"] == "simulated 404"
    given_up = report["given-up"]
    assert [c for c in given_up["calls"] if c.startswith("sleep")] == [
        "sleep 10", "sleep 30", "sleep 90",
    ]  # fmt: skip
    assert given_up["calls"].count("get") == 4
    assert given_up["error"] == "simulated 504"
    assert report["dropped"]["calls"] == ["get", "info", "sleep 10", "get"]
    assert report["dropped"]["file"] == "data"


def test_timescaledb_is_opt_in_until_the_licence_decision() -> None:
    build = (INSTALLER / "Build-ArciBundle.ps1").read_text(encoding="utf-8-sig")
    assert "[switch]$IncludeTimescaleDB" in build
    assert "$component.name -eq 'timescaledb' -and -not $IncludeTimescaleDB" in build
    timescale = next(c for c in _components() if c["name"] == "timescaledb")
    assert "Timescale License" in timescale["licence"]


def test_bundled_components_are_pinned_verified_release_downloads() -> None:
    bundled = {c["name"]: c for c in _components() if c["role"] == "bundled"}
    assert set(bundled) == {"python", "winsw", "caddy", "postgresql_binaries"}
    postgres = bundled.pop(
        "postgresql_binaries"
    )  # test_bundled_postgresql_is_pinned_on_first_download
    assert postgres["required"] is False
    for component in bundled.values():
        assert component["required"] is True
        assert component["sha256"]
        assert component["url"]
        # Fixed release assets only: never "latest" or a moving branch.
        assert "/releases/download/" in component["url"]
        assert "latest" not in component["url"]
    assert bundled["python"]["version"].startswith("3.12.")
    assert "x86_64-pc-windows-msvc-install_only" in bundled["python"]["url"]
    assert bundled["winsw"]["version"] == "2.12.0"
    assert bundled["winsw"]["url"].endswith("/v2.12.0/WinSW.NET461.exe")
    caddy = bundled["caddy"]
    assert f"/v{caddy['version']}/caddy_{caddy['version']}_windows_amd64.zip" in caddy["url"]
    assert caddy["licence"] == "Apache-2.0"
    assert bundled["winsw"]["licence"] == "MIT"


def test_unverified_components_are_operator_installed() -> None:
    components = {c["name"]: c for c in _components()}
    for component in components.values():
        if component["sha256"] is None:
            # an optional bundled one waits for its first download (-PinComponent, 0.4.0 P1)
            optional = component["role"] == "bundled" and component["required"] is False
            assert component["role"] == "operator" or optional, component["name"]
    # Could not be verified from the build environment: must stay null until someone does.
    assert components["postgresql"]["sha256"] is None
    assert components["zamane"]["sha256"] is None
    assert components["zamane"]["url"] is None
    assert components["timescaledb"]["required"] is False  # ARCILOGGER runs on plain PostgreSQL


# --- script files --------------------------------------------------------------------------------


def _powershell_files() -> list[Path]:
    return sorted([*WINDOWS.rglob("*.ps1"), *WINDOWS.rglob("*.psm1")])


@pytest.mark.parametrize("path", _powershell_files(), ids=lambda p: p.name)
def test_powershell_file_is_utf8_bom_crlf(path: Path) -> None:
    data = path.read_bytes()
    assert data.startswith(BOM), "Windows PowerShell 5.1 reads files without BOM as ANSI"
    body = data[len(BOM) :]
    body.decode("utf-8")
    assert b"\n" in body
    assert body.count(b"\n") == body.count(b"\r\n"), "every line must end with CRLF"


def test_inno_script_is_utf8_with_bom() -> None:
    data = (INSTALLER / "ARCILOGGER.iss").read_bytes()
    assert data.startswith(BOM), "Inno Setup reads non-ASCII text correctly only with a BOM"
    text = data[len(BOM) :].decode("utf-8")
    assert 'MessagesFile: "compiler:Languages\\Turkish.isl"' in text
    assert 'MessagesFile: "compiler:Default.isl"' in text
    assert "Install-Arcilogger.ps1" in text
    assert "-Uninstall" in text
    assert not re.search(r"(?im)^\s*Source:.*\.(exe|jar|msi|zip)\"", text), "no binaries"


def test_setup_counts_exit_0_or_1_only_when_this_bundle_is_recorded() -> None:
    """PowerShell also ends with 1 when a script stops before its first line (ADR-0007, section 7).

    After exit code 0 or 1 the setup .exe looks for its own bundle's fingerprint in VERSION.json,
    computed as the installer computes it: the SHA-256 of the bundle's SHA256SUMS.
    """
    text = (INSTALLER / "ARCILOGGER.iss").read_bytes()[len(BOM) :].decode("utf-8")
    assert "GetSHA256OfFile(ExpandConstant('{tmp}\\bundle\\SHA256SUMS'))" in text
    assert "ExpandConstant('{commonpf64}\\ARCILOGGER\\VERSION.json')" in text
    run = text[text.index("procedure RunArciInstaller") :]
    run = run[: run.index("\nend;")]
    assert run.index("Fingerprint := BundleFingerprint()") < run.index("Exec(")
    assert run.index("(ResultCode <> 0) and (ResultCode <> 1)") < run.index(
        "not BundleIsInstalled(Fingerprint)"
    )
    assert run.index("not BundleIsInstalled(Fingerprint)") < run.index("ResultCode = 1")
    module = MODULE.read_text(encoding="utf-8-sig")
    assert "$sumsPath = Join-Path $BundleRoot 'SHA256SUMS'" in module
    assert "Fingerprint = (Get-ArciFileSha256 -Path $sumsPath)" in module
    installer = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    record = installer[installer.index("Invoke-Step 'version.write'") :]
    record = record[: record.index("'VERSION.json'")]
    assert re.search(r"fingerprint\s*=\s*\$script:BundleInfo\.Fingerprint", record), record


def _iss() -> str:
    return (INSTALLER / "ARCILOGGER.iss").read_bytes()[len(BOM) :].decode("utf-8")


def _pascal(text: str, header: str) -> str:
    """One routine of the [Code] section, from its header to its closing "end;" at column 0."""
    begin = text.index(header + "(")
    return text[begin : text.index("\nend;", begin)].replace("\r\n", "\n")


#: The first statement of InstallerParameters: what the setup always ran (-Auto only).
SETUP_DEFAULT_PARAMETERS = (
    "Result := '-NoProfile -ExecutionPolicy Bypass -File \"' + "
    "ExpandConstant('{tmp}\\bundle\\installer\\Install-Arcilogger.ps1') + '\" -Auto';"
)


def setup_command_line(script: str, license_file: str | None, allow_uncovered: bool) -> str:
    """The PowerShell command line InstallerParameters builds (its statements are pinned by
    test_setup_passes_its_licence_switches_to_the_script)."""
    line = f'-NoProfile -ExecutionPolicy Bypass -File "{script}" -Auto'
    if license_file:
        line += f' -LicenseFile "{license_file}"'
    if allow_uncovered:
        line += " -AllowUncoveredUpgrade"
    return line


def windows_argv(command_line: str) -> list[str]:
    """Split a command line as the Microsoft C runtime does (powershell.exe's own argv):
    2n backslashes before a quote give n and toggle quoting, 2n+1 give n and a literal quote,
    other backslashes are literal; "" inside quotes is one literal quote."""
    args: list[str] = []
    current: list[str] = []
    quoted = started = False
    i = 0
    while i < len(command_line):
        char = command_line[i]
        if char == "\\":
            end = i
            while end < len(command_line) and command_line[end] == "\\":
                end += 1
            count = end - i
            started = True
            if end < len(command_line) and command_line[end] == '"':
                current.append("\\" * (count // 2))
                if count % 2:
                    current.append('"')
                    end += 1
            else:
                current.append("\\" * count)
            i = end
        elif char == '"':
            started = True
            if quoted and command_line[i + 1 : i + 2] == '"':
                current.append('"')
                i += 2
            else:
                quoted = not quoted
                i += 1
        elif char in " \t" and not quoted:
            if started:
                args.append("".join(current))
                current, started = [], False
            i += 1
        else:
            current.append(char)
            started = True
            i += 1
    if started:
        args.append("".join(current))
    return args


def test_windows_argv_follows_the_c_runtime_rules() -> None:
    assert windows_argv(r'-File "C:\a b\c.ps1" -Auto') == ["-File", r"C:\a b\c.ps1", "-Auto"]
    assert windows_argv(r'"C:\dir\\" x') == ["C:\\dir\\", "x"]
    assert windows_argv(r'"a\"b" "c""d"') == ['a"b', 'c"d']
    assert windows_argv(r'C:\a\b "" end') == [r"C:\a\b", "", "end"]


def test_setup_passes_its_licence_switches_to_the_script() -> None:
    """C-6: a customer with only the setup .exe can pass -LicenseFile and -AllowUncoveredUpgrade:
    /LICENSEFILE="<file>" and /ALLOWUNCOVEREDUPGRADE (any case, / or -) are read from the
    command line in InitializeSetup and appended to -Auto; without them the command line is the
    old one. A /LICENSEFILE that names no file stops the setup before anything is copied."""
    text = _iss()
    parameters = _pascal(text, "function InstallerParameters")
    statements = [line.strip() for line in parameters.splitlines()]
    start = statements.index(SETUP_DEFAULT_PARAMETERS)
    # the licence switches first; the setup pages' values of a first installation follow, as
    # test_setup_pages_ask_on_a_first_installation_only checks
    assert statements[start : start + 6] == [
        SETUP_DEFAULT_PARAMETERS,
        "if LicenseFileArgument <> '' then",
        "Result := Result + ' -LicenseFile \"' + LicenseFileArgument + '\"';",
        "if AllowUncoveredUpgrade then",
        "Result := Result + ' -AllowUncoveredUpgrade';",
        "if not FirstInstallation() then",
    ]
    run = _pascal(text, "procedure RunArciInstaller")
    assert "Parameters := InstallerParameters();" in run
    assert run.index("Parameters := InstallerParameters();") < run.index("Exec(")
    assert "-Auto" not in run, "one place builds the command line"
    # Read from the command line: every parameter, case-insensitive, "/" or "-".
    prefix = _pascal(text, "function HasSwitchPrefix")
    assert "(Copy(Param, 1, 1) = '/') or (Copy(Param, 1, 1) = '-')" in prefix
    for name in ("function SwitchGiven", "function SwitchValue"):
        routine = _pascal(text, name)
        assert "for I := 1 to ParamCount do" in routine, name
        assert "ParamStr(I)" in routine, name
    assert "Lowercase(Copy(Param, 2, Length(Param))) = Lowercase(Name)" in _pascal(
        text, "function IsSwitch"
    )
    value = _pascal(text, "function SwitchValue")
    assert "Head := Lowercase(Name) + '=';" in value
    assert "Result := Trim(Copy(Param, Length(Head) + 2, Length(Param)));" in value
    initialize = _pascal(text, "function InitializeSetup")
    assert "AllowUncoveredUpgrade := SwitchGiven('ALLOWUNCOVEREDUPGRADE');" in initialize
    assert "Given := SwitchValue('LICENSEFILE', Found);" in initialize
    assert "LicenseFileArgument := ResolveLicenseFile(Given);" in initialize
    refused = initialize[initialize.index("if LicenseFileArgument = '' then") :]
    assert "CustomMessage('LicenseFileMissing'), [Given]" in refused
    assert "Result := False;" in refused
    # Quoted safely: a full path to an existing file, never one with a double quote (Windows
    # file names cannot hold one), so '"' + path + '"' is always exactly one argument.
    resolve = _pascal(text, "function ResolveLicenseFile")
    assert "if (Value = '') or (Pos('\"', Value) > 0) then\n    Exit;" in resolve
    assert resolve.count("FileExists(Candidate)") == 2
    assert "Candidate := ExpandFileName(Value);" in resolve
    assert "ExpandFileName(AddBackslash(ExpandConstant('{src}')) + Value)" in resolve
    for language in ("turkish", "english"):
        message = re.search(rf"(?m)^{language}\.LicenseFileMissing=(.+)\r?$", text)
        assert message is not None, language
        assert '"%1" (/LICENSEFILE)' in message.group(1)
        assert '/LICENSEFILE="C:\\Kurulum\\ARCI-L-....lic"' in message.group(1)
    # Every message the code uses exists in both languages.
    for name in sorted(set(re.findall(r"CustomMessage\('(\w+)'\)", text))):
        for language in ("turkish", "english"):
            assert re.search(rf"(?m)^{language}\.{name}=", text), (language, name)
    # The script takes exactly these parameters (a misspelt one stops it before its first line).
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    params = script[script.index("param(") : script.index("$ErrorActionPreference")]
    assert "[string]$LicenseFile," in params
    assert "[switch]$AllowUncoveredUpgrade," in params
    assert "[switch]$Auto," in params


def _iscc() -> str | None:
    """Inno Setup's compiler: ARCILOGGER_ISCC, or where Build-ArciBundle.ps1 looks for it."""
    override = os.environ.get("ARCILOGGER_ISCC")
    if override:
        return override
    for variable in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(variable)
        if base and (Path(base) / "Inno Setup 6" / "ISCC.exe").is_file():
            return str(Path(base) / "Inno Setup 6" / "ISCC.exe")
    return shutil.which("iscc")


@pytest.mark.skipif(sys.platform != "win32", reason="Inno Setup runs on Windows only")
def test_inno_script_compiles(tmp_path: Path) -> None:
    """ISCC compiles the setup and its [Code] section (an unknown function fails the compile).

    Needs Inno Setup 6.3 or newer, as Build-ArciBundle.ps1 does; skipped where it is not installed
    (the CI bundle build uses -NoInno).
    """
    iscc = _iscc()
    if iscc is None:
        pytest.skip(
            "Inno Setup 6 (ISCC.exe) not found; ARCILOGGER_ISCC=<ISCC.exe> enables this test"
        )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "SHA256SUMS").write_text("", encoding="utf-8")
    # SetupIconFile: the bundle carries the program's icon (Build-ArciBundle.ps1).
    icons = bundle / "desktop" / "icons"
    icons.mkdir(parents=True)
    shutil.copyfile(
        INSTALLER.parent / "desktop" / "icons" / "arcilogger.ico", icons / "arcilogger.ico"
    )
    out = tmp_path / "out"
    command = [
        iscc,
        "/Q",
        f"/DBundleDir={bundle}",
        "/DAppVersion=0.0.0",
        f"/O{out}",
        str(INSTALLER / "ARCILOGGER.iss"),
    ]
    result = subprocess.run(
        command, capture_output=True, text=True, errors="replace", timeout=600, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (out / "ARCILOGGER-Setup-0.0.0.exe").is_file()


_PARSE_SCRIPT = r"""
param([string]$ListPath, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
# Windows PowerShell 5.1 would otherwise write arrays as {"value": [...], "Count": n}.
if ($PSVersionTable.PSVersion.Major -lt 6) {
    Remove-TypeData -TypeName System.Array -ErrorAction SilentlyContinue
}
$parser = [System.Management.Automation.Language.Parser]
$results = @()
foreach ($path in [System.IO.File]::ReadAllLines($ListPath)) {
    if (-not $path) { continue }
    $tokens = $null
    $errors = $null
    $ast = $parser::ParseFile($path, [ref]$tokens, [ref]$errors)
    $newer = @()
    if ($PSVersionTable.PSVersion.Major -ge 7) {
        # Syntax that Windows PowerShell 5.1 (the server's PowerShell) cannot parse.
        $found = $ast.FindAll({
                param($node)
                $kind = $node.GetType().Name
                $operator = ''
                if ($node.PSObject.Properties['Operator']) { $operator = [string]$node.Operator }
                $nullConditional = $false
                if ($node.PSObject.Properties['NullConditional']) {
                    $nullConditional = [bool]$node.NullConditional
                }
                ($kind -eq 'TernaryExpressionAst') -or ($kind -eq 'PipelineChainAst') -or
                ($operator -eq 'QuestionQuestion') -or ($operator -eq 'QuestionQuestionEquals') -or
                $nullConditional
            }, $true)
        $newer = @($found | ForEach-Object {
                '{0}: {1}' -f $_.Extent.StartLineNumber, $_.Extent.Text
            })
    }
    # Windows PowerShell 5.1 leaves $PSScriptRoot empty while it evaluates the parameter defaults
    # of a script started with "powershell -File" (as the setup and the tests start the installer).
    # $PSCommandPath and $MyInvocation stay out of parameter defaults for the same reason.
    $rootDefaults = @()
    $variableAst = [System.Management.Automation.Language.VariableExpressionAst]
    $scriptPathVariables = @('PSScriptRoot', 'PSCommandPath', 'MyInvocation')
    if ($null -ne $ast.ParamBlock) {
        foreach ($parameter in $ast.ParamBlock.Parameters) {
            if ($null -eq $parameter.DefaultValue) { continue }
            $uses = @($parameter.DefaultValue.FindAll({
                        param($node)
                        ($node -is $variableAst) -and
                        ($scriptPathVariables -contains $node.VariablePath.UserPath)
                    }, $true))
            if ($uses.Count -gt 0) {
                $line = $parameter.Extent.StartLineNumber
                $rootDefaults += ('{0}: {1}' -f $line, $parameter.Extent.Text)
            }
        }
    }
    $results += [pscustomobject]@{
        path   = $path
        errors = @($errors | ForEach-Object { '{0}: {1}' -f $_.Extent.StartLineNumber, $_.Message })
        newer  = $newer
        script_root_defaults = $rootDefaults
    }
}
[pscustomobject]@{ version = $PSVersionTable.PSVersion.ToString(); results = $results } |
    ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $OutputPath -Encoding UTF8
"""


def test_powershell_scripts_parse(engine: str, tmp_path: Path) -> None:
    files = _powershell_files()
    listing = tmp_path / "files.txt"
    listing.write_text("\n".join(str(p) for p in files) + "\n", encoding="utf-8")
    output = tmp_path / "parse.json"
    script = write_script(tmp_path / "parse.ps1", _PARSE_SCRIPT)
    result = run_powershell(engine, script, "-ListPath", str(listing), "-OutputPath", str(output))
    assert result.returncode == 0, result.stdout + result.stderr
    report = read_json(output)
    checked = {Path(item["path"]).name for item in report["results"]}
    assert checked == {p.name for p in files}
    for item in report["results"]:
        assert not item["errors"], (item["path"], item["errors"])
        assert not item["newer"], ("PowerShell 7-only syntax", item["path"], item["newer"])
        assert not item["script_root_defaults"], (
            "a parameter default uses $PSScriptRoot/$PSCommandPath/$MyInvocation ($PSScriptRoot is "
            "empty there under 'powershell -File' in Windows PowerShell 5.1): set it in the body",
            item["path"],
            item["script_root_defaults"],
        )


# --- service definitions -------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(SERVICE_ENTRY_POINTS))
def test_service_definition(name: str) -> None:
    path = SERVICES / f"{name}.xml"
    root = ET.parse(path).getroot()  # noqa: S314 - our own repository file
    assert root.tag == "service"
    assert {child.tag for child in root} <= WINSW_ELEMENTS, "only documented WinSW 2.12 options"
    assert root.findtext("id") == name
    executable, arguments = SERVICE_ENTRY_POINTS[name]
    command = root.findtext("executable") or ""
    assert command.startswith("{{INSTALL_DIR}}\\")
    assert command.endswith("\\" + executable)
    if name != "ArciWeb":
        assert command == f"{{{{INSTALL_DIR}}}}\\venv\\Scripts\\{executable}"
    assert root.findtext("arguments") == arguments
    assert root.findtext("startmode") == "Automatic"
    # The virtual account is set with sc.exe: WinSW 2.12 documents no option for it.
    assert root.find("serviceaccount") is None
    failures = root.findall("onfailure")
    assert failures
    assert all(f.get("action") == "restart" for f in failures)
    assert root.findtext("logpath") == "{{LOG_DIR}}"
    log = root.find("log")
    assert log is not None
    assert log.get("mode") == "roll-by-size"
    assert int(log.findtext("sizeThreshold") or 0) > 0
    assert int(log.findtext("keepFiles") or 0) > 0
    stop = root.findtext("stoptimeout") or ""
    assert re.fullmatch(r"\d+ sec", stop)


def test_collector_starts_immediately_others_delayed() -> None:
    for name in SERVICE_ENTRY_POINTS:
        root = ET.parse(SERVICES / f"{name}.xml").getroot()  # noqa: S314
        delayed = root.find("delayedAutoStart") is not None
        assert delayed is (name != "ArciCollector"), name


def test_service_set_matches_installer_and_placeholders_are_filled() -> None:
    module = MODULE.read_text(encoding="utf-8-sig")
    declared = re.search(r"\$script:ArciServiceNames = @\(([^)]*)\)", module)
    assert declared is not None
    names = re.findall(r"'([A-Za-z]+)'", declared.group(1))
    assert names[0] == "ArciCollector", "the collector starts first"
    # ArciAdmin writes the configuration the others load: it starts last and stops first.
    assert names[-1] == "ArciAdmin"
    assert set(names) == {p.stem for p in SERVICES.glob("*.xml")} == set(SERVICE_ENTRY_POINTS)

    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    block = re.search(r"function Get-TemplateValues \{(.*?)\n\}", script, re.S)
    assert block is not None
    keys = set(re.findall(r"(?m)^\s+([A-Z_]+)\s+=", block.group(1)))
    for xml_file in SERVICES.glob("*.xml"):
        used = set(re.findall(r"\{\{([A-Z_]+)\}\}", xml_file.read_text(encoding="utf-8")))
        assert used <= keys, (xml_file.name, used - keys)


def test_python_entry_points_match_the_contract() -> None:
    declared: dict[str, str] = {}
    for package in ("core", "collector", "ingest", "api", "worker"):
        project = tomllib.loads((REPO / package / "pyproject.toml").read_text(encoding="utf-8"))
        declared.update(project["project"].get("scripts", {}))
    assert declared["arcilogger-core"] == "arcilogger_core.cli:main"
    assert declared["arcilogger-collector"] == "arcilogger_collector.cli:main"
    # Every Python service runs "python -m <package>" (isolated, contract 9.6) instead of its
    # console-script launcher: the package's __main__.py must run exactly the launcher's main.
    for module, _ in SERVICE_MODULES.values():
        package = module.removeprefix("arcilogger_")
        command = module.replace("_", "-")
        assert declared[command] == f"{module}.cli:main", command
        main = (REPO / package / "src" / module / "__main__.py").read_text(encoding="utf-8")
        assert f"from {module}.cli import main" in main, module
        assert "raise SystemExit(main())" in main, module
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    assert "'upgrade', '--config', $ConfigPath" in script  # arcilogger-db upgrade --config
    assert "'secret', 'set', 'database.password'" in script


TASKS = WINDOWS / "tasks"
TASK_NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
#: A console-script launcher of a venv (arcilogger-api.exe, ...): it starts Python without -I.
LAUNCHER = re.compile(r"arcilogger-[a-z]+\.exe", re.IGNORECASE)


def test_python_services_and_tasks_run_isolated() -> None:
    """D-T10 (contract 9.6): every Python service and scheduled task runs the venv's python.exe
    isolated, so no environment variable (machine-wide or per service) can put a module, e.g. a
    sitecustomize.py that swaps the trusted licence keys, on its path; no launcher is used."""
    services = sorted(SERVICES.glob("*.xml"))
    assert {p.stem for p in services} == set(SERVICE_ENTRY_POINTS)
    for path in services:
        assert not LAUNCHER.search(path.read_text(encoding="utf-8")), path.name
        if path.stem == "ArciWeb":
            continue
        root = ET.parse(path).getroot()  # noqa: S314 - our own repository file
        executable = root.findtext("executable") or ""
        assert executable.endswith("venv\\Scripts\\python.exe"), (path.name, executable)
        arguments = root.findtext("arguments") or ""
        assert arguments.startswith("-I -X utf8 -u -m arcilogger_"), (path.name, arguments)
        names = [env.get("name") or "" for env in root.findall("env")]
        # Not even PYTHONUTF8 / PYTHONUNBUFFERED (ignored under -I: -X utf8 -u instead) or
        # PYTHONPATH: no PYTHON* variable at all.
        assert [n for n in names if n.upper().startswith("PYTHON")] == [], (path.name, names)
        assert "ARCILOGGER_CONFIG" in names, path.name
    tasks = sorted(TASKS.glob("*.xml"))
    assert len(tasks) >= 11
    for path in tasks:
        assert not LAUNCHER.search(path.read_text(encoding="utf-8")), path.name
        root = ET.parse(path).getroot()  # noqa: S314 - our own repository file
        command = root.findtext("t:Actions/t:Exec/t:Command", namespaces=TASK_NS)
        arguments = root.findtext("t:Actions/t:Exec/t:Arguments", namespaces=TASK_NS) or ""
        if path.stem == "ApplySystem":
            # The one SYSTEM task runs no Python of its own: the system's Windows PowerShell runs
            # Sync-ArciSystem.ps1 of the program folder, which runs the venv's python.exe -I.
            assert command == "%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
            assert arguments.startswith("-NoProfile -NonInteractive "), arguments
            sync = (WINDOWS / "scripts" / "Sync-ArciSystem.ps1").read_text(encoding="utf-8-sig")
            assert (
                "@('-I', '-m', 'arcilogger_core.admin', 'system-plan', '--config', $ConfigPath)"
                in sync
            )
            # The venv of the program folder the script belongs to (any -InstallDir).
            assert (
                "$Python = Join-Path (Split-Path -Parent $PSScriptRoot) 'venv\\Scripts\\python.exe'"
                in sync
            )
            continue
        assert command == "{{PYTHON}}"
        assert arguments.startswith("-I -m arcilogger_"), (path.name, arguments)
    # Register-ArciTasks.ps1 registers the definitions as they are: only {{PYTHON}} is filled in.
    register = (WINDOWS / "scripts" / "Register-ArciTasks.ps1").read_text(encoding="utf-8-sig")
    assert '.Replace("{{PYTHON}}", $Python)' in register
    assert "-Xml $xml -Force" in register


@pytest.mark.parametrize("name", sorted([*SERVICE_MODULES, "ArciAdmin"]))
def test_isolated_service_command_ignores_python_variables(name: str, tmp_path: Path) -> None:
    """The service's own interpreter flags (here with --help) start the package from the
    environment, and a sitecustomize.py on PYTHONPATH is not loaded; without -I it would be."""
    module, _ = {**SERVICE_MODULES, "ArciAdmin": ADMIN_SERVICE}[name]
    if importlib.util.find_spec(f"{module}.__main__") is None:
        pytest.skip(f"{module} has no entry point yet (WP1 delivers it, contract 4.3)")
    inject = tmp_path / "inject"
    inject.mkdir()
    marker = tmp_path / "loaded.txt"
    (inject / "sitecustomize.py").write_text(
        f"open({str(marker)!r}, 'a', encoding='utf-8').write('loaded')\n", encoding="utf-8"
    )
    env = {**os.environ, "PYTHONPATH": str(inject), "PYTHONSTARTUP": str(inject / "x.py")}
    control = subprocess.run(
        [sys.executable, "-c", "pass"], env=env, cwd=tmp_path, check=False, timeout=60
    )
    assert control.returncode == 0
    assert marker.is_file(), "the injection works without -I"
    marker.unlink()
    flags = ISOLATED_SERVICE_FLAGS.split()
    result = subprocess.run(
        [sys.executable, *flags, module, "--help"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not marker.exists(), "sitecustomize.py from PYTHONPATH was loaded"


DATABASE_SECRET = "database.password"


def test_core_secret_set_reads_the_database_password_from_stdin(tmp_path: Path) -> None:
    """The exact call the installer makes: the generated password piped into ``secret set``."""
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    assert f"'secret', 'set', '{DATABASE_SECRET}'" in script
    config = tmp_path / "arcilogger.toml"
    config.write_text(f'data_dir = "{(tmp_path / "data").as_posix()}"\n', encoding="utf-8")
    assert cli.main(["--config", str(config), "secret", "init"]) == 0
    stdin = sys.stdin
    # A UTF-8 BOM in front (Windows PowerShell 5.1 pipes) must not become part of the password.
    sys.stdin = StringIO("\ufeffAbc123piped\r\n")
    try:
        assert cli.main(["--config", str(config), "secret", "set", DATABASE_SECRET]) == 0
    finally:
        sys.stdin = stdin
    store = SecretStore(tmp_path / "secret.key", tmp_path / "secrets.json")
    assert store.get(DATABASE_SECRET) == "Abc123piped"


# --- Caddyfile -----------------------------------------------------------------------------------


def _csp() -> dict[str, list[str]]:
    text = CADDYFILE.read_text(encoding="utf-8")
    match = re.search(r'Content-Security-Policy "([^"]+)"', text)
    assert match is not None
    directives: dict[str, list[str]] = {}
    for part in match.group(1).split(";"):
        words = part.split()
        if words:
            directives[words[0]] = words[1:]
    return directives


def test_caddyfile_security_headers_and_proxy() -> None:
    text = CADDYFILE.read_text(encoding="utf-8")
    assert re.search(r"(?m)^\s*tls internal\b", text)
    assert re.search(r"(?m)^\s*admin off$", text)
    assert re.search(r"(?m)^\s*skip_install_trust$", text)
    assert re.search(r"(?m)^\s*Strict-Transport-Security \"max-age=\d+", text)
    assert re.search(r'(?m)^\s*X-Frame-Options "DENY"$', text)
    assert re.search(r'(?m)^\s*Referrer-Policy "no-referrer"$', text)
    assert re.search(r'(?m)^\s*X-Content-Type-Options "nosniff"$', text)
    assert re.search(r"(?m)^\s*-Server$", text)
    proxy = re.search(r"handle /api/\* \{\s*reverse_proxy (\S+)\s*\}", text)
    assert proxy is not None
    assert proxy.group(1) == "{$ARCILOGGER_API_UPSTREAM:127.0.0.1:8000}"
    assert "try_files {path} /index.html" in text
    csp = _csp()
    assert csp["default-src"] == ["'self'"]
    assert csp["script-src"] == ["'self'"], "no inline or external scripts"
    assert csp["frame-ancestors"] == ["'none'"]
    assert csp["object-src"] == ["'none'"]
    for sources in csp.values():
        assert not any(s.startswith(("http:", "https:", "*")) for s in sources), "no CDNs"


CADDY = os.environ.get("ARCILOGGER_CADDY")
needs_caddy = pytest.mark.skipif(
    not CADDY or not Path(CADDY).is_file(), reason="ARCILOGGER_CADDY not set"
)


def _caddy_env(tmp_path: Path, extra: dict[str, str]) -> dict[str, str]:
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "APPDATA": str(tmp_path / "appdata"),
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "ARCILOGGER_LOG_DIR": (tmp_path / "logs").as_posix(),
    }
    env.update(extra)
    return env


@needs_caddy
def test_caddyfile_adapts_to_https_only(tmp_path: Path) -> None:
    assert CADDY is not None
    result = subprocess.run(
        [CADDY, "adapt", "--config", str(CADDYFILE), "--adapter", "caddyfile"],
        capture_output=True,
        text=True,
        check=False,
        env=_caddy_env(tmp_path, {}),
    )
    assert result.returncode == 0, result.stderr
    config = json.loads(result.stdout)
    assert config["admin"]["disabled"] is True
    assert config["apps"]["pki"]["certificate_authorities"]["local"]["install_trust"] is False
    servers = config["apps"]["http"]["servers"]
    assert [server["listen"] for server in servers.values()] == [[":443"]], "no port 80"
    policies = config["apps"]["tls"]["automation"]["policies"]
    assert all(issuer["module"] == "internal" for p in policies for issuer in p["issuers"])


def _free_port() -> int:
    """A port that is free for TCP and for UDP: Caddy binds both (HTTP/3 listens on UDP).

    The system hands out TCP ports one after another, and Windows reserves UDP ranges (``netsh
    int ipv4 show excludedportrange protocol=udp``) that they can run into: every port picked there
    is refused for UDP (WSAEACCES), five in a row in CI run 49159778237."""
    for _ in range(_FREE_PORT_TRIES):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port: int = sock.getsockname()[1]
        if _udp_port_free(port):
            return port
    raise AssertionError(f"no port free for TCP and UDP in {_FREE_PORT_TRIES} tries")


def _udp_port_free(port: int) -> bool:
    """Whether ``port`` can be bound for UDP on every address, as Caddy binds it."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.bind(("", port))
        except OSError:
            return False
    return True


#: Ports the system hands out before :func:`_free_port` gives up; a reserved UDP range on Windows
#: holds up to a few hundred of them, and a try only binds two sockets.
_FREE_PORT_TRIES = 2000


def test_a_free_port_for_caddy_is_free_for_udp_as_well(monkeypatch: pytest.MonkeyPatch) -> None:
    """Caddy's HTTP/3 binds the port for UDP too: a port the system gives out for TCP is skipped
    while its UDP side is refused (a reserved UDP range on Windows, CI run 49159778237)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as held:
        held.bind(("", 0))
        port = held.getsockname()[1]
        assert not _udp_port_free(port)
    assert _udp_port_free(port)

    asked: list[int] = []

    def refused_three_times(candidate: int) -> bool:
        asked.append(candidate)
        return len(asked) > 3

    monkeypatch.setattr(sys.modules[__name__], "_udp_port_free", refused_three_times)
    port = _free_port()
    assert len(asked) == 4
    assert port == asked[-1]


#: How Caddy's log says that the port it was given could not be bound (``listen tcp :<port>:
#: bind: …``): EADDRINUSE on Linux and WSAEADDRINUSE on Windows (another socket took it), and
#: WSAEACCES, Windows' answer for a port another socket holds exclusively or a reserved range.
_CADDY_PORT_TAKEN = (
    "address already in use",
    "Only one usage of each socket address",
    "An attempt was made to access a socket in a way forbidden by its access permissions",
)
#: Ports tried, each free when it is picked, before a test gives up starting Caddy.
_CADDY_PORT_TRIES = 5


class _CaddyPortTakenError(Exception):
    """Caddy stopped because the port it was given could not be bound."""


def _caddy_errors(log: Path, start: int) -> list[str]:
    """The ``error`` messages of Caddy's log file from byte ``start`` on. The Caddyfile sends
    Caddy's own log to a file in ``ARCILOGGER_LOG_DIR``, so a failed start leaves stderr empty."""
    if not log.is_file():
        return []
    with log.open("rb") as handle:
        handle.seek(start)
        lines = handle.read().decode("utf-8", errors="replace").splitlines()
    errors = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("level") == "error":
            errors.append(str(entry.get("msg")))
    return errors


def _caddy_port_taken(errors: list[str], port: int) -> bool:
    """Whether Caddy stopped because ``port`` could not be bound, for TCP or for HTTP/3's UDP."""
    return any(
        f"listen {network} :{port}: bind: {reason}" in error
        for error in errors
        for network in ("tcp", "udp")
        for reason in _CADDY_PORT_TAKEN
    )


def _start_caddy(
    tmp_path: Path,
    web: Path,
    upstream: str,
    extra: dict[str, str] | None = None,
    root: Path | None = None,
) -> tuple[subprocess.Popen[bytes], int, ssl.SSLContext]:
    """The real Caddyfile on a free port, serving ``web`` and proxying the API to ``upstream``;
    returns it, the port and a TLS context that trusts its local CA once it answers (``root``:
    trusts that root certificate instead, for an own certificate given in ``extra``).

    The port is free when it is picked, but only Caddy binds it, later and in its own process, so
    another process can take it in between. Only when Caddy's log says so is another port tried.
    """
    failures: list[str] = []
    for _ in range(_CADDY_PORT_TRIES):
        port = _free_port()
        try:
            process, context = _run_caddy(tmp_path, port, web, upstream, extra, root)
        except _CaddyPortTakenError as taken:
            failures.append(str(taken))
            continue
        return process, port, context
    raise AssertionError(f"Caddy's port was taken {_CADDY_PORT_TRIES} times: {failures}")


def _run_caddy(
    tmp_path: Path,
    port: int,
    web: Path,
    upstream: str,
    extra: dict[str, str] | None = None,
    trusted_root: Path | None = None,
) -> tuple[subprocess.Popen[bytes], ssl.SSLContext]:
    """The real Caddyfile on ``port``; returns it and a TLS context that trusts its local CA (or
    ``trusted_root``) once it answers, or raises :class:`_CaddyPortTakenError`."""
    assert CADDY is not None
    env = _caddy_env(
        tmp_path,
        {
            "ARCILOGGER_SITE_ADDRESSES": f"https://localhost:{port}",
            "ARCILOGGER_WEB_ROOT": web.as_posix(),
            "ARCILOGGER_API_UPSTREAM": upstream,
            **(extra or {}),
        },
    )
    log = tmp_path / "logs" / "caddy.log"
    start = log.stat().st_size if log.is_file() else 0
    process = subprocess.Popen(
        [CADDY, "run", "--config", str(CADDYFILE), "--adapter", "caddyfile"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    root = (
        trusted_root or tmp_path / "data" / "caddy" / "pki" / "authorities" / "local" / "root.crt"
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if root.is_file():
            context = ssl.create_default_context(cafile=str(root))
            try:
                with (
                    socket.create_connection(("127.0.0.1", port), timeout=2) as raw,
                    context.wrap_socket(raw, server_hostname="localhost"),
                ):
                    return process, context
            except OSError:
                pass
        if process.poll() is not None:
            _, stderr = process.communicate()
            errors = _caddy_errors(log, start)
            if _caddy_port_taken(errors, port):
                raise _CaddyPortTakenError("; ".join(errors))
            raise AssertionError(f"Caddy stopped: {stderr.decode()} {errors}")
        time.sleep(0.3)
    process.kill()
    raise AssertionError("Caddy did not answer within 30 s")


class _ApiStub(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = json.dumps({"status": "ok", "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Server", "uvicorn")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


@pytest.fixture
def api_stub() -> Iterator[int]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ApiStub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


@needs_caddy
def test_caddy_serves_spa_and_proxies_api(tmp_path: Path, api_stub: int) -> None:
    assert CADDY is not None
    web = tmp_path / "web"
    (web / "assets").mkdir(parents=True)
    (web / "index.html").write_text("<!doctype html><title>ARCILOGGER</title>", encoding="utf-8")
    (web / "assets" / "app-1a2b3c.js").write_text("console.log(1)", encoding="utf-8")
    process, port, context = _start_caddy(tmp_path, web, f"127.0.0.1:{api_stub}")
    try:

        def get(path: str) -> tuple[int, dict[str, str], bytes]:
            with urllib.request.urlopen(
                f"https://localhost:{port}{path}", context=context, timeout=10
            ) as response:
                return response.status, dict(response.headers.items()), response.read()

        status, headers, body = get("/")
        assert status == 200
        assert b"ARCILOGGER" in body
        assert headers["Cache-Control"] == "no-cache"
        for name, value in (
            ("X-Frame-Options", "DENY"),
            ("Referrer-Policy", "no-referrer"),
            ("X-Content-Type-Options", "nosniff"),
        ):
            assert headers[name] == value
        assert headers["Strict-Transport-Security"].startswith("max-age=")
        assert "script-src 'self';" in headers["Content-Security-Policy"]
        assert "Server" not in headers

        status, _, body = get("/sorgu/5651")  # deep link of the single-page app
        assert status == 200
        assert b"ARCILOGGER" in body

        status, headers, _ = get("/assets/app-1a2b3c.js")
        assert status == 200
        assert "immutable" in headers["Cache-Control"]

        status, headers, body = get("/api/v1/health")
        assert status == 200
        assert json.loads(body) == {"status": "ok", "path": "/api/v1/health"}
        assert "Server" not in headers, "the API's own Server header is removed"
        assert headers["X-Frame-Options"] == "DENY"
    finally:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


# --- PowerShell helper module --------------------------------------------------------------------

_PROBE_SCRIPT = r"""
param([string]$ModulePath, [string]$InputPath, [string]$OutputPath, [string]$Python)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
Import-Module $ModulePath -Force
$in = [System.IO.File]::ReadAllText($InputPath) | ConvertFrom-Json
$out = [ordered]@{}

function Get-Field($Object, [string]$Name) {
    $property = $Object.PSObject.Properties[$Name]
    if ($property) { return $property.Value }
    $null
}

$out['sids'] = @($in.service_names | ForEach-Object { Get-ArciServiceSid -ServiceName $_ })

$salt = [Convert]::FromBase64String($in.scram.salt)
$out['scram'] = ConvertTo-ArciScramVerifier -Password $in.scram.password -Salt $salt `
    -Iterations $in.scram.iterations
$out['scram_random_salt'] = @(
    (ConvertTo-ArciScramVerifier -Password 'abc'),
    (ConvertTo-ArciScramVerifier -Password 'abc'))
try {
    [void](ConvertTo-ArciScramVerifier -Password "kötü'parola")
    $out['scram_rejects'] = $false
}
catch { $out['scram_rejects'] = $true }

$out['passwords'] = @(
    (New-ArciRandomPassword), (New-ArciRandomPassword), (New-ArciRandomPassword -Length 16))

$quoted = @()
foreach ($case in $in.quote_cases) {
    $quoted += , (ConvertTo-ArciArgumentString -ArgumentList @($case))
}
$out['quoted'] = $quoted
$out['quoted_list'] = ConvertTo-ArciArgumentString -ArgumentList @('a b', 'c')

$argv = @('-I', '-c', 'import json,sys; print(json.dumps(sys.argv[1:]))') + @($in.argv)
$out['roundtrip'] = (Invoke-ArciProcess -FilePath $Python -ArgumentList $argv).StdOut.Trim()

$echo = Invoke-ArciProcess -FilePath $Python -ArgumentList @('-I', '-c', $in.echo_code) `
    -StdinText $in.stdin -Environment @{ ARCI_TEST_SECRET = $in.secret } -Redact @($in.secret)
$out['echo'] = $echo.StdOut.Trim()
$failed = Invoke-ArciProcess -FilePath $Python -AllowFailure `
    -ArgumentList @('-I', '-c', 'import sys; sys.exit(3)')
$out['failure_code'] = $failed.ExitCode
$out['failure_message'] = $null
try {
    $code = 'import sys; sys.stderr.write(''boom''); sys.exit(4)'
    [void](Invoke-ArciProcess -FilePath $Python -ArgumentList @('-I', '-c', $code))
}
catch { $out['failure_message'] = $_.Exception.Message }

$out['template'] = Expand-ArciTemplate -Text '<a v="{{X}}">{{Y}}</a>' -Xml `
    -Values @{ X = 'C:\A & B'; Y = '<tag>' }
$out['template_leftover'] = $null
try { [void](Expand-ArciTemplate -Text '{{X}} {{MISSING}}' -Values @{ X = '1' }) }
catch { $out['template_leftover'] = $_.Exception.Message }

$bundles = [ordered]@{}
foreach ($property in $in.bundles.PSObject.Properties) {
    try {
        $check = Test-ArciBundle -BundleRoot $property.Value
        $bundles[$property.Name] = [ordered]@{
            ok = $check.Ok; errors = @($check.Errors); warnings = @($check.Warnings)
            files = $check.Files; fingerprint = $check.Fingerprint
        }
    }
    catch {
        $bundles[$property.Name] = [ordered]@{
            ok = $false; errors = @($_.Exception.Message); warnings = @()
            files = 0; fingerprint = $null
        }
    }
}
$out['bundles'] = $bundles

$sources = [ordered]@{}
foreach ($case in $in.components) {
    $urls = @{}
    $sums = @{}
    $name = $case.component.name
    if (Get-Field $case 'url_override') { $urls[$name] = Get-Field $case 'url_override' }
    if (Get-Field $case 'sha_override') { $sums[$name] = Get-Field $case 'sha_override' }
    try {
        $resolved = Resolve-ArciComponentSource -Component $case.component `
            -UrlOverride $urls -Sha256Override $sums
        $sources[$case.id] = [ordered]@{
            ok = $true; url = $resolved.Url; sha256 = $resolved.Sha256
            source = $resolved.Source; file = $resolved.FileName
        }
    }
    catch { $sources[$case.id] = [ordered]@{ ok = $false; error = $_.Exception.Message } }
}
$out['sources'] = $sources

$config = Read-ArciTomlFile -Python $Python -ConfigPath $in.config
$out['sources_from_config'] = @(Get-ArciSourceAddresses -Config $config)
$template = Read-ArciTomlFile -Python $Python -ConfigPath $in.template
$out['sources_from_template'] = @(Get-ArciSourceAddresses -Config $template)
$out['config_value'] = Get-ArciConfigValue -Config $config -Path 'clock.fallback_server'
$out['config_empty'] = Get-ArciConfigValue -Config $config -Path 'clock.ntp_server' -Default 'x'
$out['config_default'] = Get-ArciConfigValue -Config $config -Path 'no.such' -Default 'fallback'
$out['api_from_example'] = (Get-ArciApiEndpoint -Config $config).Address
$out['api_endpoints'] = @(foreach ($case in $in.api_endpoints) {
        $apiConfig = $null
        if ($null -ne $case) { $apiConfig = [pscustomobject]@{ api = $case } }
        try { (Get-ArciApiEndpoint -Config $apiConfig).Address } catch { 'error' }
    })
$out['api_trust'] = @(foreach ($case in $in.api_endpoints) {
        $apiConfig = $null
        if ($null -ne $case) { $apiConfig = [pscustomobject]@{ api = $case } }
        try { (Get-ArciApiEndpoint -Config $apiConfig).ProxyTrust } catch { 'error' }
    })
$out['proxy_trust'] = @(foreach ($case in $in.proxy_trust) {
        Test-ArciProxyTrust -HostName $case[0] -Allowed $case[1]
    })

# A secret on stdin must reach the child without a byte order mark, also on a UTF-8 console
# (Windows PowerShell 5.1 would otherwise write one first).
$out['console_utf8_set'] = $false
try {
    [Console]::InputEncoding = [System.Text.Encoding]::UTF8
    $out['console_utf8_set'] = $true
}
catch { $out['console_utf8_set'] = $false }
$hexCode = 'import sys; print(sys.stdin.buffer.read().hex())'
$out['stdin_hex'] = (Invoke-ArciProcess -FilePath $Python -ArgumentList @('-I', '-c', $hexCode) `
        -StdinText "Abc123`n").StdOut.Trim()
$out['console_preamble_after'] = [Console]::InputEncoding.GetPreamble().Length

$out['address_specs'] = @(foreach ($value in $in.address_specs) {
        [bool](Test-ArciAddressSpec $value)
    })
$out['address_in'] = @(foreach ($case in $in.address_in) {
        [bool](Test-ArciAddressInNetwork -Address $case[0] -Network $case[1])
    })
$states = [ordered]@{}
foreach ($property in $in.folders.PSObject.Properties) {
    $states[$property.Name] = Get-ArciProgramFolderState -Path $property.Value
}
$out['folder_states'] = $states

$pathCase = $in.module_path
$out['module_path'] = Get-ArciWindowsPowerShellModulePath -ModulePath $pathCase.value `
    -ExcludeFolder @($pathCase.exclude)
$out['module_path_expected'] = $pathCase.expected
$out['module_path_empty'] = Get-ArciWindowsPowerShellModulePath -ModulePath ''

$utf8 = New-Object System.Text.UTF8Encoding -ArgumentList $false
[System.IO.File]::WriteAllText($OutputPath, ($out | ConvertTo-Json -Depth 8), $utf8)
"""

QUOTE_CASES = [
    ["simple"],
    ["with space"],
    [""],
    ['quote"inside'],
    ["C:\\dir\\"],
    ["C:\\Program Files\\x\\"],
    ['a\\"b'],
    ["tab\there"],
]
QUOTE_EXPECTED = [
    "simple",
    '"with space"',
    '""',
    '"quote\\"inside"',
    "C:\\dir\\",
    '"C:\\Program Files\\x\\\\"',
    '"a\\\\\\"b"',
    '"tab\there"',
]
ROUNDTRIP_ARGV = ["plain", "two words", "", 'say "hi"', "C:\\Program Files\\ARCILOGGER\\", "ü ı ş"]
RFC7677_SALT = "W22ZaJ0SNY7soEsUEjb6gQ=="
RFC7677_VERIFIER = (
    "SCRAM-SHA-256$4096:W22ZaJ0SNY7soEsUEjb6gQ==$"
    "WG5d8oPm3OtcPnkdi4Uo7BkeZkBFzpcXkuLmtbsT4qY=:wfPLwcE6nTWhTAmQ7tl2KeoiWGPlZqQxSrmfPwDl2dU="
)


ADDRESS_SPECS = {
    "172.20.10.37": True,
    "172.20.10.192/26": True,
    "0.0.0.0/0": True,
    "2001:db8::10": True,
    "2001:db8::/32": True,
    "172.20.10": False,  # [IPAddress]::TryParse reads it as 172.20.0.10
    "10": False,  # ... as 0.0.0.10
    "127.1": False,  # ... as 127.0.0.1
    "172.20.010.1": False,
    "172.20.10.256": False,
    "10.0.0.0/33": False,
    "10.0.0.0/": False,
    "10.0.0.0/08": False,
    "2001:db8::/129": False,
    "fe80::1%3": False,
    "172.20.10.1-172.20.10.9": False,
    "LocalSubnet": False,
    "example.com": False,
    "": False,
}
ADDRESS_IN = [
    ("172.20.10.37", "172.20.10.37", True),
    ("172.20.10.81", "172.20.10.37", False),
    ("172.20.10.37", "172.20.10.0/24", True),
    ("172.20.20.37", "172.20.10.0/24", False),
    ("::ffff:172.20.10.37", "172.20.10.0/24", True),
    ("172.20.10.129", "172.20.10.128/25", True),
    ("172.20.10.127", "172.20.10.128/25", False),
    ("10.1.255.255", "10.0.0.0/15", True),
    ("10.2.0.1", "10.0.0.0/15", False),
    ("203.0.113.9", "0.0.0.0/0", True),
    ("2001:db8::5", "2001:db8::/32", True),
    ("2001:db9::5", "2001:db8::/32", False),
    ("172.20.10.37", "2001:db8::/32", False),
    ("172.20.10.37", "172.20.10", False),
    ("not an address", "172.20.10.0/24", False),
]


# [api] tables of arcilogger.toml (None: no configuration) and where ArciApi is then reached.
API_ENDPOINTS: list[tuple[dict[str, Any] | None, str]] = [
    (None, "127.0.0.1:8000"),
    ({}, "127.0.0.1:8000"),
    ({"host": "127.0.0.1", "port": 8000}, "127.0.0.1:8000"),
    ({"host": "0.0.0.0", "port": 18641}, "127.0.0.1:18641"),  # noqa: S104 - wildcard -> loopback
    ({"host": "::", "port": 8000}, "[::1]:8000"),
    ({"host": "::1", "port": 9000}, "[::1]:9000"),
    ({"host": "[2001:db8::1]", "port": 8443}, "[2001:db8::1]:8443"),
    ({"host": "localhost"}, "localhost:8000"),
    ({"port": 70000}, "error"),
    ({"port": "x"}, "error"),
    ({"host": "evil host;", "port": 1}, "error"),
]
# Whether the API then believes the client address Caddy forwards (default forwarded_allow_ips
# 127.0.0.1): Caddy connecting over ::1 would make every request come from the server itself.
API_TRUST = [
    "trusted",
    "trusted",
    "trusted",
    "trusted",
    "untrusted",
    "untrusted",
    "untrusted",
    "unknown",
    "error",
    "error",
    "error",
]

# (address Caddy connects from = the API host after Get-ArciApiEndpoint, [api]
# forwarded_allow_ips) -> Test-ArciProxyTrust. For an address the verdict must be uvicorn's own
# (checked against uvicorn.middleware.proxy_headers._TrustedHosts below).
PROXY_TRUST: list[tuple[str, str, str]] = [
    ("127.0.0.1", "127.0.0.1", "trusted"),
    ("::1", "127.0.0.1", "untrusted"),  # IPv6 loopback with the default list
    ("::1", "127.0.0.1, ::1", "trusted"),
    ("::1", "::1/128", "trusted"),
    ("::1", "0:0:0:0:0:0:0:1", "trusted"),  # another spelling of the same address
    ("127.0.0.1", "127.0.0.0/8", "trusted"),
    ("127.0.0.1", "127.0.0.1/8", "untrusted"),  # host bits set: uvicorn keeps it as text
    ("172.20.20.15", "127.0.0.1", "untrusted"),
    ("172.20.20.15", "172.20.20.0/24,127.0.0.1", "trusted"),
    ("2001:db8::1", "2001:db8::/32", "trusted"),
    ("2001:db8::1", "2001:db8::/129", "untrusted"),
    ("127.0.0.1", "*", "trusted"),
    ("10.0.0.1", "127.0.0.1,*", "untrusted"),  # "*" inside a list is only text for uvicorn
    ("127.0.0.1", "", "untrusted"),
    ("127.0.0.1", "localhost", "untrusted"),
    ("127.0.0.1", "127.000.0.1", "untrusted"),
    ("::ffff:127.0.0.1", "127.0.0.1", "untrusted"),
    ("127.0.0.1", "::ffff:127.0.0.1", "untrusted"),
    ("localhost", "127.0.0.1", "unknown"),
    ("localhost", "*", "trusted"),
]


def _program_folders(root: Path) -> dict[str, str]:
    """One folder per state Get-ArciProgramFolderState knows."""
    folders = {name: root / name for name in ("missing", "empty", "installed", "partial")}
    folders |= {name: root / name for name in ("foreign", "foreign_version", "file")}
    for name in ("empty", "installed", "partial", "foreign", "foreign_version"):
        folders[name].mkdir(parents=True)
    product = {"product": "ARCILOGGER", "version": "1.0.0", "fingerprint": "a" * 64}
    (folders["installed"] / "VERSION.json").write_text(json.dumps(product), encoding="utf-8")
    (folders["partial"] / "INSTALL-IN-PROGRESS.json").write_text(
        json.dumps(product), encoding="utf-8"
    )
    (folders["foreign"] / "important.txt").write_text("not ours", encoding="utf-8")
    (folders["foreign_version"] / "VERSION.json").write_text(
        json.dumps({"version": "5.0"}), encoding="utf-8"
    )
    folders["file"].write_text("a file, not a folder", encoding="utf-8")
    return {name: str(path) for name, path in folders.items()}


def _module_path_case(root: Path) -> dict[str, Any]:
    """An inherited PSModulePath as PowerShell 7 hands it on, and what Windows PowerShell keeps."""
    user = root / "Documents" / "PowerShell" / "Modules"
    all_users = root / "Program Files" / "PowerShell" / "Modules"
    pwsh_home = root / "PowerShell" / "7"
    pwsh_home.mkdir(parents=True)
    (pwsh_home / "pwsh.dll").write_bytes(b"")
    windows_powershell = root / "WindowsPowerShell" / "v1.0" / "Modules"
    other = root / "Some Vendor" / "Modules"
    entries = [
        str(user),
        f"{all_users}{os.sep}",
        str(pwsh_home / "Modules"),
        "",
        str(windows_powershell),
        str(user).upper() if sys.platform == "win32" else str(user),
        str(other),
    ]
    return {
        "value": os.pathsep.join(entries),
        "exclude": [str(user), str(all_users)],
        "expected": os.pathsep.join([str(windows_powershell), str(other)]),
    }


def test_reference_scram_matches_rfc7677() -> None:
    """The golden verifier reproduces the RFC 7677 exchange (ServerSignature and ClientProof)."""
    verifier = scram_verifier("pencil", base64.b64decode(RFC7677_SALT))
    assert verifier == RFC7677_VERIFIER
    stored_key = base64.b64decode(verifier.split("$")[2].split(":")[0])
    server_key = base64.b64decode(verifier.split("$")[2].split(":")[1])
    nonce = "rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0"
    auth = (
        f"n=user,r=rOprNGfwEbeRWgbNEkqO,r={nonce},s={RFC7677_SALT},i=4096,c=biws,r={nonce}"
    ).encode()
    signature = hmac.new(server_key, auth, "sha256").digest()
    assert base64.b64encode(signature).decode() == "6rriTRBi23WpRR/wtup+mMhUZUn/dB5nLTJRsjl95G4="
    salted = hashlib.pbkdf2_hmac("sha256", b"pencil", base64.b64decode(RFC7677_SALT), 4096)
    client_key = hmac.new(salted, b"Client Key", "sha256").digest()
    assert hashlib.sha256(client_key).digest() == stored_key
    proof = bytes(
        a ^ b
        for a, b in zip(client_key, hmac.new(stored_key, auth, "sha256").digest(), strict=True)
    )
    assert base64.b64encode(proof).decode() == "dHzbZapWIk4jUhN+Ute9ytag9zjfMHgsqmmiz7AndVQ="


def test_reference_service_sid_is_windows_derivation() -> None:
    assert service_sid("TrustedInstaller") == TRUSTED_INSTALLER_SID


def _bundle_cases(root: Path) -> dict[str, str]:
    cases: dict[str, str] = {}
    for name in ("ok", "mismatch", "missing", "unlisted", "unsafe", "empty"):
        folder = root / name
        (folder / "sub").mkdir(parents=True)
        (folder / "a.txt").write_bytes(b"alpha\n")
        (folder / "sub" / "b.bin").write_bytes(bytes(range(256)))
        if name != "empty":
            write_sums(folder)
        cases[name] = str(folder)
    (root / "mismatch" / "a.txt").write_bytes(b"alpha changed\n")
    (root / "missing" / "sub" / "b.bin").unlink()
    (root / "unlisted" / "extra.txt").write_bytes(b"not in the list")
    with (root / "unsafe" / "SHA256SUMS").open("ab") as handle:
        handle.write(f"{'0' * 64}  ../outside.txt\n".encode())
    (root / "empty" / "SHA256SUMS").write_bytes(b"")
    return cases


@pytest.fixture
def probe(engine: str, tmp_path: Path) -> dict[str, Any]:
    config = tmp_path / "arcilogger.toml"
    example = (WINDOWS / "arcilogger.example.toml").read_text(encoding="utf-8")
    # The example's devices switched on, plus a source given as a network (devices with DHCP
    # addresses, e.g. access points: docs/DEVICE-SETUP.md section 3).
    network = '\n[[sources]]\nname = "ap"\ntype = "mikrotik"\naddress = "172.20.10.192/26"\n'
    switched_on = with_example_sources(example).replace(
        "\n[collector]\n", network + "\n[collector]\n", 1
    )
    config.write_text(switched_on, encoding="utf-8")
    postgres = next(c for c in _components() if c["name"] == "postgresql")
    caddy = next(c for c in _components() if c["name"] == "caddy")
    data = {
        "service_names": ["TrustedInstaller", "ArciCollector", "ArciWeb", "arcicollector"],
        "scram": {"password": "pencil", "salt": RFC7677_SALT, "iterations": 4096},
        "quote_cases": QUOTE_CASES,
        "argv": ROUNDTRIP_ARGV,
        "echo_code": (
            "import os,sys; data=sys.stdin.read(); "
            "print(repr(data) + '|' + os.environ['ARCI_TEST_SECRET'])"
        ),
        "stdin": "line one\nSECRETVALUE\n",
        "secret": "SECRETVALUE",
        "bundles": _bundle_cases(tmp_path / "bundles"),
        "components": [
            {"id": "caddy", "component": caddy},
            {"id": "postgres_unverified", "component": postgres},
            {
                "id": "postgres_override",
                "component": postgres,
                "url_override": "https://example.invalid/postgresql-16-windows-x64.exe",
                "sha_override": "AB" * 32,
            },
            {
                "id": "bad_override",
                "component": postgres,
                "url_override": "https://example.invalid/pg.exe",
                "sha_override": "abc",
            },
            {
                "id": "plain_http",
                "component": {**caddy, "url": "http://example.invalid/caddy.zip"},
            },
        ],
        "config": str(config),
        "template": str(WINDOWS / "arcilogger.example.toml"),
        "api_endpoints": [case for case, _ in API_ENDPOINTS],
        "proxy_trust": [[address, allowed] for address, allowed, _ in PROXY_TRUST],
        "address_specs": list(ADDRESS_SPECS),
        "address_in": [[address, network] for address, network, _ in ADDRESS_IN],
        "folders": _program_folders(tmp_path / "folders"),
        "module_path": _module_path_case(tmp_path / "modulepath"),
    }
    input_path = tmp_path / "probe-in.json"
    input_path.write_text(json.dumps(data), encoding="utf-8")
    output = tmp_path / "probe-out.json"
    script = write_script(tmp_path / "probe.ps1", _PROBE_SCRIPT)
    result = run_powershell(
        engine,
        script,
        "-ModulePath",
        str(MODULE),
        "-InputPath",
        str(input_path),
        "-OutputPath",
        str(output),
        "-Python",
        sys.executable,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    probed: dict[str, Any] = read_json(output)
    return probed


def test_module_service_sids(probe: dict[str, Any]) -> None:
    trusted_installer, collector, web, lower_case = probe["sids"]
    assert trusted_installer == TRUSTED_INSTALLER_SID
    assert collector == service_sid("ArciCollector")
    assert web == service_sid("ArciWeb")
    assert lower_case == collector, "service names are case-insensitive"


def test_module_api_endpoint_follows_the_configuration(probe: dict[str, Any]) -> None:
    """Caddy's upstream, the health check and the port probe: [api] host/port, not 8000 fixed."""
    assert probe["api_endpoints"] == [expected for _, expected in API_ENDPOINTS]
    # The installer's default (no configuration yet) is what the example configuration says.
    assert probe["api_from_example"] == "127.0.0.1:8000"
    example = tomllib.loads((WINDOWS / "arcilogger.example.toml").read_text(encoding="utf-8"))
    assert (example["api"]["host"], example["api"]["port"]) == ("127.0.0.1", 8000)
    assert probe["api_trust"] == API_TRUST


def test_module_proxy_trust_follows_uvicorn(probe: dict[str, Any]) -> None:
    """[api] forwarded_allow_ips must cover the address Caddy connects from, by uvicorn's rules:
    the preflight refuses a configuration where the API would record the server's own address
    for every user (audit log, sessions, per-IP limits)."""
    assert probe["proxy_trust"] == [expected for _, _, expected in PROXY_TRUST]
    for address, allowed, expected in PROXY_TRUST:
        if expected == "unknown":
            continue  # a host name: the address is decided by name resolution
        assert (address in _TrustedHosts(allowed)) == (expected == "trusted"), (address, allowed)
    # The defaults agree: the example configuration's API host is trusted by its own list.
    example = tomllib.loads((WINDOWS / "arcilogger.example.toml").read_text(encoding="utf-8"))
    assert example["api"]["host"] in _TrustedHosts(example["api"]["forwarded_allow_ips"])
    assert ApiConfig().host in _TrustedHosts(ApiConfig().forwarded_allow_ips)


def test_module_scram_verifier(probe: dict[str, Any]) -> None:
    assert probe["scram"] == RFC7677_VERIFIER
    first, second = probe["scram_random_salt"]
    assert first != second, "a fresh random salt each time"
    for verifier in (first, second):
        salt = base64.b64decode(verifier.split("$")[1].split(":")[1])
        assert len(salt) == 16
        assert verifier == scram_verifier("abc", salt)
    assert probe["scram_rejects"] is True


def test_module_random_password(probe: dict[str, Any]) -> None:
    first, second, short = probe["passwords"]
    assert len(first) == len(second) == 40
    assert len(short) == 16
    assert first != second
    for password in (first, second, short):
        assert re.fullmatch(r"[A-Za-z0-9]+", password)


def test_module_argument_quoting(probe: dict[str, Any]) -> None:
    assert probe["quoted"] == QUOTE_EXPECTED
    assert probe["quoted_list"] == '"a b" c'
    assert json.loads(probe["roundtrip"]) == ROUNDTRIP_ARGV


def test_module_process_stdin_environment_and_redaction(probe: dict[str, Any]) -> None:
    # The secret reached the child on stdin and in its environment, but never the output.
    assert probe["echo"] == "'line one\\n***\\n'|***"
    assert probe["failure_code"] == 3
    assert "boom" in probe["failure_message"]
    assert "4" in probe["failure_message"]


def test_module_template_expansion(probe: dict[str, Any]) -> None:
    assert probe["template"] == '<a v="C:\\A &amp; B">&lt;tag&gt;</a>'
    assert "{{MISSING}}" in probe["template_leftover"]


def test_module_bundle_verification(probe: dict[str, Any], tmp_path: Path) -> None:
    bundles = probe["bundles"]
    ok = bundles["ok"]
    assert ok["ok"] is True
    assert ok["files"] == 2
    assert not ok["warnings"]
    sums = tmp_path / "bundles" / "ok" / "SHA256SUMS"
    assert ok["fingerprint"] == sha256_bytes(sums.read_bytes()), "fingerprint = SHA-256 of the list"
    assert bundles["mismatch"]["ok"] is False
    assert any("a.txt" in e for e in bundles["mismatch"]["errors"])
    assert bundles["missing"]["ok"] is False
    assert any("sub/b.bin" in e for e in bundles["missing"]["errors"])
    assert bundles["unlisted"]["ok"] is True
    assert any("extra.txt" in w for w in bundles["unlisted"]["warnings"])
    assert bundles["unsafe"]["ok"] is False
    assert any("../outside.txt" in e for e in bundles["unsafe"]["errors"])
    assert bundles["empty"]["ok"] is False, "an empty list verifies nothing"


def test_module_component_sources(probe: dict[str, Any]) -> None:
    sources = probe["sources"]
    caddy = next(c for c in _components() if c["name"] == "caddy")
    assert sources["caddy"] == {
        "ok": True,
        "url": caddy["url"],
        "sha256": caddy["sha256"],
        "source": "components.json",
        "file": caddy["file"],
    }
    assert sources["postgres_unverified"]["ok"] is False
    assert "-ComponentSha256" in sources["postgres_unverified"]["error"]
    override = sources["postgres_override"]
    assert override["ok"] is True
    assert override["sha256"] == "ab" * 32
    assert override["source"].startswith("operator-supplied")
    assert override["file"] == "postgresql-16-windows-x64.exe"
    assert sources["bad_override"]["ok"] is False
    assert sources["plain_http"]["ok"] is False
    assert "https" in sources["plain_http"]["error"]


def test_module_reads_config_with_tomllib(probe: dict[str, Any]) -> None:
    assert probe["sources_from_config"] == [
        "172.31.255.1",
        "172.20.10.1",
        "172.20.10.21",
        "172.20.10.192/26",
    ]
    # The example itself (the template of a new arcilogger.toml) configures no sender.
    assert probe["sources_from_template"] == []
    assert probe["config_value"] == "time.ume.tubitak.gov.tr"
    # The example has no local time source: an empty value is a value, not a missing key.
    assert probe["config_empty"] == ""
    assert probe["config_default"] == "fallback"


def test_module_stdin_has_no_byte_order_mark(probe: dict[str, Any]) -> None:
    """The database password is piped: a BOM in front would be stored as part of it."""
    assert probe["stdin_hex"] == b"Abc123\n".hex()
    if probe["console_utf8_set"]:
        # The console setting the operator chose is back after the child has started.
        assert probe["console_preamble_after"] == len(BOM)


def test_module_address_validation_is_strict(probe: dict[str, Any]) -> None:
    assert dict(zip(ADDRESS_SPECS, probe["address_specs"], strict=True)) == ADDRESS_SPECS


def test_module_address_containment(probe: dict[str, Any]) -> None:
    expected = [inside for _, _, inside in ADDRESS_IN]
    got = probe["address_in"]
    assert got == expected, [
        case for case, ok in zip(ADDRESS_IN, got, strict=True) if ok != case[2]
    ]


def test_module_drops_powershell_7_module_folders(probe: dict[str, Any], tmp_path: Path) -> None:
    """What Windows PowerShell 5.1 may load: never the PowerShell 7 copies of its modules."""
    assert probe["module_path"] == probe["module_path_expected"]
    assert probe["module_path_empty"] == ""
    # The test harness gives powershell.exe the same module path.
    case = _module_path_case(tmp_path / "harness")
    assert windows_powershell_module_path(case["value"]) == case["expected"]


def test_module_program_folder_states(probe: dict[str, Any]) -> None:
    assert probe["folder_states"] == {
        "missing": "missing",
        "empty": "empty",
        "installed": "installed",
        "partial": "partial",
        "foreign": "foreign",
        "foreign_version": "foreign",  # a VERSION.json of some other product
        "file": "foreign",
    }


# --- HTTPS health check against a pinned root ----------------------------------------------------


# --- desktop and easier-install helpers of the module (pure functions, synthetic inputs) ----------

_SUPPORT_SCRIPT = r"""
param([string]$ModulePath, [string]$InputPath, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
Import-Module $ModulePath -Force
$in = [System.IO.File]::ReadAllText($InputPath) | ConvertFrom-Json
$out = [ordered]@{}

function ConvertTo-Checks($Checks) {
    , @(foreach ($check in $Checks) {
            [ordered]@{ id = $check.Id; status = $check.Status; text = $check.Text }
        })
}

$out['server'] = @(foreach ($case in $in.server) {
        $result = Select-ArciServerAddress -Interfaces @($case.interfaces)
        [ordered]@{
            address = $result.Address; dhcp = $result.Dhcp; candidates = @($result.Candidates)
        }
    })
$out['local'] = @(foreach ($case in $in.server) {
        $addresses = Get-ArciLocalAddresses -Interfaces @($case.interfaces)
        , @($addresses)
    })
$out['bind'] = @(foreach ($case in $in.bind) {
        (Test-ArciBindAddress -Bind $case.bind -LocalAddress @($case.local)).Kind
    })
$out['bind_text'] = @(foreach ($text in $in.bind_text) {
        $value = Get-ArciCollectorBind -Text $text
        if ($null -eq $value) { 'NULL' } else { $value }
    })
$out['source_tables'] = @(foreach ($text in $in.source_tables) {
        $tables = Get-ArciSourceTables -Text $text
        [ordered]@{ tables = $tables.Tables; addresses = @($tables.Addresses) }
    })
$out['data_root'] = @(foreach ($case in $in.data_root) {
        $choice = Select-ArciDataRoot -DataDrive $case.drive -SystemDrive $case.system
        [ordered]@{ path = $choice.Path; fallback = $choice.Fallback; reason = $choice.Reason }
    })
$out['drive_checks'] = @(foreach ($case in $in.drive_checks) {
        $checks = Get-ArciDataDriveChecks -Root $case.root -Drive $case.drive -BusType $case.bus `
            -SystemDrive $case.system -MinFreeGB $case.min -Mode $case.mode
        ConvertTo-Checks $checks
    })
$out['os'] = @(foreach ($case in $in.os) {
        $checks = Get-ArciOsSupport -ProductType $case.product -Build $case.build `
            -EditionId $case.edition -Architecture $case.arch -Caption 'Windows' `
            -AllowUnsupportedWindows:([bool]$case.allow)
        ConvertTo-Checks $checks
    })
$out['powercfg'] = @(foreach ($text in $in.powercfg) {
        $parsed = ConvertFrom-ArciPowercfgQuery -Text $text
        if ($null -eq $parsed) { 'NULL' } else { [ordered]@{ ac = $parsed.Ac; dc = $parsed.Dc } }
    })
$out['scheme'] = Get-ArciPowerSchemeGuid -Text $in.scheme
$out['interactive'] = @(foreach ($line in $in.command_lines) {
        [bool](Test-ArciInteractiveConsole -CommandLine @($line))
    })
$out['interactive_here'] = [bool](Test-ArciInteractiveConsole)
$utf8 = New-Object System.Text.UTF8Encoding -ArgumentList $false
[System.IO.File]::WriteAllText($OutputPath, ($out | ConvertTo-Json -Depth 8), $utf8)
"""


def _nic(
    name: str,
    *addresses: str,
    gateways: tuple[str, ...] = (),
    status: str = "Up",
    loopback: bool = False,
    dhcp: bool | None = False,
) -> dict[str, Any]:
    entries = [
        {"Address": a, "Family": "InterNetworkV6" if ":" in a else "InterNetwork", "Dhcp": dhcp}
        for a in addresses
    ]
    return {
        "Name": name, "Status": status, "Loopback": loopback,
        "Addresses": entries, "Gateways": list(gateways),
    }  # fmt: skip


LOOPBACK_NIC = _nic("Loopback Pseudo-Interface 1", "127.0.0.1", "::1", loopback=True)
SERVER_CASES = [
    # The only adapter with a default gateway: its single IPv4 address (DHCP flag carried).
    [LOOPBACK_NIC, _nic("Ethernet", "172.20.20.15", "fe80::1", gateways=("172.20.20.1",))],
    [LOOPBACK_NIC, _nic("Ethernet", "10.0.1.34", gateways=("10.0.1.1",), dhcp=True)],
    # Two adapters with a gateway (a second NIC, a VPN, a virtual switch): not guessed.
    [
        _nic("Ethernet", "172.20.20.15", gateways=("172.20.20.1",)),
        _nic("vEthernet (Default Switch)", "172.20.0.1", gateways=("172.20.0.254",)),
    ],
    # Two IPv4 addresses on the one adapter: not guessed either.
    [_nic("Ethernet", "172.20.20.15", "172.20.20.21", gateways=("172.20.20.1",))],
    # No gateway at all; a disconnected adapter and a link-local address do not count.
    [
        LOOPBACK_NIC,
        _nic("Ethernet", "172.20.20.15"),
        _nic("Wi-Fi", "10.0.0.5", gateways=("10.0.0.1",), status="Down"),
    ],
    [_nic("Ethernet", "169.254.10.20", "172.20.20.15", gateways=("172.20.20.1",))],
]
#: The collector's wildcard address, as arcilogger.toml writes it (data here, nothing binds).
WILDCARD = "0.0.0.0"  # noqa: S104
BIND_CASES = [
    (WILDCARD, [], "wildcard"),
    ("::", [], "wildcard"),
    ("127.0.0.1", [], "loopback"),
    ("::1", [], "loopback"),
    ("172.20.20.15", ["127.0.0.1", "172.20.20.15"], "local"),
    ("[fe80::1]", ["fe80::1"], "local"),
    ("172.20.20.15", ["127.0.0.1", "10.0.1.34"], "foreign"),
    ("arcilogger.internal", ["127.0.0.1"], "invalid"),
    ("172.20.20", ["172.20.0.20"], "invalid"),  # shorthand is never an address here
    ("172.20.20.0/24", ["172.20.20.0"], "invalid"),
    ("", [], "invalid"),
]
BIND_TEXTS = [
    (
        'data_dir = "D:/ARCILOGGER"\r\n\r\n[collector]\r\nbind = "172.20.20.15"\r\n',
        "172.20.20.15",
    ),
    ("[collector]  # syslog\nudp_port = 514\nbind = '0.0.0.0'\n", WILDCARD),
    ('[collector]\nudp_port = 514\n\n[tsa]\nbind = "10.0.0.1"\n', "NULL"),  # not in [collector]
    ('[[sources]]\nname = "x"\n[collector]\n  bind = "::"\n[api]\nhost = "127.0.0.1"\n', "::"),
    ('data_dir = "D:/ARCILOGGER"\n', "NULL"),
]
#: arcilogger.toml as text -> the [[sources]] tables Get-ArciSourceTables counts and the addresses
#: it reads, without Python (a new installation over the configuration a removal kept).
SOURCE_TABLE_TEXTS: list[tuple[str, tuple[int, list[str]]]] = [
    (
        'data_dir = "D:/ARCILOGGER"\r\n\r\n[[sources]]\r\nname = "fw"\r\ntype = "fortigate"\r\n'
        'address = "172.31.255.1"\r\n\r\n[[ sources ]]  # erişim noktaları\r\nname = "ap"\r\n'
        "address = '172.20.10.192/26'  # VLAN 10\r\n[collector]\r\nbind = \"0.0.0.0\"\r\n",
        (2, ["172.31.255.1", "172.20.10.192/26"]),
    ),
    # Commented out, as the example configuration writes them: no table.
    ('#[[sources]]\n#name = "fw"\n#address = "172.31.255.1"\n\n[collector]\n', (0, [])),
    # The address of another table is not the source's.
    ('[[sources]]\nname = "x"\n[api]\naddress = "10.0.0.9"\n', (1, [])),
    ('[collector]\naddress = "10.0.0.9"\n', (0, [])),
    # Read as written: the preflight refuses it as Set-ArciFirewall.ps1 would.
    ('[[sources]]\naddress = "172.31.255"\n', (1, ["172.31.255"])),
    # Not a plain one-line string, or empty: not seen (tomllib checks it during the installation).
    ('[[sources]]\naddress = """10.0.0.1"""\n[[sources]]\naddress = ""\n', (2, [])),
    ("", (0, [])),
]
GB = 1024**3


def _drive(
    kind: str = "Fixed", fmt: str = "NTFS", free_gb: int = 500, ready: bool = True
) -> dict[str, Any]:
    return {
        "Root": "D:\\",
        "DriveType": kind,
        "IsReady": ready,
        "DriveFormat": fmt,
        "FreeBytes": free_gb * GB,
    }


DATA_ROOT_CASES = [
    ({"drive": _drive(), "system": "C:"}, ("D:\\ARCILOGGER", False)),
    ({"drive": None, "system": "C:"}, ("C:\\ARCILOGGER", True)),
    ({"drive": _drive("CDRom", ready=False), "system": "C:"}, ("C:\\ARCILOGGER", True)),
    ({"drive": _drive("Removable", "FAT32"), "system": "C:"}, ("C:\\ARCILOGGER", True)),
    ({"drive": _drive(fmt="exFAT"), "system": "E:"}, ("E:\\ARCILOGGER", True)),
    ({"drive": _drive(ready=False), "system": ""}, ("C:\\ARCILOGGER", True)),
]


def _checks(
    root: str, drive: dict[str, Any] | None, bus: str | None = "SATA", **extra: Any
) -> dict[str, Any]:
    case = {"root": root, "drive": drive, "bus": bus, "system": "C:", "min": 100, "mode": "install"}
    return {**case, **extra}


DRIVE_CASES = [
    _checks("D:\\", _drive()),
    _checks("D:\\", _drive("Removable", "NTFS")),
    _checks("D:\\", _drive("CDRom", ready=False)),
    _checks("Z:\\", _drive("Network")),
    _checks("\\\\NAS-01\\arcilogger", None),
    _checks("R:\\", _drive("Ram")),
    _checks("D:\\", None),
    _checks("D:\\", _drive(fmt="exFAT")),
    _checks("C:\\", _drive(free_gb=60)),
    _checks("C:\\", _drive(free_gb=60), mode="upgrade"),
    _checks("D:\\", _drive(), bus="USB"),
    _checks("D:\\", _drive(), bus=None),
    _checks("C:\\", _drive()),
]
OS_CASES = [
    {"product": 3, "build": 20348, "edition": "ServerStandard", "arch": "x64", "allow": False},
    {"product": 3, "build": 26100, "edition": "ServerDatacenter", "arch": "x64", "allow": False},
    {"product": 3, "build": 17763, "edition": "ServerStandard", "arch": "x64", "allow": False},
    {"product": 1, "build": 26200, "edition": "Professional", "arch": "x64", "allow": False},
    {"product": 1, "build": 26100, "edition": "Professional", "arch": "x64", "allow": False},
    {"product": 1, "build": 22631, "edition": "Enterprise", "arch": "x64", "allow": False},
    {"product": 1, "build": 26200, "edition": "Education", "arch": "ARM64", "allow": False},
    {"product": 1, "build": 26200, "edition": "Core", "arch": "x64", "allow": False},
    {"product": 1, "build": 26200, "edition": "CoreSingleLanguage", "arch": "x64", "allow": True},
    {"product": 1, "build": 19045, "edition": "Professional", "arch": "x64", "allow": False},
    {"product": 1, "build": 19045, "edition": "Professional", "arch": "x64", "allow": True},
    {"product": 1, "build": 26200, "edition": "CloudEdition", "arch": "x64", "allow": False},
    {"product": 1, "build": 26200, "edition": "Professional", "arch": "x86", "allow": False},
    {"product": 1, "build": 19044, "edition": "EnterpriseS", "arch": "x64", "allow": False},
]
POWERCFG_STANDBY = (
    "Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced)\n"
    "  GUID Alias: SCHEME_BALANCED\n"
    "  Subgroup GUID: 238c9fa8-0aad-41ed-83f4-97be242c8f20  (Sleep)\n"
    "    GUID Alias: SUB_SLEEP\n"
    "    Power Setting GUID: 29f6c1db-86da-48c5-9fdb-f2b67b1f44da  (Sleep after)\n"
    "      GUID Alias: STANDBYIDLE\n"
    "      Minimum Possible Setting: 0x00000000\n"
    "      Maximum Possible Setting: 0xffffffff\n"
    "      Possible Settings increment: 0x00000001\n"
    "      Possible Settings units: Seconds\n"
    "    Current AC Power Setting Index: 0x00000708\n"
    "    Current DC Power Setting Index: 0x00000384\n"
)


@pytest.fixture
def support(engine: str, tmp_path: Path) -> dict[str, Any]:
    cases = {
        "server": [{"interfaces": interfaces} for interfaces in SERVER_CASES],
        "bind": [{"bind": bind, "local": local} for bind, local, _ in BIND_CASES],
        "bind_text": [text for text, _ in BIND_TEXTS],
        # The last one: the example configuration with its devices switched on.
        "source_tables": [text for text, _ in SOURCE_TABLE_TEXTS]
        + [with_example_sources((WINDOWS / "arcilogger.example.toml").read_text(encoding="utf-8"))],
        "data_root": [case for case, _ in DATA_ROOT_CASES],
        "drive_checks": DRIVE_CASES,
        "os": OS_CASES,
        "powercfg": [
            POWERCFG_STANDBY,
            # Localised labels change nothing; a different shape is not guessed at.
            POWERCFG_STANDBY.replace(
                "Current AC Power Setting Index", "Geçerli AC Güç Ayarı Dizini"
            ),
            "\n".join(POWERCFG_STANDBY.splitlines()[:-1]),
            "",
        ],
        "scheme": "Power Scheme GUID: 8C5E7FDA-E8BF-4A96-9A85-A6E23A8C635C  (High performance)",
        "command_lines": [
            ["pwsh", "-NonInteractive", "-File", "x.ps1"],
            ["powershell.exe", "-noni", "-File", "x.ps1"],
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                "x.ps1",
                "-Auto",
            ],
        ],
    }
    path = tmp_path / "support-in.json"
    path.write_text(json.dumps(cases), encoding="utf-8")
    output = tmp_path / "support-out.json"
    script = write_script(tmp_path / "support.ps1", _SUPPORT_SCRIPT)
    result = run_powershell(
        engine,
        script,
        "-ModulePath",
        str(MODULE),
        "-InputPath",
        str(path),
        "-OutputPath",
        str(output),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # pwsh has (rarely, on the Linux runner) ended with 0 and no file: show what it printed.
    assert output.exists(), result.stdout + result.stderr
    report: dict[str, Any] = read_json(output)
    return report


def test_module_detects_the_server_address_only_when_it_is_clear(support: dict[str, Any]) -> None:
    server = support["server"]
    assert [case["address"] for case in server] == [
        "172.20.20.15", "10.0.1.34", None, None, None, "172.20.20.15",
    ]  # fmt: skip
    assert server[0]["dhcp"] is False
    assert server[1]["dhcp"] is True, "a DHCP address is reported, so the preflight can warn"
    # The message lists every adapter with a gateway, so the operator can pick the right one.
    assert len(server[2]["candidates"]) == 2
    assert "vEthernet (Default Switch): 172.20.0.1" in server[2]["candidates"][1]
    assert server[3]["candidates"] == [
        "Ethernet: 172.20.20.15, 172.20.20.21 (ağ geçidi [gateway] 172.20.20.1)"
    ]
    assert server[4]["candidates"] == []
    # What the collector could listen on: up adapters and loopback, never a disconnected one.
    local = support["local"]
    assert set(local[4]) == {"127.0.0.1", "::1", "172.20.20.15"}
    assert set(local[0]) == {"127.0.0.1", "::1", "172.20.20.15", "fe80::1"}


def test_module_bind_address_must_be_one_of_this_computer(support: dict[str, Any]) -> None:
    assert support["bind"] == [kind for _, _, kind in BIND_CASES]


def test_module_reads_the_collector_bind_without_python(support: dict[str, Any]) -> None:
    assert support["bind_text"] == [value for _, value in BIND_TEXTS]


def test_module_reads_the_source_tables_without_python(support: dict[str, Any]) -> None:
    """What the sources preflight reads before Python is installed (a new installation over the
    configuration a removal kept): the [[sources]] tables and their plain addresses."""
    *cases, example = support["source_tables"]
    assert [(case["tables"], case["addresses"]) for case in cases] == [
        expected for _, expected in SOURCE_TABLE_TEXTS
    ]
    # The example with its devices switched on reads as tomllib reads it.
    text = with_example_sources((WINDOWS / "arcilogger.example.toml").read_text(encoding="utf-8"))
    sources = tomllib.loads(text)["sources"]
    assert example == {"tables": len(sources), "addresses": [s["address"] for s in sources]}


def test_module_chooses_the_data_root_of_a_new_installation(support: dict[str, Any]) -> None:
    chosen = [(case["path"], case["fallback"]) for case in support["data_root"]]
    assert chosen == [expected for _, expected in DATA_ROOT_CASES]
    reasons = [case["reason"] for case in support["data_root"]]
    assert reasons[0] is None
    assert "[no drive D:]" in reasons[1]
    assert "CDRom" in reasons[2]
    assert "exFAT" in reasons[4]


def _by_id(checks: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {check["id"]: check for check in checks}


def test_module_data_drive_checks(support: dict[str, Any]) -> None:
    cases = [_by_id(checks) for checks in support["drive_checks"]]
    good, removable, optical, network, share, ram, missing, exfat = cases[:8]
    small_install, small_upgrade, usb, unknown_bus, system = cases[8:]
    assert {k: v["status"] for k, v in good.items()} == {
        "ntfs": "ok",
        "space": "ok",
        "disk-bus": "ok",
    }
    for refused, word in (
        (removable, "[removable drive]"), (optical, "[optical drive]"),
        (network, "[network drive or share]"), (share, "[network drive or share]"),
        (ram, "[RAM disk]"), (missing, "[data drive missing]"),
    ):  # fmt: skip
        assert set(refused) == {"drive"}, refused
        assert refused["drive"]["status"] == "fail"
        assert word in refused["drive"]["text"]
        assert "-DataRoot" in refused["drive"]["text"], "says how to fix it"
    assert exfat["ntfs"]["status"] == "fail"
    # 100 GB because the evidence is kept for two years: the reason is in the message.
    assert small_install["space"]["status"] == "fail"
    assert "730" in small_install["space"]["text"]
    assert "-MinFreeGB" in small_install["space"]["text"]
    assert small_upgrade["space"]["status"] == "warn"
    assert usb["disk-bus"]["status"] == "warn"
    assert "[USB-attached disk]" in usb["disk-bus"]["text"]
    assert unknown_bus["disk-bus"]["status"] == "unknown", "no Storage module: no claim"
    assert system["system-disk"]["status"] == "warn"
    assert "[evidence shares the system disk]" in system["system-disk"]["text"]
    assert "[replica]" in system["system-disk"]["text"], "points to the second copy"
    assert "system-disk" not in good


def test_module_os_support_policy(support: dict[str, Any]) -> None:
    cases = [_by_id(checks) for checks in support["os"]]
    statuses = [case["os"]["status"] for case in cases]
    assert statuses == [
        "ok", "ok", "warn",                     # Server 2022, 2025; 2019 only warns
        "ok", "warn", "warn", "ok",             # Pro 25H2; 24H2 and 23H2 may be out of servicing
        "fail", "warn",                         # Home; Home with -AllowUnsupportedWindows
        "fail", "warn",                         # Windows 10; with -AllowUnsupportedWindows
        "warn", "ok",                           # an unknown edition; x86 is the architecture check
        "fail",                                 # Windows 10 Enterprise LTSC 2021 as well
    ]  # fmt: skip
    assert "Microsoft'un destek tarihlerini kontrol edin" in cases[4]["os"]["text"]
    assert "-AllowUnsupportedWindows" in cases[7]["os"]["text"]
    assert "-AllowUnsupportedWindows" in cases[9]["os"]["text"]
    # Windows 10 is refused by product policy. The reason given is no Microsoft end-of-support
    # date: that differs by edition (LTSC 2021, build 19044, is serviced on a fixed lifecycle).
    for case in (cases[9], cases[10], cases[13]):
        text = case["os"]["text"]
        assert "Windows 10 desteklenmiyor [Windows 10 is not supported]" in text
        assert "Windows 11 Pro, Enterprise, Education ya da Windows Server 2022/2025" in text
        assert not re.search(r"\d{1,2}\.\d{1,2}\.\d{4}|sona erdi|end of support", text), text
    assert cases[6]["os-arch"]["status"] == "warn", "ARM64: x64 programs under emulation"
    assert cases[12]["os-arch"]["status"] == "fail"
    licence = "Windows lisans koşullarını bir Microsoft iş ortağıyla doğrulayın"
    for case in cases[3:]:
        assert case["os-licence"]["status"] == "info"
        assert licence in case["os-licence"]["text"]
    for case in cases[:3]:
        assert "os-licence" not in case, "the client licence note is for client Windows only"


def test_module_os_policy_cut_off_is_a_table() -> None:
    """The serviced-build cut-off is data to review with every release, not logic."""
    module = MODULE.read_text(encoding="utf-8-sig")
    table = re.search(r"\$script:ArciClientServicedBuild = @\{([^}]*)\}", module)
    assert table is not None
    assert dict(re.findall(r"(\w+) = (\d+)", table.group(1))) == {
        "Pro": "26200", "Enterprise": "26200", "Education": "26200",
    }  # fmt: skip
    assert "[hashtable]$ServicedBuild" in module


def test_module_parses_powercfg_output_by_numbers_only(support: dict[str, Any]) -> None:
    assert support["powercfg"] == [{"ac": 1800, "dc": 900}, {"ac": 1800, "dc": 900}, "NULL", "NULL"]
    assert support["scheme"] == "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"


def test_module_knows_when_nobody_sits_at_the_console(support: dict[str, Any]) -> None:
    """-NonInteractive (and its abbreviation) or redirected output: no question, no token."""
    assert support["interactive"][:2] == [False, False]
    # The tests run PowerShell with -NonInteractive and captured output.
    assert support["interactive_here"] is False


# --- setup values: arcilogger.toml strings, names, time servers, the admin PC --------------------

_SETUP_HELPERS_SCRIPT = r"""
param([string]$ModulePath, [string]$InputPath, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
Import-Module $ModulePath -Force
$in = [System.IO.File]::ReadAllText($InputPath, [System.Text.Encoding]::UTF8) | ConvertFrom-Json
$out = [ordered]@{}

function Invoke-Case([scriptblock]$Block) {
    try { [ordered]@{ value = (& $Block); error = $null } }
    catch { [ordered]@{ value = $null; error = $_.Exception.Message } }
}
function ConvertTo-Text($Value) { if ($null -eq $Value) { 'NULL' } else { [string]$Value } }

$out['get'] = @(foreach ($case in $in.get) {
        Invoke-Case { Get-ArciTomlString -Text $case.text -Section $case.section -Key $case.key }
    })
$out['set'] = @(foreach ($case in $in.set) {
        Invoke-Case {
            Set-ArciTomlString -Text $case.text -Section $case.section -Key $case.key `
                -Value $case.value
        }
    })
$out['quote'] = @(foreach ($value in $in.quote) { ConvertTo-ArciTomlString -Value $value })
$out['site'] = @(foreach ($value in $in.site) {
        ConvertTo-Text (Get-ArciSiteNameProblem -Value $value)
    })
$out['time'] = @(foreach ($value in $in.time) {
        ConvertTo-Text (Get-ArciTimeServerProblem -Value $value)
    })
$out['peers'] = @(foreach ($case in $in.peers) {
        Invoke-Case { Get-ArciTimePeerList -Primary $case.primary -Fallback $case.fallback }
    })
# Answers typed at the console: a global Read-Host is what the module's code calls.
function global:Read-Host {
    param([Parameter(Position = 0)][string]$Prompt)
    $global:ArciPrompts.Add($Prompt)
    if ($global:ArciAnswers.Count -eq 0) { throw 'no console input' }
    $global:ArciAnswers.Dequeue()
}
$out['admin'] = @(foreach ($case in $in.admin) {
        $global:ArciAnswers = New-Object 'System.Collections.Generic.Queue[string]'
        $global:ArciPrompts = New-Object 'System.Collections.Generic.List[string]'
        foreach ($answer in @($case)) { $global:ArciAnswers.Enqueue([string]$answer) }
        $values = @(Read-ArciAdminAddress)
        [ordered]@{ values = $values; prompts = $global:ArciPrompts.ToArray() }
    })
$utf8 = New-Object System.Text.UTF8Encoding -ArgumentList $false
[System.IO.File]::WriteAllText($OutputPath, ($out | ConvertTo-Json -Depth 6), $utf8)
"""

EXAMPLE_TEXT = (WINDOWS / "arcilogger.example.toml").read_text(encoding="utf-8")
QUOTED_NAME = 'Örnek "Kalite" \\ A.Ş.'
TOML_GETS = [
    # (text, section, key, value or None, error fragment or None)
    ('site_name = "Örnek \\"Kalite\\" A.Ş."\ndata_dir = "x"\n', "", "site_name",
     'Örnek "Kalite" A.Ş.', None),
    ("site_name = 'C:\\x'   # literal\n", "", "site_name", "C:\\x", None),
    ('site_name = "a\\tb\\u00e7\\\\"\n', "", "site_name", "a\tbç\\", None),
    ('data_dir = "x"\n[clock]\nsite_name = "not top level"\n', "", "site_name", None, None),
    ('[clock]\r\nntp_server = "10.0.0.1"\r\nfallback_server = "a"\r\n', "clock", "ntp_server",
     "10.0.0.1", None),
    ('[clock.extra]\na = 1\n[clock]\nntp_server = "b"\n', "clock", "ntp_server", "b", None),
    ('data_dir = "x"\n', "clock", "ntp_server", None, None),
    ('clock.ntp_server = "x"\n', "clock", "ntp_server", None, "[written as dotted keys"),
    ('clock = { ntp_server = "x" }\n', "clock", "ntp_server", None, "[written as dotted keys"),
    ('[clock]\nx = 1\n[clock]\nntp_server = "a"\n', "clock", "ntp_server", None, "[the table"),
    ('site_name = "a"\nsite_name = "b"\n', "", "site_name", None, "[the key appears twice]"),
    ('site_name = """a"""\n', "", "site_name", None, "[not a one-line string"),
    ("site_name = 42\n", "", "site_name", None, "[not a one-line string"),
]  # fmt: skip
TOML_SETS = [
    # (text, section, key, value, error fragment or None)
    (EXAMPLE_TEXT, "", "site_name", QUOTED_NAME, None),
    (EXAMPLE_TEXT, "clock", "ntp_server", "10.0.0.1", None),
    ('# head\n\n[collector]\nbind = "0.0.0.0"\n', "", "site_name", "Kurum", None),
    ('[clock]\nfallback_server = "a"\n\n[api]\nport = 1\n', "clock", "ntp_server", "b", None),
    ('data_dir = "x"\n[api]\nport = 1', "clock", "ntp_server", "c", None),
    ('[clock]\r\nntp_server = "old"   # keep\r\n', "clock", "ntp_server", "new", None),
    ('clock.ntp_server = "x"\n', "clock", "ntp_server", "y", "[written as dotted keys"),
]  # fmt: skip
SITE_PROBLEMS = [
    (SITE_NAME, None), ("  Kurum  ", None), (QUOTED_NAME, None), ("", "[empty]"),
    ("   ", "[empty]"), ("x" * 201, "[characters, at most 200]"), ("x" * 200, None),
    ("a\u0007b", "[contains a control character]"), ("a\u200bb", "[contains a control character]"),
    ("a\u2028b", "[contains a control character]"), ("a\nb", "[contains a control character]"),
]  # fmt: skip
TIME_PROBLEMS = [
    ("", None), ("10.0.0.1", None), ("ntp.example.com", None), ("ntp.example.com.", None),
    ("core-r1", None), ("fe80::1", None), ("172.20.10", "[invalid IPv4 address]"),
    ("10.0.0.256", "[invalid IPv4 address]"), ("10.0.0.0/24", "[neither an IP address"),
    ("two words", "[contains a space]"), ("a_b.example", "[neither an IP address"),
    ("-bad.example", "[neither an IP address"), ("fe80::1/64", "[invalid IPv6 address]"),
]  # fmt: skip
TIME_PEERS = [
    ("10.0.0.1", "time.ume.tubitak.gov.tr", "10.0.0.1,0x8 time.ume.tubitak.gov.tr,0xA"),
    ("", "time.ume.tubitak.gov.tr", "time.ume.tubitak.gov.tr,0x8"),
    ("10.0.0.1", "", "10.0.0.1,0x8"),
    ("ntp.example.com", "ntp.example.com", "ntp.example.com,0x8"),
    ("", "", None),
]
ADMIN_ANSWERS = [
    (["10.0.0.10"], ["10.0.0.10"], 1),
    (["", "10.0.0.300", "10.0.0.10, 10.0.1.0/24"], ["10.0.0.10", "10.0.1.0/24"], 3),
    (["", "", ""], [], 3),  # asked three times, then the preflight stops
    ([], [], 1),  # the console cannot be read: no answer, no loop
]


@pytest.fixture
def setup_helpers(engine: str, tmp_path: Path) -> dict[str, Any]:
    cases = {
        "get": [{"text": t, "section": s, "key": k} for t, s, k, _, _ in TOML_GETS],
        "set": [{"text": t, "section": s, "key": k, "value": v} for t, s, k, v, _ in TOML_SETS],
        "quote": [SITE_NAME, QUOTED_NAME, "tab\there", "bell\u0007"],
        "site": [value for value, _ in SITE_PROBLEMS],
        "time": [value for value, _ in TIME_PROBLEMS],
        "peers": [{"primary": p, "fallback": f} for p, f, _ in TIME_PEERS],
        "admin": [answers for answers, _, _ in ADMIN_ANSWERS],
    }
    path = tmp_path / "setup-in.json"
    path.write_text(json.dumps(cases), encoding="utf-8")
    output = tmp_path / "setup-out.json"
    script = write_script(tmp_path / "setup.ps1", _SETUP_HELPERS_SCRIPT)
    arguments = ["-ModulePath", str(MODULE), "-InputPath", str(path), "-OutputPath", str(output)]
    result = run_powershell(engine, script, *arguments)
    assert result.returncode == 0, result.stdout + result.stderr
    report: dict[str, Any] = read_json(output)
    return report


def test_module_reads_one_line_toml_strings_without_python(setup_helpers: dict[str, Any]) -> None:
    for case, (text, _, key, value, error) in zip(setup_helpers["get"], TOML_GETS, strict=True):
        if error is None:
            assert case == {"value": value, "error": None}, (text, case)
            if value is not None:
                section = tomllib.loads(text.replace("\r\n", "\n"))
                found = section.get("clock", section) if key == "ntp_server" else section
                assert found[key] == value, "tomllib reads the same value"
        else:
            assert case["value"] is None, (text, case)
            assert error in case["error"], (text, case)
            assert "edit the file by hand" in case["error"] or "twice" in case["error"]


def test_module_writes_one_line_toml_strings(setup_helpers: dict[str, Any]) -> None:
    results = setup_helpers["set"]
    for case, (text, _, _, _, error) in zip(results, TOML_SETS, strict=True):
        if error is not None:
            assert case["value"] is None
            assert error in case["error"]
        else:
            assert case["error"] is None, (text, case)
    example = tomllib.loads(EXAMPLE_TEXT)
    named, timed, inserted, below_header, appended, crlf, _ = (r["value"] for r in results)
    assert tomllib.loads(named) == {**example, "site_name": QUOTED_NAME}, "only site_name changes"
    assert "# the organisation's name" in named, "the comment after the value stays"
    expected = {**example, "clock": {**example["clock"], "ntp_server": "10.0.0.1"}}
    assert tomllib.loads(timed) == expected
    # A missing key: below the comments that start the file, or right below its table header.
    assert inserted == '# head\n\nsite_name = "Kurum"\n[collector]\nbind = "0.0.0.0"\n'
    assert below_header.startswith('[clock]\nntp_server = "b"\nfallback_server = "a"\n')
    assert tomllib.loads(below_header) == {
        "clock": {"ntp_server": "b", "fallback_server": "a"}, "api": {"port": 1},
    }  # fmt: skip
    # A missing table is added at the end.
    assert tomllib.loads(appended) == {
        "data_dir": "x", "api": {"port": 1}, "clock": {"ntp_server": "c"},
    }  # fmt: skip
    assert crlf == '[clock]\r\nntp_server = "new"   # keep\r\n', "line endings and comment kept"


def test_module_quotes_toml_strings(setup_helpers: dict[str, Any]) -> None:
    originals = [SITE_NAME, QUOTED_NAME, "tab\there", "bell\u0007"]
    for quoted, original in zip(setup_helpers["quote"], originals, strict=True):
        assert tomllib.loads(f"x = {quoted}")["x"] == original, quoted
    assert setup_helpers["quote"][0] == '"Örnek A.Ş."', "Turkish letters are written as they are"


def test_module_checks_organisation_names_like_the_core(setup_helpers: dict[str, Any]) -> None:
    """The rules of arcilogger_core.config.Config.site_name (one line, at most 200)."""
    for problem, (value, expected) in zip(setup_helpers["site"], SITE_PROBLEMS, strict=True):
        if expected is None:
            assert problem == "NULL", (value, problem)
        else:
            assert expected in problem, (value, problem)


def test_module_checks_time_servers(setup_helpers: dict[str, Any]) -> None:
    for problem, (value, expected) in zip(setup_helpers["time"], TIME_PROBLEMS, strict=True):
        if expected is None:
            assert problem == "NULL", (value, problem)
        else:
            assert expected in problem, (value, problem)


def test_module_builds_the_windows_time_peer_list(setup_helpers: dict[str, Any]) -> None:
    """Without a local time source the public fallback is the only source (D2)."""
    for case, (_, _, expected) in zip(setup_helpers["peers"], TIME_PEERS, strict=True):
        if expected is None:
            assert case["value"] is None
            assert "[no time server]" in case["error"]
        else:
            assert case == {"value": expected, "error": None}


def test_module_asks_for_the_admin_address_until_it_is_valid(
    setup_helpers: dict[str, Any],
) -> None:
    for case, (_, values, asked) in zip(setup_helpers["admin"], ADMIN_ANSWERS, strict=True):
        assert case["values"] == values
        assert len(case["prompts"]) == asked
        for prompt in case["prompts"]:
            # Turkish first, English in brackets; placeholder addresses, no example network's.
            assert prompt.startswith("Yönetici PC'sinin IP adresi ya da ağı")
            assert "[admin PC address or network" in prompt
            assert "10.0.0.10" in prompt
            assert "10.0.0.0/24" in prompt


def _write_test_pki(folder: Path) -> dict[str, Path]:
    """A root CA like Caddy's internal one (ECDSA P-256, PEM), a localhost leaf, a foreign root."""
    now = datetime.now(UTC)

    def name(text: str) -> x509.Name:
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)])

    def root(text: str) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey]:
        key = ec.generate_private_key(ec.SECP256R1())
        certificate = (
            x509.CertificateBuilder()
            .subject_name(name(text))
            .issuer_name(name(text))
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256())
        )
        return certificate, key

    ca, ca_key = root("ARCILOGGER test root")
    other, _ = root("Some other root")
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf = (
        x509.CertificateBuilder()
        .subject_name(name("localhost"))
        .issuer_name(ca.subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    folder.mkdir(parents=True, exist_ok=True)
    paths = {
        "root": folder / "root.crt",
        "other": folder / "other-root.crt",
        "chain": folder / "leaf-chain.pem",
        "key": folder / "leaf.key",
    }
    pem = serialization.Encoding.PEM
    paths["root"].write_bytes(ca.public_bytes(pem))
    paths["other"].write_bytes(other.public_bytes(pem))
    paths["chain"].write_bytes(leaf.public_bytes(pem) + ca.public_bytes(pem))
    paths["key"].write_bytes(
        leaf_key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return paths


_HTTPS_HEALTH_SCRIPT = r"""
param([string]$ModulePath, [int]$Port, [string]$Root, [string]$OtherRoot, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Import-Module $ModulePath -Force
$out = [ordered]@{}
$health = Test-ArciHttpsHealth -HostName 'localhost' -Port $Port -RootCertificatePath $Root `
    -TimeoutMilliseconds 20000
$out['status'] = $health.Status
$out['body'] = $health.Body
try {
    [void](Test-ArciHttpsHealth -HostName 'localhost' -Port $Port -RootCertificatePath $OtherRoot `
            -TimeoutMilliseconds 20000)
    $out['other_root'] = 'accepted'
}
catch { $out['other_root'] = 'refused: ' + $_.Exception.Message }
$utf8 = New-Object System.Text.UTF8Encoding -ArgumentList $false
[System.IO.File]::WriteAllText($OutputPath, ($out | ConvertTo-Json), $utf8)
"""


def test_https_health_check_speaks_tls12_and_pins_the_root(engine: str, tmp_path: Path) -> None:
    """The installer's health check against a TLS 1.2+ server (Caddy: "protocols tls1.2 tls1.3").

    Windows PowerShell 5.1 (.NET Framework) does not necessarily offer TLS 1.2 unless asked to;
    the check names it. Only a chain ending at the given root (Caddy's own) is accepted.
    """
    pki = _write_test_pki(tmp_path / "pki")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(pki["chain"], pki["key"])

    protocols: list[str | None] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if isinstance(self.connection, ssl.SSLSocket):
                protocols.append(self.connection.version())
            found = self.path == "/api/v1/health"
            body = b'{"status": "ok"}' if found else b"{}"
            self.send_response(200 if found else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        out = tmp_path / "https-health.json"
        script = write_script(tmp_path / "https-health.ps1", _HTTPS_HEALTH_SCRIPT)
        result = run_powershell(
            engine,
            script,
            "-ModulePath",
            str(MODULE),
            "-Port",
            str(server.server_address[1]),
            "-Root",
            str(pki["root"]),
            "-OtherRoot",
            str(pki["other"]),
            "-OutputPath",
            str(out),
        )
    finally:
        server.shutdown()
        server.server_close()
    assert result.returncode == 0, result.stdout + result.stderr
    report = read_json(out)
    assert report["status"] == 200, report
    assert '"status": "ok"' in report["body"]
    assert report["other_root"].startswith("refused"), report["other_root"]
    assert protocols == ["TLSv1.2"], "one request, over TLS 1.2"


# --- the organisation's own HTTPS certificate ([web], Caddy) ------------------------------------


def _snippet(text: str, name: str) -> str:
    """The body of the Caddyfile snippet ``(name) { … }`` (it ends at a ``}`` in column 0)."""
    found = re.search(rf"(?ms)^\({re.escape(name)}\) \{{\n(.*?)^\}}$", text)
    assert found is not None, name
    return found.group(1)


def test_caddyfile_takes_an_own_certificate_from_the_environment() -> None:
    """One Caddyfile, installed unchanged: Caddy's internal CA by default, the certificate and
    key of [web] when ArciWeb.xml sets ARCILOGGER_TLS=files (Install-Arcilogger.ps1)."""
    text = CADDYFILE.read_text(encoding="utf-8")
    internal = _snippet(text, "arcilogger_tls_internal")
    files = _snippet(text, "arcilogger_tls_files")
    assert re.search(r"(?m)^\s*tls internal \{$", internal)
    assert re.search(
        r'(?m)^\s*tls "\{\$ARCILOGGER_TLS_CERT_FILE\}" "\{\$ARCILOGGER_TLS_KEY_FILE\}" \{$', files
    ), "quoted: a path may contain spaces"
    for body in (internal, files):
        assert re.search(r"(?m)^\s*protocols tls1\.2 tls1\.3$", body), "TLS 1.2+ either way"
    site = text[text.index("{$ARCILOGGER_SITE_ADDRESSES") :]
    assert re.findall(r"(?m)^\s*import .*$", site) == [
        "\timport arcilogger_tls_{$ARCILOGGER_TLS:internal}"
    ]
    assert not re.search(r"(?m)^\s*tls\b", site), "the site's only tls directive is the import"
    template = (SERVICES / "ArciWeb.xml").read_text(encoding="utf-8")
    for name, key in (
        ("ARCILOGGER_TLS", "TLS_MODE"),
        ("ARCILOGGER_TLS_CERT_FILE", "TLS_CERT_FILE"),
        ("ARCILOGGER_TLS_KEY_FILE", "TLS_KEY_FILE"),
    ):
        assert f'<env name="{name}" value="{{{{{key}}}}}"/>' in template, name


@needs_caddy
def test_caddyfile_adapts_to_an_own_certificate(tmp_path: Path) -> None:
    assert CADDY is not None
    folder = "C:/ProgramData/ARCILOGGER/web-tls"
    files = {
        "ARCILOGGER_TLS": "files",
        "ARCILOGGER_TLS_CERT_FILE": f"{folder}/arcilogger 2027.crt.pem",  # a space in the name
        "ARCILOGGER_TLS_KEY_FILE": f"{folder}/arcilogger 2027.key.pem",
        "ARCILOGGER_SITE_ADDRESSES": (
            "https://172.20.10.37, https://arcilogger.ornek.example, https://localhost"
        ),
    }
    command = [CADDY, "adapt", "--config", str(CADDYFILE), "--adapter", "caddyfile"]
    result = subprocess.run(
        command, capture_output=True, text=True, check=False, env=_caddy_env(tmp_path, files)
    )
    assert result.returncode == 0, result.stderr
    config = json.loads(result.stdout)
    tls = config["apps"]["tls"]
    assert tls["certificates"]["load_files"] == [
        {
            "certificate": files["ARCILOGGER_TLS_CERT_FILE"],
            "key": files["ARCILOGGER_TLS_KEY_FILE"],
            "tags": ["cert0"],
        }
    ]
    # A name the certificate lacks (an IP address, a second host name) is answered from the
    # internal CA, never from a public ACME CA: local_certs makes the catch-all policy internal.
    # Without it Caddy asked Let's Encrypt for such a name at start-up (seen with 2.11.7).
    policies = tls["automation"]["policies"]
    assert all(issuer["module"] == "internal" for p in policies for issuer in p["issuers"])
    assert any("subjects" not in p for p in policies), "a catch-all policy"
    (server,) = config["apps"]["http"]["servers"].values()
    assert server["listen"] == [":443"], "no port 80"
    policy = server["tls_connection_policies"][0]
    assert policy["certificate_selection"] == {"any_tag": ["cert0"]}
    assert (policy["protocol_min"], policy["protocol_max"]) == ("tls1.2", "tls1.3")
    # A mistyped mode stops Caddy instead of falling back to some certificate silently.
    wrong = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
        env=_caddy_env(tmp_path, {**files, "ARCILOGGER_TLS": "file"}),
    )
    assert wrong.returncode != 0
    assert "arcilogger_tls_file" in wrong.stderr


@needs_caddy
def test_caddy_serves_the_own_certificate(tmp_path: Path, api_stub: int) -> None:
    """The real Caddy with a certificate and key made here: it presents exactly that leaf."""
    pki = _write_test_pki(tmp_path / "pki")
    leaf = x509.load_pem_x509_certificates(pki["chain"].read_bytes())[0]
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<!doctype html><title>ARCILOGGER</title>", encoding="utf-8")
    files = {
        "ARCILOGGER_TLS": "files",
        "ARCILOGGER_TLS_CERT_FILE": pki["chain"].as_posix(),
        "ARCILOGGER_TLS_KEY_FILE": pki["key"].as_posix(),
    }
    process, port, context = _start_caddy(
        tmp_path, web, f"127.0.0.1:{api_stub}", files, pki["root"]
    )
    try:
        with (
            socket.create_connection(("127.0.0.1", port), timeout=10) as raw,
            context.wrap_socket(raw, server_hostname="localhost") as connection,
        ):
            assert connection.getpeercert(binary_form=True) == leaf.public_bytes(
                serialization.Encoding.DER
            )
            assert connection.version() in ("TLSv1.2", "TLSv1.3")
        with urllib.request.urlopen(
            f"https://localhost:{port}/api/v1/health", context=context, timeout=10
        ) as response:
            assert response.status == 200
            assert json.loads(response.read()) == {"status": "ok", "path": "/api/v1/health"}
            assert response.headers["Strict-Transport-Security"].startswith("max-age=")
    finally:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


_WEB_TLS_SCRIPT = r"""
param([string]$ModulePath, [string]$InputPath, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
Import-Module $ModulePath -Force
$in = [System.IO.File]::ReadAllText($InputPath) | ConvertFrom-Json
$out = New-Object System.Collections.Generic.List[object]
foreach ($case in $in.cases) {
    $tls = Get-ArciWebTls -Config $case.config -ProgramDataDir $in.programdata
    $out.Add([ordered]@{
            mode = $tls.Mode; certificate = $tls.CertificateFile; key = $tls.KeyFile
            problem = $tls.Problem
        })
}
$json = ConvertTo-Json -InputObject $out.ToArray() -Depth 4
$utf8 = New-Object System.Text.UTF8Encoding -ArgumentList $false
[System.IO.File]::WriteAllText($OutputPath, $json, $utf8)
"""


def test_web_tls_settings_for_caddy(engine: str, tmp_path: Path) -> None:
    """Get-ArciWebTls: what ArciWeb.xml gets from [web], and why the installer refuses it."""
    programdata = tmp_path / "programdata" / "ARCILOGGER"
    folder = programdata / "web-tls"
    certificate, key = folder / "arcilogger.crt.pem", folder / "arcilogger.key.pem"
    outside = tmp_path / "elsewhere" / "arcilogger.key.pem"

    def web(**keys: str) -> dict[str, Any]:
        return {"web": keys}

    cases: list[dict[str, Any] | None] = [
        None,  # no configuration yet
        {},
        web(),
        web(tls_certificate_file=str(certificate), tls_key_file=str(key)),
        web(tls_certificate_file=str(certificate)),
        web(tls_key_file=str(key)),
        web(tls_certificate_file=str(certificate), tls_key_file=str(outside)),
        web(tls_certificate_file="web-tls/arcilogger.crt.pem", tls_key_file=str(key)),
        web(tls_certificate_file=str(folder / 'a"b.pem'), tls_key_file=str(key)),
    ]
    source = tmp_path / "web-tls-cases.json"
    source.write_text(
        json.dumps({"programdata": str(programdata), "cases": [{"config": c} for c in cases]}),
        encoding="utf-8",
    )
    out = tmp_path / "web-tls.json"
    script = write_script(tmp_path / "web-tls.ps1", _WEB_TLS_SCRIPT)
    result = run_powershell(
        engine,
        script,
        "-ModulePath",
        str(MODULE),
        "-InputPath",
        str(source),
        "-OutputPath",
        str(out),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    found = read_json(out)
    internal = {"mode": "internal", "certificate": "", "key": "", "problem": None}
    assert found[:3] == [internal] * 3
    assert found[3] == {
        "mode": "files",
        "certificate": certificate.as_posix(),
        "key": key.as_posix(),
        "problem": None,
    }, "forward slashes: Go reads them on Windows without escaping questions"
    for alone in found[4:6]:
        assert alone["mode"] == "files"
        assert "tls_certificate_file" in alone["problem"]
        assert "tls_key_file" in alone["problem"]
    assert "web-tls" in found[6]["problem"]
    assert found[6]["problem"].startswith("[web] ")
    assert found[7]["problem"] is not None, "a relative path"
    assert found[8]["problem"] is not None, "a quote would end the Caddyfile's token"


_HTTPS_PIN_SCRIPT = r"""
param(
    [string]$ModulePath, [int]$Port, [string]$Sha256, [string]$OtherSha256, [string]$ChainPath,
    [string]$OutputPath
)
$ErrorActionPreference = 'Stop'
Import-Module $ModulePath -Force
$out = [ordered]@{}
$out['from_file'] = Get-ArciPemCertificateSha256 -Path $ChainPath
$health = Test-ArciHttpsHealth -HostName 'localhost' -Port $Port -CertificateSha256 $Sha256 `
    -TimeoutMilliseconds 20000
$out['status'] = $health.Status
try {
    [void](Test-ArciHttpsHealth -HostName 'localhost' -Port $Port -CertificateSha256 $OtherSha256 `
            -TimeoutMilliseconds 20000)
    $out['other'] = 'accepted'
}
catch { $out['other'] = 'refused: ' + $_.Exception.Message }
$utf8 = New-Object System.Text.UTF8Encoding -ArgumentList $false
[System.IO.File]::WriteAllText($OutputPath, ($out | ConvertTo-Json), $utf8)
"""


def test_https_health_check_pins_the_own_certificate(engine: str, tmp_path: Path) -> None:
    """With an own certificate the installer's check accepts exactly the configured leaf (its
    SHA-256 from arcilogger-core web-tls-check): the PKI's root need not be on the server."""
    pki = _write_test_pki(tmp_path / "pki")
    leaf = x509.load_pem_x509_certificates(pki["chain"].read_bytes())[0]
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(pki["chain"], pki["key"])

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b'{"status": "ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        out = tmp_path / "https-pin.json"
        script = write_script(tmp_path / "https-pin.ps1", _HTTPS_PIN_SCRIPT)
        result = run_powershell(
            engine,
            script,
            "-ModulePath",
            str(MODULE),
            "-Port",
            str(server.server_address[1]),
            # Upper case as Windows shows fingerprints: compared without regard to case.
            "-Sha256",
            leaf.fingerprint(hashes.SHA256()).hex().upper(),
            "-OtherSha256",
            "ab" * 32,
            "-ChainPath",
            str(pki["chain"]),
            "-OutputPath",
            str(out),
        )
    finally:
        server.shutdown()
        server.server_close()
    assert result.returncode == 0, result.stdout + result.stderr
    report = read_json(out)
    assert report["status"] == 200, report
    assert report["other"].startswith("refused"), report["other"]
    # What the installer pins: the first certificate of [web] tls_certificate_file.
    assert report["from_file"] == leaf.fingerprint(hashes.SHA256()).hex()


def test_installer_checks_and_applies_the_own_certificate() -> None:
    """Install-Arcilogger.ps1: the preflight refuses an unusable [web] before any change; core's
    check (the new program's) refuses a pair Caddy cannot serve before ArciWeb.xml is written;
    a repair (the same version again, the documented way to switch) writes the service
    definitions too; the health check pins the leaf; the folder exists on every installation."""
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")

    def function(name: str) -> str:
        found = re.search(rf"(?ms)^function {name}\b.*?^\}}$", script)
        assert found is not None, name
        return found.group(0)

    directories = function("Get-DataDirectories")
    assert "'web-tls'" in directories
    preflight = function("Invoke-WebTlsPreflight")
    assert "Get-ArciWebTls" in preflight
    assert "Add-Check 'web-tls'" in preflight
    assert "Invoke-WebTlsPreflight" in function("Invoke-Preflight")
    check = function("Invoke-WebTlsCheck")
    assert "'web-tls-check'" in check
    assert "'--host'" in check
    assert "'--json'" in check
    assert "throw" in check
    program_files = function("Install-ProgramFiles")
    assert program_files.index("'web.tls'") < program_files.index("Install-ServiceDefinitions")
    install = function("Invoke-Install")
    repair = install[install.index("# Repair:") :]
    assert repair.index("'web.tls'") < repair.index("Install-ServiceDefinitions")
    assert repair.index("Install-ServiceDefinitions") < repair.index("Invoke-CommonTail")
    values = function("Get-TemplateValues")
    assert "Get-WebTlsSettings" in values
    health = function("Invoke-HealthCheck")
    assert "Get-ArciPemCertificateSha256" in health
    assert "CertificateSha256 = $pin" in health


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="a symbolic link to the test interpreter acts as the venv python",
)
@pytest.mark.parametrize("inside", [True, False])
def test_dry_run_upgrade_gives_caddy_the_own_certificate(
    engine: str, tmp_path: Path, inside: bool
) -> None:
    """[web] reaches ArciWeb.xml (TLS_MODE files, forward slashes); a key outside web-tls stops
    the run in the preflight, before anything changes."""
    bundle = make_fake_bundle(tmp_path, version="9.9.10")
    program = write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    (program / "venv" / "Scripts").mkdir(parents=True)
    (program / "venv" / "Scripts" / "python.exe").symlink_to(sys.executable)
    programdata = tmp_path / "programdata" / "ARCILOGGER"
    programdata.mkdir(parents=True)
    folder = programdata / "web-tls" if inside else tmp_path / "elsewhere"
    folder.mkdir()
    certificate, key = folder / "arcilogger.crt.pem", folder / "arcilogger.key.pem"
    certificate.write_bytes(b"")
    key.write_bytes(b"")
    data_root = (tmp_path / "data" / "ARCILOGGER").as_posix()
    (programdata / "arcilogger.toml").write_text(
        f'data_dir = "{data_root}"\n'
        '[[sources]]\nname = "fw"\ntype = "fortigate"\naddress = "172.31.255.1"\n'
        f"[web]\ntls_certificate_file = '{certificate.as_posix()}'\n"
        f"tls_key_file = '{key.as_posix()}'\n",
        encoding="utf-8",
    )
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade", incomplete=not inside)
    items = {item["id"]: item for item in plan["items"]}
    if not inside:
        assert items["preflight.web-tls"]["status"] == "fail"
        assert "web-tls" in items["preflight.web-tls"]["text"]
        assert result.returncode == 2
        return
    assert_dry_run_exit(result, plan)
    assert items["preflight.web-tls"]["status"] == "ok"
    detail = items["winsw.install"]["detail"]
    assert detail["TLS_MODE"] == "files"
    assert detail["TLS_CERT_FILE"] == certificate.as_posix()
    assert detail["TLS_KEY_FILE"] == key.as_posix()
    _before(_ids(plan), "web.tls", "winsw.install")


# --- NTFS rights plan ----------------------------------------------------------------------------


def _acl_plan(engine: str, tmp_path: Path) -> dict[str, Any]:
    plan = tmp_path / "acl.json"
    result = run_powershell(
        engine,
        WINDOWS / "scripts" / "Set-ArciVaultAcl.ps1",
        "-DataRoot",
        str(tmp_path / "data"),
        "-ProgramDataDir",
        str(tmp_path / "programdata"),
        "-InstallDir",
        str(tmp_path / "program"),
        "-PlanOnly",
        "-PlanPath",
        str(plan),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    document: dict[str, Any] = read_json(plan)
    return document


def test_acl_script_follows_the_configured_data_folder(engine: str, tmp_path: Path) -> None:
    """Run by hand, Set-ArciVaultAcl.ps1 uses data_dir of arcilogger.toml: on a computer whose
    data is in C:\\ARCILOGGER it must not create and lock a D:\\ARCILOGGER."""
    script = WINDOWS / "scripts" / "Set-ArciVaultAcl.ps1"
    programdata = tmp_path / "programdata"
    programdata.mkdir()
    data = tmp_path / "system-drive" / "ARCILOGGER"
    (programdata / "arcilogger.toml").write_text(f'data_dir = "{data.as_posix()}"\n', "utf-8")
    plan = tmp_path / "acl.json"
    arguments = ["-InstallDir", str(tmp_path / "program"), "-PlanOnly", "-PlanPath", str(plan)]
    result = run_powershell(engine, script, "-ProgramDataDir", str(programdata), *arguments)
    assert result.returncode == 0, result.stdout + result.stderr
    assert Path(read_json(plan)["data_root"]) == data
    # Without a configuration it asks for -DataRoot instead of picking a drive.
    result = run_powershell(engine, script, "-ProgramDataDir", str(tmp_path / "none"), "-PlanOnly")
    assert result.returncode != 0
    assert "-DataRoot" in result.stdout + result.stderr


def test_acl_script_takes_the_recorded_data_root(engine: str, tmp_path: Path) -> None:
    """Day 0 note D0-2, WP6-2: ArciAdmin can write data_dir, the record only administrators. Run
    by hand (after a console "secret set"), Set-ArciVaultAcl.ps1 reads the record as the
    installer does and never puts the rights of the vault on a folder data_dir names instead."""
    script = WINDOWS / "scripts" / "Set-ArciVaultAcl.ps1"
    programdata = tmp_path / "programdata"
    (programdata / "admin").mkdir(parents=True)
    data = tmp_path / "data" / "ARCILOGGER"
    (programdata / "data-root.txt").write_text(f"{data}\n", "utf-8")
    config = programdata / "arcilogger.toml"
    plan = tmp_path / "acl.json"
    arguments = ["-ProgramDataDir", str(programdata), "-InstallDir", str(tmp_path / "program")]
    arguments += ["-PlanOnly", "-PlanPath", str(plan)]
    config.write_text(f'data_dir = "{data.as_posix()}"\n', "utf-8")
    result = run_powershell(engine, script, *arguments)
    assert result.returncode == 0, result.stdout + result.stderr
    assert Path(read_json(plan)["data_root"]) == data
    plan.unlink()
    elsewhere = tmp_path / "elsewhere"
    config.write_text(f'data_dir = "{elsewhere.as_posix()}"\n', "utf-8")
    result = run_powershell(engine, script, *arguments)
    assert result.returncode != 0
    # The thrown message: pwsh 7 breaks it at the console width, a long path inside a word.
    assert "-DataRoot" in _unwrapped(result.stdout + result.stderr)
    assert not plan.exists(), "nothing is planned for a data_dir the record does not name"
    # A removed record with the administration installed: only -DataRoot names the data root.
    (programdata / "data-root.txt").unlink()
    result = run_powershell(engine, script, *arguments)
    assert result.returncode != 0
    assert "data-root.txt" in _unwrapped(result.stdout + result.stderr)


def _entries_by_leaf(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {re.split(r"[\\/]", e["Path"])[-1]: e for e in document["entries"]}


def _rights(entry: dict[str, Any], sid: str) -> set[str]:
    return {
        part.strip()
        for ace in entry["Aces"]
        if ace["Sid"] == sid
        for part in ace["Rights"].split(",")
    }


def test_acl_plan_least_privilege(engine: str, tmp_path: Path) -> None:
    entries = _entries_by_leaf(_acl_plan(engine, tmp_path))
    collector, ingest, api, worker, web = (
        service_sid(n) for n in ("ArciCollector", "ArciIngest", "ArciApi", "ArciWorker", "ArciWeb")
    )
    tasks = WELL_KNOWN["local_service"]
    for entry in entries.values():
        assert all(ace["Sid"] != USERS_SID for ace in entry["Aces"]), entry["Path"]
    # Data root and configuration folder do not inherit "Users" from the drive.
    assert entries["data"]["Protect"] is True
    assert entries["programdata"]["Protect"] is True
    for protected in ("data", "programdata", "secret.key", "caddy"):
        assert _rights(entries[protected], WELL_KNOWN["system"]) == {"FullControl"}
        assert _rights(entries[protected], WELL_KNOWN["admins"]) == {"FullControl"}
    # Raw evidence: the collector can write but not delete or rename; sealing (tasks) can.
    assert _rights(entries["spool"], collector) == {"ReadAndExecute", "Write"}
    assert _rights(entries["spool"], ingest) == {"ReadAndExecute"}
    assert _rights(entries["spool"], tasks) == {"Modify"}
    # The API reads days that are not sealed yet (GET /raw, the 5651 report, the sealing
    # calendar; MVP-CONTRACTS 6.1): read only, inherited by the collector's files, never a write
    # or delete right.
    assert _rights(entries["spool"], api) == {"ReadAndExecute"}
    assert all(ace["Inherit"] for ace in entries["spool"]["Aces"] if ace["Sid"] == api)
    assert not any(ace["FoldersOnly"] for ace in entries["spool"]["Aces"] if ace["Sid"] == api)
    # The worker evaluates the licence like the API and needs the oldest spool day by file name
    # (licensing contract 3.4): it lists the spool and the source folders, never reads a file
    # (ListDirectory is ReadData on a file, so the entry is inherited by folders only).
    assert _rights(entries["spool"], worker) == {"ListDirectory", "ReadAttributes", "Traverse"}
    worker_spool = [ace for ace in entries["spool"]["Aces"] if ace["Sid"] == worker]
    assert [(ace["Inherit"], ace["FoldersOnly"]) for ace in worker_spool] == [(True, True)]
    assert _rights(entries["spool"], web) == set()
    # The audit spool is sealed like the raw logs: protected, so the collector's rights on the
    # spool do not reach it; the API appends without a Delete right, sealing removes the day.
    audit = entries["_audit"]
    assert audit["Protect"] is True
    assert _rights(audit, collector) == set()
    assert _rights(audit, api) == {"ReadAndExecute", "Write"}
    assert _rights(audit, tasks) == {"Modify"}
    assert _rights(audit, ingest) == {"ReadAndExecute"}
    assert {ace["Sid"] for ace in audit["Aces"]} == {
        WELL_KNOWN["system"],
        WELL_KNOWN["admins"],
        api,
        tasks,
        ingest,
    }
    assert _rights(audit, worker) == set(), "the worker's list right stops at spool\\_audit"
    # Vault: written by the scheduled tasks only, audited; ingest reads sealed days (ADR-0002).
    vault = entries["vault"]
    assert vault["Audit"] is True
    assert _rights(vault, tasks) == {"Modify"}
    assert _rights(vault, api) == _rights(vault, worker) == _rights(vault, ingest)
    assert _rights(vault, api) == {"ReadAndExecute"}
    assert _rights(vault, collector) == _rights(vault, web) == set()
    # Evidence-job state: core trusts state\seal\<day>.json ("sealed"), so only the tasks write it.
    assert _rights(entries["state"], collector) == {"Modify"}, "its own status and alerts"
    for job in ("seal", "replica", "verify", "clock", "crl", "renewal"):
        entry = entries[job]
        assert entry["Protect"] is True, job
        assert _rights(entry, tasks) == {"Modify"}, job
        for writer in (collector, ingest, worker, api, web):
            assert not _rights(entry, writer) & {"Modify", "Write", "FullControl"}, (job, writer)
        assert _rights(entry, collector) == set(), job
        assert _rights(entry, api) == _rights(entry, worker) == {"ReadAndExecute"}, job
    assert _rights(entries["seal"], ingest) == {"ReadAndExecute"}
    assert _rights(entries["replica"], ingest) == set()
    assert _rights(entries["crl"], ingest) == set()
    # The re-stamping state (W5-E-4): a service that could write it could silence R20-renewal,
    # R20-cert and renewal_due, or hold the run's lock.
    assert re.split(r"[\\/]", entries["renewal"]["Path"])[-2:] == ["state", "renewal"]
    assert _rights(entries["renewal"], ingest) == set()
    # New in Wave 5, so a service may have created them (and owns them) before the upgrade: the
    # owner may read their permissions, never change them (W5-E-9).
    for job in ("crl", "renewal"):
        assert _rights(entries[job], OWNER_RIGHTS_SID) == {"ReadPermissions"}, job
    for job in ("seal", "replica", "verify", "clock"):
        assert _rights(entries[job], OWNER_RIGHTS_SID) == set(), job
    # Stored reports: the Renew task reads them and their tokens (contract D3); the API and the
    # worker keep the rights of exports.
    reports = entries["reports"]
    assert re.split(r"[\\/]", reports["Path"])[-2:] == ["exports", "reports"]
    assert reports["Protect"] is False
    assert {ace["Sid"]: ace["Rights"] for ace in reports["Aces"]} == {tasks: "ReadAndExecute"}
    assert _rights(entries["exports"], tasks) == set()
    # The collector never needs a secret; Caddy's CA key is Caddy's alone.
    assert _rights(entries["secret.key"], collector) == set()
    assert entries["secret.key"]["Kind"] == "File"
    assert entries["secret.key"]["Protect"] is True
    for reader in (ingest, api, worker, tasks):
        assert _rights(entries["secret.key"], reader) == {"Read"}
    caddy_sids = {ace["Sid"] for ace in entries["caddy"]["Aces"]}
    assert caddy_sids == {WELL_KNOWN["system"], WELL_KNOWN["admins"], web}
    # Database dumps: backups (and backups\db below it, the installer's dumps before an upgrade)
    # stay administrators-only by inheritance from the data root. The scheduled dumps
    # (ADR-0009) are protected: only the Backup task writes and prunes them; no service reads
    # them (password hashes, TOTP secrets encrypted with secret.key, personal data).
    assert entries["backups"]["Aces"] == []
    assert entries["backups"]["Protect"] is False
    assert not any(re.search(r"[\\/]backups[\\/]db$", e["Path"]) for e in entries.values())
    scheduled = entries["scheduled"]
    assert re.split(r"[\\/]", scheduled["Path"])[-2:] == ["backups", "scheduled"]
    assert scheduled["Kind"] == "Directory"
    assert scheduled["Protect"] is True
    assert {ace["Sid"]: ace["Rights"] for ace in scheduled["Aces"]} == {
        WELL_KNOWN["system"]: "FullControl",
        WELL_KNOWN["admins"]: "FullControl",
        tasks: "Modify",
    }
    assert all(ace["Inherit"] for ace in scheduled["Aces"])
    for service in (collector, ingest, api, worker, web):
        assert _rights(scheduled, service) == set(), service
    data_root_scopes = {
        ace["Inherit"] for ace in entries["data"]["Aces"] if ace["Sid"] == collector
    }
    assert data_root_scopes == {False}, "services may only list the data root itself"


def test_acl_plan_lets_only_caddy_read_the_own_certificate_folder(
    engine: str, tmp_path: Path
) -> None:
    """web-tls holds the private key of the web interface's own certificate ([web]): protected,
    administrators and SYSTEM full control, ArciWeb read; inherited, so a renewed file copied in
    gets the same rights."""
    entries = _entries_by_leaf(_acl_plan(engine, tmp_path))
    entry = entries["web-tls"]
    assert re.split(r"[\\/]", entry["Path"])[-2:] == ["programdata", "web-tls"]
    assert entry["Kind"] == "Directory"
    assert entry["Protect"] is True
    assert {ace["Sid"]: ace["Rights"] for ace in entry["Aces"]} == {
        WELL_KNOWN["system"]: "FullControl",
        WELL_KNOWN["admins"]: "FullControl",
        service_sid("ArciWeb"): "ReadAndExecute",
    }
    assert all(ace["Inherit"] for ace in entry["Aces"])


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS rights are Windows-only")
def test_acl_applied_keeps_sealed_file_deny_entries(tmp_path: Path) -> None:
    """Apply the rights to temporary folders and read them back (administrator CI runner)."""
    powershell = _windows_admin_powershell()
    data, programdata, program = tmp_path / "data", tmp_path / "programdata", tmp_path / "program"
    sealed = data / "vault" / "2026" / "10" / "12" / "fortigate.log.gz"
    sealed.parent.mkdir(parents=True)
    sealed.write_bytes(b"sealed")
    spool_day = data / "spool" / "core-r1" / "2026-10-13.jsonl"
    spool_day.parent.mkdir(parents=True)
    spool_day.write_bytes(b"raw\n")
    programdata.mkdir()
    (programdata / "secret.key").write_bytes(b"key")
    program.mkdir()
    # state\crl as a service could have left it before the upgrade, with its Modify on state:
    # its own folder, with an entry of its own (W5-E-9).
    crl_state = data / "state" / "crl"
    crl_state.mkdir(parents=True)
    subprocess.run(["icacls", str(crl_state), "/grant", "*S-1-1-0:(OI)(CI)F"], check=True)
    # What arcilogger_core.immutability.lock() does to a sealed file.
    subprocess.run(["icacls", str(sealed), "/deny", "*S-1-1-0:(DE,WD,AD,WA,WEA)"], check=True)
    result = run_powershell(
        powershell,
        WINDOWS / "scripts" / "Set-ArciVaultAcl.ps1",
        "-DataRoot",
        str(data),
        "-ProgramDataDir",
        str(programdata),
        "-InstallDir",
        str(program),
        "-SkipAudit",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # The Renew task's state file, written as renew writes it (a new file replaces the old one
    # on every run) into state\renewal, which Set-ArciVaultAcl.ps1 created from the plan: it has
    # no entry of its own and keeps the folder's entries by inheritance (W5-E-4).
    renewal_state = data / "state" / "renewal"
    assert renewal_state.is_dir(), "Set-ArciVaultAcl.ps1 creates state\\renewal"
    renewal = renewal_state / "renewal.json"
    atomic_write_bytes(renewal, b"{}\n")
    atomic_write_bytes(renewal, b'{"failures_in_a_row": 0}\n')
    dump = write_script(
        tmp_path / "dump.ps1",
        r"""
param([string]$ListPath, [string]$OutputPath)
# A Get-Acl that cannot run must fail the test, not write empty rules.
$ErrorActionPreference = 'Stop'
Remove-TypeData -TypeName System.Array -ErrorAction SilentlyContinue
$out = [ordered]@{}
foreach ($path in [System.IO.File]::ReadAllLines($ListPath)) {
    $acl = Get-Acl -LiteralPath $path
    $sidType = [System.Security.Principal.SecurityIdentifier]
    $out[$path] = [ordered]@{
        protected = $acl.AreAccessRulesProtected
        rules = @($acl.GetAccessRules($true, $true, $sidType) | ForEach-Object {
                [ordered]@{
                    sid = $_.IdentityReference.Value; rights = [int]$_.FileSystemRights
                    type = [string]$_.AccessControlType; inherited = $_.IsInherited
                }
            })
    }
}
[System.IO.File]::WriteAllText($OutputPath, ($out | ConvertTo-Json -Depth 6))
""",
    )
    out = tmp_path / "acl.json"
    seal_state = data / "state" / "seal"
    reports = data / "exports" / "reports"
    audit_spool = data / "spool" / "_audit"
    scheduled = data / "backups" / "scheduled"
    paths = [
        data,
        data / "spool",
        spool_day.parent,
        spool_day,
        programdata / "secret.key",
        sealed,
        seal_state,
        crl_state,
        reports,
        renewal_state,
        renewal,
        audit_spool,
        scheduled,
    ]
    listing = tmp_path / "paths.txt"
    listing.write_text("\n".join(str(p) for p in paths) + "\n", encoding="utf-8")
    result = run_powershell(powershell, dump, "-ListPath", str(listing), "-OutputPath", str(out))
    assert result.returncode == 0, result.stdout + result.stderr
    acls = {Path(k): v for k, v in read_json(out).items()}
    delete, delete_child = 0x10000, 0x40
    collector = service_sid("ArciCollector")
    assert acls[data]["protected"] is True
    assert all(rule["sid"] != USERS_SID for rule in acls[data]["rules"])
    spool_collector = [r for r in acls[data / "spool"]["rules"] if r["sid"] == collector]
    assert spool_collector
    assert all(r["rights"] & (delete | delete_child) == 0 for r in spool_collector)
    # The API reads the spool (days not sealed yet) but can neither write nor delete there.
    write_data, append_data = 0x2, 0x4
    spool_api = [r for r in acls[data / "spool"]["rules"] if r["sid"] == service_sid("ArciApi")]
    assert spool_api, "ArciApi must read the raw spool"
    assert all(r["type"] == "Allow" for r in spool_api)
    assert all(
        r["rights"] & (delete | delete_child | write_data | append_data) == 0 for r in spool_api
    )
    # The worker lists the spool and the source folders (the licence's spool bound) but gets
    # nothing on a raw day file.
    worker = service_sid("ArciWorker")
    for folder in (data / "spool", spool_day.parent):
        assert any(r["sid"] == worker for r in acls[folder]["rules"]), folder
    assert all(r["sid"] != worker for r in acls[spool_day]["rules"])
    assert all(r["sid"] != collector for r in acls[programdata / "secret.key"]["rules"])
    denies = [r for r in acls[sealed]["rules"] if r["type"] == "Deny" and r["sid"] == "S-1-1-0"]
    assert denies, "sealed files keep their deny entry"
    assert not denies[0]["inherited"]
    # The network-facing collector reaches neither the sealing state nor the audit spool.
    for path in (seal_state, audit_spool):
        assert acls[path]["protected"] is True, path
        assert all(r["sid"] != collector for r in acls[path]["rules"]), path
    assert any(r["sid"] == WELL_KNOWN["local_service"] for r in acls[seal_state]["rules"])
    # Revocation lists (CrlFetch): protected; the tasks write, the API and the worker only read.
    tasks = WELL_KNOWN["local_service"]
    assert acls[crl_state]["protected"] is True
    writes = write_data | append_data | delete | delete_child
    modify_bits = write_data | append_data | delete
    # ReadData, ReadExtendedAttributes, ExecuteFile, ReadAttributes, ReadPermissions, Synchronize.
    read_and_execute = 0x1200A9
    crl_rules = [r for r in acls[crl_state]["rules"] if r["type"] == "Allow"]
    crl_tasks = [r for r in crl_rules if r["sid"] == tasks]
    assert any(r["rights"] & modify_bits == modify_bits for r in crl_tasks)
    for reader in (service_sid("ArciApi"), worker):
        reader_rules = [r for r in crl_rules if r["sid"] == reader]
        assert reader_rules, reader
        assert all(r["rights"] & writes == 0 for r in reader_rules), reader
    assert all(r["sid"] not in (collector, service_sid("ArciIngest")) for r in crl_rules)
    # The owner of state\crl and of state\renewal (Administrators after the ACL step, see
    # test_acl_applied_takes_over_the_protected_state_folders) reads their permissions and
    # nothing more: OWNER RIGHTS takes the owner's implicit right to change them (W5-E-9). The
    # earlier entry of state\crl is gone.
    synchronize, read_control = 0x100000, 0x20000
    for path in (crl_state, data / "state" / "renewal"):
        assert all(r["sid"] != "S-1-1-0" for r in acls[path]["rules"]), path
        owner_rules = [r for r in acls[path]["rules"] if r["sid"] == OWNER_RIGHTS_SID]
        assert any(not r["inherited"] for r in owner_rules), path
        for rule in owner_rules:
            assert (rule["type"], rule["rights"] & ~synchronize) == ("Allow", read_control), path
    # Stored reports: the Renew task reads them, never writes or deletes one.
    report_tasks = [r for r in acls[reports]["rules"] if r["sid"] == tasks]
    assert report_tasks, "LOCAL SERVICE must read exports\\reports"
    assert all(r["type"] == "Allow" and r["rights"] & writes == 0 for r in report_tasks)
    assert any(r["rights"] & read_and_execute == read_and_execute for r in report_tasks)
    # state\renewal\renewal.json after two atomic writes: the tasks' Modify, inherited from
    # the protected folder; the API and the worker read it; the collector and ingest reach
    # neither the folder nor the file (W5-E-4).
    assert acls[renewal_state]["protected"] is True
    renewal_tasks = [r for r in acls[renewal]["rules"] if r["sid"] == tasks]
    assert renewal_tasks, "the Renew task must write state\\renewal\\renewal.json"
    assert all(r["inherited"] for r in renewal_tasks)
    assert any(
        r["type"] == "Allow" and r["rights"] & modify_bits == modify_bits for r in renewal_tasks
    )
    for path in (renewal_state, renewal):
        rules = [r for r in acls[path]["rules"] if r["type"] == "Allow"]
        assert all(r["sid"] not in (collector, service_sid("ArciIngest")) for r in rules), path
        for reader in (service_sid("ArciApi"), worker):
            reader_rules = [r for r in rules if r["sid"] == reader]
            assert reader_rules, (path, reader)
            assert all(r["rights"] & writes == 0 for r in reader_rules), (path, reader)
    # Scheduled database dumps (ADR-0009): the Backup task writes them, no service reads them.
    assert acls[scheduled]["protected"] is True
    assert any(r["sid"] == WELL_KNOWN["local_service"] for r in acls[scheduled]["rules"])
    services = {service_sid(n) for n in ("ArciCollector", "ArciIngest", "ArciApi", "ArciWorker")}
    assert not any(r["sid"] in services for r in acls[scheduled]["rules"])


_OWNER_DUMP_SCRIPT = r"""
param([string]$ListPath, [string]$OutputPath)
# A Get-Acl that cannot run must fail the test, not write an empty owner or empty rules.
$ErrorActionPreference = 'Stop'
Remove-TypeData -TypeName System.Array -ErrorAction SilentlyContinue
$sidType = [System.Security.Principal.SecurityIdentifier]
$out = [ordered]@{}
foreach ($path in [System.IO.File]::ReadAllLines($ListPath)) {
    $acl = Get-Acl -LiteralPath $path
    $out[$path] = [ordered]@{
        owner = $acl.GetOwner($sidType).Value
        protected = $acl.AreAccessRulesProtected
        rules = @($acl.GetAccessRules($true, $true, $sidType) | ForEach-Object {
                [ordered]@{
                    sid = $_.IdentityReference.Value; rights = [int]$_.FileSystemRights
                    type = [string]$_.AccessControlType; inherited = $_.IsInherited
                }
            })
    }
}
[System.IO.File]::WriteAllText($OutputPath, ($out | ConvertTo-Json -Depth 6))
"""


def _owners_and_rules(powershell: str, tmp_path: Path, paths: list[Path]) -> dict[Path, Any]:
    dump = write_script(tmp_path / "owners.ps1", _OWNER_DUMP_SCRIPT)
    listing, out = tmp_path / "owner-paths.txt", tmp_path / "owners.json"
    listing.write_text("\n".join(str(p) for p in paths) + "\n", encoding="utf-8")
    result = run_powershell(powershell, dump, "-ListPath", str(listing), "-OutputPath", str(out))
    assert result.returncode == 0, result.stdout + result.stderr
    return {Path(k): v for k, v in read_json(out).items()}


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS rights are Windows-only")
def test_acl_applied_takes_over_the_protected_state_folders(tmp_path: Path) -> None:
    """state\\crl and state\\renewal as a service could have left them before the upgrade
    (W5-E-9, answer to Q4 on #158): its own folders and files, renewal.lock among them (held,
    it would stop every Renew run), each with a Modify entry of its own. After the ACL step
    Administrators own the two folders and everything below them, the items below have
    inherited entries only, and the collector and ingest have nothing there. A folder outside
    the two keeps its owner. icacls sets the foreign owners with the administrator's restore
    privilege (administrator CI runner). NETWORK SERVICE and Guests stand in for the collector
    and ingest: their own SIDs (NT SERVICE\\ArciCollector, ...) exist only where the services
    are installed, and icacls cannot map them elsewhere (error 1332)."""
    powershell = _windows_admin_powershell()
    data, programdata, program = tmp_path / "data", tmp_path / "programdata", tmp_path / "program"
    programdata.mkdir()
    program.mkdir()
    collector, ingest = STAND_IN_SERVICES
    renewal_state, crl_state, logs = (
        data / "state" / "renewal",
        data / "state" / "crl",
        data / "logs",
    )
    lock = renewal_state / "renewal.lock"
    index = crl_state / "index.json"
    # A folder of its own below state\crl: the step resets it, then what is in it.
    planted = crl_state / "planted"
    planted_list = planted / "list.crl"
    for folder in (renewal_state, planted, logs):
        folder.mkdir(parents=True)
    lock.write_bytes(b"")
    index.write_bytes(b"{}\n")
    planted_list.write_bytes(b"not a list\n")
    owned = {
        renewal_state: collector, lock: collector, crl_state: ingest, index: ingest,
        planted: ingest, planted_list: ingest, logs: collector,
    }  # fmt: skip
    for path, sid in owned.items():
        grant = f"*{sid}:(OI)(CI)M" if path.is_dir() else f"*{sid}:M"
        subprocess.run(["icacls", str(path), "/grant", grant], check=True)
        subprocess.run(["icacls", str(path), "/setowner", f"*{sid}"], check=True)
    before = _owners_and_rules(powershell, tmp_path, list(owned))
    for path, sid in owned.items():
        assert before[path]["owner"] == sid, path
        assert any(r["sid"] == sid and not r["inherited"] for r in before[path]["rules"]), path
    result = run_powershell(
        powershell,
        WINDOWS / "scripts" / "Set-ArciVaultAcl.ps1",
        "-DataRoot",
        str(data),
        "-ProgramDataDir",
        str(programdata),
        "-InstallDir",
        str(program),
        "-SkipAudit",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    after = _owners_and_rules(powershell, tmp_path, list(owned))
    admins, tasks = WELL_KNOWN["admins"], WELL_KNOWN["local_service"]
    taken_over = [path for path in owned if path != logs]
    for path in taken_over:
        assert after[path]["owner"] == admins, path
        rules = after[path]["rules"]
        assert all(r["sid"] not in (collector, ingest) for r in rules), path
    for folder in (renewal_state, crl_state):
        assert after[folder]["protected"] is True, folder
    for item in (lock, index, planted, planted_list):
        assert after[item]["protected"] is False, item
        assert after[item]["rules"], item
        assert all(r["inherited"] for r in after[item]["rules"]), item
    # The Renew task still takes its lock: the folder's Modify, inherited.
    write_data, append_data, delete = 0x2, 0x4, 0x10000
    modify_bits = write_data | append_data | delete
    lock_tasks = [r for r in after[lock]["rules"] if r["sid"] == tasks]
    assert any(
        r["type"] == "Allow" and r["rights"] & modify_bits == modify_bits for r in lock_tasks
    )
    # Everywhere else the owner stays (Set-ArciAccessControl): logs keeps the collector.
    assert after[logs]["owner"] == collector


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS rights are Windows-only")
@pytest.mark.parametrize("kind", ["junction", "hard link"])
def test_acl_step_stops_at_a_link_in_a_protected_state_folder(kind: str, tmp_path: Path) -> None:
    """A link below state\\renewal (a directory junction, or a hard link: the same file under
    another name elsewhere) stops the ACL step with an error before the folder's own entries are
    written: Windows then writes the inherited entries of everything below too, and a hard link
    shares its entries with the file it names (W5-E-9). The folder is protected beforehand, so
    that the entry of state, written first, does not reach the link either. The file elsewhere
    keeps its owner and every entry, the inherited ones too."""
    powershell = _windows_admin_powershell()
    data, programdata, program = tmp_path / "data", tmp_path / "programdata", tmp_path / "program"
    programdata.mkdir()
    program.mkdir()
    renewal_state = data / "state" / "renewal"
    renewal_state.mkdir(parents=True)
    admins = WELL_KNOWN["admins"]
    subprocess.run(["icacls", str(renewal_state), "/grant", f"*{admins}:(OI)(CI)F"], check=True)
    subprocess.run(["icacls", str(renewal_state), "/inheritance:r"], check=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    kept = elsewhere / "kept.txt"
    kept.write_bytes(b"kept\n")
    subprocess.run(["icacls", str(kept), "/grant", "*S-1-1-0:R"], check=True)
    link, target, flag = (
        (renewal_state / "renewal", elsewhere, "/J")
        if kind == "junction"
        else (renewal_state / "renewal.lock", kept, "/H")
    )
    subprocess.run(["cmd", "/c", "mklink", flag, str(link), str(target)], check=True)
    before = _owners_and_rules(powershell, tmp_path, [kept])
    assert any(r["inherited"] for r in before[kept]["rules"]), "kept.txt inherits from elsewhere"
    result = run_powershell(
        powershell,
        WINDOWS / "scripts" / "Set-ArciVaultAcl.ps1",
        "-DataRoot",
        str(data),
        "-ProgramDataDir",
        str(programdata),
        "-InstallDir",
        str(program),
        "-SkipAudit",
    )
    assert result.returncode != 0, result.stdout + result.stderr
    message = "[a link (reparse point or hard link) in a protected state folder"
    assert _unwrapped(message) in _unwrapped(result.stdout + result.stderr)
    after = _owners_and_rules(powershell, tmp_path, [kept])
    assert after[kept] == before[kept]
    assert any(r["sid"] == "S-1-1-0" and not r["inherited"] for r in after[kept]["rules"])


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS rights are Windows-only")
def test_acl_step_finds_a_link_before_it_writes_any_entry(tmp_path: Path) -> None:
    """A hard link in a state\\renewal that a service could have created before the upgrade,
    not protected yet (#170 N1, W5-E-11): written first, the entries of state would reach the
    folder, and through the link the file it names elsewhere. The ACL step checks both
    protected state folders before it writes any entry and stops at the link: the file
    elsewhere keeps its owner and every entry, the inherited ones too, the data root, state and
    state\\renewal keep theirs, and no folder of the plan is created."""
    powershell = _windows_admin_powershell()
    data, programdata, program = tmp_path / "data", tmp_path / "programdata", tmp_path / "program"
    programdata.mkdir()
    program.mkdir()
    state = data / "state"
    renewal_state = state / "renewal"
    renewal_state.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    kept = elsewhere / "kept.txt"
    kept.write_bytes(b"kept\n")
    subprocess.run(["icacls", str(kept), "/grant", "*S-1-1-0:R"], check=True)
    link = renewal_state / "renewal.lock"
    subprocess.run(["cmd", "/c", "mklink", "/H", str(link), str(kept)], check=True)
    watched = [kept, data, state, renewal_state]
    before = _owners_and_rules(powershell, tmp_path, watched)
    # What the setup guarantees: state\renewal inherits (state's entries would reach it), and
    # kept.txt has entries inherited from elsewhere that a write through the link would replace.
    assert before[renewal_state]["protected"] is False, before
    assert any(r["inherited"] for r in before[kept]["rules"]), before
    result = run_powershell(
        powershell,
        WINDOWS / "scripts" / "Set-ArciVaultAcl.ps1",
        "-DataRoot",
        str(data),
        "-ProgramDataDir",
        str(programdata),
        "-InstallDir",
        str(program),
        "-SkipAudit",
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    message = _unwrapped("[a link (reparse point or hard link) in a protected state folder")
    unwrapped = _unwrapped(output)
    assert message in unwrapped, output
    assert "renewal.lock" in unwrapped[unwrapped.index(message) :], output
    after = _owners_and_rules(powershell, tmp_path, watched)
    for path in watched:
        assert after[path] == before[path], (path, before[path], after[path], output)
    # The write loop never started: it creates the plan's missing folders as it reaches them.
    for folder in (programdata / "kamusm-roots", data / "spool"):
        assert not folder.exists(), (folder, output)


def _extended(path: Path, *names: str) -> Path:
    """The path with the names below it, with the \\\\?\\ prefix on Windows: Win32 then keeps a
    trailing dot or space and a device name as they are, which a service can do too. Elsewhere
    the path itself."""
    below = path.joinpath(*names)
    return Path("\\\\?\\" + str(below)) if os.name == "nt" else below


def _names(folder: Path) -> list[str]:
    return sorted(item.name for item in folder.iterdir())


def _remove_extended(made: list[Path]) -> None:
    """Remove what _extended made, the deepest first; what is not there (a failed setup) is
    left alone."""
    for item in reversed(made):
        with contextlib.suppress(FileNotFoundError):
            if item.is_dir():
                item.rmdir()
            else:
                item.unlink()


#: The start of the link check's error for a name Windows cannot open by its path.
_UNOPENABLE_NAME = "[a name in a protected state folder that Windows cannot open by its path"


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS rights are Windows-only")
@pytest.mark.parametrize("kind", ["trailing dot", "trailing space", "device name"])
def test_acl_step_stops_at_a_name_windows_cannot_open_by_its_path(
    kind: str, tmp_path: Path
) -> None:
    """A hard link in a pre-created state\\renewal that is not protected yet, under a name made
    through the \\\\?\\ prefix that Windows cannot open by its path (#170, review of round 2,
    answer 5): "renewal.lock." (a trailing dot), "inner.lock" in a folder "old " (a trailing
    space), or "NUL" (a device name, which its path opens instead). Opened by its path, the
    name reaches another item or none, so neither its link type nor its entries can be read,
    and reading it as gone would let the entries of state reach the file it names elsewhere
    (W5-E-11). The ACL step stops at the name before it writes any entry: the
    file elsewhere, the data root, state and state\\renewal keep their owners and every entry,
    and no folder of the plan is created."""
    powershell = _windows_admin_powershell()
    data, programdata, program = tmp_path / "data", tmp_path / "programdata", tmp_path / "program"
    programdata.mkdir()
    program.mkdir()
    state = data / "state"
    renewal_state = state / "renewal"
    renewal_state.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    kept = elsewhere / "kept.txt"
    kept.write_bytes(b"kept\n")
    subprocess.run(["icacls", str(kept), "/grant", "*S-1-1-0:R"], check=True)
    if kind == "trailing dot":
        named, made = "renewal.lock.", [_extended(renewal_state, "renewal.lock.")]
    elif kind == "device name":
        named, made = "NUL", [_extended(renewal_state, "NUL")]
    else:
        named = "old "
        made = [_extended(renewal_state, named), _extended(renewal_state, named, "inner.lock")]
        made[0].mkdir()
    try:
        made[-1].hardlink_to(kept)
        # What the setup guarantees: the name is listed as made, kept.txt has a second name,
        # state\renewal inherits (state's entries would reach it), and kept.txt has entries
        # inherited from elsewhere that a write through the link would replace.
        assert _names(renewal_state) == [named], _names(renewal_state)
        assert kept.stat().st_nlink == 2, kept.stat()
        watched = [kept, data, state, renewal_state]
        before = _owners_and_rules(powershell, tmp_path, watched)
        assert before[renewal_state]["protected"] is False, before
        assert any(r["inherited"] for r in before[kept]["rules"]), before
        result = run_powershell(
            powershell,
            WINDOWS / "scripts" / "Set-ArciVaultAcl.ps1",
            "-DataRoot",
            str(data),
            "-ProgramDataDir",
            str(programdata),
            "-InstallDir",
            str(program),
            "-SkipAudit",
        )
        output = result.stdout + result.stderr
        assert result.returncode != 0, output
        message, unwrapped = _unwrapped(_UNOPENABLE_NAME), _unwrapped(output)
        assert message in unwrapped, output
        named_path = _unwrapped("renewal" + os.sep + named)
        assert named_path in unwrapped[unwrapped.index(message) :], output
        after = _owners_and_rules(powershell, tmp_path, watched)
        for path in watched:
            assert after[path] == before[path], (path, before[path], after[path], output)
        for folder in (programdata / "kamusm-roots", data / "spool"):
            assert not folder.exists(), (folder, output)
        assert _names(renewal_state) == [named], (_names(renewal_state), output)
    finally:
        _remove_extended(made)


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS rights are Windows-only")
def test_acl_step_takes_over_a_lock_a_service_left_as_its_own(tmp_path: Path) -> None:
    """A renewal.lock a service left as its own: itself as the owner, a Modify entry of its own,
    inheritance off. Held, it would stop every Renew run (answer to Q4 on #158). The elevated
    step takes it over all the same: afterwards Administrators own it, it has inherited entries
    only, the service has nothing, and LOCAL SERVICE keeps its inherited Modify (W5-E-9).
    NETWORK SERVICE stands in for the collector, as in the test above."""
    powershell = _windows_admin_powershell()
    data, programdata, program = tmp_path / "data", tmp_path / "programdata", tmp_path / "program"
    programdata.mkdir()
    program.mkdir()
    renewal_state = data / "state" / "renewal"
    renewal_state.mkdir(parents=True)
    lock = renewal_state / "renewal.lock"
    lock.write_bytes(b"")
    collector, admins = STAND_IN_SERVICES[0], WELL_KNOWN["admins"]
    subprocess.run(["icacls", str(lock), "/grant", f"*{collector}:M"], check=True)
    subprocess.run(["icacls", str(lock), "/setowner", f"*{collector}"], check=True)
    subprocess.run(["icacls", str(lock), "/inheritance:r"], check=True)
    before = _owners_and_rules(powershell, tmp_path, [lock])[lock]
    assert before["owner"] == collector, before
    assert not any(r["inherited"] for r in before["rules"]), before
    assert any(r["sid"] == collector for r in before["rules"]), before
    result = run_powershell(
        powershell,
        WINDOWS / "scripts" / "Set-ArciVaultAcl.ps1",
        "-DataRoot",
        str(data),
        "-ProgramDataDir",
        str(programdata),
        "-InstallDir",
        str(program),
        "-SkipAudit",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    after = _owners_and_rules(powershell, tmp_path, [lock])[lock]
    assert after["owner"] == admins, (before, after)
    assert after["protected"] is False, (before, after)
    assert after["rules"], (before, after)
    assert all(r["inherited"] for r in after["rules"]), (before, after)
    assert all(r["sid"] != collector for r in after["rules"]), (before, after)
    write_data, append_data, delete = 0x2, 0x4, 0x10000
    modify_bits = write_data | append_data | delete
    tasks = [r for r in after["rules"] if r["sid"] == WELL_KNOWN["local_service"]]
    modify = [r for r in tasks if r["type"] == "Allow" and r["rights"] & modify_bits == modify_bits]
    assert modify, (before, after)


_VANISHED_ITEM_SCRIPT = r"""
param(
    [string]$ModulePath, [string]$DataRoot, [string]$Base, [string]$Stage, [string]$ListPath,
    [string]$OutputPath
)
$ErrorActionPreference = 'Stop'
$module = Import-Module $ModulePath -Force -PassThru
$plan = Get-ArciAclPlan -DataRoot $DataRoot -ProgramDataDir (Join-Path $Base 'programdata') `
    -InstallDir (Join-Path $Base 'program')
$entry = @($plan | Where-Object { $_.ResetOwner -and (Split-Path -Leaf $_.Path) -eq 'renewal' })
if ($entry.Count -ne 1) { throw ('state\renewal entries in the plan: {0}' -f $entry.Count) }
# The listed items (by name) are reached in the loop over the items below state\renewal, which
# lists them after the folder's own reset. "link check" removes each as Confirm-ArciNoLink is
# called on it there, "reset" as its entries are read for the reset, and "denied" fails that read
# with access denied instead, removing nothing. The module's own functions are wrapped in its
# scope; the module itself is the one Set-ArciVaultAcl.ps1 imports.
& $module {
    param([string]$Stage, [string[]]$Listed)
    $script:TestListed = @($Listed)
    $script:TestStage = $Stage
    $script:TestRemoved = New-Object System.Collections.Generic.List[string]
    $script:TestConfirm = ${function:Confirm-ArciNoLink}
    $script:TestAccess = ${function:Get-ArciAccessControl}
    function script:Test-Listed([System.IO.FileSystemInfo]$Item) {
        ($script:TestListed -contains $Item.Name) -and -not $script:TestRemoved.Contains($Item.Name)
    }
    function script:Remove-Listed([System.IO.FileSystemInfo]$Item) {
        Remove-Item -LiteralPath $Item.FullName -Recurse -Force -ErrorAction Stop
        $script:TestRemoved.Add($Item.Name)
    }
    if ($Stage -eq 'link check') {
        function script:Confirm-ArciNoLink {
            param([System.IO.FileSystemInfo]$Item, [string]$Folder, [switch]$Below)
            if (Test-Listed $Item) { Remove-Listed $Item }
            & $script:TestConfirm -Item $Item -Folder $Folder -Below:$Below
        }
    }
    else {
        function script:Get-ArciAccessControl {
            param([System.IO.FileSystemInfo]$Item, [string]$Sections = 'Access')
            if (Test-Listed $Item) {
                if ($script:TestStage -eq 'denied') {
                    $message = 'stand-in denial'
                    throw (New-Object System.UnauthorizedAccessException -ArgumentList $message)
                }
                Remove-Listed $Item
            }
            & $script:TestAccess -Item $Item -Sections $Sections
        }
    }
} $Stage ([System.IO.File]::ReadAllLines($ListPath))
$failure = $null
try { Set-ArciAclEntry -Entry $entry[0] -ResetOwner }
catch { $failure = [string]$_.Exception.Message }
$removed = @(& $module { $script:TestRemoved.ToArray() })
$report = [ordered]@{ failure = $failure; removed = $removed }
[System.IO.File]::WriteAllText($OutputPath, (ConvertTo-Json -InputObject $report -Depth 4))
"""


def _reset_with_vanishing_items(
    powershell: str, tmp_path: Path, data: Path, stage: str, names: list[str]
) -> dict[str, Any]:
    """Set-ArciAclEntry -ResetOwner on the plan's state\\renewal entry, with the named items
    below it removed (or, for "denied", refused) as the reset loop reaches them."""
    script = write_script(tmp_path / "vanish.ps1", _VANISHED_ITEM_SCRIPT)
    listing, out = tmp_path / "vanish-names.txt", tmp_path / "vanish.json"
    listing.write_text("\n".join(names) + "\n", encoding="utf-8")
    result = run_powershell(
        powershell, script, "-ModulePath", str(MODULE), "-DataRoot", str(data),
        "-Base", str(tmp_path), "-Stage", stage, "-ListPath", str(listing),
        "-OutputPath", str(out),
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    report: dict[str, Any] = read_json(out)
    return report


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS rights are Windows-only")
@pytest.mark.parametrize("stage", ["link check", "reset"])
def test_acl_step_skips_an_item_removed_after_its_listing(stage: str, tmp_path: Path) -> None:
    """#170 N2: an item below state\\renewal that is gone between the listing and its reset
    (renewal.json replaced in one step, a temporary name removed) is skipped, and so is what was
    below a removed folder; the step succeeds and resets what is still there. The test removes a
    file and a folder with a file in it as the reset loop reaches them, either just before the
    link check of the item or just before its entries are read (Test-ArciItemGone classifies
    the not-found error either raises). renewal.json, owned by a stand-in service with an entry
    of its own (NETWORK SERVICE, as above), is taken over as usual."""
    powershell = _windows_admin_powershell()
    data = tmp_path / "data"
    renewal_state = data / "state" / "renewal"
    gone_file, gone_folder = renewal_state / ".renewal.json.k3v9.tmp", renewal_state / "gone"
    gone_folder.mkdir(parents=True)
    (gone_folder / "inner.json").write_bytes(b"{}\n")
    gone_file.write_bytes(b"{}\n")
    kept = renewal_state / "renewal.json"
    kept.write_bytes(b"{}\n")
    collector = STAND_IN_SERVICES[0]
    subprocess.run(["icacls", str(kept), "/grant", f"*{collector}:M"], check=True)
    subprocess.run(["icacls", str(kept), "/setowner", f"*{collector}"], check=True)
    before = _owners_and_rules(powershell, tmp_path, [kept])[kept]
    assert before["owner"] == collector, before
    assert any(r["sid"] == collector and not r["inherited"] for r in before["rules"]), before
    names = [gone_file.name, gone_folder.name]
    report = _reset_with_vanishing_items(powershell, tmp_path, data, stage, names)
    assert report["failure"] is None, report
    # Each removal happened in the loop, after the listing: the hook saw both items.
    assert sorted(report["removed"]) == sorted(names), report
    assert not gone_file.exists(), report
    assert not gone_folder.exists(), report
    after = _owners_and_rules(powershell, tmp_path, [kept])[kept]
    assert after["owner"] == WELL_KNOWN["admins"], (before, after, report)
    assert after["rules"], (before, after, report)
    assert all(r["inherited"] for r in after["rules"]), (before, after, report)
    assert all(r["sid"] != collector for r in after["rules"]), (before, after, report)


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS rights are Windows-only")
def test_acl_step_still_stops_at_an_item_it_cannot_reset(tmp_path: Path) -> None:
    """#170 N2: only an item that is gone is skipped. Any other failure of an item's reset (here
    access denied when its entries are read, the item still there) stops the step with the
    take-over error that names the item and the takeown remedy."""
    powershell = _windows_admin_powershell()
    data = tmp_path / "data"
    renewal_state = data / "state" / "renewal"
    renewal_state.mkdir(parents=True)
    lock = renewal_state / "renewal.lock"
    lock.write_bytes(b"")
    report = _reset_with_vanishing_items(powershell, tmp_path, data, "denied", [lock.name])
    failure = report["failure"]
    assert failure, report
    assert "[could not take ownership, take it over by hand with takeown /A /R /F" in failure
    assert f"{lock.name}: stand-in denial" in failure, report
    assert report["removed"] == [], report
    assert lock.exists(), report


def _windows_admin_powershell() -> str:
    # os.name rather than sys.platform: mypy would treat the rest as unreachable off Windows.
    powershell = shutil.which("powershell")
    if os.name != "nt" or powershell is None:
        pytest.skip("Windows PowerShell on Windows only")
    is_admin = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-Command",
            "([Security.Principal.WindowsPrincipal]"
            "[Security.Principal.WindowsIdentity]::GetCurrent())"
            ".IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=powershell_environment(powershell),
    ).stdout.strip()
    if is_admin != "True":
        pytest.skip("not running as administrator")
    return powershell


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS auditing is Windows-only")
def test_vault_auditing_applied(tmp_path: Path) -> None:
    """The SACL on the vault and the "File System" audit subcategory (ADR-0003)."""
    powershell = _windows_admin_powershell()
    data, programdata, program = tmp_path / "data", tmp_path / "programdata", tmp_path / "program"
    for folder in (data / "vault", programdata, program):
        folder.mkdir(parents=True)
    result = run_powershell(
        powershell,
        WINDOWS / "scripts" / "Set-ArciVaultAcl.ps1",
        "-DataRoot",
        str(data),
        "-ProgramDataDir",
        str(programdata),
        "-InstallDir",
        str(program),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # The script's only output naming auditpol is its warning that auditpol failed. Checked by
    # that word near the start of the line: Windows PowerShell wraps the 126-character warning at
    # the console width (119 columns on the CI runner), and the console code page may garble its
    # Turkish text.
    output = result.stdout + result.stderr
    assert "auditpol" not in output, ("auditpol failed", output)
    dump = write_script(
        tmp_path / "audit.ps1",
        r"""
param([string]$Path, [string]$OutputPath)
# A Get-Acl that cannot run must fail the test, not report "no audit rules".
$ErrorActionPreference = 'Stop'
Remove-TypeData -TypeName System.Array -ErrorAction SilentlyContinue
$acl = Get-Acl -LiteralPath $Path -Audit
$sidType = [System.Security.Principal.SecurityIdentifier]
$rules = @($acl.GetAuditRules($true, $true, $sidType) | ForEach-Object {
        [ordered]@{
            sid = $_.IdentityReference.Value; rights = [int]$_.FileSystemRights
            flags = [string]$_.AuditFlags
        }
    })
$policy = (& auditpol.exe /get '/subcategory:{0CCE921D-69AE-11D9-BED3-505054503030}' /r) -join "`n"
$report = [ordered]@{ rules = $rules; policy = $policy }
[System.IO.File]::WriteAllText($OutputPath, ($report | ConvertTo-Json -Depth 4))
""",
    )
    out = tmp_path / "audit.json"
    result = run_powershell(powershell, dump, "-Path", str(data / "vault"), "-OutputPath", str(out))
    assert result.returncode == 0, result.stdout + result.stderr
    report = read_json(out)
    everyone = [rule for rule in report["rules"] if rule["sid"] == "S-1-1-0"]
    assert everyone, ("no audit entry (SACL) for Everyone on the vault", report["rules"])
    delete, write_data = 0x10000, 0x2
    assert all(rule["rights"] & delete and rule["rights"] & write_data for rule in everyone)
    assert "Success" in everyone[0]["flags"]
    assert "Failure" in everyone[0]["flags"]
    # auditpol /r prints CSV; the File System subcategory is now audited on success and failure.
    assert "Success and Failure" in report["policy"], report["policy"]


_MODULE_PATH_SCRIPT = r"""
param([string]$ModulePath, [string]$Target, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
$before = $env:PSModulePath
Import-Module $ModulePath -Force
Initialize-ArciModulePath
# The two commands that failed on the CI runner (module Microsoft.PowerShell.Security).
$secure = ConvertTo-SecureString 'not a secret' -AsPlainText -Force
$acl = Get-Acl -LiteralPath $Target
$report = [ordered]@{
    before = $before
    after = $env:PSModulePath
    secure_string = ($secure -is [System.Security.SecureString])
    acl = ($null -ne $acl.Owner)
    security_module = [string](Get-Module -Name Microsoft.PowerShell.Security).ModuleBase
}
[System.IO.File]::WriteAllText($OutputPath, ($report | ConvertTo-Json))
"""


def _skip_unless_required(reason: str) -> NoReturn:
    if os.environ.get("ARCILOGGER_REQUIRE_PWSH") == "1":
        pytest.fail(f"{reason} (ARCILOGGER_REQUIRE_PWSH=1)")
    pytest.skip(reason)


def _powershell_7_module_path() -> tuple[str, Path, str]:
    """Windows PowerShell, pwsh's ``Modules`` folder and a PSModulePath with pwsh's in front.

    That is what powershell.exe inherits when a program that pwsh started starts it (the CI
    steps, the setup .exe from a pwsh window; about_PSModulePath). Missing pieces fail the test
    with ARCILOGGER_REQUIRE_PWSH=1 (the Windows CI jobs) and skip it otherwise.
    """
    override = os.environ.get("ARCILOGGER_PWSH")
    windows_powershell = shutil.which("powershell")
    pwsh = override if override and Path(override).is_file() else shutil.which("pwsh")
    if windows_powershell is None or pwsh is None:
        _skip_unless_required("needs Windows PowerShell and PowerShell 7")
    pwsh_modules = Path(pwsh).resolve().parent / "Modules"
    if not (pwsh_modules / "Microsoft.PowerShell.Security").is_dir():
        _skip_unless_required(f"no Microsoft.PowerShell.Security in {pwsh_modules}")
    inherited = next((v for k, v in os.environ.items() if k.upper() == "PSMODULEPATH"), "")
    program_files = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
    polluted = os.pathsep.join(
        [str(program_files / "PowerShell" / "Modules"), str(pwsh_modules), inherited]
    )
    return windows_powershell, pwsh_modules, polluted


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1 on Windows only")
def test_installer_scripts_ignore_powershell_7_modules(tmp_path: Path) -> None:
    """Started from PowerShell 7, the installer still loads Windows PowerShell's own modules."""
    windows_powershell, pwsh_modules, polluted = _powershell_7_module_path()
    target = tmp_path / "target.txt"
    target.write_text("x", encoding="utf-8")
    out = tmp_path / "module-path.json"
    script = write_script(tmp_path / "module-path.ps1", _MODULE_PATH_SCRIPT)
    result = run_powershell(
        windows_powershell,
        script,
        "-ModulePath",
        str(MODULE),
        "-Target",
        str(target),
        "-OutputPath",
        str(out),
        env_extra={"PSModulePath": polluted},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = read_json(out)
    assert str(pwsh_modules).lower() in report["before"].lower(), "the test starts polluted"
    after = [entry.rstrip("\\").lower() for entry in report["after"].split(os.pathsep)]
    assert str(pwsh_modules).lower() not in after
    assert report["secure_string"] is True
    assert report["acl"] is True
    assert not report["security_module"].lower().startswith(str(pwsh_modules).lower())


_MODULE_IMPORT = re.compile(r"^\s*Import-Module\b.*ArciInstall\.psm1", re.IGNORECASE)


def test_scripts_drop_powershell_7_module_folders_right_after_the_import() -> None:
    """Every script that imports ArciInstall.psm1 calls Initialize-ArciModulePath next.

    The harness starts powershell.exe with a clean module path, so the other tests would not
    notice a missing call; a setup .exe started from a pwsh window would (ADR-0007, section 7).
    """
    importers: set[str] = set()
    for path in sorted(WINDOWS.rglob("*.ps1")):
        lines = path.read_text(encoding="utf-8-sig").splitlines()
        for number, line in enumerate(lines, start=1):
            if not _MODULE_IMPORT.match(line):
                continue
            importers.add(path.name)
            following = [
                text.strip()
                for text in lines[number:]
                if text.strip() and not text.strip().startswith("#")
            ]
            assert following[:1] == ["Initialize-ArciModulePath"], (
                "Initialize-ArciModulePath must follow the import",
                f"{path.relative_to(REPO)}:{number}",
            )
    assert importers >= {
        "Install-Arcilogger.ps1",
        "Build-ArciBundle.ps1",
        "Set-ArciVaultAcl.ps1",
        "Set-ArciFirewall.ps1",
    }, importers


# --- installer dry runs --------------------------------------------------------------------------


#: The release date of the fake bundles (bundle-manifest.json release_date, contract 9.2).
BUNDLE_RELEASE_DATE = "2026-10-20"


def make_fake_bundle(
    root: Path, version: str = "9.9.9", release_date: str | None = BUNDLE_RELEASE_DATE
) -> Path:
    """A minimal bundle: the real scripts and definitions, fake binaries, correct checksums.

    ``release_date`` None: a manifest without it (a bundle of a build before licensing)."""
    bundle = root / "bundle"
    (bundle / "installer").mkdir(parents=True)
    for name in ("Install-Arcilogger.ps1", "ArciInstall.psm1"):
        shutil.copyfile(INSTALLER / name, bundle / "installer" / name)
    for folder, pattern in (("scripts", "*.ps1"), ("tasks", "*.xml"), ("services", "*.xml")):
        (bundle / folder).mkdir()
        for file in (WINDOWS / folder).glob(pattern):
            shutil.copyfile(file, bundle / folder / file.name)
    (bundle / "caddy").mkdir()
    shutil.copyfile(CADDYFILE, bundle / "caddy" / "Caddyfile")
    (bundle / "config").mkdir()
    shutil.copyfile(
        WINDOWS / "arcilogger.example.toml", bundle / "config" / "arcilogger.example.toml"
    )
    (bundle / "web").mkdir()
    (bundle / "web" / "index.html").write_text("<!doctype html>", encoding="utf-8")
    (bundle / "licenses").mkdir()
    (bundle / "licenses" / "winsw-LICENSE.txt").write_text("MIT License\n", encoding="utf-8")
    wheels = bundle / "wheels"
    (wheels / "deps").mkdir(parents=True)
    (wheels / "arcilogger").mkdir()
    (wheels / "requirements.txt").write_text("tzdata==2026.5 \\\n    --hash=sha256:00\n")
    (wheels / "deps" / "tzdata-2026.5-py2.py3-none-any.whl").write_bytes(b"fake wheel")
    (wheels / "arcilogger" / f"arcilogger_core-{version}-py3-none-any.whl").write_bytes(b"fake")
    components = []
    for name, file_name in (
        ("python", "cpython-fake-install_only.tar.gz"),
        ("winsw", "WinSW.NET461.exe"),
        ("caddy", "caddy_fake_windows_amd64.zip"),
    ):
        content = f"fake {name} binary".encode()
        path = bundle / "thirdparty" / name / file_name
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
        components.append(
            {
                "name": name,
                "version": "0",
                "role": "bundled",
                "sha256": sha256_bytes(content),
                "path": f"thirdparty/{name}/{file_name}",
            }
        )
    (bundle / "components.json").write_text(
        json.dumps({"components": components}), encoding="utf-8"
    )
    manifest: dict[str, Any] = {
        "product": "ARCILOGGER",
        "version": version,
        "built_at": "2026-10-12T00:00:00Z",
        "git_commit": None,
        "components": components,
        "files": [],
    }
    if release_date is not None:
        manifest["release_date"] = release_date
    (bundle / "bundle-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    write_sums(bundle)
    return bundle


def write_version(folder: Path, version: str, fingerprint: str) -> Path:
    """What the installer writes last into a program folder it installed."""
    folder.mkdir(parents=True, exist_ok=True)
    record = {"product": "ARCILOGGER", "version": version, "fingerprint": fingerprint}
    (folder / "VERSION.json").write_text(json.dumps(record), encoding="utf-8")
    return folder


#: Where pip installs arcilogger_db's Alembic revisions in a program folder (issue #122).
MIGRATIONS = Path("venv", "Lib", "site-packages", "arcilogger_db", "migrations", "versions")
#: The revisions of this repository, which the bundle's wheel ships.
REPO_MIGRATIONS = REPO / "db" / "src" / "arcilogger_db" / "migrations" / "versions"
#: A schema with 0021_db_window (daily partitions) and the revisions the installer compares.
SCHEMA = ("0001_baseline", "0016_search", "0020_fg_traffic_transip_time", "0021_db_window")


def write_migrations(folder: Path, *revisions: str) -> Path:
    """A program folder's revision files, oldest first, each revising the one before (the two
    lines the installer reads, as Alembic's files write them)."""
    versions = folder / MIGRATIONS
    versions.mkdir(parents=True, exist_ok=True)
    parent = "None"
    for revision in revisions:
        text = (
            f'"""Revision ID: {revision}"""\n\nrevision: str = "{revision}"\n'
            f"down_revision: str | Sequence[str] | None = {parent}\n"
        )
        (versions / f"v{revision}.py").write_text(text, encoding="utf-8")
        parent = f'"{revision}"'
    return versions


def write_rollback_programs(
    tmp_path: Path, previous: tuple[str, ...] | None = SCHEMA
) -> tuple[Path, Path]:
    """The installed program (``SCHEMA``) and the one -Rollback returns to, with ``previous`` as
    its revisions (the same schema by default: no downgrade; None: no migrations folder)."""
    program = write_version(tmp_path / "program" / "ARCILOGGER", "9.9.10", "1" * 64)
    write_migrations(program, *SCHEMA)
    kept = write_version(Path(f"{program}.previous"), "9.9.9", "2" * 64)
    if previous is not None:
        write_migrations(kept, *previous)
    return program, kept


#: The server address the dry runs pass unless a test checks how it is remembered or detected
#: (it is not an address of the test machine: the collector-bind check fails for a new install).
SERVER_ADDRESS = "172.20.20.15"
#: An address no test machine has (TEST-NET-2, RFC 5737).
FOREIGN_ADDRESS = "198.51.100.7"


def _setup_arguments(
    extra: tuple[str, ...], site_name: str | None, admin_address: str | None
) -> list[str]:
    """-SiteName and -AdminAddress unless None or already among the arguments."""
    arguments = []
    if site_name is not None and "-SiteName" not in extra:
        arguments += ["-SiteName", site_name]
    if admin_address is not None and "-AdminAddress" not in extra:
        arguments += ["-AdminAddress", admin_address]
    return arguments


def dry_run(
    engine: str,
    tmp_path: Path,
    bundle: Path,
    *extra: str,
    switch: str = "-DryRun",
    install_dir: Path | None = None,
    env_extra: dict[str, str] | None = None,
    server_address: str | None = SERVER_ADDRESS,
    site_name: str | None = SITE_NAME,
    admin_address: str | None = ADMIN_ADDRESS,
    data_root: bool = True,
    incomplete: bool = False,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    """``data_root`` False: no -DataRoot (the installer takes it from its record or the
    configuration). ``incomplete`` True: the plan may stop at an error after failed preflight
    checks (plan.incomplete, exit 2, what the real run returns); otherwise that error fails the
    test, which its exit code alone no longer shows."""
    plan = tmp_path / f"plan-{len(list(tmp_path.glob('plan-*.json')))}.json"
    server = ["-ServerAddress", server_address] if server_address else []
    server += _setup_arguments(extra, site_name, admin_address)
    if data_root:
        server += ["-DataRoot", str(tmp_path / "data" / "ARCILOGGER")]
    result = run_powershell(
        engine,
        bundle / "installer" / "Install-Arcilogger.ps1",
        switch,
        "-PlanPath",
        str(plan),
        "-InstallDir",
        str(install_dir or tmp_path / "program" / "ARCILOGGER"),
        "-ProgramDataDir",
        str(tmp_path / "programdata" / "ARCILOGGER"),
        *server,
        *extra,
        env_extra=env_extra,
    )
    assert plan.is_file(), result.stdout + result.stderr
    document: dict[str, Any] = read_json(plan)
    if not incomplete:
        assert "plan.incomplete" not in _ids(document), result.stdout + result.stderr
    return result, document


def assert_dry_run_exit(result: subprocess.CompletedProcess[str], plan: dict[str, Any]) -> None:
    """A dry run returns what the real run would: 2 when that would stop in the preflight."""
    assert plan["dry_run"] is True
    assert plan["would_stop"] == bool(plan["failures"])
    expected = 2 if plan["would_stop"] else 0
    assert result.returncode == expected, result.stdout + result.stderr
    assert plan["exit_code"] == expected


def _ids(document: dict[str, Any]) -> list[str]:
    return [item["id"] for item in document["items"]]


def _before(ids: list[str], *ordered: str) -> None:
    positions = [ids.index(step) for step in ordered]
    assert positions == sorted(positions), list(zip(ordered, positions, strict=True))


def _changes(ids: list[str]) -> list[str]:
    """The planned steps that change the system (no checks, no start, no health check)."""
    passive = ("bundle.", "preflight.", "upgrade.", "program.keep", "program.resume", "config.keep")
    return [
        i for i in ids if not i.startswith(passive) and i not in ("services.start", "health.check")
    ]


def test_dry_run_fresh_install(engine: str, tmp_path: Path) -> None:
    bundle = make_fake_bundle(tmp_path)
    result, plan = dry_run(engine, tmp_path, bundle)
    assert_dry_run_exit(result, plan)
    assert plan["mode"] == "install"
    assert plan["bundle"]["version"] == "9.9.9"
    assert plan["bundle"]["release_date"] == BUNDLE_RELEASE_DATE
    assert plan["bundle"]["fingerprint"] == sha256_bytes((bundle / "SHA256SUMS").read_bytes())
    ids = _ids(plan)
    expected = [
        "bundle.verify", "preflight.windows", "preflight.postgresql", "preflight.admin-address",
        "preflight.license",
        "dirs.create", "program.create", "python.extract", "venv.create", "wheels.deps",
        "wheels.app", "web.copy", "caddy.install", "winsw.install", "support.copy",
        "version.write", "config.copy", "config.database-section", "config.validate",
        "secrets.init", "acl.apply", "database.provision", "services.install",
        "services.start-collector", "time.configure", "firewall.apply", "tasks.register",
        "database.upgrade", "services.start", "health.check",
    ]  # fmt: skip
    for step in expected:
        assert step in ids, step
    _before(ids, *expected)
    statuses = {item["id"]: item["status"] for item in plan["items"]}
    assert all(statuses[step] == "planned" for step in expected[expected.index("dirs.create") :])
    assert statuses["preflight.admin-address"] == "ok"
    assert not any(
        i.startswith(("program.remove", "database.backup", "services.stop")) for i in ids
    )
    # The schema migration is the last change: everything that can fail on its own comes first.
    assert _changes(ids)[-1] == "database.upgrade"
    items = {item["id"]: item for item in plan["items"]}
    data_root = str(tmp_path / "data" / "ARCILOGGER")
    # The new configuration gets the data root, as [collector] bind the server address, the
    # organisation name and (none given, nobody to ask) no local time source.
    assert items["config.copy"]["detail"] == {
        "data_dir": data_root.replace(chr(92), "/"),
        "collector_bind": SERVER_ADDRESS,
        "site_name": SITE_NAME,
        "ntp_server": "",
        "tsa_provider": "turktrust",
    }
    assert items["preflight.site-name"]["status"] == "ok"
    assert SITE_NAME in items["preflight.site-name"]["text"]
    assert items["preflight.ntp-server"]["status"] == "warn"
    # The new configuration has no log source (the example's are commented out): a warning that
    # says what to add, never a stop.
    sources = items["preflight.sources"]
    assert sources["status"] == "warn", sources
    assert sources["text"].startswith("Log kaynağı yok [no log source]: yeni arcilogger.toml")
    assert "[add the [[sources]] of your firewall and core router" in sources["text"]
    assert "DEVICE-SETUP.md" in sources["text"]
    assert "[the firewall opens 514 to no sender, no log is recorded]" in sources["text"]
    assert sources["text"] in plan["warnings"]
    assert sources["text"] not in plan["failures"]
    # 172.20.20.15 is not an address of the test machine: the collector could never start.
    bind = items["preflight.collector-bind"]
    assert bind["status"] == "fail", bind
    assert f"-ServerAddress {SERVER_ADDRESS}" in bind["text"]
    assert "-ServerAddress <adres>" in bind["text"], "the message says how to fix it"
    assert items["preflight.server-address"]["status"] == "ok"
    rendered = items["winsw.install"]["detail"]
    assert rendered["SITE_ADDRESSES"] == (
        "https://172.20.20.15, https://arcilogger.internal, https://localhost"
    )
    assert rendered["CONFIG"].endswith("arcilogger.toml")
    # No configuration yet: the defaults, which are also those of the example configuration.
    assert rendered["API_UPSTREAM"] == "127.0.0.1:8000"
    assert statuses["preflight.api-endpoint"] == "ok"
    assert "preflight.port-tcp8000" in ids, "the API port is probed like 514 and 443"
    acl_paths = {re.split(r"[\\/]", e["Path"])[-1] for e in items["acl.apply"]["detail"]}
    assert {"spool", "_audit", "vault", "seal", "secret.key", "caddy"} <= acl_paths
    firewall = items["firewall.apply"]["detail"]
    assert firewall["strict_outbound"] == "kept", "the recorded strict mode is not overridden"
    assert firewall["state_file"].endswith("firewall-state.json")
    assert not (tmp_path / "program").exists(), "a dry run changes nothing"
    assert not (tmp_path / "data").exists(), "a dry run changes nothing"


def test_dry_run_without_the_firewall_step_says_every_sender_is_unknown(
    engine: str, tmp_path: Path
) -> None:
    """-SkipFirewall: nothing keeps 514 closed, so without [[sources]] every sender is recorded
    as unknown-<ip> (parser chosen by content) and R15 watches nothing."""
    bundle = make_fake_bundle(tmp_path)
    _, plan = dry_run(engine, tmp_path, bundle, "-SkipFirewall", admin_address=None)
    check = {item["id"]: item for item in plan["items"]}["preflight.sources"]
    assert check["status"] == "warn", check
    assert "(unknown-<ip>)" in check["text"]
    assert "[every sender counts as unknown, no source is watched for silence]" in check["text"]
    assert "514" not in check["text"]


def test_dry_run_passes_strict_outbound_only_when_given(engine: str, tmp_path: Path) -> None:
    bundle = make_fake_bundle(tmp_path)
    _, plan = dry_run(engine, tmp_path, bundle, "-StrictOutbound")
    items = {item["id"]: item for item in plan["items"]}
    assert items["firewall.apply"]["detail"]["strict_outbound"] is True


def test_dry_run_uses_the_remembered_admin_addresses(engine: str, tmp_path: Path) -> None:
    """Without -AdminAddress an upgrade keeps what the firewall state file remembers."""
    bundle = make_fake_bundle(tmp_path)
    install = tmp_path / "programdata" / "ARCILOGGER" / "install"
    install.mkdir(parents=True)
    state = {"strict_outbound": True, "admin_address": ["172.20.10.0/28"]}
    (install / "firewall-state.json").write_text(json.dumps(state), encoding="utf-8")
    _, plan = dry_run(engine, tmp_path, bundle, admin_address=None)
    items = {item["id"]: item for item in plan["items"]}
    assert items["firewall.apply"]["detail"]["admin_address"] == ["172.20.10.0/28"]
    assert items["firewall.apply"]["detail"]["strict_outbound"] == "kept"
    assert "172.20.10.0/28" in items["preflight.admin-address"]["text"]
    _, plan = dry_run(engine, tmp_path, bundle, "-AdminAddress", "172.20.10.37")
    items = {item["id"]: item for item in plan["items"]}
    assert items["firewall.apply"]["detail"]["admin_address"] == ["172.20.10.37"]


def test_dry_run_needs_the_organisation_name_and_the_admin_pc(engine: str, tmp_path: Path) -> None:
    """D1, D3: neither has a default. Nobody at the console (the tests, CI): a clear stop that
    says which parameter to give, with placeholder examples."""
    bundle = make_fake_bundle(tmp_path)
    result, plan = dry_run(engine, tmp_path, bundle, site_name=None, admin_address=None)
    assert_dry_run_exit(result, plan)
    assert result.returncode == 2
    items = {item["id"]: item for item in plan["items"]}
    site = items["preflight.site-name"]
    assert site["status"] == "fail"
    assert site["text"].startswith("Kuruluş adı gerekli [organisation name required]")
    assert '-SiteName "<kuruluş adı>"' in site["text"]
    admin = items["preflight.admin-address"]
    assert admin["status"] == "fail"
    assert "[admin PC address required]" in admin["text"]
    assert "-AdminAddress 10.0.0.10" in admin["text"]
    assert "10.0.0.0/24" in admin["text"]
    assert {site["text"], admin["text"]} <= set(plan["failures"])
    assert "Kurulum bilgileri [setup values]" not in result.stdout, "nobody to ask"
    # Without the firewall step the admin PC is not needed.
    _, plan = dry_run(engine, tmp_path, bundle, "-SkipFirewall", admin_address=None)
    items = {item["id"]: item for item in plan["items"]}
    assert "preflight.admin-address" not in items
    assert not [f for f in plan["failures"] if "-AdminAddress" in f], plan["failures"]


@pytest.mark.parametrize(
    ("arguments", "status", "fragment"),
    [
        ((), "warn", "[no local time source is set]"),
        (("-NtpServer", "10.0.0.1"), "ok", "10.0.0.1 (-NtpServer)"),
        (("-NtpServer", "ntp.example.com"), "ok", "ntp.example.com"),
        (("-NtpServer", "172.20.10"), "fail", "[invalid IPv4 address]"),
        (("-SiteName", "x" * 201), "fail", "[characters, at most 200]"),
    ],
)
def test_dry_run_checks_the_time_source_and_the_name(
    engine: str, tmp_path: Path, arguments: tuple[str, ...], status: str, fragment: str
) -> None:
    """D2: without a local time source only the public fallback is used, with a warning."""
    bundle = make_fake_bundle(tmp_path)
    _, plan = dry_run(engine, tmp_path, bundle, *arguments)
    items = {item["id"]: item for item in plan["items"]}
    check = items["preflight.site-name" if "-SiteName" in arguments else "preflight.ntp-server"]
    assert check["status"] == status, check
    assert fragment in check["text"], check
    if status == "warn":
        assert "time.ume.tubitak.gov.tr" in check["text"], "names the server the clock follows"
        assert "-NtpServer" in check["text"], "and how to set a local one"
        assert check["text"] in plan["warnings"]
    if status == "fail":
        assert check["text"] in plan["failures"]
    if "-NtpServer" in arguments and status == "ok":
        assert items["config.copy"]["detail"]["ntp_server"] == arguments[1]


def _existing_config(tmp_path: Path, body: str) -> Path:
    programdata = tmp_path / "programdata" / "ARCILOGGER"
    programdata.mkdir(parents=True, exist_ok=True)
    data_root = (tmp_path / "data" / "ARCILOGGER").as_posix()
    config = programdata / "arcilogger.toml"
    config.write_text(f'data_dir = "{data_root}"\n{body}', encoding="utf-8")
    return config


def test_dry_run_upgrade_keeps_the_configured_name_and_time_source(
    engine: str, tmp_path: Path
) -> None:
    """D1, D2: an upgrade asks for nothing and changes nothing the configuration already says;
    a given parameter is written into it (only that key)."""
    bundle = make_fake_bundle(tmp_path, version="9.9.10")
    write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    _existing_config(tmp_path, 'site_name = "Kurum A.Ş."\n[clock]\nntp_server = "10.0.0.1"\n')
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade", site_name=None)
    assert_dry_run_exit(result, plan)
    items = {item["id"]: item for item in plan["items"]}
    assert items["preflight.site-name"]["status"] == "ok"
    assert "Kurum A.Ş. (arcilogger.toml)" in items["preflight.site-name"]["text"]
    assert items["preflight.ntp-server"]["status"] == "ok"
    assert "10.0.0.1 ([clock] ntp_server)" in items["preflight.ntp-server"]["text"]
    assert "config.update" not in items, "nothing to write"
    assert "config.keep" in items
    # Given on the upgrade: written into the existing file, the previous one kept.
    _, plan = dry_run(
        engine, tmp_path, bundle, "-Upgrade", "-SiteName", "Yeni Kurum", "-NtpServer", "10.0.0.2"
    )
    items = {item["id"]: item for item in plan["items"]}
    update = items["config.update"]
    assert update["status"] == "planned"
    assert update["detail"]["keys"] == ["site_name", "clock.ntp_server"]
    assert ".before-" in update["detail"]["backup"]
    ids = _ids(plan)
    _before(ids, "config.keep", "config.update", "config.validate", "database.upgrade")
    # The same values as configured: nothing to write.
    _, plan = dry_run(engine, tmp_path, bundle, "-Upgrade", "-SiteName", "Kurum A.Ş.")
    assert "config.update" not in _ids(plan)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="a symbolic link to the test interpreter acts as the venv python",
)
def test_dry_run_upgrade_keeps_a_configuration_without_sources(engine: str, tmp_path: Path) -> None:
    """No log source is a valid state: an upgrade (or a repair) warns and says what to add
    instead of stopping, and never touches the existing arcilogger.toml."""
    bundle = make_fake_bundle(tmp_path, version="9.9.10")
    program = write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    (program / "venv" / "Scripts").mkdir(parents=True)
    (program / "venv" / "Scripts" / "python.exe").symlink_to(sys.executable)
    config = _existing_config(
        tmp_path, 'site_name = "Kurum A.Ş."\n#[[sources]]\n[clock]\nntp_server = "10.0.0.1"\n'
    )
    before = config.read_bytes()
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade", site_name=None)
    assert_dry_run_exit(result, plan)
    items = {item["id"]: item for item in plan["items"]}
    check = items["preflight.sources"]
    assert check["status"] == "warn", check
    assert f"{config} içinde [[sources]] yok [no [[sources]] in it]" in check["text"]
    assert check["text"] not in plan["failures"]
    assert "config.keep" in items
    assert "config.copy" not in items, "an existing configuration is never replaced"
    assert "config.update" not in items, "nothing given, nothing written"
    assert config.read_bytes() == before


_FW_SOURCE = '[[sources]]\nname = "fw"\ntype = "fortigate"\naddress = "{}"\n'


@pytest.mark.parametrize(
    ("sources", "extra", "status", "expected"),
    [
        # Commented out, as the example writes them: a warning that says what to add.
        (
            '#[[sources]]\n#address = "172.31.255.1"\n',
            (),
            "warn",
            "içinde [[sources]] yok [no [[sources]] in it]",
        ),
        # Refused before any change, as Set-ArciFirewall.ps1 would refuse it halfway.
        (_FW_SOURCE.format("172.31.255"), (), "fail", "address geçersiz [invalid]: 172.31.255"),
        (_FW_SOURCE.format("172.31.255.1"), (), "ok", "514 yalnızca [only from] 1 gönderici"),
        (_FW_SOURCE.format("172.31.255.1"), ("-SkipFirewall",), "ok", "[log sources]: 1"),
    ],
    ids=["commented-out", "invalid-address", "one-source", "without-firewall-step"],
)
def test_dry_run_reinstall_reads_the_kept_sources_without_python(
    engine: str,
    tmp_path: Path,
    sources: str,
    extra: tuple[str, ...],
    status: str,
    expected: str,
) -> None:
    """A new installation over the arcilogger.toml a removal kept (the configuration folder stays,
    the program folder and its Python are gone): the sources preflight reads the file without
    Python, so a kept file without [[sources]] gets the warning and the next steps' instruction
    (``$script:SourceCount``), and an invalid address stops the run before any change."""
    bundle = make_fake_bundle(tmp_path)
    config = _existing_config(tmp_path, f'site_name = "Kurum A.Ş."\n{sources}')
    assert not (tmp_path / "program").exists(), "nothing installed: no venv"
    admin = None if "-SkipFirewall" in extra else ADMIN_ADDRESS
    result, plan = dry_run(engine, tmp_path, bundle, *extra, site_name=None, admin_address=admin)
    assert_dry_run_exit(result, plan)
    assert plan["mode"] == "install"
    items = {item["id"]: item for item in plan["items"]}
    check = items["preflight.sources"]
    assert check["status"] == status, check
    assert expected in check["text"]
    if status == "warn":
        assert check["text"].startswith(f"Log kaynağı yok [no log source]: {config} içinde")
        assert check["text"] in plan["warnings"]
    if status == "fail":
        assert check["text"] in plan["failures"]
        assert result.returncode == 2
    else:
        assert check["text"] not in plan["failures"]
    assert "config.keep" in items
    assert "config.copy" not in items, "a kept configuration is never replaced"


def test_dry_run_upgrade_stops_without_an_organisation_name(engine: str, tmp_path: Path) -> None:
    bundle = make_fake_bundle(tmp_path, version="9.9.10")
    write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    config = _existing_config(tmp_path, 'site_name = ""\n')
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade", site_name=None)
    assert result.returncode == 2
    check = {item["id"]: item for item in plan["items"]}["preflight.site-name"]
    assert check["status"] == "fail"
    assert str(config) in check["text"], "names the file"
    assert "-SiteName" in check["text"]
    # A configuration whose keys the installer cannot read safely is not guessed at.
    _existing_config(tmp_path, 'site_name = """Kurum"""\n')
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade")
    assert result.returncode == 2
    check = {item["id"]: item for item in plan["items"]}["preflight.setup-values"]
    assert check["status"] == "fail"
    assert "[not a one-line string: edit the file by hand]" in check["text"]


# Resolve-SetupValues for real (dot-sourced installer) with a person at the console: Read-Host
# answers come from the test, every prompt is recorded.
_SETUP_PROMPT_SCRIPT = r"""
param([string]$Installer, [string]$Base, [string]$DataRoot, [string]$Scenario,
    [string]$InputPath, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
$parameters = @{
    InstallDir = (Join-Path $Base 'program/ARCILOGGER')
    ProgramDataDir = (Join-Path $Base 'programdata/ARCILOGGER')
    DataRoot = $DataRoot; BundleRoot = (Join-Path $Base 'bundle'); ServerAddress = '172.20.20.15'
}
if ($Scenario -eq 'given') {
    $parameters['SiteName'] = 'Kurum'
    $parameters['NtpServer'] = ''
    $parameters['AdminAddress'] = @('10.0.0.10')
}
if ($Scenario -like 'setup-page*') {
    # Setup's page: the optional time server left empty is -NoNtpServer (0.4.0 P2)
    $parameters['SiteName'] = 'Kurum'
    $parameters['NoNtpServer'] = $true
    $parameters['AdminAddress'] = @('10.0.0.10')
    if ($Scenario -eq 'setup-page-both') { $parameters['NtpServer'] = '10.0.0.1' }
}
if ($Scenario -eq 'no-firewall') { $parameters['SkipFirewall'] = $true }
. $Installer @parameters
function Test-ArciInteractiveConsole { $Scenario -ne 'quiet' }
$global:ArciAnswers = New-Object 'System.Collections.Generic.Queue[string]'
# Assigned first: Windows PowerShell 5.1 passes a JSON array on as one object.
$answers = [System.IO.File]::ReadAllText($InputPath, [System.Text.Encoding]::UTF8) |
    ConvertFrom-Json
foreach ($answer in @($answers)) { $global:ArciAnswers.Enqueue([string]$answer) }
$global:ArciPrompts = New-Object 'System.Collections.Generic.List[string]'
function global:Read-Host {
    param([Parameter(Position = 0)][string]$Prompt, [switch]$AsSecureString)
    $global:ArciPrompts.Add($Prompt)
    if ($global:ArciAnswers.Count -eq 0) { throw 'no console input' }
    $global:ArciAnswers.Dequeue()
}
Resolve-SetupValues
$report = [ordered]@{
    site = $script:SiteNameValue; site_source = $script:SiteNameSource
    ntp = $script:NtpServerValue; ntp_source = $script:NtpServerSource
    admin = @(Get-EffectiveAdminAddress); prompts = $global:ArciPrompts.ToArray()
    error = $script:ConfigReadError
}
$utf8 = New-Object System.Text.UTF8Encoding -ArgumentList $false
[System.IO.File]::WriteAllText($OutputPath, ($report | ConvertTo-Json -Depth 4), $utf8)
"""

ORGANISATION_PROMPT = "Kuruluş adı; raporlarda, e-postalarda ve kanıt paketlerinde görünür"
TIME_PROMPT = "Yerel saat kaynağı: ana yönlendiricinin ya da yerel bir NTP sunucusunun"
ADMIN_PROMPT = "Yönetici PC'sinin IP adresi ya da ağı"
SETUP_PROMPT_CASES = [
    # (scenario, configuration, remembered admin, answers, expected values, prompts)
    ("new", None, None, ["", SITE_NAME, "172.20.10", "10.0.0.1", "10.0.0.10"],
     (SITE_NAME, "prompt", "10.0.0.1", "prompt", ["10.0.0.10"]),
     [ORGANISATION_PROMPT] * 2 + [TIME_PROMPT] * 2 + [ADMIN_PROMPT]),
    ("new-enter", None, None, ["Kurum", "", "10.0.0.0/24"],
     ("Kurum", "prompt", "", "prompt", ["10.0.0.0/24"]),
     [ORGANISATION_PROMPT, TIME_PROMPT, ADMIN_PROMPT]),
    ("upgrade", 'site_name = "Kurum"\n[clock]\nntp_server = "10.0.0.1"\n', ["10.0.0.10"], [],
     ("Kurum", "config", "10.0.0.1", "config", ["10.0.0.10"]), []),
    ("empty-name", 'site_name = ""\n[clock]\nntp_server = ""\n', ["10.0.0.10"], ["Kurum"],
     ("Kurum", "prompt", "", "config", ["10.0.0.10"]), [ORGANISATION_PROMPT]),
    ("given", None, None, [], ("Kurum", "parameter", "", "parameter", ["10.0.0.10"]), []),
    # An empty time server on Setup's page is not asked again in the window; -NtpServer wins.
    ("setup-page", None, None, [], ("Kurum", "parameter", "", "parameter", ["10.0.0.10"]), []),
    ("setup-page-both", None, None, [],
     ("Kurum", "parameter", "10.0.0.1", "parameter", ["10.0.0.10"]), []),
    ("no-firewall", None, None, ["Kurum", ""], ("Kurum", "prompt", "", "prompt", []),
     [ORGANISATION_PROMPT, TIME_PROMPT]),
    ("quiet", None, None, [], ("", "none", "", "none", []), []),
    # The console cannot be read: every question once, no loop, the preflight stops.
    ("no-answer", None, None, [], ("", "none", "", "none", []),
     [ORGANISATION_PROMPT, TIME_PROMPT, ADMIN_PROMPT]),
]  # fmt: skip


@pytest.mark.parametrize(
    ("scenario", "config", "remembered", "answers", "expected", "prompts"),
    SETUP_PROMPT_CASES,
    ids=[case[0] for case in SETUP_PROMPT_CASES],
)
def test_installer_asks_at_the_console_only_for_what_is_missing(
    engine: str,
    tmp_path: Path,
    scenario: str,
    config: str | None,
    remembered: list[str] | None,
    answers: list[str],
    expected: tuple[str, str, str, str, list[str]],
    prompts: list[str],
) -> None:
    """D1-D3: given, configured or remembered values are never asked again; a missing one is
    asked (again while it is invalid) when a person sits at the console, Turkish first."""
    base = tmp_path / "base"
    make_fake_bundle(base)
    data_root = base / "data" / "ARCILOGGER"
    programdata = base / "programdata" / "ARCILOGGER"
    (programdata / "install").mkdir(parents=True)
    if config is not None:
        text = f'data_dir = "{data_root.as_posix()}"\n{config}'
        (programdata / "arcilogger.toml").write_text(text, encoding="utf-8")
    if remembered is not None:
        state = {"schema": 1, "admin_address": remembered}
        (programdata / "install" / "firewall-state.json").write_text(json.dumps(state), "utf-8")
    answers_path = tmp_path / "answers.json"
    answers_path.write_text(json.dumps(answers), encoding="utf-8")
    output = tmp_path / "prompts.json"
    script = write_script(tmp_path / "prompts.ps1", _SETUP_PROMPT_SCRIPT)
    result = run_powershell(
        engine, script, "-Installer", str(INSTALL_SCRIPT), "-Base", str(base),
        "-DataRoot", str(data_root), "-Scenario", scenario,
        "-InputPath", str(answers_path), "-OutputPath", str(output),
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    report = read_json(output)
    assert report["error"] is None
    site, site_source, ntp, ntp_source, admin = expected
    assert (report["site"], report["site_source"]) == (site, site_source)
    assert (report["ntp"], report["ntp_source"]) == (ntp, ntp_source)
    assert report["admin"] == admin
    assert len(report["prompts"]) == len(prompts), report["prompts"]
    for asked, start in zip(report["prompts"], prompts, strict=True):
        assert asked.startswith(start), asked
        assert "[" in asked, "the English text follows in brackets"
    if any(start == TIME_PROMPT for start in prompts):
        assert any("time.ume.tubitak.gov.tr" in asked for asked in report["prompts"])


def _sites(plan: dict[str, Any]) -> str:
    items = {item["id"]: item for item in plan["items"]}
    sites: str = items["winsw.install"]["detail"]["SITE_ADDRESSES"]
    return sites


def test_dry_run_remembers_the_server_address_and_name(engine: str, tmp_path: Path) -> None:
    """install\\state.json keeps -ServerAddress and -ServerName; a given parameter wins."""
    bundle = make_fake_bundle(tmp_path)
    install = tmp_path / "programdata" / "ARCILOGGER" / "install"
    install.mkdir(parents=True)
    state = {"database_provisioned": False, "server_address": "127.0.0.1", "server_name": "logs"}
    (install / "state.json").write_text(json.dumps(state), encoding="utf-8")
    _, plan = dry_run(engine, tmp_path, bundle, server_address=None)
    items = {item["id"]: item for item in plan["items"]}
    assert _sites(plan) == "https://127.0.0.1, https://logs, https://localhost"
    assert "[remembered]" in items["preflight.server-address"]["text"]
    assert items["config.copy"]["detail"]["collector_bind"] == "127.0.0.1"
    # Loopback: the collector can start, but no device reaches it (the CI end-to-end case).
    assert items["preflight.collector-bind"]["status"] == "warn"
    _, plan = dry_run(engine, tmp_path, bundle, "-ServerName", "other.internal")
    assert _sites(plan) == f"https://{SERVER_ADDRESS}, https://other.internal, https://localhost"


def test_dry_run_detects_the_server_address_or_asks_for_it(engine: str, tmp_path: Path) -> None:
    """Neither given nor remembered: the only adapter with a default gateway, or a clear stop."""
    bundle = make_fake_bundle(tmp_path)
    _, plan = dry_run(engine, tmp_path, bundle, server_address=None)
    items = {item["id"]: item for item in plan["items"]}
    check = items["preflight.server-address"]
    if check["status"] == "fail":
        assert "-ServerAddress" in check["text"]
        assert check["text"] in plan["failures"]
        return
    detected = re.search(r"\[server address detected\]: (\S+) ", check["text"])
    assert detected is not None, check
    assert items["config.copy"]["detail"]["collector_bind"] == detected.group(1)
    assert _sites(plan).startswith(f"https://{detected.group(1)}, https://arcilogger.internal")
    # A detected address is one of this computer's: the collector can listen on it.
    assert items["preflight.collector-bind"]["status"] == "ok", items["preflight.collector-bind"]


@pytest.mark.parametrize(
    ("collector", "status"),
    [
        ('[collector]\nbind = "0.0.0.0"\n', "ok"),
        ("[collector]\nudp_port = 514\n", "ok"),  # no bind: the collector's default, 0.0.0.0
        ('[collector]\nbind = "127.0.0.1"\n', "warn"),  # the CI end-to-end configuration
        (f'[collector]\nbind = "{FOREIGN_ADDRESS}"\n', "fail"),
        ("[collector]\nbind = 'arcilogger.internal'\n", "fail"),
    ],
)
def test_dry_run_checks_the_configured_collector_address(
    engine: str, tmp_path: Path, collector: str, status: str
) -> None:
    """[collector] bind of an existing arcilogger.toml must be an address of this computer."""
    bundle = make_fake_bundle(tmp_path)
    programdata = tmp_path / "programdata" / "ARCILOGGER"
    programdata.mkdir(parents=True)
    data_root = (tmp_path / "data" / "ARCILOGGER").as_posix()
    config = programdata / "arcilogger.toml"
    config.write_text(f'data_dir = "{data_root}"\n\n{collector}', encoding="utf-8")
    result, plan = dry_run(engine, tmp_path, bundle, server_address="127.0.0.1")
    assert_dry_run_exit(result, plan)
    check = {item["id"]: item for item in plan["items"]}["preflight.collector-bind"]
    assert check["status"] == status, check
    if status == "fail":
        assert check["text"] in plan["failures"]
        assert str(config) in check["text"], "names the file to change"
        assert WILDCARD in check["text"], "and the values that work"
        assert result.returncode == 2


def test_dry_run_refuses_a_server_address_of_another_computer(engine: str, tmp_path: Path) -> None:
    bundle = make_fake_bundle(tmp_path)
    result, plan = dry_run(engine, tmp_path, bundle, server_address=FOREIGN_ADDRESS)
    assert result.returncode == 2, result.stdout + result.stderr
    check = {item["id"]: item for item in plan["items"]}["preflight.collector-bind"]
    assert check["status"] == "fail"
    assert f"-ServerAddress {FOREIGN_ADDRESS}" in check["text"]
    _, plan = dry_run(engine, tmp_path, bundle, server_address="not-an-address")
    items = {item["id"]: item for item in plan["items"]}
    assert items["preflight.server-address-format"]["status"] == "fail"
    assert "preflight.collector-bind" not in items


def test_whatif_is_a_dry_run(engine: str, tmp_path: Path) -> None:
    bundle = make_fake_bundle(tmp_path)
    result, plan = dry_run(engine, tmp_path, bundle, switch="-WhatIf")
    assert_dry_run_exit(result, plan)
    statuses = {item["id"]: item["status"] for item in plan["items"]}
    assert statuses["program.create"] == statuses["database.upgrade"] == "planned"
    assert not (tmp_path / "program").exists(), "-WhatIf changes nothing"
    assert not (tmp_path / "data").exists(), "-WhatIf changes nothing"
    assert not (tmp_path / "programdata").exists(), "-WhatIf changes nothing"


def test_dry_run_upgrade_backs_up_first_and_migrates_last(engine: str, tmp_path: Path) -> None:
    bundle = make_fake_bundle(tmp_path, version="9.9.10")
    program = write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    programdata = tmp_path / "programdata" / "ARCILOGGER"
    programdata.mkdir(parents=True)
    data_root = (tmp_path / "data" / "ARCILOGGER").as_posix()
    (programdata / "arcilogger.toml").write_text(f'data_dir = "{data_root}"\n', encoding="utf-8")
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade")
    assert_dry_run_exit(result, plan)
    assert plan["mode"] == "upgrade"
    ids = _ids(plan)
    _before(
        ids,
        "upgrade.versions",
        "database.backup",
        "tasks.disable",
        "services.stop",
        # Moved while the services are still registered: if Windows refuses the move,
        # nothing else has changed yet.
        "program.move-previous",
        "services.remove",
        "python.extract",
        "wheels.deps",
        "config.keep",
        "acl.apply",
        "services.install",
        "services.start-collector",
        "firewall.apply",
        "tasks.register",
        "database.upgrade",
        "services.start",
        "health.check",
    )
    assert _changes(ids)[0] == "database.backup", "no change before the backup"
    assert _changes(ids)[-1] == "database.upgrade", "the migration is the last change"
    assert "config.copy" not in ids, "an existing configuration is never replaced"
    assert plan["paths"]["previous_dir"] == str(program) + ".previous"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="a symbolic link to the test interpreter acts as the venv python",
)
def test_dry_run_upgrade_checks_firewall_inputs_before_any_change(
    engine: str, tmp_path: Path
) -> None:
    bundle = make_fake_bundle(tmp_path, version="9.9.10")
    program = write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    (program / "venv" / "Scripts").mkdir(parents=True)
    (program / "venv" / "Scripts" / "python.exe").symlink_to(sys.executable)
    programdata = tmp_path / "programdata" / "ARCILOGGER"
    programdata.mkdir(parents=True)
    data_root = (tmp_path / "data" / "ARCILOGGER").as_posix()
    (programdata / "arcilogger.toml").write_text(
        f'data_dir = "{data_root}"\n'
        '[[sources]]\nname = "fw"\ntype = "fortigate"\naddress = "172.31.255"\n',
        encoding="utf-8",
    )
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade", "-AdminAddress", "172.20.10")
    assert_dry_run_exit(result, plan)
    assert result.returncode == 2
    statuses = {item["id"]: item["status"] for item in plan["items"]}
    assert statuses["preflight.admin-address"] == "fail"
    assert statuses["preflight.sources"] == "fail"
    assert any("172.31.255" in failure for failure in plan["failures"])


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="a symbolic link to the test interpreter acts as the venv python",
)
def test_dry_run_upgrade_points_caddy_at_the_configured_api_port(
    engine: str, tmp_path: Path
) -> None:
    """ArciWeb.xml, the health check and the port probe follow [api] port of arcilogger.toml."""
    bundle = make_fake_bundle(tmp_path, version="9.9.10")
    program = write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    (program / "venv" / "Scripts").mkdir(parents=True)
    (program / "venv" / "Scripts" / "python.exe").symlink_to(sys.executable)
    programdata = tmp_path / "programdata" / "ARCILOGGER"
    programdata.mkdir(parents=True)
    data_root = (tmp_path / "data" / "ARCILOGGER").as_posix()
    (programdata / "arcilogger.toml").write_text(
        f'data_dir = "{data_root}"\n'
        '[[sources]]\nname = "fw"\ntype = "fortigate"\naddress = "172.31.255.1"\n'
        '[api]\nhost = "127.0.0.1"\nport = 18641\n',
        encoding="utf-8",
    )
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade")
    assert_dry_run_exit(result, plan)
    items = {item["id"]: item for item in plan["items"]}
    assert items["winsw.install"]["detail"]["API_UPSTREAM"] == "127.0.0.1:18641"
    assert "127.0.0.1:18641" in items["preflight.api-endpoint"]["text"]
    assert items["preflight.api-proxy"]["status"] == "ok"
    assert "preflight.port-tcp18641" in items
    assert "preflight.port-tcp8000" not in items
    # The rendered service definition carries it (Expand-ArciTemplate fails on a leftover).
    template = (SERVICES / "ArciWeb.xml").read_text(encoding="utf-8")
    assert '<env name="ARCILOGGER_API_UPSTREAM" value="{{API_UPSTREAM}}"/>' in template
    for xml_file in SERVICES.glob("*.xml"):
        assert ':8000"' not in xml_file.read_text(encoding="utf-8"), xml_file.name
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    assert "http://127.0.0.1:8000" not in script, "no fixed API address in the health check"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="a symbolic link to the test interpreter acts as the venv python",
)
@pytest.mark.parametrize(
    ("mode", "api_table", "status"),
    [
        # Caddy would connect over ::1, uvicorn trusts only 127.0.0.1 (the default list): every
        # request would be recorded as coming from ::1 - refused before anything changes.
        ("-Upgrade", 'host = "::"\n', "fail"),
        ("-Upgrade", 'host = "::1"\nforwarded_allow_ips = "127.0.0.1"\n', "fail"),
        ("-Upgrade", 'host = "::1"\nforwarded_allow_ips = "127.0.0.1,::1"\n', "ok"),
        ("-Upgrade", 'host = "172.20.20.15"\nforwarded_allow_ips = "172.20.20.0/24"\n', "ok"),
        ("-Upgrade", 'host = "localhost"\n', "warn"),
        # A rollback puts back a version that worked: it warns instead of waiting for the fix.
        ("-Rollback", 'host = "::1"\n', "warn"),
    ],
)
def test_dry_run_refuses_an_api_address_the_api_does_not_trust_as_proxy(
    engine: str, tmp_path: Path, mode: str, api_table: str, status: str
) -> None:
    """[api] forwarded_allow_ips must cover the address Caddy connects from (the API host)."""
    bundle = make_fake_bundle(tmp_path, version="9.9.10")
    program = write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    (program / "venv" / "Scripts").mkdir(parents=True)
    (program / "venv" / "Scripts" / "python.exe").symlink_to(sys.executable)
    programdata = tmp_path / "programdata" / "ARCILOGGER"
    programdata.mkdir(parents=True)
    data_root = (tmp_path / "data" / "ARCILOGGER").as_posix()
    (programdata / "arcilogger.toml").write_text(
        f'data_dir = "{data_root}"\n'
        '[[sources]]\nname = "fw"\ntype = "fortigate"\naddress = "172.31.255.1"\n'
        f"[api]\n{api_table}",
        encoding="utf-8",
    )
    result, plan = dry_run(engine, tmp_path, bundle, mode)
    if mode == "-Upgrade":
        assert_dry_run_exit(result, plan)
    check = {item["id"]: item for item in plan["items"]}["preflight.api-proxy"]
    assert check["status"] == status, check
    if status == "fail":
        assert check["text"] in plan["failures"]
        assert "forwarded_allow_ips" in check["text"]
    else:
        assert not [f for f in plan["failures"] if "forwarded_allow_ips" in f], plan["failures"]


def test_dry_run_auto_switches_to_upgrade(engine: str, tmp_path: Path) -> None:
    bundle = make_fake_bundle(tmp_path, version="9.9.10")
    write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    result, plan = dry_run(engine, tmp_path, bundle, "-Auto")
    assert_dry_run_exit(result, plan)
    assert plan["mode"] == "upgrade"
    assert "program.move-previous" in _ids(plan)


def test_dry_run_resumes_an_interrupted_installation(engine: str, tmp_path: Path) -> None:
    bundle = make_fake_bundle(tmp_path)
    program = tmp_path / "program" / "ARCILOGGER"
    (program / "python").mkdir(parents=True)
    marker = {"product": "ARCILOGGER", "version": "9.9.9", "fingerprint": "f" * 64}
    (program / "INSTALL-IN-PROGRESS.json").write_text(json.dumps(marker), encoding="utf-8")
    result, plan = dry_run(engine, tmp_path, bundle, "-Auto")
    assert_dry_run_exit(result, plan)
    assert plan["mode"] == "install"
    ids = _ids(plan)
    _before(ids, "program.resume", "program.clean-partial", "program.create", "version.write")


def test_dry_run_refuses_to_install_over_a_foreign_folder(engine: str, tmp_path: Path) -> None:
    bundle = make_fake_bundle(tmp_path)
    program = tmp_path / "program" / "ARCILOGGER"
    program.mkdir(parents=True)
    (program / "important.txt").write_text("not ours", encoding="utf-8")
    result, plan = dry_run(engine, tmp_path, bundle)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "program.create" not in _ids(plan)


def test_dry_run_uninstall_removes_only_arcilogger_program_folders(
    engine: str, tmp_path: Path
) -> None:
    bundle = make_fake_bundle(tmp_path)
    program = write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    previous = write_version(Path(f"{program}.previous"), "9.9.8", "2" * 64)
    failed = Path(f"{program}.failed-20261012000000")
    failed.mkdir()
    (failed / "INSTALL-IN-PROGRESS.json").write_text(
        json.dumps({"product": "ARCILOGGER"}), encoding="utf-8"
    )
    notes = Path(f"{program}.notes")  # an operator's folder next to it: never touched
    notes.mkdir()
    (notes / "keep.txt").write_text("mine", encoding="utf-8")
    result, plan = dry_run(engine, tmp_path, bundle, "-Uninstall")
    assert_dry_run_exit(result, plan)
    ids = _ids(plan)
    _before(
        ids,
        "tasks.disable",
        "services.stop",
        "services.remove",
        "tasks.unregister",
        "firewall.remove",
    )
    removed = [item["detail"] for item in plan["items"] if item["id"] == "program.remove"]
    assert removed == [str(program), str(previous), str(failed)]
    kept = {item["id"]: item for item in plan["items"] if item["status"] == "kept"}
    assert set(kept) == {"keep.data", "keep.config", "keep.database"}
    assert kept["keep.data"]["detail"] == str(tmp_path / "data" / "ARCILOGGER")
    assert kept["keep.config"]["detail"] == str(tmp_path / "programdata" / "ARCILOGGER")
    assert (notes / "keep.txt").is_file()


@pytest.mark.parametrize("case", ["not-arcilogger", "windows-folder"])
def test_dry_run_uninstall_refuses_folders_it_did_not_create(
    engine: str, tmp_path: Path, case: str
) -> None:
    """A mistyped -InstallDir must never become a recursive delete."""
    bundle = make_fake_bundle(tmp_path)
    target = tmp_path / "target"
    (target / "important").mkdir(parents=True)
    (target / "important" / "file.txt").write_text("keep", encoding="utf-8")
    env_extra = None
    if case == "windows-folder":
        # Even with an ARCILOGGER VERSION.json inside, a Windows folder is never deleted.
        write_version(target, "9.9.9", "1" * 64)
        env_extra = {"PUBLIC": str(target)}
    result, plan = dry_run(
        engine, tmp_path, bundle, "-Uninstall", install_dir=target, env_extra=env_extra
    )
    assert result.returncode == 2, result.stdout + result.stderr
    ids = _ids(plan)
    assert "program.remove" not in ids
    assert "services.stop" not in ids, "refused before any change"
    assert "program.refuse" in ids
    assert (target / "important" / "file.txt").is_file()


def test_dry_run_rollback_plan(engine: str, tmp_path: Path) -> None:
    bundle = make_fake_bundle(tmp_path)
    program = write_version(tmp_path / "program" / "ARCILOGGER", "9.9.10", "1" * 64)
    write_version(Path(f"{program}.previous"), "9.9.9", "2" * 64)
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback", "-RestoreDatabase")
    assert_dry_run_exit(result, plan)
    _before(
        _ids(plan),
        "tasks.disable",
        "services.stop",
        "program.swap",
        "services.remove",
        "database.restore",
        "config.compatible",
        "system.restore",
        "services.install",
        "tasks.register",
        "services.start",
        "health.check",
    )
    assert "leases.prepare-rollback" not in _ids(plan), "the dump replaces the database"
    # Neither program has a migrations folder: with the dump no schema is looked at (issue #122).
    assert "database.downgrade" not in _ids(plan), "the dump replaces the database"


def test_dry_run_rollback_lowers_the_fortigate_leases_before_the_swap(
    engine: str, tmp_path: Path
) -> None:
    """Contract 2.2.1, 3.7: without -RestoreDatabase the rollback runs this version's
    ``arcilogger-db leases prepare-rollback`` after the services stop and before the swap."""
    bundle = make_fake_bundle(tmp_path)
    program, _ = write_rollback_programs(tmp_path)
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback")
    assert_dry_run_exit(result, plan)
    ids = _ids(plan)
    _before(ids, "services.stop", "leases.prepare-rollback", "program.swap")
    assert ids.count("leases.prepare-rollback") == 1
    detail = {item["id"]: item for item in plan["items"]}["leases.prepare-rollback"]["detail"]
    module = Path(f"{program}.previous", "venv/Lib/site-packages/arcilogger_db/lease_rollback.py")
    assert _windows_path(detail.pop("previous_module")) == _windows_path(str(module))
    # No arcilogger_db package in the previous program: undecided, so the step runs, and the
    # plan keeps why.
    _, found, folder = detail.pop("previous_check").partition(PACKAGE_NOT_FOUND)
    assert found
    assert _windows_path(folder) == _windows_path(str(module.parent))
    assert detail == {
        "command": "arcilogger-db leases prepare-rollback",
        "lowered": None,
        "previous_has_module": None,
    }
    # -SkipDatabase: no database work, also not this step (recorded as skipped), and the leases
    # stay as they are: the warning of a failed step says what that means for the lookups.
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback", "-SkipDatabase")
    assert_dry_run_exit(result, plan)
    items = {item["id"]: item for item in plan["items"]}
    assert items["leases.prepare-rollback"]["status"] == "skipped"
    assert PACKAGE_NOT_FOUND in items["leases.prepare-rollback"]["detail"]["previous_check"]
    (warning,) = [w for w in plan["warnings"] if w.startswith("FortiGate")]
    assert "[FortiGate leases not lowered] (-SkipDatabase)" in warning
    assert LEASES_NOT_LOWERED in warning


def test_dry_run_rollback_skips_the_lease_step_for_a_version_that_reads_fortigate_dhcp(
    engine: str, tmp_path: Path
) -> None:
    """Review note round 7 (a), issue #81: the previous program's arcilogger_db (in its venv, as
    pip installs the wheel) has lease_rollback.py, so it reads FortiGate DHCP itself: the step
    is recorded as skipped with its reason, also with -SkipDatabase and then without that
    warning. Without the module the step is planned as before."""
    bundle = make_fake_bundle(tmp_path)
    _, previous = write_rollback_programs(tmp_path)
    package = previous / "venv" / "Lib" / "site-packages" / "arcilogger_db"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    module = package / "lease_rollback.py"
    module.write_text("", encoding="utf-8")
    for extra in ([], ["-SkipDatabase"]):
        result, plan = dry_run(engine, tmp_path, bundle, "-Rollback", *extra)
        assert_dry_run_exit(result, plan)
        ids = _ids(plan)
        _before(ids, "services.stop", "leases.prepare-rollback", "program.swap")
        step = {item["id"]: item for item in plan["items"]}["leases.prepare-rollback"]
        assert step["status"] == "skipped", extra
        assert step["text"].startswith(LEASES_NOT_NEEDED), step["text"]
        assert step["detail"]["previous_has_module"] is True
        assert step["detail"]["previous_check"] is None
        assert _windows_path(step["detail"]["previous_module"]) == _windows_path(str(module))
        assert not [w for w in plan["warnings"] if w.startswith("FortiGate")], extra
    module.unlink()
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback")
    assert_dry_run_exit(result, plan)
    step = {item["id"]: item for item in plan["items"]}["leases.prepare-rollback"]
    assert step["status"] == "planned"
    assert step["detail"]["previous_has_module"] is False
    assert step["detail"]["previous_check"] is None


#: The schema step of a rollback (issue #122): its id, and the texts it plans, skips and refuses.
DOWNGRADE = "database.downgrade"
DOWNGRADE_TEXT = "[downgrading the database to the restored version's schema]"
DOWNGRADE_NOT_NEEDED = (
    "[database schema not downgraded: the restored version knows this version's schema, or this "
    "version's schema is from before 0021_db_window]"
)
SCHEMA_UNKNOWN = "[could not tell the restored version's database schema, nothing changed]"
#: ... the way down crosses a revision not on the installer's list (issue #164).
SCHEMA_LOSSY = (
    "[the database schema cannot go down to the restored version's without loss, nothing changed]"
)
NOT_LISTED = "[not on the list of lossless downgrades]"
#: The revision of the floor (#122-5) and the one after it in this repository (issue #164).
FLOOR = "0020_fg_traffic_transip_time"
LEASE_MOVES = "0022_lease_moves"
SCHEMA_SKIP_DATABASE = (
    "[the database schema must go down to the restored version's: no rollback with "
    "-SkipDatabase, nothing changed]"
)


def _downgrade_detail(plan: dict[str, Any]) -> dict[str, Any]:
    detail: dict[str, Any] = _items(plan)[DOWNGRADE]["detail"]
    return detail


def _repo_revisions() -> list[str]:
    """This repository's revisions, oldest first, as Alembic itself reads them."""
    from alembic.script import ScriptDirectory

    from arcilogger_db.migrate import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    return [item.revision for item in reversed(list(script.walk_revisions()))]


def _downgrade_list(name: str) -> list[tuple[str, str]]:
    """``$LosslessDowngrades`` or ``$LossyDowngrades`` of the installer (issue #164), in its
    order, each entry with the comment above it."""
    source = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    block = re.search(rf"(?m)^\${name} = @\(\r?\n(.*?)^\)\r?$", source, re.S)
    assert block, f"no ${name} = @( ... ) in the installer"
    entries: list[tuple[str, str]] = []
    comment: list[str] = []
    for line in block.group(1).splitlines():
        line = line.strip()
        if line.startswith("#"):
            comment.append(line.lstrip("# "))
            continue
        match = re.fullmatch(r"'([^']+)',?", line)
        assert match, line
        entries.append((match.group(1), " ".join(comment)))
        comment = []
    assert not comment, "a comment after the last entry"
    return entries


def test_the_lossless_downgrades_are_this_versions_revisions_above_the_floor() -> None:
    """Issue #164: a rollback goes down only through revisions judged lossless for 5651 data,
    and the installer lists them. Every revision of this version above the floor (#122-5) is
    judged once: in ``$LosslessDowngrades`` or in ``$LossyDowngrades`` (none today; a rollback
    across one is refused), never in both, each list newest first and each entry with its
    judgement. A new revision fails this test until it is judged and listed, so no downgrade
    enters the rollback silently, and a lossy one has a place of its own."""
    revisions = _repo_revisions()
    above = revisions[revisions.index(FLOOR) + 1 :]
    entries = _downgrade_list("LosslessDowngrades")
    lossy = _downgrade_list("LossyDowngrades")
    lossless = [name for name, _ in entries]
    lossy_names = [name for name, _ in lossy]
    assert not set(lossless) & set(lossy_names)
    assert sorted(lossless + lossy_names) == sorted(above)
    for names in (lossless, lossy_names):
        assert names == [name for name in above[::-1] if name in names]
    for name, judgement in entries + lossy:
        assert len(judgement) > 40, (name, judgement)
    judged = dict(entries)
    assert "leases.moves" in judged[LEASE_MOVES]
    assert "back NULL" in judged[LEASE_MOVES]
    assert "every row" in judged["0021_db_window"]


def test_dry_run_rollback_downgrades_the_schema_before_the_swap(
    engine: str, tmp_path: Path
) -> None:
    """Issue #122: this version's schema has 0021_db_window (daily partitions) and the previous
    version's head is below it: after the services stop and after the lease step, before the
    swap, ``arcilogger-db schema downgrade --to <revision>`` takes the database to the previous
    version's head, never below the revision 0021 revises (the revisions before it were made for
    a previous version to run on; their downgrades delete data). The heads are read from the
    revision files of both programs; the installed one has this repository's, as the wheel ships
    them, so the reading is checked against Alembic's own head. The previous version's revisions
    are the first ones of this version's, and one from 0021_db_window on goes down to its own
    head, through this version's later revisions (issue #164; #122 left it at this version's)."""
    from arcilogger_db.migrate import head_revisions

    bundle = make_fake_bundle(tmp_path)
    revisions = _repo_revisions()
    program, previous = write_rollback_programs(
        tmp_path, tuple(revisions[: revisions.index("0016_search") + 1])
    )
    shutil.rmtree(program / MIGRATIONS)
    shutil.copytree(REPO_MIGRATIONS, program / MIGRATIONS)
    (head,) = head_revisions()
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback")
    assert_dry_run_exit(result, plan)
    ids = _ids(plan)
    _before(ids, "services.stop", "leases.prepare-rollback", DOWNGRADE, "program.swap")
    assert ids.count(DOWNGRADE) == 1
    step = _items(plan)[DOWNGRADE]
    assert step["status"] == "planned"
    assert DOWNGRADE_TEXT in step["text"]
    assert f"arcilogger-db schema downgrade --to {SCHEMA[2]})" in step["text"]
    detail = _downgrade_detail(plan)
    assert _windows_path(detail.pop("previous_migrations")) == _windows_path(
        str(previous / MIGRATIONS)
    )
    assert detail == {
        "command": "arcilogger-db schema downgrade",
        "needed": True,
        "to": "0020_fg_traffic_transip_time",
        "installed_head": head,
        "previous_head": "0016_search",
        "database_head": None,
        "result": None,
    }
    # A previous version at the revision 0021 revises goes back to its head, the same one.
    shutil.rmtree(previous / MIGRATIONS)
    write_migrations(previous, *revisions[: revisions.index(FLOOR) + 1])
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback")
    assert_dry_run_exit(result, plan)
    assert _downgrade_detail(plan)["to"] == "0020_fg_traffic_transip_time"
    assert _downgrade_detail(plan)["previous_head"] == "0020_fg_traffic_transip_time"
    # One from 0021_db_window on (issue #164): to its head, through this version's later ones.
    shutil.rmtree(previous / MIGRATIONS)
    write_migrations(previous, *revisions[: revisions.index("0021_db_window") + 1])
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback")
    assert_dry_run_exit(result, plan)
    detail = _downgrade_detail(plan)
    assert (detail["needed"], detail["to"], detail["installed_head"]) == (
        True,
        "0021_db_window",
        head,
    )


def test_dry_run_rollback_downgrades_to_a_previous_head_from_0021_on(
    engine: str, tmp_path: Path
) -> None:
    """Issue #164 (#122-4 generalised): this version has 0022_lease_moves. A previous version
    whose revisions end at 0021_db_window gets the schema down to 0021 (its own upgrade would
    fail on a revision it does not ship), one that ends at 0020 down to 0020, one at this
    version's head none; one below the floor goes down to the floor (#122-5), past 0022 and
    0021."""
    bundle = make_fake_bundle(tmp_path)
    program, previous = write_rollback_programs(tmp_path, SCHEMA)
    write_migrations(program, *SCHEMA, LEASE_MOVES)
    cases = {
        SCHEMA: ("0021_db_window", "0021_db_window"),
        SCHEMA[:3]: (FLOOR, FLOOR),
        SCHEMA[:2]: ("0016_search", FLOOR),
    }
    for revisions, (previous_head, to) in cases.items():
        shutil.rmtree(previous / MIGRATIONS)
        write_migrations(previous, *revisions)
        result, plan = dry_run(engine, tmp_path, bundle, "-Rollback")
        assert_dry_run_exit(result, plan)
        _before(_ids(plan), "services.stop", "leases.prepare-rollback", DOWNGRADE, "program.swap")
        step = _items(plan)[DOWNGRADE]
        assert step["status"] == "planned", revisions
        assert f"({LEASE_MOVES} -> {to}, arcilogger-db schema downgrade --to {to})" in step["text"]
        detail = _downgrade_detail(plan)
        assert (detail["needed"], detail["to"]) == (True, to), revisions
        assert (detail["installed_head"], detail["previous_head"]) == (LEASE_MOVES, previous_head)
    # A previous version at this version's head: nothing to take down.
    write_migrations(previous, *SCHEMA, LEASE_MOVES)
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback")
    assert_dry_run_exit(result, plan)
    assert _items(plan)[DOWNGRADE]["status"] == "skipped"
    detail = _downgrade_detail(plan)
    assert (detail["needed"], detail["to"]) == (False, None)
    assert (detail["installed_head"], detail["previous_head"]) == (LEASE_MOVES, LEASE_MOVES)
    # -SkipDatabase cannot take 0022 down either.
    shutil.rmtree(previous / MIGRATIONS)
    write_migrations(previous, *SCHEMA)
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback", "-SkipDatabase")
    text = _assert_refused(result, plan)
    assert SCHEMA_SKIP_DATABASE in text
    assert f"({LEASE_MOVES} -> 0021_db_window)" in text


def test_dry_run_rollback_refuses_a_way_down_through_a_revision_not_listed_as_lossless(
    engine: str, tmp_path: Path
) -> None:
    """Issue #164: the way down from this version's head to the target crosses only revisions
    of the installer's list of lossless downgrades; one that is not on it (here an unlisted
    0023, or a 0022 that is not 0022_lease_moves: the ids are compared exactly) stops the
    rollback before any change (2), names the revisions and -Rollback -RestoreDatabase, also
    when the target is right below it. With the dump no schema is looked at."""
    bundle = make_fake_bundle(tmp_path)
    program, previous = write_rollback_programs(tmp_path, SCHEMA)
    write_migrations(program, *SCHEMA, LEASE_MOVES, "0023_example")
    cases = {
        (*SCHEMA, LEASE_MOVES): (LEASE_MOVES, "0023_example"),
        SCHEMA: ("0021_db_window", "0023_example"),
        SCHEMA[:2]: (FLOOR, "0023_example"),
    }
    for revisions, (to, lossy) in cases.items():
        shutil.rmtree(previous / MIGRATIONS)
        write_migrations(previous, *revisions)
        result, plan = dry_run(engine, tmp_path, bundle, "-Rollback")
        text = _assert_refused(result, plan)
        assert text.startswith("Veritabanı şeması geri alınan sürümünkine kayıpsız"), text
        assert SCHEMA_LOSSY in text
        assert f"(0023_example -> {to}; " in text, text
        assert f"{NOT_LISTED}: {lossy})" in text, text
        restore = r'-File ".*installer.Install-Arcilogger\.ps1" -Rollback -RestoreDatabase$'
        assert re.search(restore, text), text
        assert (_downgrade_detail(plan)["needed"], _downgrade_detail(plan)["to"]) == (True, to)
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback", "-RestoreDatabase")
    assert_dry_run_exit(result, plan)
    assert DOWNGRADE not in _ids(plan)
    # The ids are compared exactly: another 0022 is not 0022_lease_moves.
    shutil.rmtree(program / MIGRATIONS)
    shutil.rmtree(previous / MIGRATIONS)
    write_migrations(previous, *SCHEMA)
    write_migrations(program, *SCHEMA, "0022_example")
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback")
    text = _assert_refused(result, plan)
    assert "(0022_example -> 0021_db_window; " in text, text
    assert f"{NOT_LISTED}: 0022_example)" in text, text


def test_dry_run_rollback_skips_the_downgrade_the_restored_version_does_not_need(
    engine: str, tmp_path: Path
) -> None:
    """Issue #122: no downgrade when the previous version knows this version's head (the same
    schema, or a newer one), nor when this version has no 0021_db_window (the previous program is
    not looked at then); the step is recorded as skipped with both heads, also with
    -SkipDatabase, which then stops nothing."""
    bundle = make_fake_bundle(tmp_path)
    program, previous = write_rollback_programs(tmp_path)

    def skipped(*extra: str) -> dict[str, Any]:
        result, plan = dry_run(engine, tmp_path, bundle, "-Rollback", *extra)
        assert_dry_run_exit(result, plan)
        _before(_ids(plan), "services.stop", "leases.prepare-rollback", DOWNGRADE, "program.swap")
        step = _items(plan)[DOWNGRADE]
        assert step["status"] == "skipped", extra
        assert _unwrapped(DOWNGRADE_NOT_NEEDED) in _unwrapped(step["text"])
        assert _unwrapped(DOWNGRADE_NOT_NEEDED) in _unwrapped(result.stdout)
        detail: dict[str, Any] = step["detail"]
        assert (detail["needed"], detail["to"], detail["result"]) == (False, None, None)
        return detail

    for extra in ([], ["-SkipDatabase"]):
        detail = skipped(*extra)
        assert (detail["installed_head"], detail["previous_head"]) == (SCHEMA[-1], SCHEMA[-1])
    # A newer previous version: this version's head is among its revisions.
    write_migrations(previous, *SCHEMA, "0022_example")
    detail = skipped()
    assert (detail["installed_head"], detail["previous_head"]) == (SCHEMA[-1], "0022_example")
    # This version from before 0021_db_window: the previous program's revisions are not read.
    shutil.rmtree(program / MIGRATIONS)
    shutil.rmtree(previous / MIGRATIONS)
    write_migrations(program, *SCHEMA[:3])
    detail = skipped()
    assert (detail["installed_head"], detail["previous_head"]) == (SCHEMA[2], None)


def _assert_refused(result: subprocess.CompletedProcess[str], plan: dict[str, Any]) -> str:
    """A rollback stopped (2) before any change, with the step's refusal in the plan."""
    assert result.returncode == 2, result.stdout + result.stderr
    assert plan["exit_code"] == 2
    ids = _ids(plan)
    assert ids[-1] == DOWNGRADE, ids
    assert not {"tasks.disable", "services.stop", "leases.prepare-rollback", "program.swap"} & set(
        ids
    )
    step = _items(plan)[DOWNGRADE]
    assert step["status"] == "fail"
    assert _unwrapped(step["text"]) in _unwrapped(result.stdout)
    return str(step["text"])


def test_dry_run_rollback_refuses_a_previous_schema_it_cannot_tell(
    engine: str, tmp_path: Path
) -> None:
    """Issue #122: never a guess. No migrations folder in the previous program, revision files
    that do not form one line, or a previous head that is not one of this version's revisions:
    the rollback stops before any change (2) and names -Rollback -RestoreDatabase, with which
    the pre-upgrade dump replaces the database and no schema is looked at."""
    bundle = make_fake_bundle(tmp_path)
    _, previous = write_rollback_programs(tmp_path, None)
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback")
    text = _assert_refused(result, plan)
    assert text.startswith("Geri alınan sürümün veritabanı şeması anlaşılamadı"), text
    assert SCHEMA_UNKNOWN in text
    assert "[migrations folder not found or not readable]" in text
    assert str(previous / MIGRATIONS).replace("/", "\\") in text.replace("/", "\\")
    restore = r'-File ".*installer.Install-Arcilogger\.ps1" -Rollback -RestoreDatabase$'
    assert re.search(restore, text), text
    broken = {
        "revision found twice": ("v0016_copy.py", "0016_search", '"0001_baseline"'),
        "the revisions branch": ("v0020_other.py", "0020_other", '"0016_search"'),
        "revision or down_revision not readable": ("v0019_bad.py", "0019_bad", '("a", "b")'),
        "not one base revision": ("v0002_base.py", "0002_base", "None"),
        "the revisions do not form one line": ("v0019_lost.py", "0019_lost", '"0018_gone"'),
    }
    for reason, (name, revision, parent) in broken.items():
        versions = write_migrations(previous, *SCHEMA[:3])
        text = f'revision: str = "{revision}"\ndown_revision: str | None = {parent}\n'
        (versions / name).write_text(text, encoding="utf-8")
        result, plan = dry_run(engine, tmp_path, bundle, "-Rollback")
        text = _assert_refused(result, plan)
        assert SCHEMA_UNKNOWN in text, reason
        assert f"[{reason}]" in text, (reason, text)
        shutil.rmtree(versions)
    (previous / MIGRATIONS).mkdir(parents=True)  # a folder without a revision file
    (previous / MIGRATIONS / "__init__.py").write_text("", encoding="utf-8")
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback")
    assert "[no revision file]" in _assert_refused(result, plan)
    shutil.rmtree(previous / MIGRATIONS)
    write_migrations(previous, "0001_baseline", "0016_other")
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback")
    text = _assert_refused(result, plan)
    assert "[the previous version's head is not one of this version's revisions]: 0016_other" in (
        text
    )
    # With the dump: no schema is looked at, the rollback is planned.
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback", "-RestoreDatabase")
    assert_dry_run_exit(result, plan)
    assert DOWNGRADE not in _ids(plan)
    _before(_ids(plan), "program.swap", "database.restore")


def test_dry_run_rollback_refuses_previous_revisions_that_are_not_the_first_of_this_versions(
    engine: str, tmp_path: Path
) -> None:
    """Issue #164: the previous version's revisions must be the first ones of this version's,
    in the same order. One that has a revision this version does not ship (another 0022 after
    0021: its head is unknown here), lacks one this version has before its head, or names one
    in another place has diverged: the rollback stops before any change (2), as for revisions
    it cannot read, and names -Rollback -RestoreDatabase."""
    bundle = make_fake_bundle(tmp_path)
    program, previous = write_rollback_programs(tmp_path, SCHEMA)
    write_migrations(program, *SCHEMA, LEASE_MOVES)
    not_first = "[the previous version's revisions are not the first ones of this version's]"
    cases = {
        (*SCHEMA, "0022_other"): (
            "[the previous version's head is not one of this version's revisions]: 0022_other"
        ),
        ("0001_baseline", FLOOR, "0021_db_window"): (
            f"{not_first}: 2. revizyon {FLOOR}, bu sürümde 0016_search "
            f"[revision 2 is {FLOOR}, here 0016_search]"
        ),
        ("0001_baseline", "0016_other", FLOOR): (
            f"{not_first}: 2. revizyon 0016_other, bu sürümde 0016_search "
            "[revision 2 is 0016_other, here 0016_search]"
        ),
        ("0016_search", "0001_baseline"): (
            f"{not_first}: 1. revizyon 0016_search, bu sürümde 0001_baseline "
            "[revision 1 is 0016_search, here 0001_baseline]"
        ),
    }
    for revisions, reason in cases.items():
        shutil.rmtree(previous / MIGRATIONS)
        write_migrations(previous, *revisions)
        result, plan = dry_run(engine, tmp_path, bundle, "-Rollback")
        text = _assert_refused(result, plan)
        assert text.startswith("Geri alınan sürümün veritabanı şeması anlaşılamadı"), text
        assert SCHEMA_UNKNOWN in text
        assert reason in text, (revisions, text)
        restore = r'-File ".*installer.Install-Arcilogger\.ps1" -Rollback -RestoreDatabase$'
        assert re.search(restore, text), text
        assert _downgrade_detail(plan)["needed"] is False


def test_dry_run_rollback_needing_the_downgrade_refuses_skip_database(
    engine: str, tmp_path: Path
) -> None:
    """-SkipDatabase does no database work, so a rollback that needs the downgrade stops before
    any change (the previous version would run on the daily partitions)."""
    bundle = make_fake_bundle(tmp_path)
    write_rollback_programs(tmp_path, SCHEMA[:3])
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback", "-SkipDatabase")
    text = _assert_refused(result, plan)
    assert SCHEMA_SKIP_DATABASE in text
    assert "(0021_db_window -> 0020_fg_traffic_transip_time)" in text
    assert _downgrade_detail(plan)["needed"] is True


def test_dry_run_rollback_sets_firewall_and_time_from_the_restored_configuration(
    engine: str, tmp_path: Path
) -> None:
    """ApplySystem leaves with the newer tasks but set the 514 rule and the time peers from the
    newer configuration: before the services start, the restored program's own
    Set-ArciFirewall.ps1 (full mode, the remembered choices of the state file) and
    Set-ArciTime.ps1 run again, so a source the configuration put back lists is let through."""
    bundle = make_fake_bundle(tmp_path)
    program, _ = write_rollback_programs(tmp_path)
    state = tmp_path / "programdata" / "ARCILOGGER" / "install" / "firewall-state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"schema": 1, "admin_address": [ADMIN_ADDRESS]}), "utf-8")
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback")
    assert_dry_run_exit(result, plan)
    ids = _ids(plan)
    _before(ids, "config.compatible", "system.restore", "services.start")
    detail = {item["id"]: item for item in plan["items"]}["system.restore"]["detail"]
    for key, name in (("firewall", "Set-ArciFirewall.ps1"), ("time", "Set-ArciTime.ps1")):
        assert _windows_path(detail[key]) == _windows_path(f"{program}/scripts/{name}"), key
    assert detail["state_file"] == str(state)
    # Without a firewall ARCILOGGER manages, and with -SkipTimeSetup, nothing to set.
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback", "-SkipFirewall", "-SkipTimeSetup")
    assert_dry_run_exit(result, plan)
    detail = {item["id"]: item for item in plan["items"]}["system.restore"]["detail"]
    assert (detail["firewall"], detail["time"]) == (None, None)


def test_dry_run_rollback_restores_only_the_database_without_previous(
    engine: str, tmp_path: Path
) -> None:
    """After a failed schema migration the previous program is already back: database only."""
    bundle = make_fake_bundle(tmp_path)
    write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    dump = tmp_path / "arcilogger-before.dump"
    dump.write_bytes(b"PGDMP")
    result, plan = dry_run(
        engine, tmp_path, bundle, "-Rollback", "-RestoreDatabase", "-DatabaseDump", str(dump)
    )
    assert_dry_run_exit(result, plan)
    ids = _ids(plan)
    _before(
        ids,
        "rollback.database-only",
        "services.stop",
        "database.restore",
        "services.start-mode",
        "services.start",
    )
    assert not {
        "program.swap",
        "services.remove",
        "tasks.disable",
        "leases.prepare-rollback",
    } & set(ids)
    items = {item["id"]: item for item in plan["items"]}
    stopped = items["services.stop"]["text"]
    for name in ("ArciIngest", "ArciApi", "ArciWorker"):
        assert name in stopped, name
    assert "ArciCollector" not in stopped, "the collector keeps receiving syslog"
    assert items["database.restore"]["detail"] == str(dump)


def test_dry_run_rollback_without_previous_version_stops(engine: str, tmp_path: Path) -> None:
    bundle = make_fake_bundle(tmp_path)
    write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    result, plan = dry_run(engine, tmp_path, bundle, "-Rollback")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "program.swap" not in _ids(plan)
    assert "[no previous version]" in result.stdout


def test_dry_run_refuses_a_modified_bundle(engine: str, tmp_path: Path) -> None:
    bundle = make_fake_bundle(tmp_path)
    (bundle / "web" / "index.html").write_text("<script>tampered</script>", encoding="utf-8")
    result, plan = dry_run(engine, tmp_path, bundle)
    assert result.returncode == 2, result.stdout + result.stderr
    assert plan["exit_code"] == 2
    verify = next(item for item in plan["items"] if item["id"] == "bundle.verify")
    assert verify["status"] == "fail"
    assert any("web/index.html" in problem for problem in verify["detail"])
    assert "program.create" not in _ids(plan)


def test_dry_run_refuses_component_not_matching_catalogue(engine: str, tmp_path: Path) -> None:
    bundle = make_fake_bundle(tmp_path)
    catalogue = json.loads((bundle / "components.json").read_text(encoding="utf-8"))
    catalogue["components"][2]["sha256"] = "f" * 63 + "e"
    (bundle / "components.json").write_text(json.dumps(catalogue), encoding="utf-8")
    write_sums(bundle)
    result, plan = dry_run(engine, tmp_path, bundle)
    assert result.returncode == 2, result.stdout + result.stderr
    assert plan["exit_code"] == 2
    assert "caddy" in result.stdout


def test_dry_run_refuses_two_modes(engine: str, tmp_path: Path) -> None:
    bundle = make_fake_bundle(tmp_path)
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade", "-Uninstall")
    assert result.returncode == 2
    assert plan["items"] == []


# --- licence (contract section 9) ----------------------------------------------------------------
#
# The installer reads a licence file (-LicenseFile) and the product's status file without Python
# and without trusting them (the signature is checked by "arcilogger-db license install" and again
# by the product at run time). The CLI of contract 6.8 and the status file of 4.4 are fixtures here.

LICENSE_ID = "ARCI-L-20261020-7Q3KX9MD"
SERVER_ID = "XW68-7K1Z-5FGV-AGT8"
LICENSE_STATUS_SCHEMA = "arcilogger.license-status/1"
NO_LICENCE_TEXT = "Kurulu lisans yok; lisans durumu kurulumdan sonra geçerli [no licence installed]"
UNCOVERED_SUFFIX = "ücretli modüller kapanacak [paid modules will be off]"
TRIAL_OVER_WARNING = (
    "Bu kurulumun lisansı yok ve deneme süresi kasadaki eski mühürlü günler nedeniyle dolmuş "
    "sayılacak: Kullanım analizi, Zamanlanmış raporlar ve CSV içe aktarma kapanacak; etkin "
    "kullanıcı sayısı 3'ün üzerindeyse yeni kullanıcı eklenemez. 5651 işlevleri etkilenmez. "
    "Yükseltmeden sonra web arayüzünde Ayarlar → Lisans sayfası istek kodunu gösterir (kurulumun "
    "sonunda da yazılır); kodu lisans verene gönderin, gelen .lic dosyasını aynı sayfadan "
    "yükleyin. Lisans yüklenene kadar ücretli modüller kapalı kalır; lisans yüklenip Kullanım "
    "analizi açılınca son günlerin (varsayılan 7 gün, usage.auto_rebuild_days) kullanım özetleri "
    "kendiliğinden, daha eskileri Kullanım sayfasındaki Yeniden hesapla ile yeniden hesaplanır.",
    "[This installation has no licence and its trial counts as over because of older sealed "
    "days: usage analytics, scheduled reports and CSV import will be off; with more than 3 active "
    "users no new user can be added. 5651 functions are not affected. After the upgrade the web "
    "interface shows the request code under Settings → Licence (the end of the installation "
    "prints it too); send it to the licensor and upload the .lic you receive on the same page. "
    "Until the licence is installed the paid modules stay off; once it is installed and usage "
    "analytics is on, the usage rollups of the recent days (7 by default, usage.auto_rebuild_days) "
    "are rebuilt by themselves, older days with Recompute on the Usage page.]",
)
#: The two lines of the next steps that say where the request code goes (contract 9.4).
REQUEST_CODE_MAIL = (
    "      Bu kodu arman@khadangan.com adresine e-postayla gönderin; gelen .lic dosyasını web "
    "arayüzünde Ayarlar → Lisans'tan yükleyin ya da kurulumu -LicenseFile ile yeniden çalıştırın "
    "(docs\\LISANS.md).",
    "      [E-mail this code to arman@khadangan.com; upload the .lic you receive under Settings → "
    "Licence, or run the installer again with -LicenseFile (docs\\LICENSING.md).]",
)


def refusal_lines(version: str, release_date: str, until: str) -> list[str]:
    """The maintenance refusal of contract 9.3, Turkish line then English line."""
    return [
        f"Bu sürüm ({version}, yayın tarihi {release_date}) lisansınızın bakım süresinden "
        f"({until} tarihine kadar) sonra yayımlandı; hiçbir şey değiştirilmedi. Bakımı yenileyip "
        "yeni lisans dosyasını -LicenseFile ile verin ya da yalnızca 5651 Temel ile devam etmek "
        "için -AllowUncoveredUpgrade kullanın.",
        f"[This version ({version}, released {release_date}) was released after your licence's "
        f"maintenance period (until {until}); nothing was changed. Renew maintenance and pass the "
        "new licence file with -LicenseFile, or use -AllowUncoveredUpgrade to continue with 5651 "
        "Temel only.]",
    ]


def license_document(
    *,
    maintenance_until: Any = "2027-10-20",
    valid_until: Any = None,
    license_id: Any = LICENSE_ID,
    drop: tuple[str, ...] = (),
) -> dict[str, Any]:
    """A licence file of contract 2.1 (the signature is not checked by the installer)."""
    payload: dict[str, Any] = {
        "schema": "arcilogger.license/1",
        "product": "ARCILOGGER",
        "license_id": license_id,
        "licensee": "Örnek A.Ş.",
        "issued_at": "2026-10-20T12:00:00Z",
        "server_ids": [SERVER_ID],
        "installation_id": "3f1c2b6e-8a51-4c43-9d0f-5b7e2a61c9d4",
        "modules": ["core_5651", "usage_analytics", "usage_reports"],
        "limits": {"log_sources": 10, "users": 25},
        "maintenance_until": maintenance_until,
        "valid_until": valid_until,
        "request_sha256": "0" * 64,
    }
    for key in drop:
        del payload[key]
    return {
        "payload": payload,
        "signature": {"alg": "Ed25519", "key_id": "arci-2026a", "value": "A" * 86},
    }


def write_license_file(
    path: Path, document: dict[str, Any] | None = None, *, bom: bool = False
) -> Path:
    """As the issuer writes it: json.dumps(..., ensure_ascii=False, indent=2) + newline."""
    text = json.dumps(document or license_document(), ensure_ascii=False, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((BOM if bom else b"") + text.encode("utf-8"))
    return path


def status_document(status: str, maintenance_until: str | None, **changes: Any) -> dict[str, Any]:
    """The status file of contract 4.4."""
    licensed = maintenance_until is not None
    document: dict[str, Any] = {
        "schema": LICENSE_STATUS_SCHEMA,
        "written_at": "2026-10-20T10:05:00Z",
        "status": status,
        "license_id": LICENSE_ID if licensed else None,
        "licensee": "Örnek A.Ş." if licensed else None,
        "server_id": SERVER_ID,
        "maintenance_until": maintenance_until,
        "valid_until": None,
        "modules": ["core_5651", "usage_analytics"] if status == "licensed" else ["core_5651"],
        "version": "9.9.9",
        "release_date": "2026-10-01",
    }
    document.update(changes)
    return document


def write_license_status(
    tmp_path: Path, status: str, maintenance_until: str | None, **changes: Any
) -> Path:
    """<data_dir>\\state\\license-status.json of the dry runs' data root."""
    path = tmp_path / "data" / "ARCILOGGER" / "state" / "license-status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(status_document(status, maintenance_until, **changes), ensure_ascii=False)
    path.write_text(text, encoding="utf-8")
    return path


def write_vault_day(tmp_path: Path, day: date) -> Path:
    """A sealed day as the vault holds it: vault\\YYYY\\MM\\DD\\manifest-<day>.json (+ token)."""
    folder = tmp_path / "data" / "ARCILOGGER" / "vault" / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}"
    folder.mkdir(parents=True, exist_ok=True)
    manifest = folder / f"manifest-{day.isoformat()}.json"
    manifest.write_text("{}", encoding="utf-8")
    (folder / f"manifest-{day.isoformat()}.json.zd").write_bytes(b"token")
    return manifest


def site_today() -> date:
    return timeutil.site_day(datetime.now(UTC))


def _items(plan: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["id"]: item for item in plan["items"]}


def _license_check(plan: dict[str, Any]) -> dict[str, Any]:
    checks: list[dict[str, Any]] = [
        item for item in plan["items"] if item["id"] == "preflight.license"
    ]
    assert len(checks) == 1, plan["items"]
    return checks[0]


def _upgrade_setup(tmp_path: Path) -> Path:
    """An installed 9.9.9 and a bundle 9.9.10 released BUNDLE_RELEASE_DATE."""
    bundle = make_fake_bundle(tmp_path, version="9.9.10")
    write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    return bundle


def _assert_nothing_planned(plan: dict[str, Any]) -> None:
    ids = _ids(plan)
    assert _changes(ids) == [], ids
    assert not [i for i in ids if i.startswith(("license.", "services.", "health."))], ids


def test_dry_run_upgrade_refused_after_the_maintenance(engine: str, tmp_path: Path) -> None:
    """A bundle released after the installed licence's maintenance_until stops before any
    change (exit 2), with the published message, Turkish and English, one line each."""
    bundle = _upgrade_setup(tmp_path)
    write_license_status(tmp_path, "licensed", "2026-10-19")
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade")
    assert result.returncode == 2, result.stdout + result.stderr
    assert_dry_run_exit(result, plan)
    check = _license_check(plan)
    assert check["status"] == "fail"
    lines = refusal_lines("9.9.10", BUNDLE_RELEASE_DATE, "2026-10-19")
    assert check["text"].splitlines() == lines
    assert check["text"] in plan["failures"]
    for line in lines:
        assert line in result.stdout
    _assert_nothing_planned(plan)
    assert plan["mode"] == "upgrade"
    assert plan["bundle"]["release_date"] == BUNDLE_RELEASE_DATE
    # version_not_covered (the running version is already uncovered) applies the rule as well.
    write_license_status(tmp_path, "version_not_covered", "2026-09-30")
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade")
    assert result.returncode == 2
    assert _license_check(plan)["text"].splitlines() == refusal_lines(
        "9.9.10", BUNDLE_RELEASE_DATE, "2026-09-30"
    )
    _assert_nothing_planned(plan)


def test_dry_run_allow_uncovered_upgrade_warns_and_continues(engine: str, tmp_path: Path) -> None:
    """-AllowUncoveredUpgrade (C-6): a fix for a 5651 obligation can always be installed; the
    paid modules are then off (the product's state version_not_covered)."""
    bundle = _upgrade_setup(tmp_path)
    write_license_status(tmp_path, "licensed", "2026-10-19")
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade", "-AllowUncoveredUpgrade")
    assert_dry_run_exit(result, plan)
    check = _license_check(plan)
    assert check["status"] == "warn"
    lines = check["text"].splitlines()
    assert lines[:2] == refusal_lines("9.9.10", BUNDLE_RELEASE_DATE, "2026-10-19")
    assert UNCOVERED_SUFFIX in lines[2]
    assert check["text"] in plan["warnings"]
    assert check["text"] not in plan["failures"]
    ids = _ids(plan)
    _before(
        ids, "preflight.license", "database.backup", "program.move-previous", "database.upgrade"
    )
    assert "license.install" not in ids


def test_dry_run_covering_license_file_is_installed_after_the_migration(
    engine: str, tmp_path: Path
) -> None:
    """-LicenseFile wins over the status file; its step runs right after the schema migration."""
    bundle = _upgrade_setup(tmp_path)
    write_license_status(tmp_path, "licensed", "2026-10-19")  # the old licence: not covering
    lic = write_license_file(tmp_path / "in" / "yeni lisans.lic")
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade", "-LicenseFile", str(lic))
    assert_dry_run_exit(result, plan)
    check = _license_check(plan)
    assert check["status"] == "ok", check
    assert LICENSE_ID in check["text"]
    assert "2027-10-20" in check["text"]
    ids = _ids(plan)
    assert ids.index("license.install") == ids.index("database.upgrade") + 1
    assert _changes(ids)[-2:] == ["database.upgrade", "license.install"]
    step = _items(plan)["license.install"]
    assert step["status"] == "planned"
    assert step["text"] == f"Lisans dosyası [licence file] {LICENSE_ID}"
    assert step["detail"] == {
        "file": str(lic),
        "license_id": LICENSE_ID,
        "maintenance_until": "2027-10-20",
        "valid_until": None,
    }
    # A fresh installation gets it the same way; the same day as the release is covered.
    other = tmp_path / "fresh"
    other.mkdir()
    lic = write_license_file(
        other / "in" / "a.lic", license_document(maintenance_until=BUNDLE_RELEASE_DATE)
    )
    result, plan = dry_run(engine, other, make_fake_bundle(other), "-LicenseFile", str(lic))
    assert_dry_run_exit(result, plan)
    assert _license_check(plan)["status"] == "ok"
    ids = _ids(plan)
    assert ids.index("license.install") == ids.index("database.upgrade") + 1


@pytest.mark.parametrize("switches", ["none", "license-file", "allow-uncovered", "both"])
def test_dry_run_setup_switches_reach_the_script(
    engine: str, tmp_path: Path, switches: str
) -> None:
    """C-6 through ARCILOGGER-Setup.exe: the command line InstallerParameters builds, split as
    powershell.exe splits it, binds -Auto, -LicenseFile (a path with spaces) and
    -AllowUncoveredUpgrade as the script parameters. Without switches the default is unchanged:
    a version the installed licence does not cover is refused (exit 2)."""
    bundle = _upgrade_setup(tmp_path)
    write_license_status(tmp_path, "licensed", "2026-10-19")  # does not cover the bundle
    lic = write_license_file(tmp_path / "Lisans klasörü" / "ARCI-L yeni.lic")
    license_file = str(lic) if switches in ("license-file", "both") else None
    allow = switches in ("allow-uncovered", "both")
    script = str(bundle / "installer" / "Install-Arcilogger.ps1")
    argv = windows_argv(setup_command_line(script, license_file, allow))
    assert argv[:5] == ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script]
    passed = argv[5:]
    expected = ["-Auto"]
    if license_file:
        expected += ["-LicenseFile", str(lic)]
    if allow:
        expected.append("-AllowUncoveredUpgrade")
    assert passed == expected
    result, plan = dry_run(engine, tmp_path, bundle, *passed)
    assert_dry_run_exit(result, plan)
    assert plan["mode"] == "upgrade", "-Auto upgrades the installed version"
    check = _license_check(plan)
    ids = _ids(plan)
    if switches == "none":
        assert result.returncode == 2
        assert check["status"] == "fail"
        _assert_nothing_planned(plan)
    elif license_file:
        # The covering licence file wins; it is installed right after the migration.
        assert check["status"] == "ok", check
        assert _items(plan)["license.install"]["detail"]["file"] == str(lic)
        assert ids.index("license.install") == ids.index("database.upgrade") + 1
    else:
        assert check["status"] == "warn"
        assert UNCOVERED_SUFFIX in check["text"]
        assert "database.upgrade" in ids
        assert "license.install" not in ids


def test_dry_run_license_file_not_covering_is_refused(engine: str, tmp_path: Path) -> None:
    """-LicenseFile decides even when the installed licence would cover the bundle."""
    bundle = _upgrade_setup(tmp_path)
    write_license_status(tmp_path, "licensed", "2099-12-31")
    lic = write_license_file(tmp_path / "old.lic", license_document(maintenance_until="2026-10-19"))
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade", "-LicenseFile", str(lic))
    assert result.returncode == 2
    check = _license_check(plan)
    assert check["status"] == "fail"
    assert check["text"].splitlines() == refusal_lines("9.9.10", BUNDLE_RELEASE_DATE, "2026-10-19")
    _assert_nothing_planned(plan)


def test_dry_run_without_a_licence_only_informs(engine: str, tmp_path: Path) -> None:
    """No -LicenseFile, no status file: nothing to compare, the run goes on."""
    bundle = make_fake_bundle(tmp_path)
    result, plan = dry_run(engine, tmp_path, bundle)
    assert_dry_run_exit(result, plan)
    check = _license_check(plan)
    assert check == {
        "id": "preflight.license",
        "status": "info",
        "text": NO_LICENCE_TEXT,
        "detail": None,
    }
    assert NO_LICENCE_TEXT in result.stdout
    ids = _ids(plan)
    assert "database.upgrade" in ids
    assert "license.install" not in ids
    # A status file without a licence (trial, trial_expired, ...) is the same.
    for state in ("trial", "trial_expired"):
        write_license_status(tmp_path, state, None)
        _, plan = dry_run(engine, tmp_path, bundle)
        assert _license_check(plan)["status"] == "info"
        assert _license_check(plan)["text"] == NO_LICENCE_TEXT


def test_dry_run_fresh_install_over_a_kept_status_file_applies_the_rule(
    engine: str, tmp_path: Path
) -> None:
    """The data folder (and its status file) survives a removal: a new installation of an
    uncovered version over it is refused like an upgrade."""
    bundle = make_fake_bundle(tmp_path)
    write_license_status(tmp_path, "licensed", "2026-10-01")
    result, plan = dry_run(engine, tmp_path, bundle)
    assert result.returncode == 2
    assert plan["mode"] == "install"
    check = _license_check(plan)
    assert check["status"] == "fail"
    assert check["text"].splitlines() == refusal_lines("9.9.9", BUNDLE_RELEASE_DATE, "2026-10-01")
    _assert_nothing_planned(plan)
    assert not (tmp_path / "program").exists()


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("missing", "dosya yok [file not found]"),
        ("not-json", "JSON değil [not JSON]"),
        ("no-maintenance-date", "payload.maintenance_until"),
        ("too-large", "dosya çok büyük"),
    ],
)
def test_dry_run_unreadable_license_file_stops(
    engine: str, tmp_path: Path, case: str, reason: str
) -> None:
    bundle = make_fake_bundle(tmp_path)
    lic = tmp_path / "in" / "customer.lic"
    if case == "not-json":
        lic.parent.mkdir(parents=True)
        lic.write_text("Lisans dosyası değil\n", encoding="utf-8")
    elif case == "no-maintenance-date":
        write_license_file(lic, license_document(drop=("maintenance_until",)))
    elif case == "too-large":
        document = license_document()
        document["payload"]["licensee"] = "Ö" * 40_000
        write_license_file(lic, document)
    result, plan = dry_run(engine, tmp_path, bundle, "-LicenseFile", str(lic))
    assert result.returncode == 2, result.stdout + result.stderr
    assert_dry_run_exit(result, plan)
    check = _license_check(plan)
    assert check["status"] == "fail"
    assert check["text"].startswith("Lisans dosyası okunamadı [licence file unreadable]: ")
    assert reason in check["text"]
    assert check["text"] in result.stdout
    _assert_nothing_planned(plan)


def test_dry_run_bundle_without_release_date_stops(engine: str, tmp_path: Path) -> None:
    """A bundle of a build without RELEASE_DATE: nothing to compare the maintenance with."""
    bundle = make_fake_bundle(tmp_path, release_date=None)
    result, plan = dry_run(engine, tmp_path, bundle)
    assert result.returncode == 2
    check = _license_check(plan)
    assert check["status"] == "fail"
    assert check["text"] == "Paket yayın tarihi yok [bundle has no release_date]"
    assert plan["bundle"]["release_date"] is None
    _assert_nothing_planned(plan)


def test_dry_run_edited_status_file_passes_the_advisory_rule(engine: str, tmp_path: Path) -> None:
    """The status file is the customer's to edit: maintenance_until 2099 gets past the
    preflight. That is accepted (contract 9.3): the product's own state version_not_covered
    switches the paid modules off at run time whatever the installer did (B-T33)."""
    bundle = _upgrade_setup(tmp_path)
    write_license_status(tmp_path, "licensed", "2099-12-31")
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade")
    assert_dry_run_exit(result, plan)
    assert _license_check(plan)["status"] == "ok"
    assert "database.upgrade" in _ids(plan)


@pytest.mark.parametrize("damage", ["not-json", "wrong-schema", "licensed-without-date"])
def test_dry_run_damaged_status_file_counts_as_no_licence(
    engine: str, tmp_path: Path, damage: str
) -> None:
    bundle = _upgrade_setup(tmp_path)
    path = write_license_status(tmp_path, "licensed", "2026-10-19")
    if damage == "not-json":
        path.write_text("{", encoding="utf-8")
    elif damage == "wrong-schema":
        write_license_status(
            tmp_path, "licensed", "2026-10-19", schema="arcilogger.license-status/0"
        )
    else:
        write_license_status(tmp_path, "licensed", None)
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade")
    assert_dry_run_exit(result, plan)
    check = _license_check(plan)
    assert check["status"] == "info"
    assert check["text"].startswith(
        NO_LICENCE_TEXT + " (lisans durum dosyası okunamadı [licence status file unreadable]: "
    )


#: A terminal escape sequence (colour): PowerShell 7 writes them into redirected output too.
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
#: The margin of an error record PowerShell 7 writes (ConciseView): ``Line |``, `` 371 | `` and
#: ``     | `` in front of each line the message is broken onto at the console width.
_ERROR_MARGIN = re.compile(r"(?m)^(?:Line| *\d*) *\|")


def _unwrapped(text: str) -> str:
    """Windows PowerShell 5.1 hard-wraps host output at the console width, even inside a word
    (``ARCILOG`` / ``GER``), and PowerShell 7 breaks an uncaught error's message onto lines that
    start with ``     | ``, in colour: compare texts without colour codes, those margins and any
    whitespace."""
    return "".join(_ERROR_MARGIN.sub("", _ANSI_ESCAPE.sub("", text)).split())


_RED, _CYAN, _RESET = "\x1b[31;1m", "\x1b[36;1m", "\x1b[0m"
#: How pwsh 7 on a Linux runner (no terminal, 80 columns) wrote the error of a thrown message:
#: colour codes and the message broken onto ``     | `` lines (Set-ArciFirewall.ps1, Linux CI).
_PWSH_ERROR_RECORD = "\n".join(
    [
        f"{_RED}Exception: {_RESET}/home/runner/work/x/scripts/Set-ArciFirewall.ps1:371{_RESET}",
        f"{_RED}{_RESET}{_CYAN}Line |{_RESET}",
        f"{_RED}{_RESET}{_CYAN}{_CYAN} 371 | {_RESET}     {_CYAN}throw '-LiveSourceAddress "
        f"yalnızca -SyncFromConfig -DryRun ile [o{_RESET} …{_RESET}",
        f"{_RED}{_RESET}{_CYAN}{_CYAN}{_RESET}{_CYAN}{_RESET}{_CYAN}     | {_RED}     "
        + "~" * 65
        + _RESET,
        f"{_RED}{_RESET}{_CYAN}{_CYAN}{_RESET}{_CYAN}{_RESET}{_CYAN}{_RED}{_RED}{_CYAN}     | "
        f"{_RED}-LiveSourceAddress yalnızca -SyncFromConfig -DryRun ile [only with{_RESET}",
        f"{_RED}{_RESET}{_CYAN}{_CYAN}{_RESET}{_CYAN}{_RESET}{_CYAN}{_RED}{_RED}{_CYAN}{_RED}{_CYAN}"
        f"     | {_RED}-SyncFromConfig -DryRun]: kuralların adresleri her zaman kuralların{_RESET}",
    ]
)


def test_unwrapped_reads_an_error_record_of_powershell_7() -> None:
    """The error texts the tests look for are found in pwsh 7's coloured, wrapped error record
    whatever the console width (a Linux runner has 80 columns, a local terminal often more)."""
    assert "[only with -SyncFromConfig -DryRun]" not in _PWSH_ERROR_RECORD, "split by the wrap"
    assert _unwrapped("[only with -SyncFromConfig -DryRun]") in _unwrapped(_PWSH_ERROR_RECORD)
    assert _unwrapped("-DryRun]: kuralların adresleri") in _unwrapped(_PWSH_ERROR_RECORD)
    assert "|" not in _unwrapped(_PWSH_ERROR_RECORD), "no margin is left between the words"
    # Windows PowerShell 5.1's hard wrap inside a word, as before.
    assert _unwrapped("[only with -DryRun]") in _unwrapped("[only with -Dry\nRun]")


def test_dry_run_upgrade_without_a_licence_warns_about_old_sealed_days(
    engine: str, tmp_path: Path
) -> None:
    """C-12: an installation without a licence whose vault holds sealed days older than the
    trial starts in trial_expired after the upgrade; the preflight warns (never refuses)."""
    bundle = _upgrade_setup(tmp_path)
    write_vault_day(tmp_path, site_today() - timedelta(days=30))
    write_vault_day(tmp_path, site_today() - timedelta(days=1))
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade")
    assert_dry_run_exit(result, plan)
    check = _license_check(plan)
    assert check["status"] == "warn"
    assert check["text"].splitlines() == [NO_LICENCE_TEXT, *TRIAL_OVER_WARNING]
    assert check["text"] in plan["warnings"]
    for line in TRIAL_OVER_WARNING:
        assert _unwrapped(line) in _unwrapped(result.stdout)
    assert "database.upgrade" in _ids(plan), "a warning, the upgrade goes on"


@pytest.mark.parametrize("vault", ["young", "before-the-product", "with-status-file", "install"])
def test_dry_run_trial_warning_only_when_it_applies(
    engine: str, tmp_path: Path, vault: str
) -> None:
    """No warning for days younger than 14 days, for days before the product's epoch (the
    product ignores them too), when a status file says what the licence state is, or on a
    first installation. The script counts the 14 days from its own site day: when midnight in
    Istanbul falls between writing the young day and the script's run, that day is 15 days old
    there (seen on #279), so such a run is made once more, in a fresh folder."""
    for attempt in range(2):
        root = tmp_path / f"attempt-{attempt}"
        today = site_today()
        bundle = make_fake_bundle(root) if vault == "install" else _upgrade_setup(root)
        if vault == "young":
            write_vault_day(root, today - timedelta(days=14))
        elif vault == "before-the-product":
            write_vault_day(root, date(2025, 12, 31))
        else:
            write_vault_day(root, today - timedelta(days=60))
        if vault == "with-status-file":
            write_license_status(root, "trial_expired", None)
        _, plan = dry_run(engine, root, bundle, *([] if vault == "install" else ["-Upgrade"]))
        if site_today() == today:
            break
    check = _license_check(plan)
    assert check["status"] == "info", check
    assert check["text"] == NO_LICENCE_TEXT


def test_trial_over_warning_gives_only_steps_a_pre_licensing_installation_can_take() -> None:
    """The warning is mostly read when upgrading from a version without licensing: that version
    has no request-code command and no installation id before the migration, so the warning
    sends the operator to the licence page after the upgrade instead of to -LicenseFile. Its
    "7 days" is the worker's own default window: usage.reattribute rebuilds a day without rollups
    once usage_analytics is on again. The installation may have changed usage.auto_rebuild_days
    (even to 0), so the text names the setting and says "default", and sends older days to the
    Usage page's rebuild action by its label in each language."""
    from arcilogger_db.settings import DEFAULT_SETTINGS, INTEGER_RANGES
    from arcilogger_worker.usage import jobs

    turkish, english = TRIAL_OVER_WARNING
    assert "-LicenseFile" not in turkish + english
    assert "Ayarlar → Lisans" in turkish
    assert "Settings → Licence" in english
    assert "5651 işlevleri etkilenmez" in turkish
    assert "5651 functions are not affected" in english
    days = DEFAULT_SETTINGS["usage.auto_rebuild_days"]
    assert f"(varsayılan {days} gün, usage.auto_rebuild_days)" in turkish
    assert f"({days} by default, usage.auto_rebuild_days)" in english
    assert INTEGER_RANGES["usage.auto_rebuild_days"][0] == 0, "configurable, hence 'default'"
    locales = REPO / "web" / "src" / "locales"
    for name, text in (("tr", turkish), ("en", english)):
        usage = json.loads((locales / f"{name}.json").read_text("utf-8"))["usage"]
        action = usage["rebuild"]["action"].rstrip("…")
        assert f"{action} " in text, (name, action)
    assert "Kullanım sayfasındaki Yeniden hesapla" in turkish
    assert "Recompute on the Usage page" in english
    assert 'return "missing" if _has_traffic(session, day)' in inspect.getsource(jobs.stale_reason)
    assert "window = settings.auto_rebuild_days" in inspect.getsource(jobs.reattribute)
    service = (REPO / "worker" / "src" / "arcilogger_worker" / "service.py").read_text("utf-8")
    reattribute = _between(service, 'Job(\n            "usage.reattribute"', "),")
    assert "module=USAGE_MODULE" in reattribute, "it runs again once the module is licensed"
    # The script's single-quoted strings, as the test above reads them from the plan.
    preflight = _function(INSTALL_SCRIPT.read_text(encoding="utf-8-sig"), "Invoke-LicensePreflight")
    for line in TRIAL_OVER_WARNING:
        assert "'" + line.replace("'", "''") + "'" in preflight
    assert "Add-Check 'license' 'warn' $warning" in preflight, "a warning, never a refusal"


def test_dry_run_license_file_without_database_step_is_a_warning(
    engine: str, tmp_path: Path
) -> None:
    """-SkipDatabase: the licence cannot be installed; the command to run later is printed."""
    bundle = make_fake_bundle(tmp_path)
    lic = write_license_file(tmp_path / "in" / "customer.lic")
    result, plan = dry_run(engine, tmp_path, bundle, "-SkipDatabase", "-LicenseFile", str(lic))
    assert_dry_run_exit(result, plan)
    step = _items(plan)["license.install"]
    assert step["status"] == "skipped"
    warning = next(w for w in plan["warnings"] if w.startswith("Lisans dosyası yüklenmedi"))
    assert "(-SkipDatabase)" in warning
    assert f' license install "{lic}" --config "' in warning
    assert _unwrapped(warning) in _unwrapped(result.stdout.replace("WARNING: ", ""))


@pytest.mark.parametrize("mode", ["-Uninstall", "-Rollback"])
@pytest.mark.parametrize("option", ["-LicenseFile", "-AllowUncoveredUpgrade"])
def test_license_options_only_for_install_and_upgrade(
    engine: str, tmp_path: Path, mode: str, option: str
) -> None:
    bundle = make_fake_bundle(tmp_path)
    extra = (
        [option, str(write_license_file(tmp_path / "x.lic"))]
        if option == "-LicenseFile"
        else [option]
    )
    result, plan = dry_run(engine, tmp_path, bundle, mode, *extra)
    assert result.returncode == 2
    assert plan["items"] == []
    assert "[only for an installation or an upgrade]" in result.stdout


def test_dry_run_repair_of_the_installed_bundle_only_warns(engine: str, tmp_path: Path) -> None:
    """Running the installed bundle again (a repair) installs no newer version: an uncovered
    status only warns, so the services and tasks of the running version can always be repaired."""
    bundle = make_fake_bundle(tmp_path)
    fingerprint = sha256_bytes((bundle / "SHA256SUMS").read_bytes())
    write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", fingerprint)
    write_license_status(tmp_path, "version_not_covered", "2026-10-19")
    result, plan = dry_run(engine, tmp_path, bundle)
    assert_dry_run_exit(result, plan)
    assert "program.keep" in _ids(plan)
    check = _license_check(plan)
    assert check["status"] == "warn"
    assert check["text"].splitlines()[:2] == refusal_lines(
        "9.9.9", BUNDLE_RELEASE_DATE, "2026-10-19"
    )
    assert "[the same bundle is installed: repair only]" in check["text"]
    # The same with -Upgrade -Force (the installed bundle once more).
    _, plan = dry_run(engine, tmp_path, bundle, "-Upgrade", "-Force")
    assert plan["mode"] == "upgrade"
    assert _license_check(plan)["status"] == "warn"
    # A different (newer) bundle over it is refused.
    newer = tmp_path / "newer"
    newer.mkdir()
    result, plan = dry_run(engine, tmp_path, make_fake_bundle(newer, version="9.9.10"), "-Upgrade")
    assert result.returncode == 2
    assert _license_check(plan)["status"] == "fail"


# The helper module's licence functions (contract 9.3), checked without Windows.

_LICENSE_PROBE_SCRIPT = r"""
param([string]$ModulePath, [string]$InputPath, [string]$OutputPath, [string]$Python)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
Import-Module $ModulePath -Force
$in = [System.IO.File]::ReadAllText($InputPath) | ConvertFrom-Json
$out = [ordered]@{}

function Invoke-Case([scriptblock]$Action) {
    try { [ordered]@{ ok = $true; value = (& $Action); error = $null } }
    catch { [ordered]@{ ok = $false; value = $null; error = $_.Exception.Message } }
}

$cases = [ordered]@{}
foreach ($property in $in.license_files.PSObject.Properties) {
    $path = $property.Value
    $cases[$property.Name] = Invoke-Case { Read-ArciLicenseFile -Path $path }
}
$out['license_files'] = $cases
$cases = [ordered]@{}
foreach ($property in $in.status_files.PSObject.Properties) {
    $path = $property.Value
    $cases[$property.Name] = Invoke-Case { Read-ArciLicenseStatus -Path $path }
}
$out['status_files'] = $cases
$out['covers'] = @(foreach ($pair in $in.covers) {
        Invoke-Case {
            Test-ArciMaintenanceCovers -ReleaseDate $pair[0] -MaintenanceUntil $pair[1] `
                -Version '1.2.3'
        }
    })
$out['release_dates'] = @(foreach ($text in $in.init_texts) {
        Invoke-Case { Get-ArciProductReleaseDate -InitText $text }
    })
$out['oldest'] = @(foreach ($vault in $in.vaults) { Get-ArciOldestVaultDay -VaultPath $vault })
$culture = [System.Globalization.CultureInfo]::InvariantCulture
$styles = [System.Globalization.DateTimeStyles]'AssumeUniversal, AdjustToUniversal'
$out['site_today'] = @(foreach ($text in $in.utc_times) {
        $utc = [DateTime]::ParseExact($text, 'yyyy-MM-dd HH:mm:ss', $culture, $styles)
        Get-ArciSiteToday -UtcNow $utc
    })
$out['days_between'] = @(foreach ($pair in $in.days_between) {
        Get-ArciDaysBetween -From $pair[0] -To $pair[1]
    })
$wheels = [ordered]@{}
foreach ($property in $in.wheels.PSObject.Properties) {
    # Assigned first, as Build-ArciBundle.ps1 does: the list comes back as one object.
    $problems = Get-ArciWheelTestHelpers -WheelDirectory $property.Value
    $wheels[$property.Name] = $problems
}
$out['wheels'] = $wheels
$clock = [System.Diagnostics.Stopwatch]::StartNew()
$out['timeout'] = Invoke-Case {
    $sleep = @('-I', '-c', 'import time; time.sleep(60)')
    Invoke-ArciProcess -FilePath $Python -ArgumentList $sleep -TimeoutSeconds 1 -AllowFailure
}
$out['timeout_seconds'] = $clock.Elapsed.TotalSeconds
$print = @('-I', '-c', 'print("ARCIREQ1-ABCDE")')
$quick = Invoke-ArciProcess -FilePath $Python -ArgumentList $print -TimeoutSeconds 60
$out['quick'] = $quick.StdOut.Trim()
$utf8 = New-Object System.Text.UTF8Encoding -ArgumentList $false
[System.IO.File]::WriteAllText($OutputPath, ($out | ConvertTo-Json -Depth 8), $utf8)
"""


def _wheel(folder: Path, name: str, *members: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(folder / name, "w") as wheel:
        for member in members:
            wheel.writestr(member, "")


@pytest.fixture
def license_probe(engine: str, tmp_path: Path) -> dict[str, Any]:
    files = tmp_path / "licenses"
    files.mkdir()
    licence_cases: dict[str, Any] = {
        "valid": license_document(),
        "valid_until": license_document(valid_until="2027-01-31"),
        "no_payload": {"signature": {}},
        "missing_date": license_document(drop=("maintenance_until",)),
        "bad_date": license_document(maintenance_until="2027-02-30"),
        "datetime_date": license_document(maintenance_until="2027-10-20T00:00:00Z"),
        "number_date": license_document(maintenance_until=20271020),
        "missing_valid_until": license_document(drop=("valid_until",)),
        "bad_valid_until": license_document(valid_until="soon"),
        "bad_id": license_document(license_id="ARCI-L-2026-1"),
        "lowercase_id": license_document(license_id=LICENSE_ID.lower()),
        "no_id": license_document(drop=("license_id",)),
    }
    paths = {
        name: str(write_license_file(files / f"{name}.lic", doc))
        for name, doc in licence_cases.items()
    }
    paths["bom"] = str(write_license_file(files / "bom.lic", license_document(), bom=True))
    # Exactly the limit is accepted, one byte more is not (contract 2.1: at most 65,536 bytes).
    base = (json.dumps(license_document(), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (files / "limit.lic").write_bytes(base[:-2] + b" " * (65_536 - len(base)) + base[-2:])
    (files / "over.lic").write_bytes(base[:-2] + b" " * (65_537 - len(base)) + base[-2:])
    (files / "not_json.lic").write_text("not a licence", encoding="utf-8")
    (files / "array.lic").write_text("[1, 2]", encoding="utf-8")
    (files / "empty.lic").write_bytes(b"")
    (files / "not_utf8.lic").write_bytes(b'{"payload": "\xff\xfe"}')
    for name in ("limit", "over", "not_json", "array", "empty", "not_utf8"):
        paths[name] = str(files / f"{name}.lic")
    paths["missing"] = str(files / "missing.lic")
    states = tmp_path / "states"
    states.mkdir()
    status_cases = {
        "licensed": status_document("licensed", "2027-10-20"),
        "not_covered": status_document("version_not_covered", "2026-09-30"),
        "trial": status_document("trial", None),
        "wrong_schema": status_document(
            "licensed", "2027-10-20", schema="arcilogger.license-status/2"
        ),
        "licensed_without_date": status_document("licensed", None),
        "bad_date": status_document("licensed", "20.10.2027"),
        "bad_status": status_document("Licensed", "2027-10-20"),
    }
    status_paths = {}
    for name, doc in status_cases.items():
        (states / f"{name}.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        status_paths[name] = str(states / f"{name}.json")
    (states / "bom.json").write_bytes(BOM + json.dumps(status_cases["licensed"]).encode())
    (states / "damaged.json").write_text(
        '{"schema": "arcilogger.license-status/1", ', encoding="utf-8"
    )
    status_paths.update(bom=str(states / "bom.json"), damaged=str(states / "damaged.json"))
    status_paths["missing"] = str(states / "missing.json")
    vault = tmp_path / "vault"
    for relative in (
        "2026/10/01/manifest-2026-10-01.json",
        "2026/09/15/manifest-2026-09-15.json",
        "2025/12/31/manifest-2025-12-31.json",  # before the product's epoch: ignored
        "2026/06/31/manifest-2026-06-31.json",  # no such day
        "2026/07/02/manifest-2026-07-02.json.zd",  # a token without its manifest
        "2026/07/03/notes.json",
        "2026/7/04/manifest-2026-07-04.json",  # not the sealer's folder layout
        "deletions/2026/01/01/manifest-2026-01-01.json",
    ):
        (vault / relative).parent.mkdir(parents=True, exist_ok=True)
        (vault / relative).write_text("{}", encoding="utf-8")
    (tmp_path / "empty-vault").mkdir()
    wheels = tmp_path / "wheels"
    core = "arcilogger_core-0.1.0-py3-none-any.whl"
    db = "arcilogger_db-0.1.0-py3-none-any.whl"
    _wheel(
        wheels / "clean", core, "arcilogger_core/__init__.py", "arcilogger_core/license/state.py"
    )
    _wheel(wheels / "clean", db, "arcilogger_db/__init__.py", "arcilogger_db/licensing.py")
    _wheel(wheels / "core-helper", core, "arcilogger_core/license/testing.py")
    _wheel(wheels / "core-helper", db, "arcilogger_db/__init__.py")
    _wheel(wheels / "db-plugin", core, "arcilogger_core/__init__.py")
    _wheel(wheels / "db-plugin", db, "arcilogger_db/pytest_plugin.py")
    _wheel(wheels / "no-db", core, "arcilogger_core/__init__.py")
    document = {
        "license_files": paths,
        "status_files": status_paths,
        "covers": [
            ["2026-10-20", "2026-10-21"],
            ["2026-10-20", "2026-10-20"],
            ["2026-10-21", "2026-10-20"],
            ["2026-10-20", "2026-13-01"],
            ["20.10.2026", "2027-10-20"],
        ],
        "init_texts": [
            '__version__ = "0.1.0"\nRELEASE_DATE: Final = "2026-10-20"\n',
            '__version__ = "0.1.0"\r\nRELEASE_DATE: Final = "2026-10-21"\r\n',
            '__version__ = "0.1.0"\n',
            'RELEASE_DATE = "2026-10-20"\n',
            '    RELEASE_DATE: Final = "2026-10-20"\n',
            'RELEASE_DATE: Final = "2026-02-30"\n',
        ],
        "vaults": [str(vault), str(tmp_path / "empty-vault"), str(tmp_path / "no-vault")],
        "utc_times": ["2026-10-20 20:59:59", "2026-10-20 21:00:00", "2026-12-31 22:30:00"],
        "days_between": [
            ["2026-10-01", "2026-10-20"],
            ["2026-10-20", "2026-10-01"],
            ["2026-02-28", "2026-03-01"],
        ],
        "wheels": {
            name: str(wheels / name) for name in ("clean", "core-helper", "db-plugin", "no-db")
        },
    }
    input_path = tmp_path / "license-input.json"
    input_path.write_text(json.dumps(document), encoding="utf-8")
    output = tmp_path / "license-output.json"
    script = write_script(tmp_path / "license-probe.ps1", _LICENSE_PROBE_SCRIPT)
    result = run_powershell(
        engine,
        script,
        "-ModulePath",
        str(MODULE),
        "-InputPath",
        str(input_path),
        "-OutputPath",
        str(output),
        "-Python",
        sys.executable,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report: dict[str, Any] = read_json(output)
    return report


def test_module_reads_the_license_file_without_python(license_probe: dict[str, Any]) -> None:
    cases = license_probe["license_files"]
    expected = {"LicenseId": LICENSE_ID, "MaintenanceUntil": "2027-10-20", "ValidUntil": None}
    for name in ("valid", "bom", "limit"):
        assert cases[name]["ok"] is True, (name, cases[name])
        value = cases[name]["value"]
        assert {key: value[key] for key in expected} == expected, name
    assert cases["limit"]["value"]["Size"] == 65_536
    assert cases["valid_until"]["value"]["ValidUntil"] == "2027-01-31"
    refused = {
        "missing": "dosya yok [file not found]",
        "over": "dosya çok büyük: 65537 bayt, en çok 65536",
        "not_json": "JSON değil [not JSON]",
        "array": "JSON nesnesi değil [not a JSON object]",
        "empty": "dosya boş [file empty]",
        "not_utf8": "UTF-8 değil [not UTF-8]",
        "no_payload": "payload nesnesi yok [no payload object]",
        "missing_date": "payload.maintenance_until",
        "bad_date": "payload.maintenance_until",
        "datetime_date": "payload.maintenance_until",
        "number_date": "payload.maintenance_until",
        "missing_valid_until": "payload.valid_until yok [missing]",
        "bad_valid_until": "payload.valid_until null ya da",
        "bad_id": "payload.license_id",
        "lowercase_id": "payload.license_id",
        "no_id": "payload.license_id",
    }
    for name, reason in refused.items():
        assert cases[name]["ok"] is False, (name, cases[name])
        assert reason in cases[name]["error"], (name, cases[name]["error"])


def test_module_reads_the_license_status_file(license_probe: dict[str, Any]) -> None:
    cases = license_probe["status_files"]
    for name in ("licensed", "bom"):
        value = cases[name]["value"]
        assert value == {
            "Status": "licensed",
            "MaintenanceUntil": "2027-10-20",
            "LicenseId": LICENSE_ID,
            "Licensee": "Örnek A.Ş.",
            "Version": "9.9.9",
            "ReleaseDate": "2026-10-01",
        }, name
    assert cases["not_covered"]["value"]["Status"] == "version_not_covered"
    assert cases["not_covered"]["value"]["MaintenanceUntil"] == "2026-09-30"
    assert cases["trial"]["value"]["Status"] == "trial"
    assert cases["trial"]["value"]["MaintenanceUntil"] is None
    assert cases["missing"] == {"ok": True, "value": None, "error": None}
    for name in ("damaged", "wrong_schema", "licensed_without_date", "bad_date", "bad_status"):
        assert cases[name]["ok"] is False, (name, cases[name])
    assert "arcilogger.license-status/1" in cases["wrong_schema"]["error"]


def test_module_compares_release_and_maintenance_dates(license_probe: dict[str, Any]) -> None:
    before, same, after, bad_until, bad_release = license_probe["covers"]
    assert before["value"]["Covered"] is True
    assert same["value"]["Covered"] is True, "maintenance_until is inclusive"
    assert after["value"]["Covered"] is False
    assert after["value"]["Text"].splitlines() == refusal_lines("1.2.3", "2026-10-21", "2026-10-20")
    assert "kapsanıyor" in same["value"]["Text"]
    assert bad_until["ok"] is False
    assert bad_release["ok"] is False


def test_module_reads_the_release_date_line(license_probe: dict[str, Any]) -> None:
    ok, crlf, missing, untyped, indented, impossible = license_probe["release_dates"]
    assert ok["value"] == "2026-10-20"
    assert crlf["value"] == "2026-10-21"
    for case in (missing, untyped, indented, impossible):
        assert case["ok"] is False, case
        assert "RELEASE_DATE" in case["error"]


def test_module_finds_the_oldest_sealed_day_by_path_name(license_probe: dict[str, Any]) -> None:
    assert license_probe["oldest"] == ["2026-09-15", None, None]
    assert license_probe["site_today"] == ["2026-10-20", "2026-10-21", "2027-01-01"]
    assert license_probe["days_between"] == [19, -19, 1]


def test_module_finds_test_helpers_in_the_bundle_wheels(license_probe: dict[str, Any]) -> None:
    """D-T9b: Build-ArciBundle.ps1 refuses wheels that would ship the licence test helpers."""
    wheels = license_probe["wheels"]
    assert wheels["clean"] == []
    assert wheels["core-helper"] == [
        "arcilogger_core-0.1.0-py3-none-any.whl: arcilogger_core/license/testing.py"
    ]
    assert wheels["db-plugin"] == [
        "arcilogger_db-0.1.0-py3-none-any.whl: arcilogger_db/pytest_plugin.py"
    ]
    assert wheels["no-db"] == ["wheel yok [missing]: arcilogger_db-*.whl"]


def test_module_process_runner_stops_a_program_that_runs_too_long(
    license_probe: dict[str, Any],
) -> None:
    timeout = license_probe["timeout"]
    assert timeout["ok"] is False, "a time limit throws, also with -AllowFailure"
    assert "[did not finish within 1 s, stopped]" in timeout["error"]
    assert license_probe["timeout_seconds"] < 30
    assert license_probe["quick"] == "ARCIREQ1-ABCDE"


def test_build_writes_the_release_date_and_checks_the_wheels() -> None:
    """Contract 9.2: release_date (RELEASE_DATE, not the build clock) beside version in the
    manifest; the built wheels are checked for the test helpers right after they are built."""
    build = (INSTALLER / "Build-ArciBundle.ps1").read_text(encoding="utf-8-sig")
    module = MODULE.read_text(encoding="utf-8-sig")
    assert "$releaseDate = Get-ProductReleaseDate" in build
    assert "Get-ArciProductReleaseDate -InitText $init" in build
    assert "core\\src\\arcilogger_core\\__init__.py" in _function(build, "Get-ProductReleaseDate")
    assert """'(?m)^RELEASE_DATE: Final = "(?<d>\\d{4}-\\d{2}-\\d{2})"'""" in module
    manifest = build[build.index("$manifest = [pscustomobject]@{") :]
    manifest = manifest[: manifest.index("\n}")]
    assert re.search(r"(?m)^\s+version\s+= \$version$", manifest)
    assert re.search(r"(?m)^\s+release_date\s+= \$releaseDate$", manifest)
    built = build.index("'build', '--all-packages', '--wheel'")
    check = build.index("Get-ArciWheelTestHelpers -WheelDirectory $appWheels")
    assert built < check < build.index("'export', '--frozen'")
    assert "if ($shipped.Count -gt 0) { throw" in build
    # The installer copies it into VERSION.json.
    installer = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    record = installer[installer.index("Invoke-Step 'version.write'") :]
    record = record[: record.index("'VERSION.json'")]
    assert re.search(r"release_date\s*=\s*\$script:ReleaseDate", record), record


def test_bundle_never_ships_the_license_issuer() -> None:
    """D-T9: tools\\license-issuer (the owner's signing tool) has no step in the bundle."""
    for path in (INSTALLER / "Build-ArciBundle.ps1", INSTALL_SCRIPT, INSTALLER / "ARCILOGGER.iss"):
        text = path.read_bytes().decode("utf-8-sig").lower()
        assert "license-issuer" not in text, path.name
        assert "licence-issuer" not in text, path.name
    build = (INSTALLER / "Build-ArciBundle.ps1").read_text(encoding="utf-8-sig")
    sources = re.findall(r"Join-Path \$(?:RepoRoot|Windows) '([^']+)'", build)
    assert sources, "the build's sources are found"
    # The one build tool of tools\: run by the shipped Python to write the third-party notices
    # (tools\release, standard library only), never copied into the bundle.
    notices_tool = "tools\\release\\third_party_notices.py"
    assert not [s for s in sources if s.lower().split("\\")[0] == "tools" and s != notices_tool], (
        sources
    )
    for use in re.finditer(re.escape(f"(Join-Path $RepoRoot '{notices_tool}')"), build):
        line_start = build.rindex("\n", 0, use.start()) + 1
        assert build[line_start : use.start()] == "    '-I', ", "only run: python -I <tool>"
        assert build[:line_start].endswith(
            "Invoke-ArciExe -FilePath $buildPython -ArgumentList @(\n"
        )


def test_next_steps_show_the_request_code_and_the_licensor() -> None:
    """Contract 9.4: step 6 runs "arcilogger-db license request-code" and names the licensor."""
    steps = _function(INSTALL_SCRIPT.read_text(encoding="utf-8-sig"), "Show-NextSteps")
    assert "@('request-code')" in steps
    assert "@('status', '--json')" in steps
    assert "-TimeoutSeconds 5" in steps
    assert 'license request-code --config "{1}"' in steps
    assert "arman@khadangan.com" in steps
    assert "6. Lisans [licence]" in steps
    invoke = _function(INSTALL_SCRIPT.read_text(encoding="utf-8-sig"), "Invoke-DbLicense")
    assert "(@('license') + $ArgumentList + @('--config', $ConfigPath))" in invoke


def test_license_parameters_are_declared() -> None:
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    block = script[script.index("param(") : script.index("\n)\n")]
    assert re.search(r"(?m)^\s+\[string\]\$LicenseFile,$", block)
    assert re.search(r"(?m)^\s+\[switch\]\$AllowUncoveredUpgrade,$", block)


# --- installer recovery, simulated ---------------------------------------------------------------
#
# The installer is dot-sourced (it then only defines its functions) and its real upgrade, repair,
# rollback, uninstall and recovery functions run against simulated Windows services and
# scheduled tasks, with real folders in a temporary directory. Failures are injected where they
# happen on a real server: a folder Windows refuses to move, a failed program installation, a
# failed schema migration, a failed task registration.

_SIM_SCRIPT = r"""
param([string]$Installer, [string]$Base, [string]$Scenario, [string]$OutputPath)
$ErrorActionPreference = 'Stop'

$program = Join-Path $Base 'program/ARCILOGGER'
$programData = Join-Path $Base 'programdata/ARCILOGGER'
$dataRoot = Join-Path $Base 'data/ARCILOGGER'
$executables = @{
    ArciCollector = 'venv/Scripts/arcilogger-collector.exe'
    ArciIngest    = 'venv/Scripts/arcilogger-ingest.exe'
    ArciApi       = 'venv/Scripts/arcilogger-api.exe'
    ArciWorker    = 'venv/Scripts/arcilogger-worker.exe'
    ArciWeb       = 'caddy/caddy.exe'
    ArciAdmin     = 'venv/Scripts/python.exe'
}
# The versions installed before the run come from before the browser administration (no
# ArciAdmin); the bundle's version (Install-ProgramFiles below) has it.
$oldServices = @('ArciCollector', 'ArciIngest', 'ArciApi', 'ArciWorker', 'ArciWeb')

function Write-Text([string]$Path, [string]$Text) { [System.IO.File]::WriteAllText($Path, $Text) }

function New-FakeProgram {
    # -InstallPath: the program folder its service definitions name (the installer fills in
    # {{INSTALL_DIR}}), also for a version kept aside as .previous.
    # -Revisions: the Alembic revision files of its arcilogger_db where pip installs the wheel,
    # oldest first (issue #122); none: no migrations folder.
    param(
        [string]$Folder, [string]$Version, [string]$Fingerprint, [switch]$Partial,
        [string[]]$Services = @($executables.Keys), [string]$InstallPath = $Folder,
        [string[]]$Revisions = @()
    )
    foreach ($sub in @('services', 'venv/Scripts', 'tasks', 'caddy', 'installer')) {
        [void](New-Item -ItemType Directory -Path (Join-Path $Folder $sub) -Force)
    }
    $record = @{ product = 'ARCILOGGER'; version = $Version; fingerprint = $Fingerprint }
    $file = if ($Partial) { 'INSTALL-IN-PROGRESS.json' } else { 'VERSION.json' }
    Write-Text (Join-Path $Folder $file) ($record | ConvertTo-Json)
    foreach ($exe in @('arcilogger-core', 'arcilogger-db', 'python')) {
        Write-Text (Join-Path $Folder "venv/Scripts/$exe.exe") 'stub'
    }
    foreach ($name in $Services) {
        Write-Text (Join-Path $Folder $executables[$name]) 'stub'
        Write-Text (Join-Path $Folder "services/$name.exe") 'stub'
        $target = Join-Path $InstallPath $executables[$name]
        $xml = "<service><id>$name</id><executable>$target</executable></service>"
        Write-Text (Join-Path $Folder "services/$name.xml") $xml
    }
    foreach ($task in @('Seal', 'Replica', 'VerifyDaily')) {
        Write-Text (Join-Path $Folder "tasks/$task.xml") '<Task/>'
    }
    Write-Text (Join-Path $Folder 'installer/Install-Arcilogger.ps1') '# stub'
    $versions = Join-Path $Folder 'venv/Lib/site-packages/arcilogger_db/migrations/versions'
    $parent = 'None'
    foreach ($revision in $Revisions) {
        [void](New-Item -ItemType Directory -Path $versions -Force)
        $text = "revision: str = `"$revision`"`ndown_revision: str | None = $parent`n"
        Write-Text (Join-Path $versions "v$revision.py") $text
        $parent = "`"$revision`""
    }
}

function Get-FolderVersion([string]$Folder) {
    foreach ($name in @('VERSION.json', 'INSTALL-IN-PROGRESS.json')) {
        $file = Join-Path $Folder $name
        if (Test-Path -LiteralPath $file) {
            return ([System.IO.File]::ReadAllText($file) | ConvertFrom-Json).version
        }
    }
    $null
}

# --- the installed system before the run ---
$rollback = $Scenario.StartsWith('rollback')
# A rollback leaves a version with ArciAdmin for one from before it. Both have the same schema
# (no downgrade, issue #122), except in the downgrade scenarios: the version before has no
# 0021_db_window, or (rollback-downgrade-unknown) no migrations folder that tells.
$currentServices = $(if ($rollback) { @($executables.Keys) } else { $oldServices })
$schema = @('0001_baseline', '0020_fg_traffic_transip_time', '0021_db_window')
$previousSchema = $schema
if ($Scenario.Contains('downgrade')) { $previousSchema = $schema[0..1] }
if ($Scenario -eq 'rollback-downgrade-unknown') { $previousSchema = @() }
# rollback-moves-* (issue #164): this version has 0022_lease_moves (-lossy: and a later revision
# that is not on the installer's list of lossless downgrades) and the database is at its head;
# the version before ends at 0021_db_window (-0021, -lossy; -at-target: the database is there
# too), at the revision before it (-0020), at this version's head (-0022), or has a 0022 of its
# own (-diverged). Names of the simulation's own: the installer's functions call the stubs below.
$simDatabaseHead = '0021_db_window'
if ($Scenario.StartsWith('rollback-moves')) {
    $schema += '0022_lease_moves'
    if ($Scenario -eq 'rollback-moves-lossy') { $schema += '0023_example' }
    $simDatabaseHead = $schema[-1]
    $previousSchema = $schema[0..2]
    if ($Scenario -eq 'rollback-moves-at-target') { $simDatabaseHead = '0021_db_window' }
    if ($Scenario -eq 'rollback-moves-0020') { $previousSchema = $schema[0..1] }
    if ($Scenario -eq 'rollback-moves-0022') { $previousSchema = $schema }
    if ($Scenario -eq 'rollback-moves-diverged') { $previousSchema = $schema[0..2] + '0022_other' }
}
$simSchemaHead = $schema[-1]
$revisions = $(if ($rollback) { $schema } else { @() })
New-FakeProgram -Folder $program -Version '1.0.0' -Fingerprint ('a' * 64) `
    -Services $currentServices -Revisions $revisions
$uninstall = $Scenario.StartsWith('uninstall')
# rollback-restore-db-only-*: no previous program folder (an upgrade's swap-back put it in
# place), so -Rollback -RestoreDatabase restores the database only.
$databaseOnly = $Scenario.StartsWith('rollback-restore-db-only')
if (($rollback -or $uninstall) -and -not $databaseOnly) {
    $previous = "$program.previous"
    $revisions = $(if ($rollback) { $previousSchema } else { @() })
    New-FakeProgram -Folder $previous -Version '0.9.0' -Fingerprint ('c' * 64) `
        -Services $oldServices -InstallPath $program -Revisions $revisions
}
# The previous version's arcilogger_db as pip installed it (issue #81): with the rollback step's
# module (a version that reads FortiGate DHCP; also with a swap that fails), without it (one from
# before), or the module without the package's __init__.py (undecidable). The other scenarios
# have no such folder.
$previousModules = @{
    'rollback-reads-fortigate-dhcp'      = @('__init__.py', 'lease_rollback.py')
    'rollback-swap-reads-fortigate-dhcp' = @('__init__.py', 'lease_rollback.py')
    'rollback-before-fortigate-dhcp'     = @('__init__.py', 'cli.py')
    'rollback-module-no-package'         = @('lease_rollback.py')
    'rollback-downgrade-usage'           = @('__init__.py', 'lease_rollback.py')
}
if ($previousModules.ContainsKey($Scenario)) {
    $package = Join-Path $previous 'venv/Lib/site-packages/arcilogger_db'
    [void](New-Item -ItemType Directory -Path $package -Force)
    foreach ($name in $previousModules[$Scenario]) {
        Write-Text (Join-Path $package $name) '# stub'
    }
}
if ($uninstall) {
    $failed = "$program.failed-20261012000000"
    New-FakeProgram -Folder $failed -Version '1.1.0' -Fingerprint ('d' * 64) -Partial
    [void](New-Item -ItemType Directory -Path "$program.notes" -Force)
    Write-Text "$program.notes/keep.txt" 'mine'
}
[void](New-Item -ItemType Directory -Path (Join-Path $dataRoot 'vault') -Force)
[void](New-Item -ItemType Directory -Path (Join-Path $programData 'install') -Force)
Write-Text (Join-Path $dataRoot 'vault/sealed.log.gz') 'evidence'
Write-Text (Join-Path $programData 'install/state.json') '{"database_provisioned": true}'
if ($Scenario -eq 'maintenance-unwritable') {
    # A folder where the record of the collector's stops would be: it cannot be written.
    $unwritable = Join-Path $dataRoot 'state/collector-maintenance.jsonl'
    [void](New-Item -ItemType Directory -Path $unwritable -Force)
}
if ($Scenario -eq 'health-port') {
    $toml = "[api]`nhost = `"0.0.0.0`"`nport = 18641`n"
    Write-Text (Join-Path $programData 'arcilogger.toml') $toml
}
if ($Scenario -eq 'next-steps-turktrust') {
    # Read through the Read-ArciTomlFile stand-in below; the next steps read only an existing file.
    $toml = "[tsa]`nprovider = `"turktrust`"`nurl = `"https://zd.turktrust.com.tr/`"`n"
    Write-Text (Join-Path $programData 'arcilogger.toml') $toml
}
if ($Scenario -eq 'next-steps-zamane') {
    $toml = "[tsa]`nprovider = `"zamane`"`nurl = `"http://tzd.kamusm.gov.tr`"`n"
    Write-Text (Join-Path $programData 'arcilogger.toml') $toml
}
if ($Scenario -eq 'uninstall-desktop') {
    # What Set-ArciPower.ps1 recorded on a desktop Windows at the installation.
    Write-Text (Join-Path $programData 'install/power-state.json') '{"schema": 1, "previous": {}}'
}
# uninstall-data*: -Uninstall -RemoveData over a data folder with every kind of ARCILOGGER data,
# PostgreSQL's data directory (db, kept) and a file of the operator's (kept), a backup folder
# outside it ([backup] dir) and a restore's replaced database in install\state.json. On Windows
# the sealed files are locked as arcilogger_core.immutability locks them.
$backupElsewhere = Join-Path $Base 'elsewhere/backups'
if ($Scenario.StartsWith('uninstall-data')) {
    $files = @(
        'spool/fw/2026-11-07.log', 'spool/_audit/2026-11-07.jsonl',
        'vault/2026/11/05/manifest-2026-11-05.json', 'vault/2026/11/06/manifest-2026-11-06.json',
        'vault/2026/11/06/fw.log.gz', 'vault/deletions/anchor.json', 'exports/package.zip',
        'state/seal/2026-11-06.json', 'state/crl/kamusm.crl', 'logs/collector.log',
        'backups/db/arcilogger-20261101-before-1.0.0.dump',
        'backups/scheduled/arcilogger-20261107-014000.dump',
        'db/PG_VERSION', 'notes.txt'
    )
    foreach ($relative in $files) {
        $path = Join-Path $dataRoot $relative
        [void](New-Item -ItemType Directory -Path (Split-Path -Parent $path) -Force)
        Write-Text $path 'x'
    }
    [void](New-Item -ItemType Directory -Path $backupElsewhere -Force)
    Write-Text (Join-Path $backupElsewhere 'arcilogger-20261107-014000.dump') 'dump'
    Write-Text (Join-Path $backupElsewhere 'arcilogger-20261107-014000.dump.json') '{}'
    Write-Text (Join-Path $backupElsewhere 'another-system.dump') 'not ARCILOGGER''s'
    $toml = "site_name = `"Örnek A.Ş.`"`n[backup]`ndir = '$backupElsewhere'`n"
    Write-Text (Join-Path $programData 'arcilogger.toml') $toml
    $recorded = '{"database_provisioned": true, "replaced_databases": [{"name": ' +
    '"arcilogger_replaced_20261104120000", "dump": "x"}, {"name": "Not Valid"}]}'
    Write-Text (Join-Path $programData 'install/state.json') $recorded
    if ($env:OS -eq 'Windows_NT') {
        $day = 'vault/2026/11/06'
        foreach ($sealed in @("$day/fw.log.gz", "$day/manifest-2026-11-06.json")) {
            $path = Join-Path $dataRoot $sealed
            & attrib.exe +R $path
            & icacls.exe $path /deny '*S-1-1-0:(DE,WD,AD,WA,WEA)' | Out-Null
        }
    }
}
# The configuration: as the version installed before the run wrote it, or (rollback) as the
# browser changed it after the upgrade (a source switched off), with the copy that upgrade kept.
$configPath = Join-Path $programData 'arcilogger.toml'
$beforeUpgrade = "site_name = `"Kurum`"`n[[sources]]`nname = `"fw`"`naddress = `"172.20.10.1`"`n"
if ($Scenario -in @('success', 'migration', 'program-files')) {
    Write-Text $configPath $beforeUpgrade
}
if ($rollback) {
    $changed = $beforeUpgrade
    if ($Scenario -eq 'rollback-incompatible' -or $Scenario.StartsWith('rollback-no-copy')) {
        $changed += "enabled = false`n"
    }
    Write-Text $configPath $changed
    $copy = "$configPath.before-upgrade-20261020-101500"
    if (-not $Scenario.StartsWith('rollback-no-copy')) { Write-Text $copy $beforeUpgrade }
    $recorded = @{ database_provisioned = $true; config_before_upgrade = $copy }
    if ($Scenario.EndsWith('-demand')) {
        # What the failed upgrade's migration recorded with the stopped services (below).
        $recorded['pending_database_restore'] = Join-Path $Base 'before-upgrade.dump'
        $recorded['last_failure'] = @{
            operation = 'upgrade'; reason = 'simulated: schema migration failed'
            at = '2026-10-20T10:20:00Z'; database_uncertain = $true; manual_steps = @()
        }
    }
    $recorded = $recorded | ConvertTo-Json
    Write-Text (Join-Path $programData 'install/state.json') $recorded
}
$stubScripts = Join-Path $Base 'stubscripts'
[void](New-Item -ItemType Directory -Path $stubScripts -Force)
$stub = 'param([switch]$Remove, [string]$StateFile) ' +
'[System.IO.File]::WriteAllText((Join-Path $PSScriptRoot "called.txt"), "remove=$Remove")'
Write-Text (Join-Path $stubScripts 'Set-ArciFirewall.ps1') $stub
$powerStub = 'param([switch]$Remove, [string]$StateFile) ' +
'[System.IO.File]::WriteAllText((Join-Path $PSScriptRoot "power.txt"), ' +
'"remove=$Remove state=$StateFile")'
Write-Text (Join-Path $stubScripts 'Set-ArciPower.ps1') $powerStub

$mode = @{}
switch ($Scenario) {
    { $rollback } { $mode['Rollback'] = $true }
    { $uninstall } { $mode['Uninstall'] = $true }
    'repair' { }
    default { $mode['Upgrade'] = $true }
}
# rollback-restore-*: -Rollback -RestoreDatabase -DatabaseDump <dump>, whose restore fails
# after the swap (-db-fails: psql cannot reach the server; -db-cancel: the operator answers H),
# or whose rename committed (-committed-*, below); -db-only-*: without a previous program
# folder, the restore refused or failed as Invoke-PgTool says below (-cancel: the operator
# answers H; -no-dump: the dump given does not exist).
if ($Scenario.StartsWith('rollback-restore-')) {
    $mode['RestoreDatabase'] = $true
    $mode['DatabaseDump'] = Join-Path $Base 'before-upgrade.dump'
    if (-not $Scenario.Contains('-cancel')) { $mode['Force'] = $true }
    if (-not $Scenario.Contains('-no-dump')) { Write-Text $mode['DatabaseDump'] 'PGDMP simulated' }
}
# uninstall-data: the organisation name in other letter case; -wrong-name: another name.
if ($Scenario.StartsWith('uninstall-data')) {
    $mode['RemoveData'] = $true
    $mode['ConfirmRemoveData'] = ' örnek   a.ş. '
    if ($Scenario -eq 'uninstall-data-wrong-name') { $mode['ConfirmRemoveData'] = 'Başka Kurum' }
}
$bundle = Join-Path $Base 'bundle'
$taskWait = if ($Scenario -in @('tasks-busy', 'uninstall-busy-stuck')) { 0 } else { 1 }
. $Installer @mode -InstallDir $program -ProgramDataDir $programData -DataRoot $dataRoot `
    -BundleRoot $bundle -SkipFirewall -SkipTimeSetup -TaskWaitMinutes $taskWait `
    -HealthWaitSeconds 3 -ServerAddress '172.20.20.15'
$ScriptsDir = $stubScripts
# What the preflight found on a desktop Windows (Windows 11, ProductType 1).
if ($Scenario -eq 'desktop-upgrade') { $script:IsClientOs = $true }

$sim = @{
    services = @{}; tasks = @{}; exit = $null; message = $null; error = $null; failed_once = $false
    api_calls = 0; https_calls = 0; api_uri = $null; busy_polls = 0; event = $null
    sql = (New-Object System.Collections.Generic.List[string])
    calls = (New-Object System.Collections.Generic.List[string])
    registered_from = (New-Object System.Collections.Generic.List[string])
    processes = (New-Object System.Collections.Generic.List[object])
    transcript = $null; redirected = $null
}
foreach ($name in $currentServices) {
    $sim.services[$name] = @{
        status = 'Running'; start = 'auto'; account = "NT SERVICE\$name"; version = '1.0.0'
    }
}
# ...-demand: the database services stopped and on manual start, as a failed upgrade's
# migration left them (Complete-FailedChange).
if ($Scenario.EndsWith('-demand')) {
    foreach ($name in @('ArciIngest', 'ArciApi', 'ArciWorker', 'ArciAdmin')) {
        $sim.services[$name].status = 'Stopped'
        $sim.services[$name].start = 'demand'
    }
}
# ...-mixed: ArciIngest started by hand on manual start, ArciApi stopped on manual start,
# ArciWorker still starting at boot (delayed-auto), ArciAdmin running.
if ($Scenario.EndsWith('-mixed')) {
    $sim.services['ArciIngest'].start = 'demand'
    $sim.services['ArciApi'].status = 'Stopped'
    $sim.services['ArciApi'].start = 'demand'
    $sim.services['ArciWorker'].status = 'StartPending'
    $sim.services['ArciWorker'].start = 'delayed-auto'
}
$sim.tasks['Seal'] = 'Ready'
$sim.tasks['Replica'] = 'Disabled'   # switched off by the operator: stays off after a recovery
$sim.tasks['VerifyDaily'] = 'Ready'
# tasks-busy, uninstall-busy-stuck: never finishes in time; uninstall-busy: after a few polls.
if ($Scenario -in @('tasks-busy', 'uninstall-busy-stuck', 'uninstall-busy')) {
    $sim.tasks['Seal'] = 'Running'
}
$fingerprint = if ($Scenario -eq 'repair') { 'a' * 64 } else { 'b' * 64 }
$version = if ($Scenario -eq 'repair') { '1.0.0' } else { '2.0.0' }
$script:BundleInfo = [pscustomobject]@{ Fingerprint = $fingerprint; Files = 1 }
$script:Manifest = [pscustomobject]@{
    version = $version; git_commit = $null; built_at = 'x'; release_date = '2026-10-20'
}
$script:ReleaseDate = '2026-10-20'

# --- simulated Windows ---
# ServiceController.StartType of each sc.exe "start=" value (delayed-auto reads as Automatic).
$startTypes = @{ 'auto' = 'Automatic'; 'delayed-auto' = 'Automatic'; 'demand' = 'Manual' }
function Get-Service {
    param([string]$Name, $ErrorAction)
    if (-not $sim.services.ContainsKey($Name)) { return }
    $service = [pscustomobject]@{
        Name = $Name; Status = $sim.services[$Name].status
        StartType = $startTypes[$sim.services[$Name].start]
    }
    $wait = { param($Status, $Timeout) }
    $service | Add-Member -MemberType ScriptMethod -Name WaitForStatus -Value $wait
    $service
}
function Stop-Service {
    param([string]$Name, [switch]$Force)
    $sim.services[$Name].status = 'Stopped'
    $sim.calls.Add("stop $Name")
}
function Start-Service {
    param([string]$Name)
    $sim.calls.Add("start $Name")
    if ($Scenario.EndsWith('-start-fails') -and $Name -eq 'ArciApi') {
        throw 'simulated: ArciApi did not start'
    }
    $sim.services[$Name].status = 'Running'
    # The collector writes listening_since once its sockets are bound: the installer records it
    # as the end of the stop (state\collector-maintenance.jsonl). collector-silent: a collector
    # that never writes its status file (one that cannot bind its port).
    if ($Name -eq 'ArciCollector' -and $Scenario -ne 'collector-silent') {
        $invariant = [System.Globalization.CultureInfo]::InvariantCulture
        $now = [DateTimeOffset]::UtcNow.ToOffset([TimeSpan]::FromHours(3))
        $status = '{{"started_at": "{0}", "listening_since": "{1}"}}' -f `
            $now.ToString('yyyy-MM-ddTHH:mm:sszzz', $invariant), `
            $now.ToString('yyyy-MM-ddTHH:mm:ss.ffffffzzz', $invariant)
        $statusPath = Join-Path $dataRoot 'state/collector-status.json'
        [void](New-Item -ItemType Directory -Path (Split-Path -Parent $statusPath) -Force)
        Write-Text $statusPath $status
    }
}
function Get-ScheduledTask {
    param([string]$TaskPath, [string]$TaskName, $ErrorAction)
    if ($Scenario -eq 'uninstall-busy' -and $sim.tasks['Seal'] -eq 'Running') {
        # The sealing run ends after a few polls; it had been disabled meanwhile.
        $sim.busy_polls++
        if ($sim.busy_polls -ge 4) {
            $sim.tasks['Seal'] = 'Disabled'
            $sim.calls.Add('seal instance finished')
        }
    }
    foreach ($key in @($sim.tasks.Keys)) {
        if ($TaskName -and $key -ne $TaskName) { continue }
        [pscustomobject]@{ TaskName = $key; State = $sim.tasks[$key] }
    }
}
function Disable-ScheduledTask {
    param([Parameter(ValueFromPipeline = $true)]$InputObject)
    process {
        # A running instance goes on running: disabling only stops new starts.
        $name = $InputObject.TaskName
        if ($sim.tasks[$name] -ne 'Running') { $sim.tasks[$name] = 'Disabled' }
    }
}
function Enable-ScheduledTask {
    param([Parameter(ValueFromPipeline = $true)]$InputObject)
    process { $sim.tasks[$InputObject.TaskName] = 'Ready' }
}
function Unregister-ScheduledTask {
    param([Parameter(ValueFromPipeline = $true)]$InputObject, [switch]$Confirm)
    process {
        # Unregistering does not stop a running instance either.
        $name = $InputObject.TaskName
        $sim.calls.Add(('unregister {0} state={1}' -f $name, $sim.tasks[$name]))
        $sim.tasks.Remove($InputObject.TaskName)
    }
}
function Remove-Item {
    param([string]$LiteralPath, [switch]$Recurse, [switch]$Force, $ErrorAction)
    # A running evidence job holds python.exe and python312.dll of the program folder open.
    $running = @($sim.tasks.Keys | Where-Object { $sim.tasks[$_] -eq 'Running' })
    $programs = Split-Path -Parent $program
    if ($running.Count -gt 0 -and $LiteralPath.StartsWith($programs)) {
        throw ('simulated: python312.dll is in use by {0}' -f ($running -join ', '))
    }
    $sim.calls.Add(('remove {0}' -f (Split-Path -Leaf $LiteralPath)))
    $parameters = @{ LiteralPath = $LiteralPath; Recurse = $Recurse; Force = $Force }
    if ($PSBoundParameters.ContainsKey('ErrorAction')) { $parameters['ErrorAction'] = $ErrorAction }
    Microsoft.PowerShell.Management\Remove-Item @parameters
}
function Invoke-ArciExe {
    param([string]$FilePath, [string[]]$ArgumentList = @())
    $exe = [System.IO.Path]::GetFileName($FilePath)
    $sim.calls.Add(('exe {0} {1}' -f $exe, ($ArgumentList -join ' ')))
    if ($FilePath -eq 'sc.exe') {
        $service = $ArgumentList[1]
        if ($ArgumentList[0] -eq 'delete') { $sim.services.Remove($service) }
        elseif ($ArgumentList[2] -eq 'obj=') { $sim.services[$service].account = $ArgumentList[3] }
        elseif ($ArgumentList[2] -eq 'start=') {
            # ...-start-fails: ArciIngest's start type cannot be set (ArciApi does not start).
            if ($Scenario.EndsWith('-start-fails') -and $service -eq 'ArciIngest') {
                throw 'sc.exe: çıkış kodu 5 [exit code]: simulated'
            }
            $sim.services[$service].start = $ArgumentList[3]
        }
        return
    }
    if ($exe -eq 'arcilogger-db.exe') {
        if ($Scenario -eq 'migration') { throw 'simulated: schema migration failed' }
        return
    }
    if ($ArgumentList -contains 'install') {
        $service = [System.IO.Path]::GetFileNameWithoutExtension($FilePath)
        $folder = Split-Path -Parent (Split-Path -Parent $FilePath)
        $sim.services[$service] = @{
            status = 'Stopped'; start = 'delayed-auto'; account = 'LocalSystem'
            version = (Get-FolderVersion $folder)
        }
    }
}
function Rename-Item {
    param([string]$LiteralPath, [string]$NewName)
    $toPrevious = $NewName.EndsWith('.previous')
    if ($Scenario -eq 'move' -and $LiteralPath -eq $InstallDir -and $toPrevious) {
        throw 'simulated: the folder is in use'
    }
    if ($Scenario.StartsWith('rollback-swap') -and $LiteralPath -eq $PreviousDir) {
        throw 'simulated: the folder is in use'
    }
    $sim.calls.Add(('rename {0} {1}' -f (Split-Path -Leaf $LiteralPath), $NewName))
    Microsoft.PowerShell.Management\Rename-Item -LiteralPath $LiteralPath -NewName $NewName
}
function Register-ArciTaskSet {
    param([string]$Root, [switch]$Replace)
    if ($Scenario -eq 'repair' -and -not $sim.failed_once) {
        $sim.failed_once = $true
        throw 'simulated: task registration failed'
    }
    if ($Replace) { $sim.tasks.Clear() }
    foreach ($xml in Get-ChildItem -LiteralPath (Join-Path $Root 'tasks') -Filter '*.xml') {
        $sim.tasks[$xml.BaseName] = 'Ready'
    }
    $sim.registered_from.Add([string](Get-FolderVersion $Root))
}
function Install-ProgramFiles {
    $partial = $Scenario -eq 'program-files'
    New-FakeProgram -Folder $InstallDir -Version $script:Manifest.version `
        -Fingerprint $script:BundleInfo.Fingerprint -Partial:$partial
    if ($partial) { throw 'simulated: caddy adapt failed' }
}
# A repair writes the service definitions again ([api] and [web] reach ArciWeb.xml that way);
# the fake programs bring their own.
function Install-ServiceDefinitions { $sim.calls.Add('service-definitions') }
function Stop-Installer {
    param([int]$Code, [string]$Message)
    $sim.exit = $Code
    $sim.message = $Message
    throw 'SIMULATED-STOP'
}
function Invoke-ConfigSteps { $sim.calls.Add('config') }
# What the restored program's Python makes of arcilogger.toml: a version from before the browser
# administration refuses enabled = false of a log source (extra="forbid").
function Test-ArciProgramConfig {
    param([string]$Python, [string]$ConfigPath)
    $folder = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $Python))
    $sim.calls.Add(('config-check {0}' -f (Get-FolderVersion $folder)))
    if ([System.IO.File]::ReadAllText($ConfigPath).Contains('enabled = false')) {
        return '1 validation error for Config sources.0.enabled Extra inputs are not permitted'
    }
    $null
}
function Unregister-ArciEventSource { $sim.calls.Add('event source removed'); 'removed' }
function Write-ArciEvent {
    param([int]$Id, [string]$Level, [string]$Message)
    $sim.calls.Add("event $Id $Level")
    $sim.event = $Message
    $true
}
if ($Scenario.StartsWith('uninstall-data')) {
    # psql.exe where the PostgreSQL service names it, and the postgres password given
    # (-PgSuperuserCredential): the removal's query runs through Invoke-PgTool below.
    $script:PgBin = Join-Path $Base 'pgbin'
    [void](New-Item -ItemType Directory -Path $script:PgBin -Force)
    Write-Text (Join-Path $script:PgBin 'psql.exe') 'stub'
    $secret = ConvertTo-SecureString 'x' -AsPlainText -Force
    $script:PgCredential = New-Object System.Management.Automation.PSCredential `
        -ArgumentList 'postgres', $secret
    function Find-PostgresService { $null }
    # The module's own removal (it calls the real Remove-Item), recorded by its path below $Base.
    function Remove-ArciDataFolder {
        param([string]$Path)
        $relative = $Path.Substring($Base.Length).TrimStart([char]92, [char]47)
        $relative = $relative.Replace([char]92, [char]47)
        $sim.calls.Add("remove-data $relative")
        ArciInstall\Remove-ArciDataFolder -Path $Path
    }
    function Remove-ArciBackupDumps {
        param([string]$Path, [switch]$KeepFolder)
        $relative = $Path.Substring($Base.Length).TrimStart([char]92, [char]47)
        $relative = $relative.Replace([char]92, [char]47)
        $sim.calls.Add("remove-dumps $relative keep=$([bool]$KeepFolder)")
        ArciInstall\Remove-ArciBackupDumps -Path $Path -KeepFolder:$KeepFolder
    }
}
function Invoke-AclSteps { $sim.calls.Add('acl') }
# ArciAdmin's entries on arcilogger.toml and secrets.json once more (after a secret was stored).
function Restore-ConfigFileAccess {
    $sim.calls.Add('config file rights')
    $entry = [ordered]@{ exe = 'Set-ArciAclEntry'; arguments = 'arcilogger.toml secrets.json' }
    $sim.processes.Add($entry)
}
function Invoke-DatabaseProvision { $sim.calls.Add('provision') }
if (-not $Scenario.StartsWith('health')) {
    function Invoke-HealthCheck { $sim.calls.Add('health') }
}
# Health check: the API answers after a while, Caddy's leaf certificate a little later.
function Start-Sleep {
    param([int]$Seconds, [int]$Milliseconds)
    [System.Threading.Thread]::Sleep(20)
}
function Invoke-WebRequest {
    param([string]$Uri, [switch]$UseBasicParsing, [int]$TimeoutSec)
    $sim.api_calls++
    $sim.api_uri = $Uri
    if ($Scenario -eq 'health-api-down' -or $sim.api_calls -lt 3) { throw 'simulated: refused' }
    [pscustomobject]@{ Content = '{"status": "ok", "version": "2.0.0"}' }
}
function Test-ArciHttpsHealth {
    param([string]$HostName, [string]$RootCertificatePath)
    $sim.https_calls++
    if ($Scenario -eq 'health-api-down') { return [pscustomobject]@{ Status = 502; Body = '' } }
    if ($sim.https_calls -lt 2) { throw 'simulated: no leaf certificate yet' }
    [pscustomobject]@{ Status = 200; Body = '{"status": "ok"}' }
}
function Test-JavaForZamane { }
# arcilogger.toml as the venv's tomllib would read it (the stub python.exe cannot run).
function Read-ArciTomlFile {
    param([string]$Python, [string]$ConfigPath)
    $config = [pscustomobject]@{ api = [pscustomobject]@{ host = '0.0.0.0'; port = 18641 } }
    if ($Scenario -eq 'next-steps-turktrust') {
        $tsa = [pscustomobject]@{ provider = 'turktrust'; url = 'https://zd.turktrust.com.tr/' }
        $config | Add-Member -NotePropertyName tsa -NotePropertyValue $tsa
    }
    if ($Scenario -eq 'next-steps-zamane') {
        $tsa = [pscustomobject]@{ provider = 'zamane'; url = 'http://tzd.kamusm.gov.tr' }
        $config | Add-Member -NotePropertyName tsa -NotePropertyValue $tsa
    }
    $config
}
function Get-DatabaseSettings {
    [pscustomobject]@{ host = '127.0.0.1'; port = 5432; name = 'arcilogger'; user = 'arcilogger' }
}
function Get-PgCredential {
    $secret = ConvertTo-SecureString 'x' -AsPlainText -Force
    New-Object System.Management.Automation.PSCredential -ArgumentList 'postgres', $secret
}
function Invoke-PgTool {
    param([string]$Tool, [string[]]$ArgumentList, [string]$StdinText, [string[]]$Redact = @())
    $sim.calls.Add("pg $Tool")
    if ($Scenario.StartsWith('uninstall-data') -and $Tool -eq 'psql.exe') {
        # What PostgreSQL 16 answers the removal's query (Get-ArciDatabaseRemovalSql): both
        # databases, the role to drop, its data directory (in the data folder, as the guide has it).
        $sim.sql.Add([string]$StdinText)
        $out = ''
        if ([string]$StdinText -match "'database\|'") {
            $out = "database|arcilogger`ndatabase|arcilogger_replaced_20261104120000`n" +
            "role|arcilogger|drop`ndata_directory|$(Join-Path $dataRoot 'db')`n"
        }
        return [pscustomobject]@{ ExitCode = 0; StdOut = $out; StdErr = '' }
    }
    if ($Scenario -eq 'rollback-restore-db-fails' -and $Tool -eq 'psql.exe') {
        throw ('psql.exe: çıkış kodu 2 [exit code]: connection to server at "127.0.0.1", ' +
            'port 5432 failed')
    }
    if ($databaseOnly -and $Tool -eq 'psql.exe') {
        # As PostgreSQL 16 answers for a TimescaleDB 2.30.2 database of 5 GB (max_wal_size 1 GB)
        # whose data directory's drive Get-ArciDriveFacts reads below; -locale: the database's
        # locale is ICU's; -fails: the connection is lost on the run after CREATE DATABASE (the
        # new database's settings and rights), -pre-restore-fails: on the first change, the
        # current database's timescaledb_pre_restore(), -unreachable: on the first query (the
        # locale's), before any change. The changes are recorded as "sql <change>".
        $sql = [string]$StdinText
        foreach ($change in @('timescaledb_pre_restore', 'CREATE DATABASE', 'RENAME TO')) {
            if ($sql.Contains($change)) { $sim.calls.Add("sql $change") }
        }
        $lost = @{
            'rollback-restore-db-only-fails'             = 'ALTER DATABASE %I SET'
            'rollback-restore-db-only-pre-restore-fails' = 'SELECT timescaledb_pre_restore();'
            'rollback-restore-db-only-unreachable'       = 'datlocprovider'
        }[$Scenario]
        if ($lost -and $sql.Contains($lost)) {
            throw ('psql.exe: çıkış kodu 2 [exit code]: connection to server at "127.0.0.1", ' +
                'port 5432 failed')
        }
        $out = ''
        if ($sql.Contains('datlocprovider')) {
            $out = $(if ($Scenario.Contains('-locale')) { 'i' } else { 'c' })
        }
        elseif ($sql.Contains('pg_database_size')) { $out = '{0}|{1}|D:\ARCILOGGER\db' -f 5GB, 1GB }
        elseif ($sql.Contains('extversion')) { $out = '2.30.2' }
        return [pscustomobject]@{ ExitCode = 0; StdOut = $out; StdErr = '' }
    }
    if ($Tool -eq 'pg_dump.exe') {
        Write-Text $ArgumentList[[array]::IndexOf($ArgumentList, '-f') + 1] 'PGDMP simulated'
    }
}
if ($databaseOnly) {
    # The drive of PostgreSQL's data directory: 1 MB free (-space) or 100 GB.
    function Get-ArciDriveFacts {
        param([string]$Root)
        $free = $(if ($Scenario.Contains('-space')) { 1MB } else { 100GB })
        [pscustomobject]@{
            Root = $Root; DriveType = 'Fixed'; IsReady = $true; DriveFormat = 'NTFS'
            FreeBytes = [int64]$free
        }
    }
}
if ($Scenario.Contains('-cancel')) {
    # The operator answers H (no) at the restore's question.
    function Read-Host {
        param([Parameter(Position = 0)][string]$Prompt)
        $sim.calls.Add(('read-host: {0}' -f $Prompt))
        'H'
    }
}
if ($Scenario.StartsWith('first-install')) {
    # The end of a first installation (after the transcript): a person at the console or not;
    # -zamane: the operator chose Kamu SM (-TimeStampProvider zamane), the others TÜRKTRUST.
    function Test-ArciInteractiveConsole { $Scenario -ne 'first-install-quiet' }
    if ($Scenario.EndsWith('-zamane')) { $script:TimeStampProviderValue = 'zamane' }
    function Read-Host {
        param([Parameter(Position = 0)][string]$Prompt, [switch]$AsSecureString)
        $sim.calls.Add(('read-host secure={0}: {1}' -f [bool]$AsSecureString, $Prompt))
        if ($AsSecureString) {
            return (ConvertTo-SecureString 'kamu-sim-pw-1' -AsPlainText -Force)  # gitleaks:allow
        }
        if ($Prompt -match 'ister misiniz') { return '' }   # Enter: the default answer, yes
        '7654321'
    }
    function Invoke-ArciProcess {
        param([string]$FilePath, [string[]]$ArgumentList, [string]$StdinText,
            [hashtable]$Environment, [string[]]$Redact, [switch]$AllowFailure)
        $record = [ordered]@{
            exe = [System.IO.Path]::GetFileName($FilePath); arguments = ($ArgumentList -join ' ')
            stdin = $StdinText; redact = @($Redact)
        }
        $sim.processes.Add($record)
        $out = '{0} kaydedildi.' -f $ArgumentList[-1]
        $code = 0
        if ($ArgumentList -contains 'setup-token' -and $Scenario -eq 'first-install-admin-exists') {
            # A reinstallation over a kept database: arcilogger-api refuses with exit code 4.
            $out = "Bir yönetici hesabı zaten var; kurulum anahtarı oluşturulmadı.`n" +
            "Kurtarma için: arcilogger-api create-admin`n"
            $code = 4
        }
        elseif ($ArgumentList -contains 'setup-token') {
            $out = "Kurulum anahtarı:`n`n    SIMULATED-SETUP-TOKEN`n`nGeçerlilik: 24 saat.`n"
        }
        elseif ($ArgumentList -contains 'list') { $out = "database.password  (kayıtlı)`n" }
        [pscustomobject]@{ ExitCode = $code; StdOut = $out; StdErr = '' }
    }
}

$licenseScenario = $Scenario.StartsWith('next-steps-licen') -or
    $Scenario.StartsWith('license-install') -or $Scenario -eq 'upgrade-license-refused'
if ($licenseScenario) {
    # A licence file given with -LicenseFile (as the preflight read it), and the answers of
    # "arcilogger-db license ..." (contract 6.8: exit 0 done, 1 refused, 3 database unreachable).
    $LicenseFile = Join-Path $Base 'customer.lic'
    $script:LicenseInfo = [pscustomobject]@{
        LicenseId = 'ARCI-L-20261020-7Q3KX9MD'; MaintenanceUntil = '2027-10-20'; ValidUntil = $null
        Size = 1
    }
    function Invoke-ArciProcess {
        param([string]$FilePath, [string[]]$ArgumentList, [string]$StdinText,
            [hashtable]$Environment, [string[]]$Redact, [switch]$AllowFailure,
            [int]$TimeoutSeconds)
        $exe = [System.IO.Path]::GetFileName($FilePath)
        $sim.processes.Add([ordered]@{
                exe = $exe; arguments = ($ArgumentList -join ' '); timeout = $TimeoutSeconds
                allow_failure = [bool]$AllowFailure
            })
        $sim.calls.Add(('process {0} {1}' -f $exe, ($ArgumentList -join ' ')))
        if ($Scenario.EndsWith('-slow')) {
            $text = '{0}: {1} saniyede bitmedi, durduruldu [did not finish within {1} s, stopped]'
            throw ($text -f $exe, $TimeoutSeconds)
        }
        if ($Scenario.EndsWith('-crash')) {
            throw 'simulated: arcilogger-db.exe could not be started'
        }
        if ($Scenario.EndsWith('-db-down')) {
            $unreachable = "Veritabanına ulaşılamadı.`n[The database cannot be reached.]`n"
            return [pscustomobject]@{ ExitCode = 3; StdOut = ''; StdErr = $unreachable }
        }
        $command = $ArgumentList[1]
        $state = @{
            'next-steps-license-trial' = 'trial'; 'next-steps-license-expired' = 'trial_expired'
            'next-steps-licensed' = 'licensed'; 'next-steps-license-wrong-server' = 'wrong_server'
        }[$Scenario]
        if ($command -eq 'status') {
            $licensee = $(if ($state -eq 'licensed') { '"Örnek A.Ş."' } else { 'null' })
            $json = '{{"status": "{0}", "problem": null, "licensee": {1}}}' -f $state, $licensee
            return [pscustomobject]@{ ExitCode = 0; StdOut = $json; StdErr = '' }
        }
        if ($command -eq 'request-code') {
            $code = "ARCIREQ1-ABCDE-FGHJK-MNPQR-ST`r`n"
            return [pscustomobject]@{ ExitCode = 0; StdOut = $code; StdErr = '' }
        }
        if ($command -eq 'install' -and $Scenario -eq 'license-install-ok') {
            $json = '{"ok": true, "status": {"status": "licensed", "licensee": "Örnek A.Ş."}}'
            return [pscustomobject]@{ ExitCode = 0; StdOut = $json; StdErr = '' }
        }
        $refusal = [ordered]@{
            ok = $false; code = 'license_other_server'
            message_tr = ('Lisans bu sunucu için düzenlenmemiş (bu sunucu: XW68-7K1Z-5FGV-AGT8). ' +
                'Yeni lisans için istek kodunu gönderin.')
            message_en = ('The licence was not issued for this server (this server: ' +
                'XW68-7K1Z-5FGV-AGT8). Send the request code for a new licence.')
            details = [ordered]@{
                server_id = 'XW68-7K1Z-5FGV-AGT8'; allowed = @('AAAA-BBBB-CCCC-DDDD')
            }
        }
        $json = $refusal | ConvertTo-Json -Depth 4
        [pscustomobject]@{ ExitCode = 1; StdOut = $json; StdErr = '' }
    }
}

if ($rollback) {
    # "arcilogger-db leases prepare-rollback" (contract 2.2.1): the count it prints, or (rollback-
    # leases-down) the database cannot be reached; "arcilogger-db upgrade" after a failed swap:
    # the seed's restore, or (...-restore-fails) a database error; "arcilogger-db current": the
    # database at 0021_db_window (rollback-moves-*: as set above), (rollback-downgrade-below) at
    # the revision before it, or (rollback-downgrade-current-down) unreachable; "arcilogger-db
    # schema downgrade --to <revision> --json" (issue #122): its JSON, or a failure
    # (rollback-downgrade-fails: 1, -usage: 2, -db-down: 3), an answer of exit 0 that is not it
    # (-bad-to, -not-json), or a process that could not be started or died without an answer
    # (-crash: Invoke-ArciProcess throws).
    function Invoke-ArciProcess {
        param([string]$FilePath, [string[]]$ArgumentList, [string]$StdinText,
            [hashtable]$Environment, [string[]]$Redact, [switch]$AllowFailure,
            [int]$TimeoutSeconds)
        $exe = [System.IO.Path]::GetFileName($FilePath)
        $sim.calls.Add(('process {0} {1}' -f $exe, ($ArgumentList[0..1] -join ' ')))
        $sim.processes.Add([ordered]@{
                exe = $exe; arguments = ($ArgumentList -join ' '); timeout = $TimeoutSeconds
            })
        if ($Scenario -eq 'rollback-leases-down') {
            $unreachable = "Veritabanına ulaşılamadı.`n[The database cannot be reached.]`n"
            return [pscustomobject]@{ ExitCode = 3; StdOut = ''; StdErr = $unreachable }
        }
        if ($ArgumentList[0] -eq 'current') {
            if ($Scenario -eq 'rollback-downgrade-current-down') {
                $unreachable = "Veritabanına ulaşılamadı.`n[The database cannot be reached.]`n"
                return [pscustomobject]@{ ExitCode = 3; StdOut = ''; StdErr = $unreachable }
            }
            if ($Scenario -eq 'rollback-downgrade-below') {
                $out = "Veritabanı: 0020_fg_traffic_transip_time`nEn yeni   : 0021_db_window`n"
                return [pscustomobject]@{ ExitCode = 1; StdOut = $out; StdErr = '' }
            }
            $out = "Veritabanı: $simDatabaseHead`nEn yeni   : $simSchemaHead`n"
            $code = $(if ($simDatabaseHead -eq $simSchemaHead) { 0 } else { 1 })
            return [pscustomobject]@{ ExitCode = $code; StdOut = $out; StdErr = '' }
        }
        if (($ArgumentList[0..1] -join ' ') -eq 'schema downgrade') {
            if ($Scenario -eq 'rollback-downgrade-crash') {
                throw ('arcilogger-db.exe: işlem yanıtsız sonlandı [the process ended without ' +
                    'an answer]')
            }
            if ($Scenario -eq 'rollback-downgrade-fails') {
                $refused = "Günlük bölümler birleştirilemedi: kilit beklenirken süre doldu.`n" +
                "[The daily partitions could not be merged: lock timeout.]`n"
                return [pscustomobject]@{ ExitCode = 1; StdOut = ''; StdErr = $refused }
            }
            if ($Scenario -eq 'rollback-downgrade-usage') {
                $refused = 'Şema geri alınmadı [schema not downgraded]: bilinmeyen şema sürümü ' +
                "[unknown schema revision]`n"
                return [pscustomobject]@{ ExitCode = 2; StdOut = ''; StdErr = $refused }
            }
            if ($Scenario -eq 'rollback-downgrade-db-down') {
                $unreachable = "Veritabanına ulaşılamadı.`n[The database cannot be reached.]`n"
                return [pscustomobject]@{ ExitCode = 3; StdOut = ''; StdErr = $unreachable }
            }
            if ($Scenario -eq 'rollback-downgrade-not-json') {
                return [pscustomobject]@{ ExitCode = 0; StdOut = "Şema geri alındı`n"; StdErr = '' }
            }
            $to = $ArgumentList[[array]::IndexOf($ArgumentList, '--to') + 1]
            if ($Scenario -eq 'rollback-downgrade-bad-to') { $to = '0021_db_window' }
            $json = '{{"from": "{1}", "to": "{0}", "downgraded": true, ' +
            '"audit_id": 4711, "retention_days": {{"before": 30, "after": 400}}, ' +
            '"upgrade_audit_id": 4710}}'
            if ($Scenario.StartsWith('rollback-moves') -and $to -eq '0021_db_window') {
                # Down to 0021 only 0022's downgrade runs: db.retention_days stays, no entry.
                $json = '{{"from": "{1}", "to": "{0}", "downgraded": true, "audit_id": null, ' +
                '"retention_days": {{"before": 30, "after": 30}}, "upgrade_audit_id": null}}'
            }
            $answer = $json -f $to, $simDatabaseHead
            return [pscustomobject]@{ ExitCode = 0; StdOut = $answer; StdErr = '' }
        }
        if ($ArgumentList[0] -eq 'upgrade') {
            if ($Scenario.EndsWith('-restore-fails')) {
                return [pscustomobject]@{ ExitCode = 1; StdOut = ''; StdErr = "lock timeout`n" }
            }
            $out = 'Geri almadan sonra FortiGate kiraları [FortiGate leases after a rollback]: ' +
            "1.234 yüksek güvene döndü [restored to high], 0 hâlâ düşük güvende [still low]`n"
            return [pscustomobject]@{ ExitCode = 0; StdOut = $out; StdErr = '' }
        }
        $out = 'FortiGate kiraları düşük güvene indirildi [FortiGate leases lowered to low ' +
        "confidence]: 1.234`n"
        [pscustomobject]@{ ExitCode = 0; StdOut = $out; StdErr = '' }
    }
}
# rollback-restore-committed-*: the restore's rename committed (Invoke-DatabaseRestore itself is
# tested on its own below), then (-post-fails) its timescaledb_post_restore() of the database in
# place failed, or (-health-fails) the restore is done and the health check after it fails.
if ($Scenario.StartsWith('rollback-restore-committed')) {
    function Invoke-DatabaseRestore {
        $sim.calls.Add('database restore')
        $script:RestoreDump = $DatabaseDump
        $due = $Scenario -eq 'rollback-restore-committed-post-fails'
        $script:RestoreCommitted = [pscustomobject]@{
            database = 'arcilogger'; replaced = 'arcilogger_replaced_20261104120000'
            host = '127.0.0.1'; port = '5432'; user = 'postgres'; post_restore_due = $due
        }
        if ($due) { throw 'psql.exe: çıkış kodu 3 [exit code]: ERROR: simulated post_restore' }
    }
    if ($Scenario -eq 'rollback-restore-committed-health-fails') {
        function Invoke-HealthCheck { $sim.calls.Add('health'); throw 'simulated: API down' }
    }
}

if ($Scenario.StartsWith('health')) {
    # The self-test (0.4.0 P3) has tests of its own; here it passes and is recorded.
    function Invoke-SelfTest { $sim.calls.Add('selftest'); $true }
    # Caddy's root certificate, as Caddy writes it on its first start.
    [void](New-Item -ItemType Directory -Path (Split-Path -Parent $CaddyRootSource) -Force)
    $rsa = [System.Security.Cryptography.RSA]::Create(2048)
    $request = New-Object System.Security.Cryptography.X509Certificates.CertificateRequest `
        -ArgumentList 'CN=ARCILOGGER test root', $rsa, `
    ([System.Security.Cryptography.HashAlgorithmName]::SHA256), `
    ([System.Security.Cryptography.RSASignaturePadding]::Pkcs1)
    $now = [DateTimeOffset]::UtcNow
    $root = $request.CreateSelfSigned($now.AddDays(-1), $now.AddDays(1))
    $der = $root.Export([System.Security.Cryptography.X509Certificates.X509ContentType]::Cert)
    [System.IO.File]::WriteAllBytes($CaddyRootSource, $der)
}
try {
    switch ($Scenario) {
        'health-slow' { Invoke-HealthCheck }
        'health-api-down' { Invoke-HealthCheck }
        'health-port' { Invoke-HealthCheck }
        'next-steps' { Show-NextSteps }
        'next-steps-turktrust' { Show-NextSteps }
        'next-steps-zamane' { Show-NextSteps }
        # A configuration without [[sources]] (Invoke-SourcesPreflight counted none); the harness
        # runs with -SkipFirewall, the last scenario as if the firewall step had run.
        'next-steps-no-sources' { $script:SourceCount = 0; Show-NextSteps }
        'next-steps-no-sources-firewall' {
            $script:SourceCount = 0
            $SkipFirewall = [switch]$false
            Show-NextSteps
        }
        'next-steps-kept-config' {
            # A new installation over the arcilogger.toml a removal kept: no Python yet, the
            # example sources still commented out. The preflight counts them, the next steps say.
            Microsoft.PowerShell.Management\Remove-Item -LiteralPath $VenvPython
            $kept = "site_name = `"Kurum`"`n#[[sources]]`n#address = `"172.31.255.1`"`n"
            Write-Text $ConfigPath $kept
            Invoke-SourcesPreflight
            Show-NextSteps
        }
        { $_.StartsWith('next-steps-licen') } { Show-NextSteps }
        { $_.StartsWith('license-install') } { Install-LicenseFile }
        'first-install-console' { Complete-FirstInstall }
        'first-install-console-zamane' { Complete-FirstInstall }
        'first-install-quiet' { Complete-FirstInstall }
        'first-install-admin-exists' { Complete-FirstInstall }
        'first-install-captured' {
            # What the operator or a Group Policy may record around the installer: a transcript
            # of the whole session, and the PowerShell streams redirected into a file.
            $outer = Join-Path $Base 'outer-transcript.txt'
            Start-Transcript -LiteralPath $outer | Out-Null
            try { Complete-FirstInstall }
            finally { Stop-Transcript | Out-Null }
            $sim.transcript = [System.IO.File]::ReadAllText($outer)
            $sim.redirected = (Complete-FirstInstall *>&1 | Out-String)
        }
        'repair' { Invoke-Install }
        { $rollback } { Invoke-RollbackMode }
        { $uninstall } { Invoke-UninstallMode }
        default { Invoke-Upgrade }
    }
}
catch {
    if ([string]$_.Exception.Message -ne 'SIMULATED-STOP') {
        $sim.error = '{0} @ {1}' -f $_.Exception.Message, $_.ScriptStackTrace
    }
}

$siblings = @(Get-ChildItem -LiteralPath (Split-Path -Parent $program) -Directory | ForEach-Object {
        [ordered]@{ name = $_.Name; version = (Get-FolderVersion $_.FullName) }
    })
$services = [ordered]@{}
foreach ($key in ($sim.services.Keys | Sort-Object)) { $services[$key] = $sim.services[$key] }
$tasks = [ordered]@{}
foreach ($key in ($sim.tasks.Keys | Sort-Object)) { $tasks[$key] = $sim.tasks[$key] }
$statePath = Join-Path $programData 'install/state.json'
$state = $null
if (Test-Path -LiteralPath $statePath) {
    $state = [System.IO.File]::ReadAllText($statePath) | ConvertFrom-Json
}
$called = Join-Path $stubScripts 'called.txt'
# An explicit $null: Windows PowerShell 5.1 turns an empty $(...) into {} in ConvertTo-Json.
$firewall = $null
if (Test-Path -LiteralPath $called) { $firewall = [System.IO.File]::ReadAllText($called) }
$powerCalled = Join-Path $stubScripts 'power.txt'
$power = $null
if (Test-Path -LiteralPath $powerCalled) { $power = [System.IO.File]::ReadAllText($powerCalled) }
$report = [ordered]@{
    exit = $sim.exit; message = $sim.message; error = $sim.error
    services = $services; tasks = $tasks; folders = $siblings; state = $state
    calls = $sim.calls.ToArray(); registered_from = $sim.registered_from.ToArray()
    processes = $sim.processes.ToArray()
    firewall = $firewall; power = $power
    transcript = $sim.transcript; redirected = $sim.redirected
    data_kept = (Test-Path -LiteralPath (Join-Path $dataRoot 'vault/sealed.log.gz'))
    data_left = $(if (Test-Path -LiteralPath $dataRoot) {
            @(Get-ChildItem -LiteralPath $dataRoot -Force | ForEach-Object { $_.Name } |
                    Sort-Object)
        })
    backup_elsewhere_left = (Test-Path -LiteralPath $backupElsewhere)
    backup_elsewhere_files = @(if (Test-Path -LiteralPath $backupElsewhere) {
            Get-ChildItem -LiteralPath $backupElsewhere -Force | ForEach-Object { $_.Name }
        })
    programdata_left = (Test-Path -LiteralPath $programData)
    event = $sim.event
    sql = $sim.sql.ToArray()
    config = $(if (Test-Path $configPath) { [System.IO.File]::ReadAllText($configPath) })
    config_files = @(if (Test-Path -LiteralPath $programData) {
            Get-ChildItem -LiteralPath $programData -File | ForEach-Object { $_.Name }
        })
    config_kept = (Test-Path -LiteralPath $statePath)
    module_path = $env:PSModulePath
    plan = @($script:Plan.ToArray())
    health = [ordered]@{
        exit_code = $script:ExitCode; warnings = $script:Warnings.ToArray()
        api_calls = $sim.api_calls; https_calls = $sim.https_calls; api_uri = $sim.api_uri
        root_copied = (Test-Path -LiteralPath $CaddyRootCopy)
    }
}
Write-Text $OutputPath ($report | ConvertTo-Json -Depth 8)
"""


def simulate(
    engine: str, tmp_path: Path, scenario: str, env_extra: dict[str, str] | None = None
) -> dict[str, Any]:
    output = tmp_path / "simulation.json"
    script = write_script(tmp_path / "simulate.ps1", _SIM_SCRIPT)
    base = tmp_path / "sim"
    base.mkdir()
    result = run_powershell(
        engine,
        script,
        "-Installer",
        str(INSTALL_SCRIPT),
        "-Base",
        str(base),
        "-Scenario",
        scenario,
        "-OutputPath",
        str(output),
        env_extra=env_extra,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # pwsh has (rarely, on the Linux runner) ended with 0 and no file: show what it printed.
    assert output.exists(), result.stdout + result.stderr
    report: dict[str, Any] = read_json(output)
    assert report["error"] is None, report["error"]
    report["stdout"] = result.stdout
    return report


def _folders(report: dict[str, Any]) -> dict[str, str | None]:
    return {item["name"]: item["version"] for item in report["folders"]}


def _running(report: dict[str, Any]) -> set[str]:
    return {name for name, s in report["services"].items() if s["status"] == "Running"}


#: The services of the versions the harness installed before the run (before the browser
#: administration), and of the bundle's version, which adds the administration agent.
ALL_SERVICES = {"ArciCollector", "ArciIngest", "ArciApi", "ArciWorker", "ArciWeb"}
NEW_SERVICES = ALL_SERVICES | {"ArciAdmin"}


def test_upgrade_succeeds_and_keeps_the_previous_version(engine: str, tmp_path: Path) -> None:
    report = simulate(engine, tmp_path, "success")
    assert report["exit"] is None, report["message"]
    assert _folders(report) == {"ARCILOGGER": "2.0.0", "ARCILOGGER.previous": "1.0.0"}
    assert _running(report) == NEW_SERVICES
    assert {s["version"] for s in report["services"].values()} == {"2.0.0"}
    assert {s["account"] for s in report["services"].values()} == {
        f"NT SERVICE\\{name}" for name in NEW_SERVICES
    }
    assert report["registered_from"] == ["2.0.0"]
    assert report["tasks"] == {"Replica": "Disabled", "Seal": "Ready", "VerifyDaily": "Ready"}
    calls = report["calls"]
    assert calls.index("pg pg_dump.exe") < calls.index("stop ArciCollector"), "backup first"
    migration = next(
        i for i, c in enumerate(calls) if c.startswith("exe arcilogger-db.exe upgrade --config ")
    )
    assert calls[migration].endswith("arcilogger.toml")
    assert migration > max(i for i, c in enumerate(calls) if c.startswith("exe ArciWeb.exe"))
    # The collector and Caddy need no database: they run again before the migration (UDP syslog
    # is lost only while the program is replaced); ingest, API and worker start after it.
    assert calls.index("start ArciCollector") < migration, "collector back before the migration"
    assert calls.index("start ArciWeb") < migration
    for name in ("ArciIngest", "ArciApi", "ArciWorker"):
        assert migration < calls.index(f"start {name}"), f"{name} only on the migrated schema"
    assert calls.count("start ArciCollector") == 1, "a running service is not started again"
    # "secret set database.password" replaces secrets.json after the ACL step: ArciAdmin's
    # entry is put back right after it (contract 2.2).
    assert calls.index("acl") < calls.index("provision") < calls.index("config file rights")
    # ArciAdmin writes the configuration the others load: it starts after all of them.
    starts = [c for c in calls if c.startswith("start ")]
    assert starts[-1] == "start ArciAdmin", starts
    dump = report["state"]["last_dump"]
    assert Path(dump).is_file()
    assert Path(dump).parent == tmp_path / "sim" / "data" / "ARCILOGGER" / "backups" / "db"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1 on Windows only")
def test_upgrade_started_with_powershell_7_modules_in_front(tmp_path: Path) -> None:
    """The installer itself takes PowerShell 7's module folders out of the path it inherited.

    On the CI runner this upgrade stopped at the database backup (exit 2) because
    ConvertTo-SecureString could not be loaded. The harness does not clean the path here: only
    Initialize-ArciModulePath in Install-Arcilogger.ps1 (run when the harness dot-sources it)
    lets the backup and the rest of the upgrade run.
    """
    windows_powershell, pwsh_modules, polluted = _powershell_7_module_path()
    report = simulate(windows_powershell, tmp_path, "success", env_extra={"PSModulePath": polluted})
    after = [entry.rstrip("\\").lower() for entry in report["module_path"].split(os.pathsep)]
    assert str(pwsh_modules).lower() not in after, report["module_path"]
    assert report["exit"] is None, report["message"]
    assert _folders(report) == {"ARCILOGGER": "2.0.0", "ARCILOGGER.previous": "1.0.0"}
    assert _running(report) == NEW_SERVICES


def test_upgrade_failing_in_the_program_files_restores_the_previous_version(
    engine: str, tmp_path: Path
) -> None:
    report = simulate(engine, tmp_path, "program-files")
    assert report["exit"] == 3
    assert "[previous state restored]" in report["message"]
    folders = _folders(report)
    assert folders.pop("ARCILOGGER") == "1.0.0", "the previous version is back in place"
    assert "ARCILOGGER.previous" not in folders
    (failed_name, failed_version), *rest = folders.items()
    assert not rest
    assert failed_name.startswith("ARCILOGGER.failed-")
    assert failed_version == "2.0.0", "the half-installed new version is kept aside"
    assert _running(report) == ALL_SERVICES
    assert {s["version"] for s in report["services"].values()} == {"1.0.0"}
    assert all(s["start"] != "demand" for s in report["services"].values())
    # The paused evidence jobs run again; a job the operator had switched off stays off.
    assert report["tasks"] == {"Replica": "Disabled", "Seal": "Ready", "VerifyDaily": "Ready"}
    assert report["state"]["last_failure"]["operation"] == "upgrade"
    assert report["state"]["last_failure"]["database_uncertain"] is False
    assert report["state"]["pending_database_restore"] is None
    assert report["data_kept"] is True


def test_upgrade_failing_in_the_migration_runs_only_the_evidence_path(
    engine: str, tmp_path: Path
) -> None:
    """The old program never runs against a half-migrated schema; no syslog is lost."""
    report = simulate(engine, tmp_path, "migration")
    assert report["exit"] == 3
    assert "[only collector and web running]" in report["message"]
    folders = _folders(report)
    assert folders.pop("ARCILOGGER") == "1.0.0"
    assert list(folders.values()) == ["2.0.0"]
    assert next(iter(folders)).startswith("ARCILOGGER.failed-")
    services = report["services"]
    assert _running(report) == {"ArciCollector", "ArciWeb"}
    for name in ("ArciIngest", "ArciApi", "ArciWorker"):
        assert services[name]["status"] == "Stopped", name
        assert services[name]["start"] == "demand", "a reboot must not start it either"
    assert {s["version"] for s in services.values()} == {"1.0.0"}
    # The new version's ArciAdmin was registered before the migration; the previous version has
    # no wrapper for it, so it stays removed (Install-ArciServices skips it with a warning).
    assert "ArciAdmin" not in services
    assert "exe sc.exe delete ArciAdmin" in report["calls"]
    assert "ArciAdmin: hizmet sarmalayıcısı bu sürümde yok" in report["stdout"]
    assert "config-check 1.0.0" in report["calls"], "the restored version loads the configuration"

    # The new version had registered its tasks: those of the restored version replace them,
    # and a job the operator had switched off stays off.
    assert report["registered_from"] == ["2.0.0", "1.0.0"]
    assert report["tasks"] == {"Replica": "Disabled", "Seal": "Ready", "VerifyDaily": "Ready"}
    dump = report["state"]["pending_database_restore"]
    assert dump == report["state"]["last_dump"]
    assert Path(dump).is_file()
    assert report["state"]["last_failure"]["database_uncertain"] is True
    assert "-Rollback -RestoreDatabase -DatabaseDump" in report["stdout"]


def test_upgrade_failing_in_the_migration_names_this_versions_installer_for_the_restore(
    engine: str, tmp_path: Path
) -> None:
    """Review of #147 (round 2), as item 1 for a rollback: after the swap-back
    <InstallDir>\\installer\\ holds the previous version's installer, whose -RestoreDatabase
    is pg_restore --clean into the live database (it fails on a schema from 0021_db_window on).
    The printed restore names this version's copy, in the folder the failed version was moved
    to, and says why not the one in the program folder."""
    report = simulate(engine, tmp_path, "migration")
    assert report["exit"] == 3
    (failed,) = [n for n in _folders(report) if n.startswith("ARCILOGGER.failed-")]
    stdout = _unwrapped(report["stdout"])
    retry = re.search(r'-File"([^"]*)"-Rollback-RestoreDatabase-DatabaseDump"([^"]*)"', stdout)
    assert retry is not None, stdout
    program = tmp_path / "sim" / "program"
    assert Path(retry.group(1).replace("\\", "/")) == (
        program / failed / "installer" / "Install-Arcilogger.ps1"
    )
    assert Path(retry.group(2)) == Path(report["state"]["last_dump"])
    installed = str(program / "ARCILOGGER" / "installer").replace("\\", "").replace("/", "")
    shown = stdout.replace("\\", "").replace("/", "")
    assert _unwrapped(NOT_THE_PREVIOUS_INSTALLER.format(installed)) in shown


def test_upgrade_failing_to_move_the_program_folder_changes_nothing(
    engine: str, tmp_path: Path
) -> None:
    report = simulate(engine, tmp_path, "move")
    assert report["exit"] == 3
    assert _folders(report) == {"ARCILOGGER": "1.0.0"}
    assert _running(report) == ALL_SERVICES
    assert not any(call.startswith("exe sc.exe delete") for call in report["calls"])
    assert report["tasks"] == {"Replica": "Disabled", "Seal": "Ready", "VerifyDaily": "Ready"}


def test_upgrade_waiting_too_long_for_a_task_changes_nothing(engine: str, tmp_path: Path) -> None:
    """A sealing run that does not finish in time: the services keep running, nothing moved."""
    report = simulate(engine, tmp_path, "tasks-busy")
    assert report["exit"] == 3
    assert "[previous state restored]" in report["message"]
    assert _folders(report) == {"ARCILOGGER": "1.0.0"}
    assert _running(report) == ALL_SERVICES
    assert not [c for c in report["calls"] if c.startswith(("stop ", "exe sc.exe delete"))]
    assert report["tasks"]["Replica"] == "Disabled"
    assert report["tasks"]["VerifyDaily"] == "Ready", "paused, then enabled again"


def test_repair_failure_brings_the_services_back(engine: str, tmp_path: Path) -> None:
    report = simulate(engine, tmp_path, "repair")
    assert report["exit"] == 3
    assert "[previous state restored]" in report["message"]
    assert _folders(report) == {"ARCILOGGER": "1.0.0"}
    assert _running(report) == ALL_SERVICES
    assert report["registered_from"] == ["1.0.0"], "registered again after the failed attempt"
    assert report["state"]["last_failure"]["operation"] == "repair"
    # The repair wrote the service definitions again, after the old registrations went.
    calls = report["calls"]
    assert calls.index("service-definitions") > calls.index("exe sc.exe delete ArciWeb")


# --- the collector's stops (sales-readiness audit C5) ---------------------------------------------


def _sim_data(tmp_path: Path) -> Path:
    """The simulated data root (``$dataRoot`` of the harness)."""
    return tmp_path / "sim" / "data" / "ARCILOGGER"


def _maintenance_lines(tmp_path: Path) -> list[dict[str, Any]]:
    """The lines the simulated run appended to ``state/collector-maintenance.jsonl``."""
    path = Layout(_sim_data(tmp_path)).collector_maintenance
    if not path.exists():
        return []
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "UTF-8 without a byte order mark"
    assert b"\r" not in raw, "one LF-terminated line per event"
    assert raw.endswith(b"\n"), "one LF-terminated line per event"
    return [json.loads(line) for line in raw.splitlines()]


def _listening_since(tmp_path: Path) -> datetime:
    status = json.loads(Layout(_sim_data(tmp_path)).collector_status.read_text(encoding="utf-8"))
    return datetime.fromisoformat(status["listening_since"])


@pytest.mark.parametrize(
    ("scenario", "operation", "versions", "exit_code", "stops"),
    [
        ("success", "upgrade", ("1.0.0", "2.0.0"), None, 1),
        # Failed before the collector ran again: the previous version is swapped back.
        ("program-files", "upgrade", ("1.0.0", "2.0.0"), 3, 1),
        # Failed after it ran again: the swap back stops it once more.
        ("migration", "upgrade", ("1.0.0", "2.0.0"), 3, 2),
        # The folder could not be moved: the services stopped and came back.
        ("move", "upgrade", ("1.0.0", "2.0.0"), 3, 1),
        # Failed after the collector ran again, nothing to swap: it keeps running.
        ("repair", "repair", ("1.0.0", "1.0.0"), 3, 1),
        ("rollback", "rollback", ("1.0.0", "0.9.0"), None, 1),
    ],
)
def test_upgrade_repair_and_rollback_record_the_collectors_stop_and_start(
    engine: str,
    tmp_path: Path,
    scenario: str,
    operation: str,
    versions: tuple[str, str],
    exit_code: int | None,
    stops: int,
) -> None:
    """Every upgrade, repair and rollback stops the collector while the program files and the
    rights are replaced: UDP syslog sent meanwhile is lost. The installer appends the stop
    request (before Stop-Service) and the moment the collector listens again (its own
    ``listening_since``) to the data root's ``state/collector-maintenance.jsonl``, also when
    the run fails and puts the previous state back; Uyum Durumu shows the newest run."""
    report = simulate(engine, tmp_path, scenario)
    assert report["exit"] == exit_code, report["message"]
    assert "ArciCollector" in _running(report)
    lines = _maintenance_lines(tmp_path)
    assert [line["event"] for line in lines] == ["stop", "start"] * stops, lines
    assert len({line["run"] for line in lines}) == 1
    for line in lines:
        assert line["schema"] == 1
        assert line["operation"] == operation
        assert (line["from_version"], line["to_version"]) == versions
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", line["at"]), line
    times = [datetime.fromisoformat(line["at"]) for line in lines]
    assert times == sorted(times)
    assert {line["source"] for line in lines[1::2]} == {"collector"}
    # The collector's own clock, to the millisecond: the end of the gap, not the service start.
    assert abs(times[-1] - _listening_since(tmp_path)) < timedelta(milliseconds=1)
    # What the page reads of it (the API's reader of the installer's lines).
    run = last_maintenance(Layout(_sim_data(tmp_path)))
    assert run is not None
    assert (run.operation, run.from_version, run.to_version) == (operation, *versions)
    pairs = list(zip(times[::2], times[1::2], strict=True))
    assert [(stop.stopped, stop.started) for stop in run.stops] == pairs


@pytest.mark.parametrize("scenario", ["uninstall", "tasks-busy"])
def test_no_collector_stop_is_recorded_outside_an_upgrade_repair_or_rollback(
    engine: str, tmp_path: Path, scenario: str
) -> None:
    """A removal is no maintenance, and an upgrade that stopped before the services (a sealing
    run that did not finish in time) stopped no collector: nothing is recorded."""
    simulate(engine, tmp_path, scenario)
    assert _maintenance_lines(tmp_path) == []


def test_a_collector_that_does_not_report_listening_leaves_its_stop_open(
    engine: str, tmp_path: Path
) -> None:
    """A collector that writes no ``listening_since`` in time (one that cannot bind its port):
    the installer waits for it a bounded time, then leaves the stop open with a warning, as an
    installer that was cut off leaves it, instead of inventing its end."""
    report = simulate(engine, tmp_path, "collector-silent")
    assert report["exit"] is None, report["message"]
    lines = _maintenance_lines(tmp_path)
    assert [line["event"] for line in lines] == ["stop"]
    warnings = [w for w in report["health"]["warnings"] if w.startswith("ArciCollector")]
    assert any("[ArciCollector runs but did not report that it listens" in w for w in warnings)
    run = last_maintenance(Layout(_sim_data(tmp_path)))
    assert run is not None
    assert [stop.started for stop in run.stops] == [None]


def test_an_unwritable_record_never_stops_the_upgrade(engine: str, tmp_path: Path) -> None:
    report = simulate(engine, tmp_path, "maintenance-unwritable")
    assert report["exit"] is None, report["message"]
    assert _running(report) == NEW_SERVICES
    warnings = [w for w in report["health"]["warnings"] if "collector-maintenance.jsonl" in w]
    assert warnings, report["health"]["warnings"]
    assert "[the collector's stop could not be recorded]" in warnings[0]


def test_rollback_that_cannot_swap_keeps_the_current_version(engine: str, tmp_path: Path) -> None:
    report = simulate(engine, tmp_path, "rollback-swap")
    assert report["exit"] == 3
    assert _folders(report) == {"ARCILOGGER": "1.0.0", "ARCILOGGER.previous": "0.9.0"}
    assert _running(report) == NEW_SERVICES
    assert report["tasks"] == {"Replica": "Disabled", "Seal": "Ready", "VerifyDaily": "Ready"}
    # The leases were lowered before the swap failed and this version runs on: its own
    # arcilogger-db upgrade (the seed) restores them before its services start again, so its jobs
    # cannot rewrite them first (contract 2.2.1, review note round 7).
    calls = report["calls"]
    restore = calls.index("process arcilogger-db.exe upgrade --config")
    assert restore > calls.index("process arcilogger-db.exe leases prepare-rollback")
    assert restore < min(i for i, c in enumerate(calls) if c.startswith("start "))
    assert _unwrapped(LEASES_RESTORED) in _unwrapped(report["stdout"])
    manual = report["state"]["last_failure"]["manual_steps"] or []
    assert not [s for s in manual if "FortiGate" in s]


def test_rollback_that_cannot_swap_names_the_lease_restore_when_it_fails(
    engine: str, tmp_path: Path
) -> None:
    report = simulate(engine, tmp_path, "rollback-swap-restore-fails")
    assert report["exit"] == 3
    assert _folders(report) == {"ARCILOGGER": "1.0.0", "ARCILOGGER.previous": "0.9.0"}
    (step,) = [s for s in report["state"]["last_failure"]["manual_steps"] if "FortiGate" in s]
    assert LEASES_STAY_LOW in step
    assert "lock timeout" in step
    assert re.search(r'arcilogger-db\.exe" upgrade --config ".*arcilogger\.toml"$', step), step


#: What the rollback step prints when ``arcilogger-db leases prepare-rollback`` succeeded.
LEASES_LOWERED = (
    "FortiGate kiraları düşük güvene indirildi [FortiGate leases lowered to low confidence]: 1.234"
)
#: What the seed's restore prints when a rollback failed before the swap (simulated).
LEASES_RESTORED = (
    "Geri almadan sonra FortiGate kiraları [FortiGate leases after a rollback]: 1.234 yüksek "
    "güvene döndü [restored to high], 0 hâlâ düşük güvende [still low]"
)
#: The manual step when that restore failed too.
LEASES_STAY_LOW = (
    "[FortiGate leases stay at low confidence: run this in an administrator PowerShell, then "
    "rebuild the leases of the days it prints]"
)
#: The warning when the step failed: what it means for the previous version's lookups.
LEASES_NOT_LOWERED = (
    "[FortiGate chains in the previous version may name a former holder of an address; make "
    "FortiGate-DHCP lookups of moments after the rollback after the re-upgrade]"
)


def test_rollback_lowers_the_fortigate_leases_before_the_swap(engine: str, tmp_path: Path) -> None:
    """Contract 2.2.1: with the services stopped and this version's program still in place,
    ``arcilogger-db leases prepare-rollback`` runs once and its count is printed (the installer's
    transcript logs it); then the previous version is put back."""
    report = simulate(engine, tmp_path, "rollback")
    assert report["exit"] is None, report["message"]
    calls = report["calls"]
    step = calls.index("process arcilogger-db.exe leases prepare-rollback")
    assert calls.count(calls[step]) == 1
    assert step > max(i for i, c in enumerate(calls) if c.startswith("stop "))
    assert step < calls.index("exe sc.exe delete ArciAdmin"), "before the services are removed"
    assert _unwrapped(LEASES_LOWERED) in _unwrapped(report["stdout"])
    assert not [w for w in report["health"]["warnings"] if "FortiGate" in w]
    assert _folders(report)["ARCILOGGER"] == "0.9.0"


def test_rollback_goes_on_when_the_leases_cannot_be_lowered(engine: str, tmp_path: Path) -> None:
    """A failure of the command does not stop the rollback; the warning says, in Turkish and
    English, that FortiGate chains may name a former holder until the re-upgrade."""
    report = simulate(engine, tmp_path, "rollback-leases-down")
    assert report["exit"] is None, report["message"]
    assert _folders(report)["ARCILOGGER"] == "0.9.0"
    assert _running(report) == ALL_SERVICES
    (warning,) = [w for w in report["health"]["warnings"] if "FortiGate" in w]
    assert warning.startswith("FortiGate kiraları düşük güvene indirilemedi [FortiGate leases not")
    assert "veritabanına ulaşılamadı [database unreachable]" in warning
    assert "önceki sahibini gösterebilir" in warning
    assert LEASES_NOT_LOWERED in warning
    assert report["state"].get("last_failure") is None


#: What the rollback step prints instead when the previous program has the module (issue #81).
LEASES_NOT_NEEDED = (
    "FortiGate kiraları düşük güvene indirilmiyor: geri alınan sürüm FortiGate DHCP kayıtlarını "
    "zaten okuyor [FortiGate leases not lowered: the restored version already reads FortiGate DHCP]"
)
#: ... and before it runs the command when the check could not decide.
LEASES_UNDECIDED = (
    "[could not tell whether the restored version reads FortiGate DHCP: the leases are lowered "
    "anyway]"
)
#: How the check says it could not decide, before the package folder (also in the plan's detail).
PACKAGE_NOT_FOUND = "[package not found or not readable]: "


def test_rollback_to_a_version_that_reads_fortigate_dhcp_keeps_the_leases(
    engine: str, tmp_path: Path
) -> None:
    """Review note round 7 (a), issue #81: the program the rollback returns to has
    arcilogger_db\\lease_rollback.py, so it reads FortiGate DHCP itself. The step is skipped with
    its reason, ``arcilogger-db leases prepare-rollback`` is not run and no warning is given; the
    rollback goes on as before."""
    report = simulate(engine, tmp_path, "rollback-reads-fortigate-dhcp")
    assert report["exit"] is None, report["message"]
    assert not [c for c in report["calls"] if "prepare-rollback" in c]
    assert _unwrapped(LEASES_NOT_NEEDED) in _unwrapped(report["stdout"])
    assert _unwrapped(LEASES_LOWERED) not in _unwrapped(report["stdout"])
    # PowerShell 7 on Linux joins the path with "/"
    stdout = _windows_path(_unwrapped(report["stdout"]))
    assert stdout is not None
    assert "arcilogger_db\\lease_rollback.py)" in stdout
    assert not [w for w in report["health"]["warnings"] if "FortiGate" in w]
    assert _folders(report)["ARCILOGGER"] == "0.9.0"
    assert _running(report) == ALL_SERVICES


def test_rollback_to_a_version_before_fortigate_dhcp_lowers_the_leases(
    engine: str, tmp_path: Path
) -> None:
    """The previous program's arcilogger_db has no lease_rollback.py: the step runs as before
    the check (once, before the services are removed), with no doubt to report."""
    report = simulate(engine, tmp_path, "rollback-before-fortigate-dhcp")
    assert report["exit"] is None, report["message"]
    calls = report["calls"]
    step = calls.index("process arcilogger-db.exe leases prepare-rollback")
    assert calls.count(calls[step]) == 1
    assert step < calls.index("exe sc.exe delete ArciAdmin")
    assert _unwrapped(LEASES_LOWERED) in _unwrapped(report["stdout"])
    assert _unwrapped(LEASES_UNDECIDED) not in _unwrapped(report["stdout"])
    assert _unwrapped(LEASES_NOT_NEEDED) not in _unwrapped(report["stdout"])
    assert _folders(report)["ARCILOGGER"] == "0.9.0"


def test_rollback_that_skipped_the_lease_step_and_cannot_swap_restores_no_leases(
    engine: str, tmp_path: Path
) -> None:
    """Point (b) of the review note round 7 with issue #81's skip: the step did not lower the
    leases, so the failed swap that keeps this version runs no ``arcilogger-db upgrade`` for them
    and names no FortiGate manual step."""
    report = simulate(engine, tmp_path, "rollback-swap-reads-fortigate-dhcp")
    assert report["exit"] == 3
    assert _folders(report) == {"ARCILOGGER": "1.0.0", "ARCILOGGER.previous": "0.9.0"}
    assert _running(report) == NEW_SERVICES
    calls = report["calls"]
    assert "process arcilogger-db.exe upgrade --config" not in calls
    assert not [c for c in calls if "prepare-rollback" in c]
    assert _unwrapped(LEASES_NOT_NEEDED) in _unwrapped(report["stdout"])
    assert _unwrapped(LEASES_RESTORED) not in _unwrapped(report["stdout"])
    manual = report["state"]["last_failure"]["manual_steps"] or []
    assert not [s for s in manual if "FortiGate" in s]


@pytest.mark.parametrize("scenario", ["rollback", "rollback-module-no-package"])
def test_rollback_lowers_the_leases_when_the_previous_program_cannot_be_checked(
    engine: str, tmp_path: Path, scenario: str
) -> None:
    """No arcilogger_db package folder in the previous program (the harness's other rollbacks),
    or lease_rollback.py without the package's __init__.py: the check cannot decide, so the step
    runs (lowering is the safe side) and the installer says why it ran."""
    report = simulate(engine, tmp_path, scenario)
    assert report["exit"] is None, report["message"]
    calls = report["calls"]
    assert calls.count("process arcilogger-db.exe leases prepare-rollback") == 1
    stdout = _unwrapped(report["stdout"])
    assert _unwrapped(LEASES_UNDECIDED) in stdout
    assert _unwrapped(PACKAGE_NOT_FOUND) in stdout
    assert stdout.index(_unwrapped(LEASES_UNDECIDED)) < stdout.index(_unwrapped(LEASES_LOWERED))
    assert _unwrapped(LEASES_NOT_NEEDED) not in stdout


#: What the rollback prints after "arcilogger-db schema downgrade" (the simulated JSON).
SCHEMA_DOWNGRADED = (
    "Veritabanı şeması [database schema]: 0021_db_window -> 0020_fg_traffic_transip_time; "
    "db.retention_days 30 -> 400, denetim kaydı [audit entry] 4711; yükseltmenin değişikliği "
    "[the upgrade's change]: denetim kaydı [audit entry] 4710"
)
#: ... and when the command failed: the rollback stopped before the swap, and the way back.
SCHEMA_NOT_DOWNGRADED = (
    "[the database could not be downgraded to the restored version's schema] (çıkış kodu 1 "
    "[exit code]: Günlük bölümler birleştirilemedi: kilit beklenirken süre doldu. [The daily "
    "partitions could not be merged: lock timeout.])"
)
ROLLBACK_STOPPED = (
    "Geri alma durduruldu: program değiştirilmedi, bu sürüm kurulu kaldı [the rollback stopped: "
    "the program was not swapped, this version stays installed]."
)
SCHEMA_WAY_BACK = (
    "[if it keeps failing, restore the database from the pre-upgrade backup] "
    "(docs\\YEDEKLEME.md bölüm 5, docs\\BACKUP.md section 5):"
)
#: ... when the command refused the revision itself (2): only the restore.
SCHEMA_RESTORE_ONLY = (
    "[restore the database from the pre-upgrade backup] (docs\\YEDEKLEME.md bölüm 5, "
    "docs\\BACKUP.md section 5):"
)
RUN_AGAIN = "[run -Rollback again: the downgrade goes on where it stopped]"
#: After a downgrade and a failed swap: this version's schema back, or the manual step.
SCHEMA_BACK = "[the database schema is this version's again] (arcilogger-db upgrade)"
SCHEMA_NOT_BACK = (
    "[the database schema is not this version's again: run this in an administrator PowerShell, "
    "then start the services, or restore the pre-upgrade dump (-Rollback -RestoreDatabase)]"
)
DOWNGRADE_CALL = "process arcilogger-db.exe schema downgrade"
CURRENT_CALL = "process arcilogger-db.exe current --config"
REUPGRADE_CALL = "process arcilogger-db.exe upgrade --config"


def _first_call(calls: list[str], prefix: str) -> int:
    return min(i for i, c in enumerate(calls) if c.startswith(prefix))


def test_rollback_downgrades_the_schema_before_the_swap(engine: str, tmp_path: Path) -> None:
    """Issue #122: the previous version has no 0021_db_window. With the services stopped and
    after the lease step (which works on this version's schema), before the program folders are
    swapped, this version's ``arcilogger-db schema downgrade --to <its head> --json`` runs once,
    without a time limit, after ``arcilogger-db current`` read the database's revision; its JSON
    is kept in the plan and printed (the old and the new db.retention_days and the audit entries
    the command wrote); then the rollback goes on."""
    report = simulate(engine, tmp_path, "rollback-downgrade")
    assert report["exit"] is None, report["message"]
    calls = report["calls"]
    step = calls.index(DOWNGRADE_CALL)
    assert calls.count(DOWNGRADE_CALL) == 1
    assert calls.index("process arcilogger-db.exe leases prepare-rollback") < calls.index(
        CURRENT_CALL
    )
    assert calls.index(CURRENT_CALL) < step
    assert step > max(i for i, c in enumerate(calls) if c.startswith("stop "))
    for name in ("ArciIngest", "ArciWorker"):
        assert calls.index(f"stop {name}") < step, name
    assert step > calls.index("process arcilogger-db.exe leases prepare-rollback")
    assert step < _first_call(calls, "rename "), "before the program folders are swapped"
    (process,) = [p for p in report["processes"] if p["arguments"].startswith("schema ")]
    arguments = process["arguments"]
    assert re.fullmatch(
        r"schema downgrade --to 0020_fg_traffic_transip_time --json --config \S*arcilogger\.toml",
        arguments,
    ), arguments
    assert process["timeout"] == 0
    item = {i["id"]: i for i in report["plan"]}[DOWNGRADE]
    assert item["status"] == "done"
    assert item["detail"]["result"] == {
        "from": "0021_db_window",
        "to": "0020_fg_traffic_transip_time",
        "downgraded": True,
        "audit_id": 4711,
        "retention_days": {"before": 30, "after": 400},
        "upgrade_audit_id": 4710,
    }
    assert item["detail"]["database_head"] == "0021_db_window"
    assert _unwrapped(SCHEMA_DOWNGRADED) in _unwrapped(report["stdout"])
    assert REUPGRADE_CALL not in calls
    assert _folders(report)["ARCILOGGER"] == "0.9.0"
    assert _running(report) == ALL_SERVICES
    assert report["state"].get("last_failure") is None


def test_rollback_to_the_same_schema_runs_no_downgrade(engine: str, tmp_path: Path) -> None:
    """The previous version knows this version's head: no command, the step is recorded as
    skipped, and the rollback goes on."""
    report = simulate(engine, tmp_path, "rollback")
    assert report["exit"] is None, report["message"]
    assert not [c for c in report["calls"] if "schema" in c]
    item = {i["id"]: i for i in report["plan"]}[DOWNGRADE]
    assert item["status"] == "skipped"
    assert item["detail"]["previous_head"] == item["detail"]["installed_head"] == SCHEMA[-1]
    assert _unwrapped(DOWNGRADE_NOT_NEEDED) in _unwrapped(report["stdout"])
    assert _folders(report)["ARCILOGGER"] == "0.9.0"


def test_rollback_that_cannot_downgrade_the_schema_keeps_the_current_version(
    engine: str, tmp_path: Path
) -> None:
    """Issue #122: the downgrade failed (1, its TR/EN message on stderr). The rollback stops
    before the swap (3): both program folders are as they were, this version's services and
    tasks run again on its own schema, and the output names -Rollback again and the restore of
    the pre-upgrade dump (YEDEKLEME/BACKUP section 5) as the way back. A command that failed
    may have moved alembic's version before it ended, so this version's upgrade runs once before
    its services start (a no-op at its head; with the seed, the lowered leases come back)."""
    report = simulate(engine, tmp_path, "rollback-downgrade-fails")
    assert report["exit"] == 3
    assert "[previous state restored]" in report["message"]
    assert _folders(report) == {"ARCILOGGER": "1.0.0", "ARCILOGGER.previous": "0.9.0"}
    calls = report["calls"]
    assert not [c for c in calls if c.startswith("rename ")], "nothing swapped"
    assert calls.count(DOWNGRADE_CALL) == 1
    assert _running(report) == NEW_SERVICES
    assert report["tasks"] == {"Replica": "Disabled", "Seal": "Ready", "VerifyDaily": "Ready"}
    # One upgrade (Restore-DowngradedSchema, which also restores the leases), before start.
    assert calls.count(REUPGRADE_CALL) == 1
    assert calls.index(DOWNGRADE_CALL) < calls.index(REUPGRADE_CALL) < _first_call(calls, "start ")
    assert _unwrapped(SCHEMA_BACK) in _unwrapped(report["stdout"])
    assert _unwrapped(LEASES_RESTORED) in _unwrapped(report["stdout"])
    failure = report["state"]["last_failure"]
    assert failure["operation"] == "rollback"
    assert failure["database_uncertain"] is False
    assert SCHEMA_NOT_DOWNGRADED in failure["reason"]
    assert not failure["manual_steps"]
    stdout = _unwrapped(report["stdout"])
    assert _unwrapped(SCHEMA_NOT_DOWNGRADED) in stdout
    assert _unwrapped(ROLLBACK_STOPPED) in stdout
    assert _unwrapped(RUN_AGAIN) in stdout
    assert _unwrapped(SCHEMA_WAY_BACK) in stdout
    assert re.search(r'-File"[^"]*Install-Arcilogger\.ps1"-Rollback-RestoreDatabase', stdout)
    assert DOWNGRADE not in {i["id"] for i in report["plan"]}, "not done"


def test_rollback_whose_downgrade_process_died_brings_this_versions_schema_back(
    engine: str, tmp_path: Path
) -> None:
    """The downgrade command could not be started or ended without an answer (Invoke-ArciProcess
    throws): it may have committed the version's move, so the flag set before the call makes
    this version's upgrade run once before its services start, and the rollback stops before
    the swap as after a failed downgrade (-Rollback again, then the restore)."""
    report = simulate(engine, tmp_path, "rollback-downgrade-crash")
    failure = _assert_stopped_before_the_swap(report)
    calls = report["calls"]
    assert calls.count(DOWNGRADE_CALL) == 1
    assert calls.count(REUPGRADE_CALL) == 1
    assert calls.index(DOWNGRADE_CALL) < calls.index(REUPGRADE_CALL) < _first_call(calls, "start ")
    assert "[the process ended without an answer]" in failure["reason"]
    stdout = _unwrapped(report["stdout"])
    assert _unwrapped(SCHEMA_BACK) in stdout
    assert _unwrapped(RUN_AGAIN) in stdout
    assert _unwrapped(SCHEMA_WAY_BACK) in stdout


def _assert_stopped_before_the_swap(report: dict[str, Any]) -> dict[str, Any]:
    """Exit 3, nothing swapped, this version's services and tasks back; the failure record."""
    assert report["exit"] == 3, report["message"]
    assert _folders(report) == {"ARCILOGGER": "1.0.0", "ARCILOGGER.previous": "0.9.0"}
    assert not [c for c in report["calls"] if c.startswith("rename ")], "nothing swapped"
    assert _running(report) == NEW_SERVICES
    assert report["tasks"] == {"Replica": "Disabled", "Seal": "Ready", "VerifyDaily": "Ready"}
    assert _unwrapped(ROLLBACK_STOPPED) in _unwrapped(report["stdout"])
    assert DOWNGRADE not in {i["id"] for i in report["plan"]}, "not done"
    failure: dict[str, Any] = report["state"]["last_failure"]
    assert failure["database_uncertain"] is False
    assert not failure["manual_steps"]
    return failure


def test_rollback_whose_downgrade_refused_the_revision_names_only_the_backup_restore(
    engine: str, tmp_path: Path
) -> None:
    """The command refused the revision (2: checked before it changes anything): nothing to
    bring back, so no upgrade runs (the lease step was not needed either), and running -Rollback
    again would refuse the same way: the output names only the restore of the dump."""
    report = simulate(engine, tmp_path, "rollback-downgrade-usage")
    failure = _assert_stopped_before_the_swap(report)
    calls = report["calls"]
    assert calls.count(DOWNGRADE_CALL) == 1
    assert REUPGRADE_CALL not in calls
    assert "process arcilogger-db.exe leases prepare-rollback" not in calls
    assert (
        "çıkış kodu 2 [exit code]: Şema geri alınmadı [schema not downgraded]"
        in (failure["reason"])
    )
    stdout = _unwrapped(report["stdout"])
    assert _unwrapped(SCHEMA_BACK) not in stdout
    assert _unwrapped(RUN_AGAIN) not in stdout
    assert _unwrapped(SCHEMA_RESTORE_ONLY) in stdout
    assert re.search(r'-File"[^"]*Install-Arcilogger\.ps1"-Rollback-RestoreDatabase', stdout)


def test_rollback_whose_downgrade_cannot_reach_the_database_brings_back_only_the_leases(
    engine: str, tmp_path: Path
) -> None:
    """The command could not connect (3): the schema is as it was, so only the lease restore
    runs this version's upgrade; the reason says the database cannot be reached."""
    report = simulate(engine, tmp_path, "rollback-downgrade-db-down")
    failure = _assert_stopped_before_the_swap(report)
    calls = report["calls"]
    assert calls.count(DOWNGRADE_CALL) == 1
    assert calls.count(REUPGRADE_CALL) == 1
    assert "veritabanına ulaşılamadı [database unreachable]" in failure["reason"]
    stdout = _unwrapped(report["stdout"])
    assert _unwrapped(SCHEMA_BACK) not in stdout
    assert _unwrapped(LEASES_RESTORED) in stdout
    assert _unwrapped(RUN_AGAIN) in stdout


@pytest.mark.parametrize("scenario", ["rollback-downgrade-bad-to", "rollback-downgrade-not-json"])
def test_rollback_does_not_swap_on_an_answer_it_cannot_check(
    engine: str, tmp_path: Path, scenario: str
) -> None:
    """Exit 0 with JSON whose ``to`` is not the target, or with no JSON: the schema is not known
    to be the previous version's, so nothing is swapped, and this version's upgrade runs once
    before its services start (the command may have moved the version)."""
    report = simulate(engine, tmp_path, scenario)
    failure = _assert_stopped_before_the_swap(report)
    calls = report["calls"]
    assert calls.count(DOWNGRADE_CALL) == 1
    assert calls.count(REUPGRADE_CALL) == 1
    assert calls.index(DOWNGRADE_CALL) < calls.index(REUPGRADE_CALL) < _first_call(calls, "start ")
    assert "beklenmeyen yanıt [unexpected answer]" in failure["reason"]
    assert _unwrapped(SCHEMA_BACK) in _unwrapped(report["stdout"])


def test_rollback_on_a_database_from_before_the_daily_partitions_runs_no_downgrade(
    engine: str, tmp_path: Path
) -> None:
    """``-Upgrade -SkipDatabase`` left the database at the revision before 0021_db_window: there
    are no daily partitions, so the step reads the revision and runs no downgrade, and the
    rollback goes on (the target would be above the database's revision)."""
    report = simulate(engine, tmp_path, "rollback-downgrade-below")
    assert report["exit"] is None, report["message"]
    calls = report["calls"]
    assert CURRENT_CALL in calls
    assert DOWNGRADE_CALL not in calls
    assert REUPGRADE_CALL not in calls
    item = {i["id"]: i for i in report["plan"]}[DOWNGRADE]
    assert item["status"] == "done"
    assert item["detail"]["database_head"] == "0020_fg_traffic_transip_time"
    assert item["detail"]["result"] is None
    below = "[the database schema is at 0020_fg_traffic_transip_time, from before 0021_db_window"
    assert below in report["stdout"]
    assert _folders(report)["ARCILOGGER"] == "0.9.0"
    assert _running(report) == ALL_SERVICES


def test_rollback_that_cannot_read_the_database_revision_runs_no_downgrade(
    engine: str, tmp_path: Path
) -> None:
    """``arcilogger-db current`` cannot reach the database: no downgrade command, nothing to
    bring back for the schema, the rollback stops before the swap."""
    report = simulate(engine, tmp_path, "rollback-downgrade-current-down")
    failure = _assert_stopped_before_the_swap(report)
    calls = report["calls"]
    assert CURRENT_CALL in calls
    assert DOWNGRADE_CALL not in calls
    assert calls.count(REUPGRADE_CALL) == 1, "the lease restore only"
    assert "[could not read the database's schema revision]" in failure["reason"]
    assert "veritabanına ulaşılamadı [database unreachable]" in failure["reason"]
    assert _unwrapped(SCHEMA_BACK) not in _unwrapped(report["stdout"])


def test_rollback_that_downgraded_and_failed_after_the_swap_does_not_upgrade_the_schema(
    engine: str, tmp_path: Path
) -> None:
    """The downgrade and the swap succeeded, then a later step failed (a configuration the
    previous version cannot load and no copy to put back): the previous version is in place on
    its own schema, so no upgrade runs (this version's command would be the previous one's now)
    and nothing claims this version's schema is back."""
    report = simulate(engine, tmp_path, "rollback-no-copy-downgrade")
    assert report["exit"] == 3
    assert _unwrapped("fix it by hand]") in _unwrapped(report["stdout"])
    calls = report["calls"]
    assert calls.count(DOWNGRADE_CALL) == 1
    assert calls.index(DOWNGRADE_CALL) < _first_call(calls, "rename ")
    assert REUPGRADE_CALL not in calls
    assert _unwrapped(SCHEMA_BACK) not in _unwrapped(report["stdout"])
    assert _unwrapped(ROLLBACK_STOPPED) not in _unwrapped(report["stdout"])
    assert _folders(report)["ARCILOGGER"] == "0.9.0"


def test_rollback_that_downgraded_and_cannot_swap_brings_the_schema_back(
    engine: str, tmp_path: Path
) -> None:
    """The downgrade succeeded, then the swap failed: this version runs on, so its own
    ``arcilogger-db upgrade`` brings its schema back (and the lowered leases, once) before its
    services start; nothing is left to do by hand."""
    report = simulate(engine, tmp_path, "rollback-swap-downgrade")
    assert report["exit"] == 3
    assert _folders(report) == {"ARCILOGGER": "1.0.0", "ARCILOGGER.previous": "0.9.0"}
    assert _running(report) == NEW_SERVICES
    calls = report["calls"]
    assert calls.count(REUPGRADE_CALL) == 1
    assert calls.index(DOWNGRADE_CALL) < calls.index(REUPGRADE_CALL) < _first_call(calls, "start ")
    assert _unwrapped(SCHEMA_BACK) in _unwrapped(report["stdout"])
    assert _unwrapped(LEASES_RESTORED) in _unwrapped(report["stdout"])
    failure = report["state"]["last_failure"]
    assert failure["database_uncertain"] is False
    assert not failure["manual_steps"]
    assert _unwrapped(ROLLBACK_STOPPED) not in _unwrapped(report["stdout"])


def test_rollback_that_downgraded_cannot_swap_nor_upgrade_keeps_the_database_services_stopped(
    engine: str, tmp_path: Path
) -> None:
    """... and that upgrade failed too: this version must not run on the previous version's
    schema, so only the collector and the web server run (no syslog is lost), and the manual step
    names this version's upgrade command and the restore of the pre-upgrade dump."""
    report = simulate(engine, tmp_path, "rollback-swap-downgrade-restore-fails")
    assert report["exit"] == 3
    assert _folders(report) == {"ARCILOGGER": "1.0.0", "ARCILOGGER.previous": "0.9.0"}
    assert _running(report) == {"ArciCollector", "ArciWeb"}
    for name in ("ArciIngest", "ArciApi", "ArciWorker", "ArciAdmin"):
        assert report["services"][name]["start"] == "demand", name
    assert report["calls"].count(REUPGRADE_CALL) == 1, "the leases are not tried again"
    failure = report["state"]["last_failure"]
    assert failure["database_uncertain"] is True
    (step,) = failure["manual_steps"]
    assert SCHEMA_NOT_BACK in step
    assert "lock timeout" in step
    assert re.search(r'arcilogger-db\.exe" upgrade --config ".*arcilogger\.toml"$', step), step


#: After a restore that failed after the swap: run it again with this version's installer ...
RESTORE_AGAIN = (
    "Hatayı giderip geri yüklemeyi bu sürümün kurulum betiğiyle yeniden çalıştırın [fix the error "
    "and run the restore again with this version's installer]:"
)
#: ... not with the previous version's, now in <InstallDir>\\installer\\.
NOT_THE_PREVIOUS_INSTALLER = (
    "[not the one in {0}: it is the previous version's, whose restore writes the dump over the "
    "live database (pg_restore --clean)]."
)


def test_rollback_whose_restore_fails_after_the_swap_names_this_versions_installer(
    engine: str, tmp_path: Path
) -> None:
    """Review of #147, item 1: after the swap <InstallDir>\\installer\\ holds the previous
    version's installer, whose -RestoreDatabase writes the dump over the live database
    (pg_restore --clean, the failure #122-8 fixes). A restore that fails then keeps the database
    services stopped and names this version's copy, in the folder it was moved to, with the dump
    it was restoring, and says why not the one in the program folder."""
    report = simulate(engine, tmp_path, "rollback-restore-db-fails")
    assert report["exit"] == 3, report["message"]
    folders = _folders(report)
    (aside,) = [n for n in folders if n.startswith("ARCILOGGER.rolled-back-")]
    assert folders["ARCILOGGER"] == "0.9.0"
    assert folders[aside] == "1.0.0"
    assert re.fullmatch(r"ARCILOGGER\.rolled-back-\d{14}", aside), aside
    assert _running(report) == {"ArciCollector", "ArciWeb"}, "the database services stay stopped"
    failure = report["state"]["last_failure"]
    assert failure["operation"] == "rollback"
    assert failure["database_uncertain"] is True
    assert "connection to server" in failure["reason"]
    stdout = _unwrapped(report["stdout"])
    assert _unwrapped(RESTORE_AGAIN) in stdout
    program = tmp_path / "sim" / "program"
    retry = re.search(r'-File"([^"]*)"-Rollback-RestoreDatabase-DatabaseDump"([^"]*)"', stdout)
    assert retry is not None, stdout
    copy = Path(retry.group(1).replace("\\", "/"))
    assert copy == program / aside / "installer" / "Install-Arcilogger.ps1"
    assert Path(retry.group(2)) == tmp_path / "sim" / "before-upgrade.dump"
    installed = str(program / "ARCILOGGER" / "installer").replace("\\", "").replace("/", "")
    shown = stdout.replace("\\", "").replace("/", "")
    assert _unwrapped(NOT_THE_PREVIOUS_INSTALLER.format(installed)) in shown
    # Refused before the rename: the database is as it was, only the program does not match it.
    assert _unwrapped(RESTORE_NOT_CHANGED) in stdout
    assert _unwrapped("[the database may be half-changed]") not in stdout


#: A restore refused or failed before its rename.
RESTORE_NOT_CHANGED = (
    "[the database was not changed; the database services do not start before the restore is done]."
)
#: A restore whose rename committed ...
RESTORE_DONE = "[the database was restored from the dump]: {0}"
#: ... is not run again.
RESTORE_NOT_AGAIN = (
    "[do not run the restore again: it would replace the restored database once more and take "
    "the space of another copy]."
)


@pytest.mark.parametrize("scenario", ["fails", "pre-restore-fails"])
def test_database_only_restore_that_fails_after_its_first_change_keeps_the_services_stopped(
    engine: str, tmp_path: Path, scenario: str
) -> None:
    """Review of #147 (round 2), issue #155: -Rollback -RestoreDatabase without
    ARCILOGGER.previous (after an upgrade's swap-back, or the retry run from the rolled-back
    folder) restores the database only. The program in place may not match the database, so a
    restore that fails from its first change on (here psql loses the server on the run after
    CREATE DATABASE, or on the first change itself, timescaledb_pre_restore() in the current
    database) keeps the database services stopped and on manual start, also those that ran
    before, as after a rollback's swap, and names the retry."""
    report = simulate(engine, tmp_path, f"rollback-restore-db-only-{scenario}")
    assert report["exit"] == 3, report["message"]
    assert _folders(report) == {"ARCILOGGER": "1.0.0"}
    calls = report["calls"]
    if scenario == "fails":
        assert calls.index("sql timescaledb_pre_restore") < calls.index("sql CREATE DATABASE")
    else:
        assert "sql timescaledb_pre_restore" in calls
        assert "sql CREATE DATABASE" not in calls
    assert "sql RENAME TO" not in calls
    assert _running(report) == {"ArciCollector", "ArciWeb"}, "the database services stay stopped"
    for name in ("ArciIngest", "ArciApi", "ArciWorker", "ArciAdmin"):
        assert report["services"][name]["start"] == "demand", name
    failure = report["state"]["last_failure"]
    assert failure["operation"] == "rollback"
    assert failure["database_uncertain"] is True
    assert "connection to server" in failure["reason"]
    stdout = _unwrapped(report["stdout"])
    # A failed pre_restore may have put the current database into TimescaleDB's restore mode;
    # after CREATE DATABASE the failure dropped the new one and ended that mode again.
    said = RESTORE_NOT_CHANGED if scenario == "fails" else "[the database may be half-changed]"
    assert _unwrapped(said) in stdout
    assert _unwrapped(RESTORE_AS_THEY_WERE) not in stdout
    assert _unwrapped(RESTORE_AGAIN) in stdout
    retry = re.search(r'-File"([^"]*)"-Rollback-RestoreDatabase-DatabaseDump"([^"]*)"', stdout)
    assert retry is not None, stdout
    assert Path(retry.group(1)) == INSTALL_SCRIPT, "no swap: the running installer"
    assert Path(retry.group(2)) == tmp_path / "sim" / "before-upgrade.dump"


#: A database-only restore refused before its first change (issue #155) ...
RESTORE_AS_THEY_WERE = "[the database was not changed; the database services are as they were]:"
#: ... and each database service as it was: running on automatic start, or stopped on manual
#: start (as a failed upgrade's migration leaves them).
SERVICE_WAS_RUNNING = "{0}: çalışıyor, otomatik başlatma [running, automatic start]"
SERVICE_WAS_STOPPED = "{0}: durdurulmuş, elle başlatma [stopped, manual start]"
DATABASE_SERVICES = ("ArciIngest", "ArciApi", "ArciWorker", "ArciAdmin")
#: After a cancel there is no error to fix (RESTORE_AGAIN otherwise).
RESTORE_AGAIN_CANCELLED = (
    "Geri yüklemeyi bu sürümün kurulum betiğiyle yeniden çalıştırmak için [to run the restore "
    "again, with this version's installer]:"
)


def _refusal(case: str, tmp_path: Path) -> str:
    """What the restore of the database-only scenario ``case`` says when it refuses."""
    dump = tmp_path / "sim" / "before-upgrade.dump"
    return {
        "cancel": "İptal edildi [cancelled].",
        "space": RESTORE_DISK_SHORT.format(1, RESTORE_SIM_NEED_MB, "D:\\ARCILOGGER\\db"),
        "no-dump": f"Yedek dosyası yok [dump not found]: {dump}",
        "unreachable": 'connection to server at "127.0.0.1", port 5432 failed',
        "locale": (
            "[database not found, or its locale is not libc: restore the dump by hand, "
            "docs\\BACKUP.md section 5]"
        ),
    }[case]


@pytest.mark.parametrize("case", ["cancel", "space", "no-dump", "locale", "unreachable"])
def test_database_only_restore_refused_before_any_change_starts_the_services_again(
    engine: str, tmp_path: Path, case: str
) -> None:
    """Issue #155: a database-only restore that fails before its first change (the operator
    answers H, the PostgreSQL data drive is short, the dump does not exist, the database's
    locale is not libc, psql cannot reach the server on the first query) changed nothing: the
    database services that ran on automatic start run again, on delayed-auto, also while
    PostgreSQL is not reachable (they ran so before), and the output says, TR/EN, that the
    database was not changed and the services are as they were."""
    report = simulate(engine, tmp_path, f"rollback-restore-db-only-{case}")
    assert report["exit"] == 3, report["message"]
    calls = report["calls"]
    assert not [c for c in calls if c.startswith("sql ")], "refused before any change"
    assert "pg pg_restore.exe" not in calls
    if case == "cancel":
        assert [c for c in calls if c.startswith("read-host: ")], calls
    assert _running(report) == NEW_SERVICES, "the database services run again"
    for name in DATABASE_SERVICES:
        assert report["services"][name]["start"] == "delayed-auto", name
        assert calls.index(f"stop {name}") < calls.index(f"start {name}"), name
    failure = report["state"]["last_failure"]
    assert failure["operation"] == "rollback"
    assert failure["database_uncertain"] is False
    assert failure["manual_steps"] == []
    stdout = _unwrapped(report["stdout"])
    assert _unwrapped(_refusal(case, tmp_path)) in stdout
    assert _unwrapped(RESTORE_AS_THEY_WERE) in stdout
    for name in DATABASE_SERVICES:
        assert _unwrapped(SERVICE_WAS_RUNNING.format(name)) in stdout, name
    assert _unwrapped(RESTORE_NOT_CHANGED) not in stdout
    assert _unwrapped("[set to manual start, stopped]") not in stdout
    again = RESTORE_AGAIN_CANCELLED if case == "cancel" else RESTORE_AGAIN
    assert _unwrapped(again) in stdout
    assert _unwrapped("[previous state restored]") in _unwrapped(report["message"])


@pytest.mark.parametrize("case", ["cancel", "space"])
def test_database_only_restore_refused_before_any_change_leaves_stopped_services_stopped(
    engine: str, tmp_path: Path, case: str
) -> None:
    """Issue #155: the same refusals after a failed upgrade, whose migration left the database
    services stopped and on manual start: they stay so, and the output says so. What
    install\\state.json says of the database stays as it was too: its pending_database_restore
    and that the database is uncertain."""
    report = simulate(engine, tmp_path, f"rollback-restore-db-only-{case}-demand")
    assert report["exit"] == 3, report["message"]
    calls = report["calls"]
    assert not [c for c in calls if c.startswith("sql ")], "refused before any change"
    assert _running(report) == {"ArciCollector", "ArciWeb"}, "they stay stopped"
    for name in DATABASE_SERVICES:
        assert report["services"][name]["start"] == "demand", name
        assert f"start {name}" not in calls, name
    assert not [c for c in calls if c.startswith("exe sc.exe config ")], calls
    state = report["state"]
    assert state["last_failure"]["operation"] == "rollback"
    assert state["last_failure"]["database_uncertain"] is True
    assert state["pending_database_restore"] == str(tmp_path / "sim" / "before-upgrade.dump")
    stdout = _unwrapped(report["stdout"])
    assert _unwrapped(_refusal(case, tmp_path)) in stdout
    assert _unwrapped(RESTORE_AS_THEY_WERE) in stdout
    for name in DATABASE_SERVICES:
        assert _unwrapped(SERVICE_WAS_STOPPED.format(name)) in stdout, name
    assert _unwrapped(RESTORE_AGAIN_CANCELLED if case == "cancel" else RESTORE_AGAIN) in stdout


def test_database_only_restore_refused_before_any_change_puts_each_service_back_as_it_was(
    engine: str, tmp_path: Path
) -> None:
    """Issue #155: each database service goes back as it was: one that ran on manual start runs
    again and keeps manual start, one stopped on manual start stays so, one still starting at
    boot (StartPending) and one running on automatic start run again on delayed-auto."""
    report = simulate(engine, tmp_path, "rollback-restore-db-only-cancel-mixed")
    assert report["exit"] == 3, report["message"]
    calls = report["calls"]
    assert not [c for c in calls if c.startswith("sql ")], "refused before any change"
    services = report["services"]
    assert _running(report) == NEW_SERVICES - {"ArciApi"}
    assert services["ArciIngest"]["start"] == "demand"
    assert services["ArciApi"]["start"] == "demand"
    assert services["ArciWorker"]["start"] == "delayed-auto"
    assert services["ArciAdmin"]["start"] == "delayed-auto"
    configs = [c for c in calls if c.startswith("exe sc.exe config ")]
    assert configs == [
        "exe sc.exe config ArciWorker start= delayed-auto",
        "exe sc.exe config ArciAdmin start= delayed-auto",
    ]
    assert "start ArciApi" not in calls
    assert report["state"]["last_failure"]["manual_steps"] == []
    stdout = _unwrapped(report["stdout"])
    assert _unwrapped(RESTORE_AS_THEY_WERE) in stdout
    assert _unwrapped("ArciIngest: çalışıyor, elle başlatma [running, manual start]") in stdout
    assert _unwrapped(SERVICE_WAS_STOPPED.format("ArciApi")) in stdout
    assert _unwrapped(SERVICE_WAS_RUNNING.format("ArciWorker")) in stdout
    assert _unwrapped(SERVICE_WAS_RUNNING.format("ArciAdmin")) in stdout


#: The database services a database-only restore that changed nothing could not put back.
RESTORE_NOT_PUT_BACK = (
    "[the database was not changed; these database services could not be put back as they "
    "were]: {0}"
)


def test_database_only_restore_whose_services_cannot_be_put_back_names_them(
    engine: str, tmp_path: Path
) -> None:
    """Issue #155, review: when a database service cannot be put back (here ArciIngest's start
    type cannot be set, and ArciApi does not start), the output does not say the services are
    as they were: it names those it could not put back, with the command that does it, and the
    run reports what is left to do. The others are put back, and ArciIngest is started all the
    same."""
    report = simulate(engine, tmp_path, "rollback-restore-db-only-cancel-start-fails")
    assert report["exit"] == 3, report["message"]
    calls = report["calls"]
    assert not [c for c in calls if c.startswith("sql ")], "refused before any change"
    services = report["services"]
    assert _running(report) == NEW_SERVICES - {"ArciApi"}
    assert "start ArciApi" in calls
    assert services["ArciIngest"]["start"] == "auto", "its start type could not be set"
    for name in ("ArciApi", "ArciWorker", "ArciAdmin"):
        assert services[name]["start"] == "delayed-auto", name
    steps = report["state"]["last_failure"]["manual_steps"]
    assert len(steps) == 1
    assert steps[0].endswith("[not put back as they were]: ArciIngest, ArciApi"), steps
    stdout = _unwrapped(report["stdout"])
    assert _unwrapped(RESTORE_AS_THEY_WERE) not in stdout
    assert _unwrapped(RESTORE_NOT_PUT_BACK.format("ArciIngest, ArciApi")) in stdout
    for name in DATABASE_SERVICES:
        assert _unwrapped(SERVICE_WAS_RUNNING.format(name)) in stdout, name
    assert (
        _unwrapped(
            "foreach ($n in 'ArciIngest', 'ArciApi') { sc.exe config $n start= delayed-auto; "
            "Start-Service $n }"
        )
        in stdout
    )
    assert _unwrapped("[manual action needed]:") in stdout
    assert _unwrapped("[recovery incomplete, see above]") in _unwrapped(report["message"])


def test_rollback_cancelled_after_the_swap_keeps_the_database_services_stopped(
    engine: str, tmp_path: Path
) -> None:
    """Issue #155, item 4: after a rollback's swap the previous version is in place, which must
    not run on this version's database: a cancel at the restore's question, before any change,
    keeps the database services stopped and on manual start (#147), not as they were."""
    report = simulate(engine, tmp_path, "rollback-restore-db-cancel")
    assert report["exit"] == 3, report["message"]
    assert _folders(report)["ARCILOGGER"] == "0.9.0"
    assert [c for c in report["calls"] if c.startswith("read-host: ")], report["calls"]
    assert "pg pg_restore.exe" not in report["calls"], "refused before any change"
    assert _running(report) == {"ArciCollector", "ArciWeb"}, "the database services stay stopped"
    for name in ("ArciIngest", "ArciApi", "ArciWorker"):
        assert report["services"][name]["start"] == "demand", name
    assert report["state"]["last_failure"]["database_uncertain"] is True
    stdout = _unwrapped(report["stdout"])
    assert _unwrapped("İptal edildi [cancelled].") in stdout
    assert _unwrapped(RESTORE_NOT_CHANGED) in stdout
    assert _unwrapped(RESTORE_AS_THEY_WERE) not in stdout


def test_rollback_whose_restore_committed_but_post_restore_failed_says_what_is_left(
    engine: str, tmp_path: Path
) -> None:
    """Review of #147 (round 2): the rename committed, timescaledb_post_restore() of the database
    now in place failed. The database is the dump's but in TimescaleDB's restore mode: the
    database services stay stopped, and the text says so, names the replaced database, the
    post_restore to run and how to start the services; it does not tell to restore again (that
    would replace the restored database once more)."""
    report = simulate(engine, tmp_path, "rollback-restore-committed-post-fails")
    assert report["exit"] == 3, report["message"]
    assert _running(report) == {"ArciCollector", "ArciWeb"}
    assert report["state"]["last_failure"]["database_uncertain"] is True
    stdout = _unwrapped(report["stdout"])
    dump = str(tmp_path / "sim" / "before-upgrade.dump")
    assert _unwrapped(RESTORE_DONE.format(dump)) in stdout
    kept = "[the replaced database is kept as 'arcilogger_replaced_20261104120000'"
    assert _unwrapped(kept) in stdout
    assert _unwrapped('"arcilogger" -c "SELECT timescaledb_post_restore();"') in stdout
    start_services = (
        "foreach ($n in 'ArciIngest', 'ArciApi', 'ArciWorker', 'ArciAdmin') { if (Get-Service "
        "$n -ErrorAction SilentlyContinue) { sc.exe config $n start= delayed-auto; "
        "Start-Service $n } }"
    )
    assert _unwrapped(start_services) in stdout
    assert _unwrapped(RESTORE_NOT_AGAIN) in stdout
    assert _unwrapped(RESTORE_AGAIN) not in stdout
    assert _unwrapped("[the database may be half-changed]") not in stdout


def test_rollback_whose_restore_is_done_starts_the_services_when_a_later_step_fails(
    engine: str, tmp_path: Path
) -> None:
    """Review of #147 (round 2): the restore is done (renamed, post_restore run): the database is
    the pre-upgrade dump's, which the restored program runs on. A later step (the health check)
    fails: the services start again and the text does not ask for another restore."""
    report = simulate(engine, tmp_path, "rollback-restore-committed-health-fails")
    assert report["exit"] == 3, report["message"]
    assert "health" in report["calls"]
    assert _running(report) == ALL_SERVICES
    assert report["state"]["last_failure"]["database_uncertain"] is False
    stdout = _unwrapped(report["stdout"])
    dump = str(tmp_path / "sim" / "before-upgrade.dump")
    assert _unwrapped(RESTORE_DONE.format(dump)) in stdout
    assert _unwrapped(RESTORE_NOT_AGAIN) in stdout
    assert _unwrapped(RESTORE_AGAIN) not in stdout
    assert "timescaledb_post_restore" not in stdout


def test_rollback_refuses_when_the_previous_schema_cannot_be_told(
    engine: str, tmp_path: Path
) -> None:
    """No migrations folder in the previous program: the rollback stops before any change (2),
    the services and tasks of this version run on untouched."""
    report = simulate(engine, tmp_path, "rollback-downgrade-unknown")
    assert report["exit"] == 2
    assert SCHEMA_UNKNOWN in report["message"]
    assert "-Rollback -RestoreDatabase" in report["message"]
    calls = report["calls"]
    assert not [c for c in calls if c.startswith(("stop ", "process ", "rename ", "exe "))]
    assert _folders(report) == {"ARCILOGGER": "1.0.0", "ARCILOGGER.previous": "0.9.0"}
    assert _running(report) == NEW_SERVICES
    assert report["tasks"] == {"Replica": "Disabled", "Seal": "Ready", "VerifyDaily": "Ready"}
    assert report["state"].get("last_failure") is None


@pytest.mark.parametrize(
    ("scenario", "to", "printed"),
    [
        # Down to 0021 db.retention_days stays 30: not printed (nothing changed, no entry).
        ("rollback-moves-0021", "0021_db_window", ""),
        ("rollback-moves-0020", FLOOR, SCHEMA_DOWNGRADED.split(FLOOR, 1)[1]),
    ],
    ids=["0021", "0020"],
)
def test_rollback_from_0022_downgrades_to_the_previous_head(
    engine: str, tmp_path: Path, scenario: str, to: str, printed: str
) -> None:
    """Issue #164: the database is at 0022_lease_moves, this version's head, and the previous
    version's revisions end at 0021_db_window (its own upgrade fails on a database at 0022:
    "Can't locate revision") or at 0020. With the services stopped and after the lease step,
    before the swap, the command takes the database down to that head once (to 0021 through
    0022's downgrade only; to 0020 through 0021's too), then the rollback goes on."""
    report = simulate(engine, tmp_path, scenario)
    assert report["exit"] is None, report["message"]
    calls = report["calls"]
    step = calls.index(DOWNGRADE_CALL)
    assert calls.count(DOWNGRADE_CALL) == 1
    leases = calls.index("process arcilogger-db.exe leases prepare-rollback")
    assert leases < calls.index(CURRENT_CALL) < step < _first_call(calls, "rename ")
    assert step > max(i for i, c in enumerate(calls) if c.startswith("stop "))
    (process,) = [p for p in report["processes"] if p["arguments"].startswith("schema ")]
    assert re.fullmatch(
        rf"schema downgrade --to {to} --json --config \S*arcilogger\.toml", process["arguments"]
    ), process["arguments"]
    item = {i["id"]: i for i in report["plan"]}[DOWNGRADE]
    assert item["status"] == "done"
    detail = item["detail"]
    assert (detail["installed_head"], detail["database_head"]) == (LEASE_MOVES, LEASE_MOVES)
    assert (detail["previous_head"], detail["to"]) == (to, to)
    assert (detail["result"]["from"], detail["result"]["to"]) == (LEASE_MOVES, to)
    line = _unwrapped(f"Veritabanı şeması [database schema]: {LEASE_MOVES} -> {to}{printed}")
    stdout = _unwrapped(report["stdout"])
    assert line in stdout
    assert not stdout[stdout.index(line) + len(line) :].startswith((";", ",")), stdout
    assert REUPGRADE_CALL not in calls
    assert _folders(report)["ARCILOGGER"] == "0.9.0"
    assert _running(report) == ALL_SERVICES
    assert report["state"].get("last_failure") is None


def test_rollback_to_a_version_at_this_versions_head_runs_no_downgrade(
    engine: str, tmp_path: Path
) -> None:
    """Issue #164: the previous version's revisions end at 0022_lease_moves too: no command,
    not even the read of the database's revision; the step is recorded as skipped."""
    report = simulate(engine, tmp_path, "rollback-moves-0022")
    assert report["exit"] is None, report["message"]
    assert not [c for c in report["calls"] if "schema" in c or c.startswith(CURRENT_CALL)]
    item = {i["id"]: i for i in report["plan"]}[DOWNGRADE]
    assert item["status"] == "skipped"
    assert item["detail"]["previous_head"] == item["detail"]["installed_head"] == LEASE_MOVES
    assert _unwrapped(DOWNGRADE_NOT_NEEDED) in _unwrapped(report["stdout"])
    assert _folders(report)["ARCILOGGER"] == "0.9.0"


def test_rollback_on_a_database_at_the_target_runs_no_downgrade(
    engine: str, tmp_path: Path
) -> None:
    """Issue #164: the target is 0021_db_window and the database is there already (an -Upgrade
    -SkipDatabase left it there): the step reads the revision, runs no command, and the
    rollback goes on."""
    report = simulate(engine, tmp_path, "rollback-moves-at-target")
    assert report["exit"] is None, report["message"]
    calls = report["calls"]
    assert CURRENT_CALL in calls
    assert DOWNGRADE_CALL not in calls
    assert REUPGRADE_CALL not in calls
    item = {i["id"]: i for i in report["plan"]}[DOWNGRADE]
    assert item["status"] == "done"
    assert (item["detail"]["database_head"], item["detail"]["to"]) == (
        "0021_db_window",
        "0021_db_window",
    )
    assert item["detail"]["result"] is None
    at = (
        "[the database schema is at 0021_db_window, the target 0021_db_window or before it: not "
        "downgraded]"
    )
    assert _unwrapped(at) in _unwrapped(report["stdout"])
    assert _folders(report)["ARCILOGGER"] == "0.9.0"
    assert _running(report) == ALL_SERVICES


@pytest.mark.parametrize(
    ("scenario", "reason", "named"),
    [
        ("rollback-moves-diverged", SCHEMA_UNKNOWN, "0022_other"),
        ("rollback-moves-lossy", SCHEMA_LOSSY, f"{NOT_LISTED}: 0023_example"),
    ],
)
def test_rollback_refuses_a_diverged_or_lossy_way_down_before_any_change(
    engine: str, tmp_path: Path, scenario: str, reason: str, named: str
) -> None:
    """Issue #164: previous revisions that are not the first ones of this version's (a 0022 of
    their own), or a way down across a revision not listed as lossless (an unlisted 0023): the
    rollback stops (2) before any change, the services and tasks of this version run on
    untouched, and the message names -Rollback -RestoreDatabase."""
    report = simulate(engine, tmp_path, scenario)
    assert report["exit"] == 2
    message = _unwrapped(report["message"])
    assert _unwrapped(reason) in message
    assert _unwrapped(named) in message
    assert "-Rollback -RestoreDatabase" in report["message"]
    calls = report["calls"]
    assert not [c for c in calls if c.startswith(("stop ", "process ", "rename ", "exe "))]
    assert _folders(report) == {"ARCILOGGER": "1.0.0", "ARCILOGGER.previous": "0.9.0"}
    assert _running(report) == NEW_SERVICES
    assert report["tasks"] == {"Replica": "Disabled", "Seal": "Ready", "VerifyDaily": "Ready"}
    assert report["state"].get("last_failure") is None


class _FakeConnection:
    """What ``arcilogger-db``'s handlers do with a connection when the database parts are
    replaced (the installer's side of the interface is tested, not the database's)."""

    def __enter__(self) -> _FakeConnection:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


class _FakeEngine:
    def connect(self) -> _FakeConnection:
        return _FakeConnection()

    def dispose(self) -> None:
        return None


def _db_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str], capsys: Any
) -> tuple[int, str]:
    """The real ``arcilogger-db`` parser and handler for ``argv`` (``--config`` appended)."""
    from arcilogger_db import cli

    monkeypatch.setattr(cli, "_engine", lambda config: _FakeEngine())
    config = tmp_path / "arcilogger.toml"
    config.write_text(f'data_dir = "{(tmp_path / "data").as_posix()}"\n', encoding="utf-8")
    capsys.readouterr()
    code = cli.main([*argv, "--config", str(config)])
    return code, capsys.readouterr().out


def _installer_downgrade_argv(revision: str) -> list[str]:
    """The arguments Invoke-SchemaDowngradeStep passes, from the installer's own text."""
    text = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    match = re.search(r"^\$SchemaDowngradeCommand = @\(([^)]*)\)$", text, re.MULTILINE)
    assert match, "the installer names its command in $SchemaDowngradeCommand"
    command = re.findall(r"'([^']*)'", match.group(1))
    step = text[text.index("function Invoke-SchemaDowngradeStep") :]
    call = "@($SchemaDowngradeCommand) + @('--to', $Plan.to, '--json', '--config', $ConfigPath)"
    assert call in step
    return [*command, "--to", revision, "--json"]


def test_the_installers_downgrade_call_and_its_json_match_arcilogger_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Issue #122, the interface between the two halves: the installer's exact arguments go
    through the real ``arcilogger-db`` parser to the schema handler, and every field the
    installer reads from the answer is in the JSON that handler prints (``to`` as the target)."""
    from arcilogger_db import cli
    from arcilogger_db.downgrade import DowngradeResult

    seen: list[str] = []

    def downgrade(connection: Any, revision: str, **_kwargs: Any) -> DowngradeResult:
        seen.append(revision)
        return DowngradeResult(
            before=("0021_db_window",),
            after=(revision,),
            retention_before=30,
            retention_after=400,
            audit_id=12,
            upgrade_audit_id=11,
        )

    monkeypatch.setattr(cli, "downgrade_schema", downgrade)
    target = "0020_fg_traffic_transip_time"
    code, out = _db_cli(monkeypatch, tmp_path, _installer_downgrade_argv(target), capsys)
    assert code == 0
    assert seen == [target]
    document = json.loads(out)
    text = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    step = text[text.index("function Invoke-SchemaDowngradeStep") :]
    step = step[: step.index("\nfunction ")]
    fields = set(re.findall(r"-Object \$answer -Name '(\w+)'", step))
    assert fields == {"to", "from", "retention_days", "audit_id", "upgrade_audit_id"}
    assert fields <= set(document)
    assert set(re.findall(r"-Object \$days -Name '(\w+)'", step)) == set(document["retention_days"])
    assert document["to"] == target


@pytest.mark.parametrize(("revisions", "code"), [(("0021_db_window",), 0), (("0020_x",), 1)])
def test_the_installers_reading_of_arcilogger_db_current_matches_its_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    revisions: tuple[str, ...],
    code: int,
) -> None:
    """Get-DatabaseSchemaRevision's pattern finds the revision in what the real ``arcilogger-db
    current`` prints, at this version's head (0) and below it (1); no schema prints none."""
    from arcilogger_db import cli

    monkeypatch.setattr(cli, "head_revisions", lambda: ("0021_db_window",))
    text = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    function = text[text.index("function Get-DatabaseSchemaRevision") :]
    pattern = re.search(r"\[regex\]::Match\(\[string\]\$result\.StdOut, '([^']+)'\)", function)
    assert pattern, "the installer's pattern"
    assert "@('current', '--config', $ConfigPath)" in function
    regex = re.compile(pattern.group(1).replace("(?m)", ""), re.MULTILINE)
    for current, exit_code in ((revisions, code), ((), 1)):
        monkeypatch.setattr(cli, "current_revisions", lambda connection, c=current: c)
        result, out = _db_cli(monkeypatch, tmp_path, ["current"], capsys)
        assert result == exit_code
        match = regex.search(out)
        if current:
            assert match, out
            assert match.group(1) == current[0], out
        else:
            assert match is None, out


#: arcilogger.toml as the harness writes it before an upgrade (no key a version before the
#: browser administration would refuse).
CONFIG_BEFORE_UPGRADE = 'site_name = "Kurum"\n[[sources]]\nname = "fw"\naddress = "172.20.10.1"\n'
ROLLED_BACK = (
    "Tarayıcıdan yapılan sonraki değişiklikler geri alındı; denetim kaydında duruyorlar "
    "[later browser changes were rolled back; they remain in the audit log]"
)


def test_rollback_removes_the_administration_agent_and_keeps_sealing(
    engine: str, tmp_path: Path
) -> None:
    """Contract 2.16: a rollback to a version without ArciAdmin stops it first, removes its
    registration and starts the previous version's services; its Python must load the
    configuration first, which it does when the browser added nothing it does not know."""
    report = simulate(engine, tmp_path, "rollback")
    assert report["exit"] is None, report["message"]
    folders = _folders(report)
    assert folders.pop("ARCILOGGER") == "0.9.0"
    assert list(folders.values()) == ["1.0.0"]
    assert next(iter(folders)).startswith("ARCILOGGER.rolled-back-")
    assert set(report["services"]) == ALL_SERVICES, "ArciAdmin is not part of 0.9.0"
    assert _running(report) == ALL_SERVICES
    calls = report["calls"]
    stops = [c for c in calls if c.startswith("stop ")]
    assert stops[0] == "stop ArciAdmin", "the agent stops before the services it configures"
    assert "exe sc.exe delete ArciAdmin" in calls
    assert "ArciAdmin: hizmet sarmalayıcısı bu sürümde yok" in report["stdout"]
    check = calls.index("config-check 0.9.0")
    assert check < next(i for i, c in enumerate(calls) if c.startswith("exe ArciCollector.exe"))
    assert report["config"] == CONFIG_BEFORE_UPGRADE, "a configuration that loads stays"
    assert not [name for name in report["config_files"] if ".refused-" in name]
    assert _unwrapped(ROLLED_BACK) not in _unwrapped(report["stdout"])
    assert report["tasks"] == {"Replica": "Disabled", "Seal": "Ready", "VerifyDaily": "Ready"}


def test_rollback_puts_back_the_configuration_from_before_the_upgrade(
    engine: str, tmp_path: Path
) -> None:
    """The browser switched a source off (enabled = false) after the upgrade: the previous
    version's Config refuses the key (extra="forbid"), so the copy kept before the upgrade comes
    back, the refused file stays beside it and the operator is told what that undoes."""
    report = simulate(engine, tmp_path, "rollback-incompatible")
    assert report["exit"] is None, report["message"]
    assert report["config"] == CONFIG_BEFORE_UPGRADE
    refused = [
        name for name in report["config_files"] if name.startswith("arcilogger.toml.refused-")
    ]
    assert len(refused) == 1, report["config_files"]
    kept = tmp_path / "sim" / "programdata" / "ARCILOGGER" / refused[0]
    assert "enabled = false" in kept.read_text(encoding="utf-8")
    assert _unwrapped(ROLLED_BACK) in _unwrapped(report["stdout"])
    assert any(ROLLED_BACK in warning for warning in report["health"]["warnings"])
    assert _running(report) == ALL_SERVICES
    calls = report["calls"]
    assert calls.count("config-check 0.9.0") == 2, "the copy is checked too"


def test_rollback_without_the_copy_asks_for_the_configuration_to_be_fixed(
    engine: str, tmp_path: Path
) -> None:
    report = simulate(engine, tmp_path, "rollback-no-copy")
    assert report["exit"] == 3
    assert _unwrapped("fix it by hand]") in _unwrapped(report["stdout"])
    assert report["state"]["last_failure"]["operation"] == "rollback"


def test_upgrade_keeps_a_copy_of_the_configuration_for_a_rollback(
    engine: str, tmp_path: Path
) -> None:
    """Contract 2.16: before an upgrade changes anything (after the database backup),
    arcilogger.toml is copied and the copy's name remembered for a later rollback."""
    report = simulate(engine, tmp_path, "success")
    copy = Path(report["state"]["config_before_upgrade"])
    assert re.fullmatch(r"arcilogger\.toml\.before-upgrade-\d{8}-\d{6}", copy.name), copy.name
    assert copy.name in report["config_files"]
    assert copy.read_text(encoding="utf-8") == CONFIG_BEFORE_UPGRADE
    calls = report["calls"]
    assert calls.index("pg pg_dump.exe") < calls.index("stop ArciCollector")


def test_health_check_waits_for_the_api_and_the_certificate(engine: str, tmp_path: Path) -> None:
    """Services report "Running" before Python has imported and Caddy has its certificate."""
    report = simulate(engine, tmp_path, "health-slow")
    health = report["health"]
    assert health["exit_code"] == 0
    assert "selftest" in report["calls"], "the health check ends with the self-test"
    assert health["warnings"] == []
    assert health["api_calls"] == 3, "polled until the API answered"
    assert health["https_calls"] == 2, "polled until the TLS handshake worked"
    assert health["root_copied"] is True


def test_health_check_reports_an_api_that_never_answers(engine: str, tmp_path: Path) -> None:
    health = simulate(engine, tmp_path, "health-api-down")["health"]
    assert health["exit_code"] == 1, "done with warnings"
    assert health["api_calls"] > 3, "polled for -HealthWaitSeconds"
    assert health["https_calls"] == 1, "Caddy answering 502 proves TLS; no further wait"
    assert any(w.startswith("API health") for w in health["warnings"])
    assert any(w == "HTTPS health: HTTP 502" for w in health["warnings"])


def test_health_check_follows_the_configured_api_port(engine: str, tmp_path: Path) -> None:
    """[api] host/port of arcilogger.toml, not a fixed 127.0.0.1:8000 (wildcard -> loopback)."""
    health = simulate(engine, tmp_path, "health-port")["health"]
    assert health["api_uri"] == "http://127.0.0.1:18641/api/v1/health"
    assert health["exit_code"] == 0
    assert health["warnings"] == []


def test_next_steps_print_the_setup_token_command(engine: str, tmp_path: Path) -> None:
    """The first administrator: the exact command with the installed program and config paths."""
    stdout = simulate(engine, tmp_path, "next-steps")["stdout"]
    sim = tmp_path / "sim"
    api_exe = sim / "program" / "ARCILOGGER" / "venv" / "Scripts" / "arcilogger-api.exe"
    config = sim / "programdata" / "ARCILOGGER" / "arcilogger.toml"
    shown = re.search(r'& "([^"]+)" setup-token --config "([^"]+)"', stdout)
    assert shown is not None, stdout
    assert Path(shown.group(1).replace("\\", "/")) == api_exe
    assert Path(shown.group(2).replace("\\", "/")) == config
    assert "https://172.20.20.15/setup" in stdout
    # With the default folders this is the command docs/KURULUM.md gives (decision 7).
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    assert "$ApiExe = Join-Path $Venv 'Scripts\\arcilogger-api.exe'" in script
    assert "$Venv = Join-Path $InstallDir 'venv'" in script
    assert "Join-Path $env:ProgramFiles 'ARCILOGGER'" in script
    assert "$ConfigPath = Join-Path $ProgramDataDir 'arcilogger.toml'" in script


def test_next_steps_follow_the_time_stamp_provider(engine: str, tmp_path: Path) -> None:
    """Contract 2.4: with TÜRKTRUST, step 3 says where its account goes and (0.3.1) that its H7
    root ships with the product and where it is; Kamu SM's Java, Zamane client and credit lines
    stay with Kamu SM. No secret is asked or shown. Without a readable configuration the text is
    TÜRKTRUST's, the default of a new installation (0.4.0 D3)."""
    kamusm = simulate(engine, tmp_path, "next-steps-zamane")["stdout"]
    assert "3. Kamu SM test hesabı [test account]:" in kamusm
    assert "secret set kamusm.customer" in kamusm
    assert "TÜRKTRUST" not in kamusm
    for scenario in ("next-steps-turktrust", "next-steps"):
        run = tmp_path / scenario
        run.mkdir()
        stdout = simulate(engine, run, scenario)["stdout"]
        assert_turktrust_step(stdout, run)


def assert_turktrust_step(stdout: str, run: Path) -> None:
    step = stdout[stdout.index("   3. ") : stdout.index("   4. ")]
    assert step.startswith("   3. TÜRKTRUST zaman damgası hesabı [time-stamp account]:")
    assert "Ayarlar → Zaman damgası" in step
    assert "[enter the user name and password under Settings → Time stamping" in step
    assert "secret set turktrust.username" in step
    assert "secret set turktrust.password" in step
    assert "TÜRKTRUST'un H7 kökü ürünle gelir" in step
    assert "yasal kök sayılır [TÜRKTRUST's H7 root ships with the product" in step
    roots = run / "sim" / "programdata" / "ARCILOGGER" / "kamusm-roots"
    shown = re.search(r"ürünle gelir ve (.+) içine konmuştur", step)
    assert shown is not None, step
    assert Path(shown.group(1).replace("\\", "/")) == roots
    for word in ("Kamu SM", "kamusm.", "Java", "Zamane", "kontör", "credit"):
        assert word not in step, word


def test_next_steps_explain_re_stamping_and_the_revocation_lists(
    engine: str, tmp_path: Path
) -> None:
    """#103 step 6 (W5-E): for every provider, step 3 ends with the Renew and CrlFetch tasks and,
    for strict outbound mode, tsa.crl_urls; it asks for nothing and names no secret."""
    for scenario in ("next-steps", "next-steps-turktrust", "next-steps-zamane"):
        run = tmp_path / scenario
        run.mkdir()
        stdout = simulate(engine, run, scenario)["stdout"]
        step = " ".join(stdout[stdout.index("   3. ") : stdout.index("   4. ")].split())
        assert "Yeniden damgalama ve iptal listeleri [re-stamping and revocation lists]" in step
        assert "Renew görevi (her gün 02:30)" in step
        assert "CrlFetch görevi (her gün 00:30)" in step
        assert "tsa.renew_before_days" in step
        assert "R20-renewal, R20-cert, R20-crl" in step
        assert re.search(r'& "[^"]+arcilogger-core\.exe" renew --dry-run', step), step
        assert "Sıkı giden kipte (-StrictOutbound) iptal listelerinin adreslerini" in step
        assert "[in strict outbound mode enter the lists' addresses in tsa.crl_urls" in step
        assert "(TCP 80 ve 443)" in step
        # The block closes step 3, after the provider's own lines.
        assert step.index("secret set") < step.index("Yeniden damgalama ve iptal listeleri")


def test_the_java_check_is_for_zamane_only() -> None:
    """Contract 2.4: the Java and Zamane-jar warnings return before any check for another
    provider (turktrust, rfc3161, mock)."""
    check = _function(INSTALL_SCRIPT.read_text(encoding="utf-8-sig"), "Test-JavaForZamane")
    guard = "-Path 'tsa.provider' -Default 'mock') -ne 'zamane') { return }"
    assert guard in check
    assert check.index(guard) < check.index("tsa.java")


def test_next_steps_say_which_sources_to_add(engine: str, tmp_path: Path) -> None:
    """Without a log source the next steps name the file, what to add and what happens until
    then; with sources (or when they were not read) they say nothing about them."""
    assert "Log kaynağı yok" not in simulate(engine, tmp_path, "next-steps")["stdout"]
    shown = re.compile(
        r"Log kaynağı yok \[no log source yet\]: .* \[\[sources\]\] kayıtlarını (.+) dosyasına"
    )
    for scenario in ("next-steps-no-sources", "next-steps-no-sources-firewall"):
        run = tmp_path / scenario
        run.mkdir()
        stdout = simulate(engine, run, scenario)["stdout"]
        found = shown.search(stdout)
        assert found is not None, stdout
        config = run / "sim" / "programdata" / "ARCILOGGER" / "arcilogger.toml"
        assert Path(found.group(1).replace("\\", "/")) == config
        assert "to this file; its examples are commented out]" in stdout
        assert "docs\\DEVICE-SETUP.md bölüm 4" in stdout
        if scenario.endswith("-firewall"):
            assert "[until then the firewall opens 514 to no sender" in stdout
            assert "kurulumu yeniden çalıştırın" in stdout
        else:
            assert "[until then every sender counts as unknown" in stdout
            assert "hizmetleri yeniden başlatın" in stdout


def test_next_steps_after_a_reinstall_over_a_kept_configuration(
    engine: str, tmp_path: Path
) -> None:
    """The arcilogger.toml a removal kept, read before Python is installed: without [[sources]]
    the run ends with the preflight warning in its summary and the next steps' instruction."""
    report = simulate(engine, tmp_path, "next-steps-kept-config")
    config = tmp_path / "sim" / "programdata" / "ARCILOGGER" / "arcilogger.toml"
    warnings = report["health"]["warnings"]
    assert len(warnings) == 1, warnings
    assert warnings[0].startswith("Log kaynağı yok [no log source]: ")
    assert Path(warnings[0].split(": ", 1)[1].split(" içinde ")[0].replace("\\", "/")) == config
    assert "Log kaynağı yok [no log source yet]: " in report["stdout"]
    assert "[until then every sender counts as unknown" in report["stdout"]


def _db_license_calls(report: dict[str, Any], tmp_path: Path) -> list[tuple[list[str], int]]:
    """The "arcilogger-db license ..." calls of a simulation: the arguments before --config
    (checked to be the installation's arcilogger.toml) and the time limit."""
    config = tmp_path / "sim" / "programdata" / "ARCILOGGER" / "arcilogger.toml"
    calls = []
    for process in report["processes"]:
        assert process["exe"] == "arcilogger-db.exe", process
        assert process["allow_failure"] is True, "the exit code is evaluated, never thrown"
        arguments, _, path = process["arguments"].rpartition(" --config ")
        assert Path(path.replace("\\", "/")) == config, process
        calls.append((arguments.split(" "), process["timeout"]))
    return calls


def _step_six(stdout: str) -> list[str]:
    lines = stdout.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("   6. Lisans [licence]: "))
    return lines[start:]


@pytest.mark.parametrize(
    ("scenario", "head"),
    [
        (
            "next-steps-license-trial",
            "deneme süresi 14 gündür [14-day trial]. İstek kodu [request code]:",
        ),
        (
            "next-steps-license-expired",
            "deneme süresi doldu [trial over]. İstek kodu [request code]:",
        ),
        (
            "next-steps-license-wrong-server",
            "lisans durumu [licence state] wrong_server. İstek kodu [request code]:",
        ),
    ],
)
def test_next_steps_print_the_request_code(
    engine: str, tmp_path: Path, scenario: str, head: str
) -> None:
    """Contract 9.4: step 6 asks the CLI for the licence state and the request code (5 s each)
    and prints the code on one line with where to send it."""
    report = simulate(engine, tmp_path, scenario)
    lines = _step_six(report["stdout"])
    assert lines[0] == "   6. Lisans [licence]: " + head
    assert lines[1] == "      ARCIREQ1-ABCDE-FGHJK-MNPQR-ST"
    assert lines[2:4] == list(REQUEST_CODE_MAIL)
    assert _db_license_calls(report, tmp_path) == [
        (["license", "status", "--json"], 5),
        (["license", "request-code"], 5),
    ]


def test_next_steps_show_the_licensee_instead_of_the_code(engine: str, tmp_path: Path) -> None:
    report = simulate(engine, tmp_path, "next-steps-licensed")
    lines = _step_six(report["stdout"])
    assert lines[0] == "   6. Lisans [licence]: lisanslı [licensed]: Örnek A.Ş."
    assert "ARCIREQ1" not in report["stdout"]
    assert "arman@khadangan.com" not in report["stdout"]
    assert _db_license_calls(report, tmp_path) == [(["license", "status", "--json"], 5)]


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("next-steps-license-db-down", "(veritabanına ulaşılamadı [database unreachable])"),
        (
            "next-steps-license-slow",
            "5 saniyede bitmedi, durduruldu [did not finish within 5 s, stopped]",
        ),
        # The simulated arcilogger-db.exe is no program: starting it fails.
        ("next-steps", "("),
    ],
)
def test_next_steps_print_the_request_code_command_when_it_fails(
    engine: str, tmp_path: Path, scenario: str, reason: str
) -> None:
    report = simulate(engine, tmp_path, scenario)
    lines = _step_six(report["stdout"])
    assert lines[0].startswith(
        "   6. Lisans [licence]: istek kodu alınamadı [request code not available] "
    )
    assert reason in lines[0]
    assert lines[0].endswith(
        "; daha sonra yönetici PowerShell'inde çalıştırın "
        "[run it later in an administrator PowerShell]:"
    )
    command = re.fullmatch(r'      & "([^"]+)" license request-code --config "([^"]+)"', lines[1])
    assert command is not None, lines[1]
    sim = tmp_path / "sim"
    db_exe = sim / "program" / "ARCILOGGER" / "venv" / "Scripts" / "arcilogger-db.exe"
    assert Path(command.group(1).replace("\\", "/")) == db_exe
    assert (
        Path(command.group(2).replace("\\", "/"))
        == sim / "programdata" / "ARCILOGGER" / "arcilogger.toml"
    )
    assert lines[2:4] == list(REQUEST_CODE_MAIL)


def test_license_file_is_installed_with_the_cli(engine: str, tmp_path: Path) -> None:
    report = simulate(engine, tmp_path, "license-install-ok")
    lic = tmp_path / "sim" / "customer.lic"
    [(arguments, timeout)] = _db_license_calls(report, tmp_path)
    assert arguments[:2] == ["license", "install"]
    assert Path(arguments[2].replace("\\", "/")) == lic
    assert arguments[3:] == ["--json"]
    assert timeout == 120
    assert (
        f"Lisans yüklendi [licence installed]: {LICENSE_ID}; durum [state]: licensed"
        in report["stdout"]
    )
    assert report["health"]["warnings"] == []


OTHER_SERVER_TR = (
    "Lisans bu sunucu için düzenlenmemiş (bu sunucu: XW68-7K1Z-5FGV-AGT8). Yeni lisans için "
    "istek kodunu gönderin."
)
OTHER_SERVER_EN = (
    "The licence was not issued for this server (this server: XW68-7K1Z-5FGV-AGT8). Send the "
    "request code for a new licence."
)


@pytest.mark.parametrize(
    ("scenario", "reason", "later"),
    [
        ("license-install-refused", f"{OTHER_SERVER_TR} [{OTHER_SERVER_EN}]", False),
        ("license-install-db-down", "veritabanına ulaşılamadı [database unreachable]", True),
        ("license-install-crash", "simulated: arcilogger-db.exe could not be started", True),
    ],
)
def test_license_problems_are_warnings_not_failures(
    engine: str, tmp_path: Path, scenario: str, reason: str, later: bool
) -> None:
    """Exit 1 (refused: the product's message_tr [message_en]), exit 3 (database unreachable) or
    a program that cannot run: a warning, never an exception (simulate checks that none
    escaped), so the installation goes on and ends with exit code 1."""
    report = simulate(engine, tmp_path, scenario)
    [warning] = report["health"]["warnings"]
    prefix = "Lisans dosyası yüklenmedi [licence file not installed]: "
    if later:
        assert warning.startswith(f"{prefix}{reason}. Daha sonra yönetici PowerShell'inde ")
        assert re.search(
            r' license install "[^"]+customer\.lic" --config "[^"]+arcilogger\.toml"$', warning
        )
    else:
        # The same file would be refused again: no command to run later.
        assert warning == prefix + reason


def test_upgrade_with_a_refused_licence_completes(engine: str, tmp_path: Path) -> None:
    """The licence step runs after the migration and never triggers the recovery: the new
    version runs (5651 functions on), the licence state stays what it was."""
    report = simulate(engine, tmp_path, "upgrade-license-refused")
    assert report["exit"] is None, report["message"]
    assert _folders(report) == {"ARCILOGGER": "2.0.0", "ARCILOGGER.previous": "1.0.0"}
    assert _running(report) == NEW_SERVICES
    calls = report["calls"]
    migration = next(
        i for i, c in enumerate(calls) if c.startswith("exe arcilogger-db.exe upgrade --config ")
    )
    licence = next(
        i for i, c in enumerate(calls) if c.startswith("process arcilogger-db.exe license install ")
    )
    assert migration < licence < calls.index("start ArciIngest")
    assert report["health"]["warnings"] == [
        "Lisans dosyası yüklenmedi [licence file not installed]: "
        f"{OTHER_SERVER_TR} [{OTHER_SERVER_EN}]"
    ]
    assert "last_failure" not in report["state"], "no recovery ran"


def test_first_install_shows_the_setup_token_and_stores_kamusm_credentials(
    engine: str, tmp_path: Path
) -> None:
    """After the transcript: the token on the console only, the Kamu SM secrets on stdin (a
    site that chose Kamu SM)."""
    report = simulate(engine, tmp_path, "first-install-console-zamane")
    stdout = report["stdout"]
    assert "SIMULATED-SETUP-TOKEN" in stdout
    assert "https://172.20.20.15/setup" in stdout, "with the browser address"
    assert "https://localhost/setup" in stdout
    processes = report["processes"]
    assert [p["arguments"].split(" --config ")[0] for p in processes][:1] == ["setup-token"]
    stored = {
        p["arguments"].rsplit(" ", 1)[-1]: p for p in processes if " secret set " in p["arguments"]
    }
    # The names the core's Kamu SM client reads (arcilogger_core.secretstore).
    assert set(stored) == {KAMUSM_CUSTOMER, KAMUSM_PASSWORD}
    assert stored[KAMUSM_CUSTOMER]["stdin"] == "7654321\n"
    assert stored[KAMUSM_PASSWORD]["stdin"] == "kamu-sim-pw-1\n"  # gitleaks:allow
    for process in stored.values():
        assert set(process["redact"]) == {"7654321", "kamu-sim-pw-1"}, "never printed"
        assert "7654321" not in process["arguments"], "never on a command line"
        assert "kamu-sim-pw-1" not in process["arguments"], "never on a command line"
    # Each "secret set" replaced secrets.json: ArciAdmin's entry comes back after the last one.
    order = [p["exe"] for p in processes]
    assert order.index("Set-ArciAclEntry") > max(
        i for i, p in enumerate(processes) if " secret set " in p["arguments"]
    )
    secure = [c for c in report["calls"] if c.startswith("read-host secure=True")]
    assert len(secure) == 1, "the password is read hidden"
    assert "parola" in secure[0]
    assert "kamu-sim-pw-1" not in stdout


def test_first_install_with_turktrust_shows_the_token_and_asks_nothing(
    engine: str, tmp_path: Path
) -> None:
    """0.4.0 D2/D3: on a TÜRKTRUST site (the default) the window shows the setup token and asks
    no question; TÜRKTRUST's account is entered in the browser (the next steps say where)."""
    report = simulate(engine, tmp_path, "first-install-console")
    assert "SIMULATED-SETUP-TOKEN" in report["stdout"]
    assert [p["arguments"].split(" --config ")[0] for p in report["processes"]] == ["setup-token"]
    assert not [c for c in report["calls"] if c.startswith("read-host")], "no question"
    assert "Kamu SM" not in report["stdout"]


def test_first_install_token_bypasses_transcripts_and_redirection(
    engine: str, tmp_path: Path
) -> None:
    """A transcript or a redirection started outside the installer (by the operator or a Group
    Policy) records Write-Host; the token line goes to the console handle and is not in it."""
    report = simulate(engine, tmp_path, "first-install-captured")
    assert report["stdout"].count("SIMULATED-SETUP-TOKEN") == 2, "shown both times"
    transcript = report["transcript"]
    redirected = report["redirected"]
    # The text around the token is captured (so the capture works), the token itself is not.
    assert "İlk yönetici [first administrator]" in transcript
    assert "İlk yönetici [first administrator]" in redirected
    assert "PowerShell kayıtlarına (transcript, yönlendirme) yazılmadı" in transcript
    assert "SIMULATED-SETUP-TOKEN" not in transcript
    assert "SIMULATED-SETUP-TOKEN" not in redirected
    assert "Geçerlilik: 24 saat." in transcript, "the Turkish lines stay Write-Host"


def test_first_install_over_an_existing_administrator_needs_no_token(
    engine: str, tmp_path: Path
) -> None:
    """A reinstallation over a kept database: setup-token exits 4, which is no failure."""
    report = simulate(engine, tmp_path, "first-install-admin-exists")
    stdout = report["stdout"]
    assert "Bir yönetici hesabı zaten var" in stdout, "the API's own reason"
    assert "Kurulum anahtarı gerekmiyor" in stdout
    assert "create-admin" in stdout
    assert "alınamadı" not in stdout, "no 'fix it and run setup-token' instruction"
    assert "[fix it and run]" not in stdout
    assert "https://localhost/setup" not in stdout


def test_first_install_without_a_person_at_the_console_shows_and_asks_nothing(
    engine: str, tmp_path: Path
) -> None:
    """Redirected output, -NonInteractive or CI: no token in a captured log, no question."""
    report = simulate(engine, tmp_path, "first-install-quiet")
    assert report["processes"] == []
    assert not [c for c in report["calls"] if c.startswith("read-host")]
    assert "SIMULATED-SETUP-TOKEN" not in report["stdout"]


def _power_call(report: dict[str, Any], tmp_path: Path) -> str:
    """How the Set-ArciPower.ps1 stub was called: "remove=True" or "remove=False"."""
    called, _, state = str(report["power"]).partition(" state=")
    expected = tmp_path / "sim" / "programdata" / "ARCILOGGER" / "install" / "power-state.json"
    assert Path(state) == expected, report["power"]
    return called


def test_desktop_upgrade_applies_the_power_settings(engine: str, tmp_path: Path) -> None:
    report = simulate(engine, tmp_path, "desktop-upgrade")
    assert report["exit"] is None, report["message"]
    assert _power_call(report, tmp_path) == "remove=False"
    # On Windows Server (the other simulations) the power settings are not touched.
    server = tmp_path / "server"
    server.mkdir()
    assert simulate(engine, server, "success")["power"] is None


def test_uninstall_restores_the_recorded_power_settings(engine: str, tmp_path: Path) -> None:
    report = simulate(engine, tmp_path, "uninstall-desktop")
    assert report["exit"] is None, report["message"]
    assert _power_call(report, tmp_path) == "remove=True"


def test_uninstall_removes_programs_and_keeps_data(engine: str, tmp_path: Path) -> None:
    report = simulate(engine, tmp_path, "uninstall")
    assert report["exit"] is None, report["message"]
    assert _folders(report) == {"ARCILOGGER.notes": None}, "only ARCILOGGER's program folders"
    assert report["services"] == {}
    assert report["tasks"] == {}
    assert report["firewall"] == "remove=True"
    assert report["power"] is None, "nothing recorded: nothing to restore"
    assert report["data_kept"] is True
    assert report["config_kept"] is True
    calls = report["calls"]
    # The tasks are paused before anything else; installer\ and VERSION.json go last, with the
    # folder itself (a refused file leaves the script that can finish the removal).
    assert calls.index("unregister Seal state=Disabled") < calls.index("remove ARCILOGGER")
    removed = [c for c in calls if c.startswith("remove ")]
    program_removal = removed[: removed.index("remove ARCILOGGER") + 1]
    assert {"remove venv", "remove services", "remove caddy"} <= set(program_removal)
    assert program_removal[-1] == "remove ARCILOGGER"
    assert "remove installer" not in program_removal
    assert "remove VERSION.json" not in program_removal


def test_uninstall_waits_for_a_running_evidence_job(engine: str, tmp_path: Path) -> None:
    """A sealing run holds python.exe of the program folder open: wait for it, then remove."""
    report = simulate(engine, tmp_path, "uninstall-busy")
    assert report["exit"] is None, report["message"]
    calls = report["calls"]
    assert "seal instance finished" in calls
    assert calls.index("seal instance finished") < calls.index("stop ArciWeb")
    assert not [c for c in calls if c.startswith("unregister") and c.endswith("state=Running")]
    assert _folders(report) == {"ARCILOGGER.notes": None}
    assert report["services"] == {}
    assert report["tasks"] == {}


def test_uninstall_with_a_job_that_does_not_finish_changes_nothing(
    engine: str, tmp_path: Path
) -> None:
    report = simulate(engine, tmp_path, "uninstall-busy-stuck")
    assert report["exit"] == 2, "stopped before any change"
    assert "[task still running]" in report["message"]
    assert "[nothing removed]" in report["message"]
    assert not [c for c in report["calls"] if c.startswith(("stop ", "exe sc.exe", "remove "))]
    assert report["firewall"] is None, "the firewall rules stay"
    assert _running(report) == ALL_SERVICES
    assert _folders(report)["ARCILOGGER"] == "1.0.0"
    assert _folders(report)["ARCILOGGER.previous"] == "0.9.0"
    # The paused jobs run again; the one the operator switched off stays off.
    assert report["tasks"]["VerifyDaily"] == "Ready"
    assert report["tasks"]["Replica"] == "Disabled"


def test_setup_uninstaller_reports_a_failed_removal() -> None:
    """The removal script can stop (a task still running): the operator is told how to retry."""
    text = (INSTALLER / "ARCILOGGER.iss").read_bytes()[len(BOM) :].decode("utf-8")
    step = text[text.index("procedure CurUninstallStepChanged") :]
    step = step[: step.index("\nend;")]
    assert "(ResultCode <> 0) and (ResultCode <> 1)" in step
    assert "CustomMessage('UninstallFailed')" in step
    for language in ("turkish", "english"):
        message = re.search(rf"(?m)^{language}\.UninstallFailed=(.+)$", text)
        assert message is not None, language
        assert "%1" in message.group(1)
        assert '-File "%2" -Uninstall%3' in message.group(1), "the retry keeps -RemoveData"


# --- removal with the data (-Uninstall -RemoveData, contract addendum C8) ------------------------


def test_setup_uninstaller_asks_whether_to_delete_the_data_too() -> None:
    """Owner decision Q6: the uninstaller offers "Tüm verileri de sil"; No is the default button,
    a silent uninstall keeps the data, and Yes only passes -RemoveData: the script shows what
    goes and asks for the organisation name before it changes anything."""
    text = (INSTALLER / "ARCILOGGER.iss").read_bytes()[len(BOM) :].decode("utf-8")
    step = text[text.index("procedure CurUninstallStepChanged") :]
    step = step[: step.index("\nend;")]
    question = "SuppressibleMsgBox(CustomMessage('RemoveDataQuestion'), mbConfirmation, "
    assert question + "MB_YESNO or MB_DEFBUTTON2, IDNO) = IDYES then" in step
    assert step.index("if not UninstallSilent() then") < step.index("RemoveDataQuestion")
    assert "RemoveData := ' -RemoveData'" in step
    run = text[text.index("function RunRemoval") :]
    assert "'\" -Uninstall' + Extra" in run[: run.index("\nend;")]
    assert step.index("RemoveDataQuestion") < step.index(
        "RunRemoval(Script, RemoveData, ResultCode)"
    )
    # 2 with -RemoveData (name not confirmed, a check stopped it): the program is removed with
    # the data kept, never left running without its uninstall entry.
    fallback = step[step.index("(RemoveData <> '') and (ResultCode = 2)") :]
    assert "CustomMessage('DataNotRemoved')" in fallback
    assert fallback.index("RemoveData := '';") < fallback.index("RunRemoval(")
    for language, keep, wording in (
        ("turkish", "KORUNUR", "TÜM VERİLER DE SİLİNSİN Mİ? Bu GERİ ALINAMAZ."),
        ("english", "KEPT", "DELETE ALL THE DATA AS WELL? This CANNOT be undone."),
    ):
        message = re.search(rf"(?m)^{language}\.RemoveDataQuestion=(.+)$", text)
        assert message is not None, language
        assert keep in message.group(1)
        assert wording in message.group(1)
        assert "730" in message.group(1)
        assert "5651" in message.group(1)
        kept = re.search(rf"(?m)^{language}\.DataNotRemoved=(.+)$", text)
        assert kept is not None, language
        assert "14.1" in kept.group(1)


def test_removal_event_id_is_the_contract_s() -> None:
    """Event 4130 is registered with the other IDs of the source ARCILOGGER-Admin."""
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    assert int(Event.DATA_REMOVED) == 4130
    assert "Write-ArciEvent -Id 4130 -Level 'Warning'" in script


def _data_removal_report(engine: str, tmp_path: Path, scenario: str) -> dict[str, Any]:
    report = simulate(engine, tmp_path, scenario)
    left = report["data_left"]
    report["data_left"] = [left] if isinstance(left, str) else left
    return report


def test_uninstall_with_the_data_removes_the_database_and_every_folder(
    engine: str, tmp_path: Path
) -> None:
    """-Uninstall -RemoveData: the database (both, with the restore's replaced one) and its role,
    every ARCILOGGER folder of the data folder (sealed files too, locked on Windows), the backup
    folder outside it and the configuration folder; PostgreSQL's data directory and the
    operator's file stay, and so does the data folder that holds them."""
    report = _data_removal_report(engine, tmp_path, "uninstall-data")
    assert report["exit"] is None, report["message"]
    assert report["data_left"] == ["db", "notes.txt"]
    # [backup] dir: only the Backup task's files go; the other system's dump and the folder stay.
    assert report["backup_elsewhere_left"] is True
    assert report["backup_elsewhere_files"] == ["another-system.dump"]
    assert report["programdata_left"] is False
    assert _folders(report) == {"ARCILOGGER.notes": None}
    assert report["services"] == {}
    assert report["tasks"] == {}
    assert report["firewall"] == "remove=True"
    query, drop, role = report["sql"]
    assert "\\set db_names 'arcilogger,arcilogger_replaced_20261104120000'" in query
    assert "Not Valid" not in query, "only valid names from install\\state.json"
    assert "\\set db_names 'arcilogger,arcilogger_replaced_20261104120000'" in drop
    assert "DROP DATABASE IF EXISTS %I WITH (FORCE)" in drop
    assert "\\set role_name 'arcilogger'" in role
    assert "DROP ROLE IF EXISTS %I" in role
    calls = report["calls"]
    data = [c.removeprefix("remove-data ") for c in calls if c.startswith("remove-data ")]
    folders = ("spool", "vault", "exports", "state", "logs", "backups")
    assert data == [
        *(f"data/ARCILOGGER/{folder}" for folder in folders),
        "programdata/ARCILOGGER",
    ], "never db, notes.txt or the data folder that still holds them"
    assert "remove-dumps elsewhere/backups keep=False" in calls
    # Nothing is changed before the tasks are paused and the services are gone; event 4130 is
    # written before the first deletion and again after the data; then its source goes; the
    # firewall and power steps read their records in the configuration folder, which goes
    # after them; the program folder last.
    position = {call: index for index, call in enumerate(calls)}
    events = [index for index, call in enumerate(calls) if call == "event 4130 Warning"]
    assert len(events) == 2
    assert position["unregister Seal state=Disabled"] < events[0]
    assert events[0] < position["remove-data data/ARCILOGGER/spool"]
    assert position["remove-dumps elsewhere/backups keep=False"] < events[1]
    assert events[1] < position["event source removed"]
    assert position["event source removed"] < position["remove-data programdata/ARCILOGGER"]
    assert position["remove-data programdata/ARCILOGGER"] < position["remove ARCILOGGER"]
    event = report["event"]
    done = "[the database and the data folders are deleted; the configuration folder follows]"
    assert done in event
    assert "Örnek A.Ş." in event
    assert "arcilogger, arcilogger_replaced_20261104120000" in event
    assert "2 mühürlü gün [sealed days], en eskisi [oldest] 2026-11-05" in event
    kept = {item["id"]: item for item in report["plan"] if item["status"] == "kept"}
    assert set(kept) == {"keep.postgresql", "keep.other", "keep.remote"}
    confirmed = next(item for item in report["plan"] if item["id"] == "data.confirm")
    assert confirmed["status"] == "done"
    assert confirmed["detail"] == "Örnek A.Ş."


def test_uninstall_with_the_data_and_another_name_changes_nothing(
    engine: str, tmp_path: Path
) -> None:
    report = _data_removal_report(engine, tmp_path, "uninstall-data-wrong-name")
    assert report["exit"] == 2
    assert "[the organisation name was not confirmed, nothing removed]" in report["message"]
    assert not [c for c in report["calls"] if c.startswith(("stop ", "exe sc.exe", "remove "))]
    assert report["tasks"]["Seal"] == "Ready", "never paused"
    assert _running(report) == ALL_SERVICES
    assert report["data_kept"] is True
    assert report["programdata_left"] is True
    assert report["backup_elsewhere_left"] is True
    assert len(report["sql"]) == 1, "only the query"
    assert report["event"] is None


def _write_removal_config(tmp_path: Path, extra: str = "") -> Path:
    """arcilogger.toml of a dry run's installation: the organisation, its data folder."""
    config = tmp_path / "programdata" / "ARCILOGGER" / "arcilogger.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    data = tmp_path / "data" / "ARCILOGGER"
    data_dir = str(data).replace("'", "")
    config.write_text(
        f"site_name = \"{SITE_NAME}\"\ndata_dir = '{data_dir}'\n{extra}", encoding="utf-8"
    )
    return data


def test_dry_run_uninstall_with_the_data_plans_each_deletion(engine: str, tmp_path: Path) -> None:
    bundle = make_fake_bundle(tmp_path)
    program = write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    data = _write_removal_config(tmp_path)
    for name in ("vault/2026/11/06/manifest-2026-11-06.json", "spool/fw/2026-11-07.log"):
        (data / name).parent.mkdir(parents=True, exist_ok=True)
        (data / name).write_text("x", encoding="utf-8")
    (data / "db").mkdir()
    result, plan = dry_run(engine, tmp_path, bundle, "-Uninstall", "-RemoveData")
    assert_dry_run_exit(result, plan)
    ids = _ids(plan)
    _before(
        ids,
        "tasks.disable",
        "services.remove",
        "tasks.unregister",
        "data.event",
        "database.remove",
        "data.remove",
        "data.result",
        "eventlog.remove",
        "firewall.remove",
        "config.remove",
        "data.root",
        "program.remove",
    )
    removed = [item["detail"] for item in plan["items"] if item["id"] == "data.remove"]
    assert removed == [str(data / "spool"), str(data / "vault")], "only what is there"
    config = [item["detail"] for item in plan["items"] if item["id"] == "config.remove"]
    assert config == [str(tmp_path / "programdata" / "ARCILOGGER")]
    database = next(item for item in plan["items"] if item["id"] == "database.remove")
    assert database["detail"] == {"databases": ["arcilogger"], "role": "arcilogger"}
    confirm = next(item for item in plan["items"] if item["id"] == "data.confirm")
    assert confirm["status"] == "planned"
    assert confirm["detail"] == SITE_NAME
    kept = {item["id"] for item in plan["items"] if item["status"] == "kept"}
    assert "keep.data" not in kept
    assert "keep.database" not in kept
    assert str(program) in [i["detail"] for i in plan["items"] if i["id"] == "program.remove"]
    stdout = _unwrapped(result.stdout)
    assert _unwrapped("[ALL DATA WILL BE DELETED, IRREVERSIBLY]") in stdout
    assert _unwrapped("1 mühürlü gün [sealed days]; en eskisi [oldest] 2026-11-06") in stdout
    assert _unwrapped("en az 730 gün saklar") in stdout
    assert _unwrapped("hukuk danışmanınıza danışın") in stdout
    assert (data / "vault" / "2026" / "11" / "06" / "manifest-2026-11-06.json").is_file()


def test_dry_run_uninstall_with_the_data_keeps_the_database_with_skip_database(
    engine: str, tmp_path: Path
) -> None:
    bundle = make_fake_bundle(tmp_path)
    write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    _write_removal_config(tmp_path)
    result, plan = dry_run(engine, tmp_path, bundle, "-Uninstall", "-RemoveData", "-SkipDatabase")
    assert_dry_run_exit(result, plan)
    ids = _ids(plan)
    assert "database.remove" not in ids
    assert "keep.database" in ids
    assert "config.remove" in ids


@pytest.mark.parametrize(
    "extra", [["-RemoveData"], ["-ConfirmRemoveData", SITE_NAME], ["-Upgrade", "-RemoveData"]]
)
def test_remove_data_needs_uninstall(engine: str, tmp_path: Path, extra: list[str]) -> None:
    bundle = make_fake_bundle(tmp_path)
    result, plan = dry_run(engine, tmp_path, bundle, *extra, incomplete=True)
    assert result.returncode == 2, result.stdout + result.stderr
    assert _unwrapped("[only with -Uninstall]") in _unwrapped(result.stdout)
    assert "program.create" not in _ids(plan)


def test_confirm_remove_data_needs_remove_data(engine: str, tmp_path: Path) -> None:
    bundle = make_fake_bundle(tmp_path)
    result, _ = dry_run(
        engine, tmp_path, bundle, "-Uninstall", "-ConfirmRemoveData", SITE_NAME, incomplete=True
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert _unwrapped("[only with -RemoveData]") in _unwrapped(result.stdout)


@pytest.mark.parametrize("case", ["drive-root", "hard-link", "bad-record", "foreign-config"])
def test_dry_run_uninstall_with_the_data_refuses_before_any_change(
    engine: str, tmp_path: Path, case: str
) -> None:
    """A [backup] dir at a drive root, a link in a data folder (never followed), a data root record
    that cannot be used (the data folder is not certain) or a configuration folder with none of
    the installer's files: the removal stops with 2 before the tasks are paused."""
    bundle = make_fake_bundle(tmp_path)
    write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    root = "C:\\" if sys.platform == "win32" else "/"
    extra = f"[backup]\ndir = '{root}'\n" if case == "drive-root" else ""
    data = _write_removal_config(tmp_path, extra)
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_text("not ARCILOGGER's", encoding="utf-8")
    if case == "hard-link":
        (data / "vault").mkdir(parents=True)
        os.link(elsewhere, data / "vault" / "linked.txt")
    config = tmp_path / "programdata" / "ARCILOGGER" / "arcilogger.toml"
    if case == "bad-record":
        (config.parent / "data-root.txt").write_text("relative/path\n", encoding="utf-8")
    if case == "foreign-config":
        # A mistyped -ProgramDataDir: a folder with none of the installer's files.
        config.unlink()
        (config.parent / "someone-else.txt").write_text("keep", encoding="utf-8")
    result, plan = dry_run(
        engine,
        tmp_path,
        bundle,
        "-Uninstall",
        "-RemoveData",
        data_root=case != "bad-record",
        incomplete=True,
    )
    assert result.returncode == 2, result.stdout + result.stderr
    ids = _ids(plan)
    assert "data.refuse" in ids
    assert "tasks.disable" not in ids, "refused before any change"
    stdout = _unwrapped(result.stdout)
    assert _unwrapped("nothing removed]") in stdout
    expected = {
        "drive-root": "[a drive or share root]",
        "hard-link": "[a link (reparse point or hard link) in a folder to delete",
        "bad-record": "[the data folder is not certain: give it with -DataRoot",
        "foreign-config": "[the configuration folder holds none of the installer's files",
    }[case]
    assert _unwrapped(expected) in stdout
    assert elsewhere.read_text(encoding="utf-8") == "not ARCILOGGER's"
    if case == "foreign-config":
        assert (config.parent / "someone-else.txt").is_file()


_REMOVAL_FUNCTIONS_SCRIPT = r"""
param([string]$ModulePath, [string]$Base, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
Import-Module $ModulePath -Force
$sep = [System.IO.Path]::DirectorySeparatorChar
$data = Join-Path $Base 'data'
$config = Join-Path $Base 'programdata'
$program = Join-Path $Base 'program'
function Plan([hashtable]$Extra) {
    $arguments = @{ DataRoot = $data; ProgramDataDir = $config; InstallDir = $program }
    foreach ($key in $Extra.Keys) { $arguments[$key] = $Extra[$key] }
    $plan = Get-ArciDataRemovalPlan @arguments
    [ordered]@{
        targets = @($plan.Targets | ForEach-Object { $_.Path }); root = $plan.Root
        kinds = @($plan.Targets | ForEach-Object { $_.Kind })
        kept = @($plan.Kept | ForEach-Object { [ordered]@{ path = $_.Path; why = $_.Why } })
        problems = @($plan.Problems)
    }
}
$pgData = Join-Path $data 'db'
$results = [ordered]@{
    plain = (Plan @{ DataRootNames = @('spool', 'Vault', 'db', 'notes', 'yedek'); Keep = @($pgData);
            BackupDir = (Join-Path $data 'yedek') })
    backup_inside = (Plan @{ BackupDir = (Join-Path $data 'backups/scheduled') })
    backup_elsewhere = (Plan @{ BackupDir = (Join-Path $Base 'elsewhere') })
    pg_in_state = (Plan @{ Keep = @((Join-Path $data 'state/pg')) })
    program_in_backup = (Plan @{ BackupDir = $Base })
    program_in_config = (Plan @{ ProgramDataDir = $Base })
    backup_is_data = (Plan @{ BackupDir = $data; DataRootNames = @('db'); Keep = @($pgData) })
    unc_backup = (Plan @{ BackupDir = '\\nas\yedek\arcilogger' })
    nested = (Plan @{ ProgramDataDir = (Join-Path $data 'config') })
    system = (Plan @{ SystemFolders = @((Join-Path $data 'logs/Users')) })
    windows = (Plan @{
            BackupDir = (Join-Path $Base 'Windows/Temp/x')
            WindowsFolder = (Join-Path $Base 'Windows')
        })
    share_root = (Plan @{ BackupDir = '\\nas\yedek' })
}
$results['confirm'] = @(
    (Test-ArciRemovalConfirmation -Expected 'Örnek A.Ş.' -Typed '  örnek   a.ş. '),
    (Test-ArciRemovalConfirmation -Expected 'Örnek A.Ş.' -Typed 'Örnek A.S.'),
    (Test-ArciRemovalConfirmation -Expected 'Örnek A.Ş.' -Typed ''),
    (Test-ArciRemovalConfirmation -Expected '' -Typed ''),
    (Test-ArciRemovalConfirmation -Expected "Örnek`tA.Ş." -Typed 'Örnek A.Ş.')
)
# As Turkish counts letter case (İ/i); where the platform has no Turkish culture, ordinal only.
$results['turkish'] = (Test-ArciRemovalConfirmation -Expected 'İZMİR' -Typed 'izmir')
$replaced = 'arcilogger_replaced_20261104120000'
$sql = Get-ArciDatabaseRemovalSql -Name 'arcilogger' -Role 'arcilogger' `
    -Extra @($replaced, 'arcilogger') -Databases @('arcilogger')
$results['sql'] = [ordered]@{ query = $sql.Query; drop = $sql.Drop; role = $sql.Role }
$refused = @()
foreach ($bad in @("arcilogger'; DROP ROLE postgres; --", 'arci-logger', '9abc')) {
    try { [void](Get-ArciDatabaseRemovalSql -Name $bad -Role 'arcilogger'); $refused += $false }
    catch { $refused += $true }
}
$results['sql_refused'] = $refused
$answer = "database|arcilogger`r`ndatabase|$replaced`nrole|arcilogger|drop`n" +
"data_directory|D:\ARCILOGGER\db`n`n"
$parsed = ConvertFrom-ArciDatabaseRemovalQuery -Text $answer
$results['parsed'] = [ordered]@{
    databases = @($parsed.Databases); role = $parsed.Role; drop = $parsed.DropRole
    dir = $parsed.DataDirectory
}
$kept = ConvertFrom-ArciDatabaseRemovalQuery -Text "role|postgres|keep`n"
$results['parsed_keep'] = [ordered]@{
    databases = @($kept.Databases); role = $kept.Role; drop = $kept.DropRole
}
$owned = ConvertFrom-ArciDatabaseRemovalQuery -Text ("database|arcilogger`ndatabase|Bad-Name`n" +
    "owned|other_app`nrole|arcilogger|drop`n")
$results['parsed_owned'] = [ordered]@{
    databases = @($owned.Databases); owned = @($owned.Owned); unnamed = @($owned.Unnamed)
    drop = $owned.DropRole
}
$results['mixed_case_sql'] = (Get-ArciDatabaseRemovalSql -Name 'Arcilogger' -Role 'Arcilogger').Role
# The Backup task's files in a [backup] dir of their own: only those go, the folder once empty.
$dumps = Join-Path $Base 'dumps'
$dumpFacts = Get-ArciFolderFacts -Path $dumps -DumpsOnly
$results['dump_facts'] = [ordered]@{ files = $dumpFacts.Files; bytes = $dumpFacts.Bytes }
$results['dumps_first'] = (Remove-ArciBackupDumps -Path $dumps)
$results['dumps_left'] = @(Get-ChildItem -LiteralPath $dumps -Force | ForEach-Object { $_.Name })
Remove-Item -LiteralPath (Join-Path $dumps 'other-system.dump')
$results['dumps_kept_folder'] = (Remove-ArciBackupDumps -Path $dumps -KeepFolder)
$results['dumps_second'] = (Remove-ArciBackupDumps -Path $dumps)
$results['dumps_absent'] = (Remove-ArciBackupDumps -Path $dumps)
# Folders on disk (made by the test): facts, then the removal.
$tree = Join-Path $Base 'tree'
$facts = Get-ArciFolderFacts -Path $tree
$results['facts'] = [ordered]@{
    exists = $facts.Exists; files = $facts.Files; bytes = $facts.Bytes; links = @($facts.Links)
}
$results['facts_missing'] = (Get-ArciFolderFacts -Path (Join-Path $Base 'missing')).Exists
$results['removed'] = (Remove-ArciDataFolder -Path $tree)
$results['tree_left'] = (Test-Path -LiteralPath $tree)
$results['absent'] = (Remove-ArciDataFolder -Path (Join-Path $Base 'missing'))
$linked = Join-Path $Base 'linked'
try { $results['linked'] = (Remove-ArciDataFolder -Path $linked) }
catch { $results['linked'] = $_.Exception.Message }
$results['linked_left'] = @(Get-ChildItem -LiteralPath $linked -Recurse -Force |
        ForEach-Object { $_.Name } | Sort-Object)
[System.IO.File]::WriteAllText($OutputPath, (ConvertTo-Json -InputObject $results -Depth 5))
"""


def test_data_removal_functions(engine: str, tmp_path: Path) -> None:
    """The plan (pure), the confirmation, the database SQL and its answer, the facts of a folder
    and its removal: read-only files go, a hard link stops it before anything is deleted."""
    base = tmp_path / "base"
    tree = base / "tree"
    (tree / "2026" / "11" / "06").mkdir(parents=True)
    sealed = tree / "2026" / "11" / "06" / "fw.log.gz"
    sealed.write_bytes(b"12345")
    (tree / "notes.txt").write_bytes(b"123")
    sealed.chmod(0o444)  # read-only (the attribute on Windows)
    dumps = base / "dumps"
    dumps.mkdir()
    for name, size in (
        ("arcilogger-20261107-014000.dump", 7),
        ("arcilogger-20261107-014000.dump.json", 2),
        (".arcilogger-20261108-014000.dump.partial", 1),
        ("other-system.dump", 5),
    ):
        (dumps / name).write_bytes(b"x" * size)
    linked = base / "linked"
    (linked / "vault").mkdir(parents=True)
    (linked / "vault" / "kept.txt").write_text("x", encoding="utf-8")
    elsewhere = base / "elsewhere.txt"
    elsewhere.write_text("not ARCILOGGER's", encoding="utf-8")
    os.link(elsewhere, linked / "vault" / "link.txt")
    output = tmp_path / "removal.json"
    script = write_script(tmp_path / "removal.ps1", _REMOVAL_FUNCTIONS_SCRIPT)
    arguments = ["-ModulePath", str(MODULE), "-Base", str(base), "-OutputPath", str(output)]
    result = run_powershell(engine, script, *arguments)
    assert result.returncode == 0, result.stdout + result.stderr
    results = read_json(output)
    data, config = base / "data", base / "programdata"
    standard = [str(data / name) for name in ("spool", "vault", "exports", "state", "logs")]
    standard.append(str(data / "backups"))
    plain = results["plain"]
    assert plain["targets"] == [*standard, str(data / "yedek"), str(config)]
    assert plain["kinds"] == [*(["folder"] * 6), "dumps", "folder"]
    assert plain["root"] == str(data)
    assert plain["kept"] == [
        {
            "path": str(data / "db"),
            "why": "PostgreSQL veri klasörü, korunur [PostgreSQL's data directory, kept]",
        },
        {
            "path": str(data / "notes"),
            "why": "ARCILOGGER'ın değil, korunur [not ARCILOGGER's, kept]",
        },
        {
            "path": str(data / "yedek"),
            "why": (
                "yedek klasörü: içindeki ARCILOGGER yedekleri silinir, gerisi korunur "
                "[the backup folder: ARCILOGGER's backups go, the rest stays]"
            ),
        },
    ]
    assert plain["problems"] == []
    # [backup] dir = the data folder, or one holding the program folder: only the Backup task's
    # files directly in it would go, never the folder with what else it holds.
    assert results["backup_is_data"]["problems"] == []
    assert results["backup_is_data"]["kinds"][-2] == "dumps"
    assert results["program_in_backup"]["problems"] == []
    # A [backup] dir on another host is never touched, only named.
    unc = results["unc_backup"]
    assert unc["targets"] == [*standard, str(config)]
    assert unc["kept"][0]["path"] == "\\\\nas\\yedek\\arcilogger"
    assert "[the backup folder is on another host" in unc["kept"][0]["why"]
    assert results["backup_inside"]["targets"] == [*standard, str(config)]
    assert results["backup_elsewhere"]["targets"][-2] == str(base / "elsewhere")
    expectations = {
        "pg_in_state": "[holds PostgreSQL's data directory]",
        "program_in_config": "[holds the program folder]",
        "nested": "[the data folder and the configuration folder are inside each other",
        "system": "[a Windows folder or holds one]",
        "windows": "[inside the Windows folder]",
        "share_root": "[a drive or share root]",
    }
    for case, expected in expectations.items():
        problems = results[case]["problems"]
        assert problems, case
        assert any(expected in problem for problem in problems), (case, problems)
    assert results["confirm"] == [True, False, False, False, True]
    if sys.platform == "win32":
        assert results["turkish"] is True
    sql = results["sql"]
    assert "\\set db_names 'arcilogger,arcilogger_replaced_20261104120000'" in sql["query"]
    assert "datname NOT IN ('postgres', 'template0', 'template1')" in sql["query"]
    assert "AND NOT rolsuper AND rolname <> current_user" in sql["query"]
    # Dropped by name, never by owner: the restore's names, and the role's others only listed.
    assert "left(:'db_name', 39) || '_replaced_[0-9]{14}$'" in sql["query"]
    assert "left(:'db_name', 40) || '_restore_[0-9]{14}$'" in sql["query"]
    assert "SELECT 'owned|' || datname" in sql["query"]
    assert "\\set db_names 'arcilogger'" in sql["drop"]
    assert sql["drop"].rstrip().endswith("\\gexec")
    assert "rolname <> current_user \\gexec" in sql["role"]
    assert results["sql_refused"] == [True, True, True]
    assert results["parsed"] == {
        "databases": ["arcilogger", "arcilogger_replaced_20261104120000"],
        "role": "arcilogger",
        "drop": True,
        "dir": "D:\\ARCILOGGER\\db",
    }
    assert results["parsed_keep"] == {"databases": [], "role": "postgres", "drop": False}
    assert results["parsed_owned"] == {
        "databases": ["arcilogger"],
        "owned": ["other_app"],
        "unnamed": ["Bad-Name"],
        "drop": False,
    }
    assert "\\set role_name 'Arcilogger'" in results["mixed_case_sql"]
    assert results["dump_facts"] == {"files": 3, "bytes": 10}
    assert results["dumps_first"] == "kept"
    assert results["dumps_left"] == ["other-system.dump"]
    assert results["dumps_kept_folder"] == "kept"
    assert results["dumps_second"] == "removed"
    assert results["dumps_absent"] == "absent"
    assert results["facts"] == {"exists": True, "files": 2, "bytes": 8, "links": []}
    assert results["facts_missing"] is False
    assert results["removed"] == "removed"
    assert results["tree_left"] is False
    assert results["absent"] == "absent"
    link = _unwrapped("[a link (reparse point or hard link) in a folder to delete")
    assert link in _unwrapped(results["linked"])
    assert results["linked_left"] == ["kept.txt", "link.txt", "vault"]
    assert elsewhere.read_text(encoding="utf-8") == "not ARCILOGGER's"


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS rights are Windows-only")
def test_data_removal_deletes_sealed_files_and_stops_at_a_junction(tmp_path: Path) -> None:
    """Sealed files carry the read-only attribute and a deny entry for Everyone on delete and
    write (arcilogger_core.immutability): the removal takes them over and deletes them. A
    junction in a folder to delete is never followed: the folder it points to stays whole."""
    powershell = _windows_admin_powershell()
    vault = tmp_path / "vault"
    day = vault / "2026" / "11" / "06"
    day.mkdir(parents=True)
    sealed = day / "fw.log.gz"
    sealed.write_bytes(b"sealed")
    subprocess.run(["attrib", "+R", str(sealed)], check=True)
    subprocess.run(
        ["icacls", str(sealed), "/deny", "*S-1-1-0:(DE,WD,AD,WA,WEA)"],
        check=True,
        capture_output=True,
    )
    junctioned = tmp_path / "junctioned"
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep.txt").write_text("keep", encoding="utf-8")
    junctioned.mkdir()
    subprocess.run(["cmd", "/c", "mklink", "/J", str(junctioned / "j"), str(target)], check=True)
    script = write_script(
        tmp_path / "remove.ps1",
        "param([string]$ModulePath, [string]$Vault, [string]$Junctioned)\n"
        "$ErrorActionPreference = 'Stop'\n"
        "Import-Module $ModulePath -Force\n"
        "Write-Output (Remove-ArciDataFolder -Path $Vault)\n"
        "try { Remove-ArciDataFolder -Path $Junctioned }\n"
        "catch { Write-Output $_.Exception.Message }\n",
    )
    result = run_powershell(
        powershell,
        script,
        "-ModulePath",
        str(MODULE),
        "-Vault",
        str(vault),
        "-Junctioned",
        str(junctioned),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[0].strip() == "removed"
    assert not vault.exists()
    assert _unwrapped("[a link (reparse point or hard link) in a folder to delete") in _unwrapped(
        result.stdout
    )
    assert (target / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert (junctioned / "j").exists()


@pytest.mark.skipif(
    not os.environ.get("ARCILOGGER_TEST_PG"),
    reason="ARCILOGGER_TEST_PG (a PostgreSQL to create a database on)",
)
def test_database_removal_statements_run_on_postgresql(engine: str, tmp_path: Path) -> None:
    """The removal's query and DROP DATABASE against a real server, the test role standing in
    for ARCILOGGER's: its own databases go; as the account psql connects as, the role is kept
    and a database it owns that is not named is neither listed nor dropped."""
    test_pg = os.environ["ARCILOGGER_TEST_PG"]
    psql = (
        os.environ.get("ARCILOGGER_PSQL")
        or shutil.which("psql")
        or next((p for p in ["/usr/lib/postgresql/16/bin/psql"] if Path(p).is_file()), None)
    )
    if not psql:
        pytest.skip("psql not found")
    dsn = urllib.parse.urlsplit(test_pg)
    owner = dsn.username or "postgres"
    name = f"arci_t_rm_{uuid.uuid4().hex[:10]}"
    replaced, other = f"{name}_replaced_20261107120000", f"{name}_other"
    output = tmp_path / "sql.json"
    script = write_script(
        tmp_path / "sql.ps1",
        "param([string]$ModulePath, [string]$Name, [string]$Role, [string]$Replaced, "
        "[string]$OutputPath)\n"
        "$ErrorActionPreference = 'Stop'\n"
        "Import-Module $ModulePath -Force\n"
        "$sql = Get-ArciDatabaseRemovalSql -Name $Name -Role $Role -Extra @($Replaced) "
        "-Databases @($Name, $Replaced)\n"
        "$json = [ordered]@{ query = $sql.Query; drop = $sql.Drop; role = $sql.Role } |\n"
        "    ConvertTo-Json\n"
        "[System.IO.File]::WriteAllText($OutputPath, $json)\n",
    )
    result = run_powershell(
        engine,
        script,
        "-ModulePath",
        str(MODULE),
        "-Name",
        name,
        "-Role",
        owner,
        "-Replaced",
        replaced,
        "-OutputPath",
        str(output),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    sql = read_json(output)
    env = {**os.environ, "PGPASSWORD": dsn.password or "", "PGCONNECT_TIMEOUT": "15"}
    base = [psql, "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", dsn.hostname or "127.0.0.1"]
    base += ["-p", str(dsn.port or 5432), "-U", owner, "-d", (dsn.path or "/postgres")[1:]]

    def run(script: str, *extra: str) -> str:
        done = subprocess.run(
            [*base, *extra, "-f", "-"],
            input=script,
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=120,
        )
        assert done.returncode == 0, done.stderr
        return done.stdout

    for database in (name, replaced, other):
        run(f'CREATE DATABASE "{database}";\n')
    try:
        listed = run(sql["query"], "-t", "-A").split()
        assert f"database|{name}" in listed
        assert f"database|{replaced}" in listed
        assert f"database|{other}" not in listed, "the connecting account's: only named ones"
        assert f"role|{owner}|keep" in listed
        run(sql["drop"])
        run(sql["role"])
        left = run(
            "SELECT datname FROM pg_database WHERE starts_with(datname, :'prefix') ORDER BY 1;\n",
            *("-t", "-A", "-v", f"prefix={name}"),
        ).split()
        assert left == [other]
        role = "SELECT count(*) FROM pg_roles WHERE rolname = :'role';\n"
        assert run(role, "-t", "-A", "-v", f"role={owner}").strip() == "1"
    finally:
        for database in (name, replaced, other):
            run(f'DROP DATABASE IF EXISTS "{database}";\n')


# --- database provisioning SQL -------------------------------------------------------------------
#
# Invoke-DatabaseProvision runs for real (dot-sourced installer); only psql and arcilogger-core are
# replaced by recorders, so the test sees exactly the SQL the installer sends to PostgreSQL.

_PROVISION_SCRIPT = r"""
param([string]$Installer, [string]$Base, [string]$DbName, [string]$OutputPath, [switch]$NoTimescale)
$ErrorActionPreference = 'Stop'
$programData = Join-Path $Base 'programdata/ARCILOGGER'
[void](New-Item -ItemType Directory -Path (Join-Path $programData 'install') -Force)
. $Installer -InstallDir (Join-Path $Base 'program/ARCILOGGER') -ProgramDataDir $programData `
    -DataRoot (Join-Path $Base 'data/ARCILOGGER') -BundleRoot (Join-Path $Base 'bundle') `
    -SkipFirewall -SkipTimeSetup
$script:Recorded = New-Object System.Collections.Generic.List[object]
function Get-DatabaseSettings {
    [pscustomobject]@{ host = '127.0.0.1'; port = 5432; name = $DbName; user = $DbName }
}
function Get-PgCredential {
    $secret = ConvertTo-SecureString 'x' -AsPlainText -Force
    New-Object System.Management.Automation.PSCredential -ArgumentList 'postgres', $secret
}
function Invoke-ArciProcess {
    param([string]$FilePath, [string[]]$ArgumentList, [string]$StdinText, [hashtable]$Environment,
        [string[]]$Redact, [switch]$AllowFailure)
    [pscustomobject]@{ ExitCode = 0; StdOut = ''; StdErr = '' }
}
function Invoke-PgTool {
    param([string]$Tool, [string[]]$ArgumentList, [string]$StdinText, [string[]]$Redact = @())
    $database = $ArgumentList[[array]::IndexOf($ArgumentList, '-d') + 1]
    $script:Recorded.Add([ordered]@{ database = $database; sql = $StdinText })
    # TimescaleDB available and preloaded: the installer creates the extension.
    $out = ''
    if ($StdinText -match 'pg_available_extensions') {
        $out = $(if ($NoTimescale) { '0' } else { '1' })
    }
    elseif ($StdinText -match 'shared_preload_libraries') { $out = 'timescaledb' }
    [pscustomobject]@{ ExitCode = 0; StdOut = $out; StdErr = '' }
}
Invoke-DatabaseProvision
$utf8 = New-Object System.Text.UTF8Encoding -ArgumentList $false
$json = ConvertTo-Json -InputObject $script:Recorded.ToArray() -Depth 4
[System.IO.File]::WriteAllText($OutputPath, $json, $utf8)
"""


def _provision_sql(
    engine: str, tmp_path: Path, db_name: str = "arcilogger", *, timescale: bool = True
) -> list[dict[str, str]]:
    output = tmp_path / "provision.json"
    script = write_script(tmp_path / "provision.ps1", _PROVISION_SCRIPT)
    base = tmp_path / "provision"
    base.mkdir()
    result = run_powershell(
        engine,
        script,
        "-Installer",
        str(INSTALL_SCRIPT),
        "-Base",
        str(base),
        "-DbName",
        db_name,
        "-OutputPath",
        str(output),
        *([] if timescale else ["-NoTimescale"]),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    recorded: list[dict[str, str]] = read_json(output)
    return recorded


def _first(calls: list[dict[str, str]], *needles: str) -> int:
    return next(i for i, call in enumerate(calls) if all(n in call["sql"] for n in needles))


def test_database_provision_turns_timescaledb_telemetry_off_before_the_extension(
    engine: str, tmp_path: Path
) -> None:
    """ADR-0005 / spec 21: no telemetry, also not in the minute between extension and migration.

    CREATE EXTENSION starts TimescaleDB's scheduler, whose telemetry job runs at once (verified
    with TimescaleDB 2.30.2 on PostgreSQL 16: without the database setting the job ran when the
    extension was created; with it, telemetry_level was 'off' and the job never ran).
    """
    calls = _provision_sql(engine, tmp_path)
    setting = _first(calls, "ALTER DATABASE %I SET timescaledb.telemetry_level")
    extension = _first(calls, "CREATE EXTENSION IF NOT EXISTS timescaledb")
    assert setting < extension, "the database setting exists before the extension"
    assert calls[setting]["database"] == "postgres"
    provisioning = calls[setting]["sql"]
    assert provisioning.index("CREATE DATABASE") < provisioning.index("telemetry_level")
    assert "%L', :'db_name', 'off') \\gexec" in provisioning
    # Server-wide too, once the extension (and so the parameter) is loaded in the session.
    created = calls[extension]["sql"]
    assert calls[extension]["database"] == "arcilogger"
    assert (
        created.index("CREATE EXTENSION IF NOT EXISTS timescaledb;")
        < created.index("ALTER SYSTEM SET timescaledb.telemetry_level = 'off';")
        < created.index("SELECT pg_reload_conf();")
    )


def test_database_is_created_with_the_c_locale_only_when_new(engine: str, tmp_path: Path) -> None:
    """A Windows locale name can change with an update (PostgreSQL BUG #18196); C cannot."""
    calls = _provision_sql(engine, tmp_path, timescale=False)
    provisioning = calls[_first(calls, "CREATE DATABASE")]["sql"]
    create = next(line for line in provisioning.splitlines() if "CREATE DATABASE" in line)
    assert (
        "TEMPLATE template0 ENCODING %L LOCALE %L', :'db_name', :'role_name', 'UTF8', 'C')"
        in create
    )
    assert "WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'db_name')" in create
    assert "ALTER DATABASE %I SET timescaledb" in provisioning
    assert not re.search(r"ALTER DATABASE[^\n]*(LOCALE|COLLATE|CTYPE)", provisioning), (
        "an existing database is never altered"
    )


TEST_PG = os.environ.get("ARCILOGGER_TEST_PG")


@pytest.mark.skipif(not TEST_PG, reason="ARCILOGGER_TEST_PG (a PostgreSQL to create a database on)")
def test_database_create_statement_runs_on_postgresql(engine: str, tmp_path: Path) -> None:
    """The installer's own CREATE DATABASE (\\gexec) against a real server: UTF8, locale C.

    Runs only the statements that need CREATEDB (ARCILOGGER_TEST_PG need not be a superuser):
    the \\set lines and the CREATE DATABASE line of the provisioning script, owned by the test
    user. psql comes from ARCILOGGER_PSQL, PATH or /usr/lib/postgresql/16/bin.
    """
    assert TEST_PG is not None
    psql = (
        os.environ.get("ARCILOGGER_PSQL")
        or shutil.which("psql")
        or next((p for p in ["/usr/lib/postgresql/16/bin/psql"] if Path(p).is_file()), None)
    )
    if not psql:
        pytest.skip("psql not found")
    dsn = urllib.parse.urlsplit(TEST_PG)
    name = f"arci_locale_{uuid.uuid4().hex[:12]}"
    calls = _provision_sql(engine, tmp_path, db_name=name, timescale=False)
    provisioning = calls[_first(calls, "CREATE DATABASE")]["sql"].splitlines()
    owner = dsn.username or "postgres"
    sql = [
        line for line in provisioning if line.startswith("\\set") and "role_verifier" not in line
    ]
    sql = [f"\\set role_name '{owner}'" if "role_name" in line else line for line in sql]
    sql += [line for line in provisioning if "CREATE DATABASE" in line]
    env = {**os.environ, "PGPASSWORD": dsn.password or "", "PGCONNECT_TIMEOUT": "15"}
    base = [psql, "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", dsn.hostname or "127.0.0.1"]
    base += ["-p", str(dsn.port or 5432), "-U", owner, "-d", (dsn.path or "/postgres")[1:]]

    def run(script: str, *extra: str) -> str:
        result = subprocess.run(
            [*base, *extra, "-f", "-"],
            input=script,
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=120,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    try:
        run("\n".join(sql) + "\n")
        query = (
            "SELECT pg_encoding_to_char(encoding), datcollate, datctype FROM pg_database "
            "WHERE datname = :'name';\n"
        )
        assert run(query, "-At", "-v", f"name={name}") == "UTF8|C|C"
        run("\n".join(sql) + "\n")  # run again: the existing database is left alone
    finally:
        run(f"DROP DATABASE IF EXISTS {name};\n")


# --- Invoke-DatabaseRestore (issue #122, -Rollback -RestoreDatabase) ------------------------------
#
# Simulated: the installer's restore runs for real (dot-sourced) with psql and pg_restore replaced
# by a recorder that answers as a server would; the tests see every call and its SQL. Then the
# same function against a real PostgreSQL 16 and a real TimescaleDB.

_RESTORE_SIM_SCRIPT = r"""
param([string]$Installer, [string]$Base, [string]$Scenario, [string]$OutputPath,
    [string]$StateFile = '')
$ErrorActionPreference = 'Stop'
$programData = Join-Path $Base 'programdata/ARCILOGGER'
[void](New-Item -ItemType Directory -Path (Join-Path $programData 'install') -Force)
if ($StateFile) {
    Copy-Item -LiteralPath $StateFile -Destination (Join-Path $programData 'install/state.json')
}
$dump = Join-Path $Base 'before.dump'
[System.IO.File]::WriteAllText($dump, 'PGDMP simulated')
. $Installer -InstallDir (Join-Path $Base 'program/ARCILOGGER') -ProgramDataDir $programData `
    -DataRoot (Join-Path $Base 'data/ARCILOGGER') -BundleRoot (Join-Path $Base 'bundle') `
    -SkipFirewall -SkipTimeSetup -PgBinDir $Base -DatabaseDump $dump -Force
$script:Recorded = New-Object System.Collections.Generic.List[object]
$script:SimRenamed = $false
# remote: PostgreSQL on another server ([database] host not loopback).
function Get-DatabaseSettings {
    $address = $(if ($Scenario -eq 'remote') { '192.0.2.10' } else { '127.0.0.1' })
    [pscustomobject]@{ host = $address; port = 5432; name = 'arcilogger'; user = 'arcilogger' }
}
# state-fails: install\state.json cannot take the replaced database (locked, or the disk full).
if ($Scenario -eq 'state-fails') {
    $script:WriteState = ${function:Write-InstallState}
    function Write-InstallState([hashtable]$Changes) {
        if ($Changes.ContainsKey('replaced_databases')) { throw 'simulated: state.json is locked' }
        & $script:WriteState $Changes
    }
}
function Get-PgCredential {
    $secret = ConvertTo-SecureString 'x' -AsPlainText -Force
    New-Object System.Management.Automation.PSCredential -ArgumentList 'postgres', $secret
}
function Find-PostgresService { $null }
# The PostgreSQL data drive: 1 MB free (disk-short), the database's size (disk-equal) or 100 GB;
# the database has 5 GB, max_wal_size is 1 GB.
function Get-ArciDriveFacts {
    param([string]$Root)
    $script:Recorded.Add([ordered]@{
            tool = 'drive'; database = $null; arguments = $Root; sql = $null
            renamed = $script:SimRenamed
        })
    $free = $(switch ($Scenario) { 'disk-short' { 1MB } 'disk-equal' { 5GB } default { 100GB } })
    [pscustomobject]@{
        Root = $Root; DriveType = 'Fixed'; IsReady = $true; DriveFormat = 'NTFS'
        FreeBytes = [int64]$free
    }
}
# A TimescaleDB 2.30.2 database (plain: none), its data directory D:\ARCILOGGER\db (disk-unknown:
# not readable), and the failures: the settings and rights after CREATE DATABASE (grant-fails),
# the rename while a pgAdmin window is open (rename-busy), the post_restore of the database
# renamed into place (post-restore-fails), and a rename that committed although psql reported
# an error (rename-lost: the connection was lost after the COMMIT).
function Invoke-PgTool {
    param([string]$Tool, [string[]]$ArgumentList, [string]$StdinText, [string[]]$Redact = @())
    $database = $null
    if ($ArgumentList -contains '-d') {
        $database = $ArgumentList[[array]::IndexOf($ArgumentList, '-d') + 1]
    }
    $script:Recorded.Add([ordered]@{
            tool = $Tool; database = $database; arguments = ($ArgumentList -join ' ')
            sql = $StdinText; renamed = $script:SimRenamed
        })
    $sql = [string]$StdinText
    $out = ''
    if ($sql -match 'datlocprovider') { $out = 'c' }
    elseif ($sql -match 'pg_database_size') {
        $directory = $(if ($Scenario -eq 'disk-unknown') { '' } else { 'D:\ARCILOGGER\db' })
        $out = '{0}|{1}|{2}' -f (5GB), (1GB), $directory
    }
    elseif ($sql -match "datname = :'old_name'") {
        $out = $(if ($script:SimRenamed) { '1' } else { '0' })
    }
    elseif ($sql -match 'extversion') {
        $out = $(if ($Scenario -eq 'plain') { '' } else { '2.30.2' })
    }
    elseif ($sql -match 'pg_stat_activity') {
        $out = "pid 4242 'pgAdmin 4 - DB:arcilogger' (arcilogger)"
    }
    elseif ($sql -match 'GRANT %s' -and $Scenario -eq 'grant-fails') {
        throw 'psql.exe: çıkış kodu 3 [exit code]: ERROR: role "arcilogger_ro" does not exist'
    }
    elseif ($sql -match 'RENAME TO') {
        if ($Scenario -eq 'rename-busy') {
            throw ('psql.exe: çıkış kodu 3 [exit code]: ERROR: database "arcilogger" is being ' +
                'accessed by other users')
        }
        $script:SimRenamed = $true
        if ($Scenario -eq 'rename-lost') {
            throw 'psql.exe: çıkış kodu 2 [exit code]: server closed the connection unexpectedly'
        }
    }
    elseif ($sql -match 'timescaledb_post_restore' -and $script:SimRenamed -and
        $Scenario -eq 'post-restore-fails') {
        throw 'psql.exe: çıkış kodu 3 [exit code]: ERROR: simulated post_restore failure'
    }
    [pscustomobject]@{ ExitCode = 0; StdOut = $out; StdErr = '' }
}
$failure = $null
try { Invoke-DatabaseRestore } catch { $failure = $_.Exception.Message }
$state = $null
if (Test-Path -LiteralPath $StatePath) {
    $state = [System.IO.File]::ReadAllText($StatePath) | ConvertFrom-Json
}
# Where the failure left the database, for Complete-FailedChange.
$report = [ordered]@{
    error = $failure; calls = $script:Recorded.ToArray(); state = $state
    committed = $script:RestoreCommitted; current_restoring = $script:RestoreCurrentRestoring
}
$utf8 = New-Object System.Text.UTF8Encoding -ArgumentList $false
[System.IO.File]::WriteAllText($OutputPath, ($report | ConvertTo-Json -Depth 6), $utf8)
"""


def _restore_sim(
    engine: str, tmp_path: Path, scenario: str, state: dict[str, Any] | None = None
) -> dict[str, Any]:
    output = tmp_path / "restore.json"
    script = write_script(tmp_path / "restore-sim.ps1", _RESTORE_SIM_SCRIPT)
    base = tmp_path / "restore-sim"
    base.mkdir()
    extra: list[str] = []
    if state is not None:
        state_file = tmp_path / "state-before.json"
        state_file.write_text(json.dumps(state), encoding="utf-8")
        extra = ["-StateFile", str(state_file)]
    result = run_powershell(
        engine, script, "-Installer", str(INSTALL_SCRIPT), "-Base", str(base), "-Scenario",
        scenario, "-OutputPath", str(output), *extra,
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    report: dict[str, Any] = read_json(output)
    report["stdout"] = result.stdout
    report["dump"] = str(base / "before.dump")
    return report


def _call(report: dict[str, Any], needle: str) -> int:
    """The index of the first call whose SQL or arguments contain ``needle``."""
    return next(
        i
        for i, call in enumerate(report["calls"])
        if needle in (call["sql"] or "") or needle in call["arguments"]
    )


def _has_call(report: dict[str, Any], needle: str) -> bool:
    return any(needle in (c["sql"] or "") or needle in c["arguments"] for c in report["calls"])


def _sql_of(report: dict[str, Any], needle: str) -> str:
    """The SQL of the first call whose SQL or arguments contain ``needle``."""
    return str(report["calls"][_call(report, needle)]["sql"])


#: The console warning when the rename has committed ...
REPLACED_KEPT = (
    "[the replaced database is kept as '{0}': the rows written after the dump are only there; it "
    "takes disk space, removing it is the administrator's decision (docs\\BACKUP.md section 5)]"
)
#: ... and, on TimescaleDB, that the replaced database is still in restore mode.
REPLACED_RESTORING = (
    "'{0}' TimescaleDB geri yükleme kipinde kaldı (timescaledb.restoring = on): yeniden "
    "kullanmadan önce onda SELECT timescaledb_post_restore(); çalıştırın [it stays in TimescaleDB "
    "restore mode: run SELECT timescaledb_post_restore(); in it before putting it back]"
)
#: The refusal when the PostgreSQL data drive cannot hold the new database.
RESTORE_DISK_SHORT = (
    "[not enough free space on the PostgreSQL data drive, the database was not changed: {0} MB "
    "free, the restore needs about {1} MB (the current database's size and a quarter more, plus "
    "max_wal_size for the WAL; the current one is kept too); free some space or restore the dump "
    "by hand, docs\\BACKUP.md section 5]: {2}"
)
#: The simulated database (5 GB) and a quarter more, plus max_wal_size (1 GB), in MB.
RESTORE_SIM_NEED_MB = 5120 + 1280 + 1024
#: The rename refused because another session is open on a database.
RESTORE_RENAME_BUSY = (
    "[the database could not be renamed: another session is open on it ({0}), for example a "
    "pgAdmin or psql window; close it and run the restore again (the new database is dropped, "
    "the current one stays as it was)]"
)


def test_database_restore_runs_pg_restore_per_object_with_the_extension_version_pinned(
    engine: str, tmp_path: Path
) -> None:
    """Review of #147, items 2 and 3: pg_restore stops at the first error but runs one
    transaction per object, as ``arcilogger-db restore`` (backup.py ``_restore_into``): one
    transaction holds a lock on every table, index and TOAST table, which a TimescaleDB
    database's chunks outgrow (max_locks_per_transaction). The new database gets TimescaleDB at
    the current database's version, in its restore mode, before pg_restore; the order is
    pre_restore of the current database, CREATE DATABASE, its settings and rights (a run of
    their own), the extension, pg_restore, the rename, post_restore of the database now in
    place."""
    report = _restore_sim(engine, tmp_path, "timescale")
    assert report["error"] is None, report["error"]
    calls = report["calls"]
    (restore,) = [c for c in calls if c["tool"] == "pg_restore.exe"]
    arguments = restore["arguments"].split(" ")
    assert "--exit-on-error" in arguments
    assert "--single-transaction" not in arguments
    assert "--clean" not in arguments
    new = restore["database"]
    assert re.fullmatch(r"arcilogger_restore_\d{14}", new), new
    assert arguments[-1] == report["dump"]
    extension = calls[_call(report, "CREATE EXTENSION")]
    assert extension["database"] == new
    assert extension["sql"] == (
        "CREATE EXTENSION IF NOT EXISTS timescaledb VERSION '2.30.2';\n"
        "SELECT timescaledb_pre_restore();\n"
    )
    pre = _call(report, "timescaledb_pre_restore")
    assert calls[pre]["database"] == "arcilogger"
    create = _call(report, "CREATE DATABASE")
    assert "GRANT" not in calls[create]["sql"]
    assert "ALTER DATABASE" not in calls[create]["sql"]
    grants = _call(report, "GRANT %s")
    rename = _call(report, "RENAME TO")
    (post,) = [i for i, c in enumerate(calls) if "timescaledb_post_restore" in (c["sql"] or "")]
    assert pre < create < grants < calls.index(extension) < calls.index(restore) < rename < post
    assert calls[post]["database"] == "arcilogger"
    assert calls[post]["renamed"]
    (entry,) = report["state"]["replaced_databases"]
    replaced = entry["name"]
    assert replaced == new.replace("_restore_", "_replaced_")
    assert entry["dump"] == report["dump"]
    assert entry["timescaledb_restoring"] is True
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", entry["replaced_at"])
    assert report["state"]["last_restore"] == report["dump"]
    stdout = _unwrapped(report["stdout"])
    assert _unwrapped(REPLACED_KEPT.format(replaced)) in stdout
    assert _unwrapped(REPLACED_RESTORING.format(replaced)) in stdout
    # Done: a later step's failure needs neither another restore nor stopped services.
    assert report["committed"] == {
        "database": "arcilogger",
        "replaced": replaced,
        "host": "127.0.0.1",
        "port": "5432",
        "user": "postgres",
        "post_restore_due": False,
    }
    assert report["current_restoring"] is False


def test_database_restore_without_timescaledb_has_no_restore_mode(
    engine: str, tmp_path: Path
) -> None:
    report = _restore_sim(engine, tmp_path, "plain")
    assert report["error"] is None, report["error"]
    assert not _has_call(report, "CREATE EXTENSION")
    assert not _has_call(report, "timescaledb_pre_restore")
    assert not _has_call(report, "timescaledb_post_restore")
    (entry,) = report["state"]["replaced_databases"]
    assert entry["timescaledb_restoring"] is False
    assert "[it stays in TimescaleDB restore mode" not in _unwrapped(report["stdout"])


def test_database_restore_records_the_replaced_database_as_soon_as_the_rename_commits(
    engine: str, tmp_path: Path
) -> None:
    """Review of #147, item 4: post_restore of the database now in place fails after the rename
    committed. The replaced database is already in install\\state.json and on the console; an
    earlier restore's replaced database stays in the record (a list, oldest first)."""
    earlier = {
        "name": "arcilogger_replaced_20261101090000",
        "dump": "D:\\ARCILOGGER\\backups\\db\\arcilogger-20261101-085500Z-before-2.0.0.dump",
        "replaced_at": "2026-11-01T09:00:00Z",
        "timescaledb_restoring": True,
    }
    state = {"database_provisioned": True, "replaced_databases": [earlier]}
    report = _restore_sim(engine, tmp_path, "post-restore-fails", state=state)
    assert report["error"] is not None
    assert "simulated post_restore failure" in report["error"]
    kept = report["state"]["replaced_databases"]
    assert kept[0] == earlier
    assert len(kept) == 2
    replaced = kept[1]["name"]
    assert re.fullmatch(r"arcilogger_replaced_\d{14}", replaced), replaced
    assert kept[1]["timescaledb_restoring"] is True
    stdout = _unwrapped(report["stdout"])
    assert _unwrapped(REPLACED_KEPT.format(replaced)) in stdout
    assert _unwrapped(REPLACED_RESTORING.format(replaced)) in stdout
    assert not _has_call(report, "DROP DATABASE"), "nothing is dropped after the rename"
    assert report["committed"]["replaced"] == replaced
    assert report["committed"]["post_restore_due"] is True, "the database services stay stopped"


def test_database_restore_refuses_when_the_data_drive_cannot_hold_the_new_database(
    engine: str, tmp_path: Path
) -> None:
    """Review of #147, item 5: before any change, the drive of PostgreSQL's data directory must
    have the current database's size free (the new database lands there, the current one is
    kept), and a margin: a quarter more (chunks the current database compressed after the dump
    come back uncompressed) plus max_wal_size for the WAL pg_restore writes on that drive. Free
    space just at the database's size is refused too (the drive would fill: PostgreSQL stops on
    a full pg_wal, the collector cannot write raw logs)."""
    for scenario, free_mb in (("disk-short", 1), ("disk-equal", 5120)):
        (tmp_path / scenario).mkdir()
        report = _restore_sim(engine, tmp_path / scenario, scenario)
        expected = RESTORE_DISK_SHORT.format(free_mb, RESTORE_SIM_NEED_MB, "D:\\ARCILOGGER\\db")
        assert report["error"] is not None, scenario
        assert report["error"].endswith(expected), report["error"]
        assert report["error"].startswith("PostgreSQL veri diskinde yeterli boş alan yok")
        assert [c["tool"] for c in report["calls"]].count("drive") == 1, "the data drive read"
        for needle in ("timescaledb_pre_restore", "CREATE DATABASE", "pg_restore", "RENAME TO"):
            assert not _has_call(report, needle), needle
        assert "replaced_databases" not in (report["state"] or {})
        assert "max_wal_size" in _sql_of(report, "pg_database_size")
        assert report["committed"] is None
        assert report["current_restoring"] is False


def test_database_restore_warns_when_the_free_space_cannot_be_read(
    engine: str, tmp_path: Path
) -> None:
    report = _restore_sim(engine, tmp_path, "disk-unknown")
    assert report["error"] is None, report["error"]
    warning = (
        "[the free space of the PostgreSQL data drive could not be read: the restore needs about "
        f"{RESTORE_SIM_NEED_MB} MB]"
    )
    assert _unwrapped(warning) in _unwrapped(report["stdout"])


def test_database_restore_does_not_read_a_local_drive_for_a_remote_server(
    engine: str, tmp_path: Path
) -> None:
    """Review of #147 (round 2): with a [database] host that is not this computer, the data
    directory is a path on that server: no local drive decides, a warning names the need."""
    report = _restore_sim(engine, tmp_path, "remote")
    assert report["error"] is None, report["error"]
    assert not [c for c in report["calls"] if c["tool"] == "drive"]
    warning = (
        "[PostgreSQL runs on another server: the free space of its data drive was not checked; "
        f"the restore needs about {RESTORE_SIM_NEED_MB} MB there]"
    )
    assert _unwrapped(warning) in _unwrapped(report["stdout"])
    assert _has_call(report, "RENAME TO")


def test_database_restore_names_the_open_session_that_keeps_the_rename_from_running(
    engine: str, tmp_path: Path
) -> None:
    """Review of #147, item 1: the rename fails while another session is open on a database (a
    pgAdmin window): the error names it, the new database is dropped and the current one leaves
    its restore mode."""
    report = _restore_sim(engine, tmp_path, "rename-busy")
    session = "pid 4242 'pgAdmin 4 - DB:arcilogger' (arcilogger)"
    assert report["error"] is not None
    assert RESTORE_RENAME_BUSY.format(session) in report["error"], report["error"]
    assert "is being accessed by other users" in report["error"]
    rename = _call(report, "RENAME TO")
    drop = _call(report, 'DROP DATABASE IF EXISTS :"new_name" WITH (FORCE);')
    post = _call(report, "timescaledb_post_restore")
    assert rename < _call(report, "pg_stat_activity") < drop < post
    assert report["calls"][post]["database"] == "arcilogger"
    assert "replaced_databases" not in (report["state"] or {})
    assert report["committed"] is None
    assert report["current_restoring"] is False, "the database was not changed"


def test_database_restore_drops_the_new_database_when_its_rights_cannot_be_copied(
    engine: str, tmp_path: Path
) -> None:
    """Review of #147, optional item: CREATE DATABASE succeeded, its settings or rights failed:
    the empty new database is dropped too."""
    report = _restore_sim(engine, tmp_path, "grant-fails")
    assert report["error"] is not None
    assert "arcilogger_ro" in report["error"]
    assert _call(report, "GRANT %s") < _call(report, 'DROP DATABASE IF EXISTS :"new_name"')
    assert not _has_call(report, "pg_restore")


def test_database_restore_names_the_replaced_database_before_it_records_it(
    engine: str, tmp_path: Path
) -> None:
    """Review of #147 (round 2): install\\state.json cannot take the replaced database after the
    rename committed (locked, or the drive full after a large restore). Its name is on the
    console already, a warning says it was not recorded, and the restore goes on: the database
    now in place leaves TimescaleDB's restore mode."""
    report = _restore_sim(engine, tmp_path, "state-fails")
    assert report["error"] is None, report["error"]
    stdout = _unwrapped(report["stdout"])
    (restore,) = [c for c in report["calls"] if c["tool"] == "pg_restore.exe"]
    replaced = restore["database"].replace("_restore_", "_replaced_")
    assert _unwrapped(REPLACED_KEPT.format(replaced)) in stdout
    not_recorded = (
        f"Yerine geçilen veritabanı '{replaced}' install\\state.json dosyasına yazılamadı; adını "
        "not edin [the replaced database could not be recorded in install\\state.json: note its "
        "name]: simulated: state.json is locked"
    )
    assert _unwrapped(not_recorded) in stdout
    assert stdout.index(_unwrapped(REPLACED_KEPT.format(replaced))) < stdout.index(
        _unwrapped(not_recorded)
    )
    (post,) = [c for c in report["calls"] if "timescaledb_post_restore" in (c["sql"] or "")]
    assert post["renamed"]
    assert "replaced_databases" not in report["state"]
    assert report["state"]["last_restore"] == report["dump"]


def test_database_restore_counts_a_rename_that_committed_although_psql_reported_an_error(
    engine: str, tmp_path: Path
) -> None:
    """Review of #147 (round 2): psql reports an error for a COMMIT that reached the server (the
    connection lost after it). The current database is already under its new name: the rename
    counts, the replaced database is recorded, nothing is dropped and post_restore runs."""
    report = _restore_sim(engine, tmp_path, "rename-lost")
    assert report["error"] is None, report["error"]
    (entry,) = report["state"]["replaced_databases"]
    assert _call(report, "RENAME TO") < _call(report, "datname = :'old_name'")
    assert not _has_call(report, "DROP DATABASE")
    assert not _has_call(report, "pg_stat_activity")
    (post,) = [c for c in report["calls"] if "timescaledb_post_restore" in (c["sql"] or "")]
    assert post["renamed"]
    assert post["database"] == "arcilogger"
    stdout = _unwrapped(report["stdout"])
    assert _unwrapped("[psql reported an error, but the rename committed]") in stdout
    assert _unwrapped(REPLACED_KEPT.format(entry["name"])) in stdout


_RESTORE_SCRIPT = r"""
param([string]$Installer, [string]$Base, [string]$DbName, [string]$DbHost, [string]$Port,
    [string]$User, [string]$Password, [string]$PgBin, [string]$Dump, [long]$FreeBytes = -1)
$ErrorActionPreference = 'Stop'
$programData = Join-Path $Base 'programdata/ARCILOGGER'
[void](New-Item -ItemType Directory -Path (Join-Path $programData 'install') -Force)
. $Installer -InstallDir (Join-Path $Base 'program/ARCILOGGER') -ProgramDataDir $programData `
    -DataRoot (Join-Path $Base 'data/ARCILOGGER') -BundleRoot (Join-Path $Base 'bundle') `
    -SkipFirewall -SkipTimeSetup -PgBinDir $PgBin -DatabaseDump $Dump -Force
function Get-DatabaseSettings {
    [pscustomobject]@{ host = $DbHost; port = [int]$Port; name = $DbName; user = $User }
}
function Get-PgCredential {
    $secret = ConvertTo-SecureString $Password -AsPlainText -Force
    New-Object System.Management.Automation.PSCredential -ArgumentList $User, $secret
}
if ($FreeBytes -ge 0) {
    # A data drive with -FreeBytes free, and the data directory the service would name for a role
    # that cannot read data_directory (not a superuser).
    function Get-ArciDriveFacts {
        param([string]$Root)
        [pscustomobject]@{
            Root = $Root; DriveType = 'Fixed'; IsReady = $true; DriveFormat = 'NTFS'
            FreeBytes = $FreeBytes
        }
    }
    function Get-PostgresDataDir($Service) { 'D:\ARCILOGGER\db' }
}
Invoke-DatabaseRestore
"""


def _pg_bin(tmp_path: Path, major: int) -> Path | None:
    """A folder with psql.exe, pg_dump.exe and pg_restore.exe as the installer runs them (on
    Linux links to PostgreSQL's binaries), of the server's own major version ``major``, as the
    installer bundles them: a newer pg_dump writes settings an older server does not know
    (``SET transaction_timeout`` from 17 on), which ``pg_restore --exit-on-error`` stops at.
    ARCILOGGER_PGBIN, /usr/lib/postgresql/<major>/bin (Debian and Ubuntu: their PATH has
    pg_wrapper scripts, which pick the tool by their own name and so fail behind a ``.exe``
    link), or the folder of psql on PATH when it is that version."""
    found = os.environ.get("ARCILOGGER_PGBIN")
    if not found and Path(f"/usr/lib/postgresql/{major}/bin/psql").is_file():
        found = f"/usr/lib/postgresql/{major}/bin"
    if not found and (psql := shutil.which("psql")):
        version = subprocess.run([psql, "--version"], capture_output=True, text=True).stdout
        if re.search(rf"\b{major}\.\d", version):
            found = str(Path(psql).parent)
    if not found:
        return None
    if os.name == "nt":  # the binaries are the .exe files already
        return Path(found)
    links = tmp_path / "pgbin"
    links.mkdir()
    for tool in ("psql", "pg_dump", "pg_restore"):
        if not (Path(found) / tool).is_file():
            return None
        (links / f"{tool}.exe").symlink_to(Path(found) / tool)
    return links


def _timescale_missing(admin: Any) -> str | None:
    """Why the server of ARCILOGGER_TEST_PG cannot take the TimescaleDB variant, or None."""
    from sqlalchemy import text

    with admin.connect() as connection:
        available = connection.execute(
            text("SELECT count(*) FROM pg_available_extensions WHERE name = 'timescaledb'")
        ).scalar()
        if not available:
            return "the timescaledb extension is not installed"
        superuser = connection.execute(
            text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        ).scalar()
        if not superuser:
            return "ARCILOGGER_TEST_PG is not a superuser (CREATE EXTENSION timescaledb)"
        preload = str(connection.execute(text("SHOW shared_preload_libraries")).scalar())
    if "timescaledb" not in preload:
        return "timescaledb is not in shared_preload_libraries"
    return None


@pytest.mark.skipif(not TEST_PG, reason="ARCILOGGER_TEST_PG (a PostgreSQL to create a database on)")
@pytest.mark.parametrize("server", ["postgresql", "timescaledb"])
def test_database_restore_puts_a_0020_dump_in_place_of_a_0021_database(
    engine: str, tmp_path: Path, server: str
) -> None:
    """Issue #122 (-Rollback -RestoreDatabase after 0021_db_window): the installer's own restore
    against a real server. A pre-upgrade dump (0020) replaces a database upgraded since (0021:
    archive_reloads depends on lookups, which pg_restore --clean into the database could not
    drop). The dump goes into a new database with the current one's owner, locale, settings and
    rights, which is renamed into place; the replaced database is kept with the rows written
    after the dump, and every restore's stays recorded. A dump that cannot be restored, a data
    drive that cannot hold the new database, and a session left open on the current one (a
    pgAdmin window) leave the database as it was and no new one.

    ``timescaledb``: the same with hypertables and their chunks, through TimescaleDB's restore
    mode (review of #147, item 6): the rename right after ``timescaledb_pre_restore()``, the
    chunks restored, the extension at the current database's version, and the replaced database
    still in restore mode (``timescaledb.restoring`` carried over by the rename). It runs where
    ARCILOGGER_TEST_PG is a TimescaleDB superuser (the Linux CI job's service container); with
    ``ARCILOGGER_EXPECT_TIMESCALE=1`` (that job) a server without it fails instead of skipping.
    The ``postgresql`` variant creates its database from template0, so it has no TimescaleDB on
    any server; ARCILOGGER_TEST_PG needs CREATEDB only there (it owns the databases)."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import NullPool

    from arcilogger_db.migrate import current_revisions, upgrade

    assert TEST_PG is not None
    timescale = server == "timescaledb"
    expected = timescale and os.environ.get("ARCILOGGER_EXPECT_TIMESCALE") == "1"
    dsn = urllib.parse.urlsplit(TEST_PG)
    user, password = dsn.username or "postgres", dsn.password or ""
    host, port = dsn.hostname or "127.0.0.1", str(dsn.port or 5432)
    name = f"arci_t_restore_{uuid.uuid4().hex[:12]}"
    base_url = f"postgresql+psycopg://{user}:{password}@{host}:{port}"
    admin = create_engine(f"{base_url}/postgres", isolation_level="AUTOCOMMIT", poolclass=NullPool)
    with admin.connect() as connection:
        major = int(connection.execute(text("SHOW server_version_num")).scalar_one()) // 10000
    pg_bin = _pg_bin(tmp_path, major)
    if pg_bin is None:
        admin.dispose()
        tools = f"PostgreSQL {major}'s psql / pg_dump / pg_restore not found"
        if expected:
            pytest.fail(f"{tools} (ARCILOGGER_EXPECT_TIMESCALE=1)")
        pytest.skip(tools)
    if timescale and (missing := _timescale_missing(admin)):
        admin.dispose()
        if expected:
            pytest.fail(f"TimescaleDB expected (ARCILOGGER_EXPECT_TIMESCALE=1): {missing}")
        pytest.skip(f"{missing} (the Linux CI job runs this)")

    def names() -> list[str]:
        with admin.connect() as connection:
            return list(
                connection.execute(
                    text("SELECT datname FROM pg_database WHERE datname LIKE :p ORDER BY 1"),
                    {"p": f"{name}%"},
                ).scalars()
            )

    def facts(database: str) -> tuple[Any, ...]:
        with admin.connect() as connection:
            return tuple(
                connection.execute(
                    text(
                        "SELECT pg_get_userbyid(d.datdba), pg_encoding_to_char(d.encoding), "
                        "d.datcollate, d.datctype, d.datacl::text, (SELECT s.setconfig::text "
                        "FROM pg_db_role_setting s WHERE s.setdatabase = d.oid AND s.setrole = 0)"
                        " FROM pg_database d WHERE d.datname = :n"
                    ),
                    {"n": database},
                ).one()
            )

    def restoring(database: str) -> bool:
        """timescaledb.restoring = on for the database (timescaledb_pre_restore() sets it)."""
        with admin.connect() as connection:
            settings = connection.execute(
                text(
                    "SELECT s.setconfig FROM pg_db_role_setting s JOIN pg_database d "
                    "ON d.oid = s.setdatabase WHERE d.datname = :n AND s.setrole = 0"
                ),
                {"n": database},
            ).scalar()
        return "timescaledb.restoring=on" in (settings or [])

    def state_of(database: str) -> tuple[Any, ...]:
        db = create_engine(f"{base_url}/{database}", poolclass=NullPool)
        try:
            with db.connect() as connection:
                chunks = extension = None
                if timescale:
                    chunks = connection.execute(
                        text(
                            "SELECT count(*) FROM timescaledb_information.chunks "
                            "WHERE hypertable_name = 'messages'"
                        )
                    ).scalar()
                    extension = connection.execute(
                        text("SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
                    ).scalar()
                return (
                    current_revisions(connection),
                    connection.execute(text("SELECT to_regclass('archive_reloads')")).scalar(),
                    connection.execute(
                        text("SELECT value FROM settings WHERE key = 'test.after_dump'")
                    ).scalar(),
                    connection.execute(text("SELECT count(*) FROM messages")).scalar(),
                    chunks,
                    extension,
                )
        finally:
            db.dispose()

    def restore(dump: Path, free_bytes: int = -1) -> tuple[subprocess.CompletedProcess[str], Any]:
        # One installation for every run: its install\\state.json collects what they record.
        script = write_script(tmp_path / "restore.ps1", _RESTORE_SCRIPT)
        base = tmp_path / "restore"
        base.mkdir(exist_ok=True)
        free = ["-FreeBytes", str(free_bytes)] if free_bytes >= 0 else []
        result = run_powershell(
            engine, script, "-Installer", str(INSTALL_SCRIPT), "-Base", str(base), "-DbName",
            name, "-DbHost", host, "-Port", port, "-User", user, "-Password", password,
            "-PgBin", str(pg_bin), "-Dump", str(dump), *free,
        )  # fmt: skip
        state_file = base / "programdata" / "ARCILOGGER" / "install" / "state.json"
        return result, (read_json(state_file) if state_file.is_file() else None)

    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}" TEMPLATE template0'))
        connection.execute(text(f'REVOKE ALL ON DATABASE "{name}" FROM PUBLIC'))
        connection.execute(text(f'GRANT CONNECT, TEMPORARY ON DATABASE "{name}" TO "{user}"'))
        connection.execute(text(f"ALTER DATABASE \"{name}\" SET work_mem = '8MB'"))
    try:
        site = create_engine(f"{base_url}/{name}", poolclass=NullPool)
        mode: Literal["require", "off"] = "require" if timescale else "off"
        upgrade(site, revision="0020_fg_traffic_transip_time", timescale=mode)
        # Lines of the last ten days: a chunk per day on TimescaleDB.
        now = datetime.now(UTC).replace(microsecond=0)
        with site.begin() as connection:
            for day in range(10):
                received = now - timedelta(days=day, hours=1)
                connection.execute(
                    text(
                        "INSERT INTO messages (time, time_received, source, sender, raw_day, "
                        "raw_line, raw_offset, type, text) VALUES (:time, :time, 'fortigate', "
                        "'172.20.10.1', :day, :line, 0, 'traffic', '')"
                    ),
                    {"time": received, "day": received.date(), "line": day + 1},
                )
        dump = tmp_path / "before.dump"
        env = {**os.environ, "PGPASSWORD": password}
        subprocess.run(
            [str(pg_bin / "pg_dump.exe"), "-h", host, "-p", port, "-U", user, "-Fc", "-f",
             str(dump), name],
            env=env, check=True, capture_output=True, timeout=300,
        )  # fmt: skip
        upgrade(site, revision="0021_db_window", timescale=mode)
        with site.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO settings (key, value, updated_by) "
                    "VALUES ('test.after_dump', CAST('1' AS jsonb), 'tolga')"
                )
            )
        site.dispose()
        upgraded = state_of(name)
        assert upgraded[:4] == (("0021_db_window",), "archive_reloads", 1, 10)
        if timescale:
            assert upgraded[4] is not None
            assert upgraded[4] >= 10, "a chunk per day"
            assert upgraded[5]
        before = facts(name)

        def unchanged(result: subprocess.CompletedProcess[str], state: Any) -> None:
            assert result.returncode != 0, result.stdout
            assert names() == [name], "no new database is left behind"
            assert state_of(name) == upgraded
            assert facts(name) == before
            assert not restoring(name), "the current database left its restore mode"
            assert "replaced_databases" not in (state or {})

        broken = tmp_path / "broken.dump"
        broken.write_bytes(dump.read_bytes()[: dump.stat().st_size // 2])
        unchanged(*restore(broken))

        # Review of #147, item 5: refused before any change (also before pre_restore).
        result, state = restore(dump, free_bytes=0)
        unchanged(result, state)
        short = "[not enough free space on the PostgreSQL data drive, the database was not "
        short += "changed: 0 MB free, the restore needs about "
        need = r"\d+MB\(thecurrentdatabase'ssizeandaquartermore,plusmax_wal_size"
        pattern = re.escape(_unwrapped(short)) + need
        assert re.search(pattern, _unwrapped(result.stdout + result.stderr)), result.stderr

        # Review of #147, item 1: a session left open on the current database (a pgAdmin window).
        window = create_engine(
            f"{base_url}/{name}",
            poolclass=NullPool,
            connect_args={"application_name": f"pgAdmin 4 - DB:{name}"},
        )
        with window.connect() as connection:
            connection.execute(text("SELECT 1"))
            result, state = restore(dump)
        window.dispose()
        unchanged(result, state)
        busy = "[the database could not be renamed: another session is open on it (pid "
        said = _unwrapped(result.stdout + result.stderr)
        assert _unwrapped(busy) in said, result.stderr
        assert _unwrapped(f"'pgAdmin 4 - DB:{name}' ({name})") in said

        result, state = restore(dump)
        assert result.returncode == 0, result.stdout + result.stderr
        (replaced,) = [n for n in names() if n != name]
        assert re.fullmatch(rf"{name}_replaced_\d{{14}}", replaced), replaced
        restored = state_of(name)
        assert restored[:4] == (("0020_fg_traffic_transip_time",), None, None, 10)
        assert state_of(replaced) == upgraded
        assert facts(name) == before, "owner, encoding, locale, rights and settings"
        kept = f"[the replaced database is kept as '{replaced}': the rows written after the dump"
        assert _unwrapped(kept) in _unwrapped(result.stdout)
        (entry,) = state["replaced_databases"]
        assert (entry["name"], entry["dump"]) == (replaced, str(dump))
        assert entry["timescaledb_restoring"] is timescale
        assert not restoring(name)
        if timescale:
            assert restored[4] == upgraded[4], "every chunk restored"
            assert restored[5] == upgraded[5], "the extension at the current database's version"
            # The assumption the console warning and BACKUP.md section 5 rest on.
            assert restoring(replaced), "the rename keeps timescaledb.restoring = on"
            assert _unwrapped(REPLACED_RESTORING.format(replaced)) in _unwrapped(result.stdout)

        # A second restore: the database the first one put in place is kept as well, and the
        # record keeps both.
        result, state_again = restore(dump)
        assert result.returncode == 0, result.stdout + result.stderr
        (second,) = [n for n in names() if n not in (name, replaced)]
        assert state_of(second)[:3] == (("0020_fg_traffic_transip_time",), None, None)
        assert state_of(name)[:4] == restored[:4]
        assert [e["name"] for e in state_again["replaced_databases"]] == [replaced, second]
        assert state_again["replaced_databases"][0] == entry
    finally:
        leftovers = names()
        admin.dispose()
        # A replaced database holds the rows written after the dump, so an autovacuum worker
        # may still be in it: the test role (not a superuser) may not end that session, and a
        # bare DROP ... WITH (FORCE) fails ("permission denied to terminate process", #361).
        # The shared helper retries until the worker is done.
        from arcilogger_db.testing import TestServer

        cleanup = TestServer(TEST_PG)
        try:
            for database in leftovers:
                cleanup.drop_database(database)
        finally:
            cleanup.dispose()


TSDB_PG = os.environ.get("ARCILOGGER_TSDB_PG")


@pytest.mark.skipif(
    not TSDB_PG, reason="ARCILOGGER_TSDB_PG (superuser DSN of a throw-away TimescaleDB) not set"
)
def test_database_provision_sql_on_a_timescaledb_server(engine: str, tmp_path: Path) -> None:
    """The installer's own SQL against a real TimescaleDB server (opt-in, changes that server).

    Proves the statements run as written (placeholder setting before the extension exists,
    ALTER SYSTEM after it) and that the telemetry job never ran. The ALTER SYSTEM right after
    CREATE EXTENSION usually wins the race against the scheduler on its own; only the database
    setting before CREATE EXTENSION makes it certain, which the test above checks.

    ARCILOGGER_TSDB_PG: a superuser DSN of a throw-away PostgreSQL 16 with
    shared_preload_libraries = 'timescaledb' (the run sets telemetry off server-wide). psql comes
    from ARCILOGGER_PSQL or PATH.
    """
    assert TSDB_PG is not None
    psql = os.environ.get("ARCILOGGER_PSQL") or shutil.which("psql")
    if not psql:
        pytest.skip("psql not found")
    dsn = urllib.parse.urlsplit(TSDB_PG)
    env = {**os.environ, "PGPASSWORD": dsn.password or "", "PGCONNECT_TIMEOUT": "15"}
    base = [psql, "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", dsn.hostname or "127.0.0.1"]
    base += ["-p", str(dsn.port or 5432), "-U", dsn.username or "postgres"]
    name = f"arci_tsdb_{uuid.uuid4().hex[:12]}"

    def run(database: str, sql: str, *extra: str) -> str:
        result = subprocess.run(
            [*base, *extra, "-d", database, "-f", "-"],
            input=sql,
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=120,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    calls = _provision_sql(engine, tmp_path, db_name=name)
    try:
        for call in calls:
            run(call["database"], call["sql"])
        time.sleep(3)  # the scheduler starts its jobs right after CREATE EXTENSION
        assert run(name, "SHOW timescaledb.telemetry_level;", "-At") == "off"
        runs = run(
            name,
            "SELECT count(*) FROM _timescaledb_internal.bgw_job_stat "
            "WHERE job_id = 1 AND total_runs > 0;",
            "-At",
        )
        assert runs == "0", "the telemetry job must never have run"
    finally:
        run("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE);\n")
        run("postgres", f"DROP ROLE IF EXISTS {name};\n")


# --- real installation (Windows CI) --------------------------------------------------------------
#
# The installer workflow's end-to-end job builds a real bundle with Build-ArciBundle.ps1 and points
# ARCILOGGER_E2E_BUNDLE at it. This test then installs, upgrades, rolls back, survives a broken
# upgrade and uninstalls on the (throw-away) runner, as Administrator.
#
# With ARCILOGGER_E2E_DB=1 (the workflow starts the PostgreSQL of the runner image and passes its
# throw-away superuser in ARCILOGGER_E2E_PGUSER / ARCILOGGER_E2E_PGPASSWORD / ARCILOGGER_E2E_PGBIN)
# the installation includes the database, and the test checks what only the real accounts and
# NTFS rights show: ingest, API and worker running as NT SERVICE\<name>; the API, through Caddy,
# reading today's raw spool line and the sealing calendar (with no "problems": the calendar answers
# 200 even when it may not list the spool); "Şimdi mühürle" through Caddy, the API and ArciAdmin
# waking the Seal task, run by Task Scheduler as LOCAL SERVICE, which seals yesterday (vault
# files, token, state, deny entry, spool day removed), and the API then reading that day (raw
# line from the vault, its calendar state and day page from state\seal). Then the browser
# administration of contract 3 (ADR-0014): a site name change reaching "active" (ArciAdmin
# replaces arcilogger.toml and keeps its own entry on it), a log source the collector takes
# without a restart and ApplySystem lets through the syslog rule within 2 minutes, "Kontör
# sorgula" in the Requests task, the agent's entries in the Application log. The rollback goes
# to a program without ArciAdmin, as to a version from before the browser administration: the
# agent and its two tasks are removed, sealing goes on. Without the database the database steps
# are skipped (-SkipDatabase) as before.

E2E_BUNDLE = os.environ.get("ARCILOGGER_E2E_BUNDLE")
E2E_DB = os.environ.get("ARCILOGGER_E2E_DB") == "1"

# Starts the installer with the PostgreSQL superuser as a PSCredential (which cannot be passed on
# a -File command line) or with -SkipDatabase.
_E2E_INSTALL_SCRIPT = r"""
param([string]$Installer, [string]$Mode, [string]$PlanPath, [string]$ServerAddress,
    [string]$AdminAddress, [string]$SourceNetwork)
$ErrorActionPreference = 'Stop'
$parameters = @{ SkipTimeSetup = $true; MinFreeGB = 1; HealthWaitSeconds = 60 }
if ($Mode) { $parameters[$Mode] = $true }
if ($SourceNetwork) { $parameters['SourceNetwork'] = @($SourceNetwork -split ',') }
if ($PlanPath) { $parameters['PlanPath'] = $PlanPath }
if ($ServerAddress) { $parameters['ServerAddress'] = $ServerAddress }
if ($AdminAddress) { $parameters['AdminAddress'] = @($AdminAddress) }
if ($env:ARCILOGGER_E2E_DB -eq '1') {
    # The runner image's throw-away superuser (not a secret); never on a command line.
    $secure = ConvertTo-SecureString -String $env:ARCILOGGER_E2E_PGPASSWORD -AsPlainText -Force
    $parameters['PgSuperuserCredential'] = New-Object System.Management.Automation.PSCredential `
        -ArgumentList $env:ARCILOGGER_E2E_PGUSER, $secure
    if ($env:ARCILOGGER_E2E_PGBIN) { $parameters['PgBinDir'] = $env:ARCILOGGER_E2E_PGBIN }
}
else {
    $parameters['SkipDatabase'] = $true
}
& $Installer @parameters
exit $LASTEXITCODE
"""

# Runs \ARCILOGGER\Seal through Task Scheduler (as LOCAL SERVICE, from its registered definition)
# and reports its result and the ACL of a sealed file. -NoStart: a run something else started
# ("Şimdi mühürle": Event 4110 of ARCILOGGER-Admin), only waited for.
_E2E_SEAL_SCRIPT = r"""
param([string]$SealedFile, [string]$OutputPath, [int]$TimeoutSeconds = 600, [switch]$NoStart)
$ErrorActionPreference = 'Stop'
Remove-TypeData -TypeName System.Array -ErrorAction SilentlyContinue
$path = '\ARCILOGGER\'
$before = (Get-ScheduledTaskInfo -TaskPath $path -TaskName 'Seal').LastRunTime
# A scheduled run (every 5 minutes) may be running: Start-ScheduledTask then starts nothing
# (IgnoreNew), so wait for a run that started after this point and has finished.
$deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
while ((Get-ScheduledTask -TaskPath $path -TaskName 'Seal').State -eq 'Running') {
    if ([DateTime]::UtcNow -gt $deadline) { throw 'Seal is still running' }
    Start-Sleep -Seconds 2
}
if (-not $NoStart) {
    $started = Get-Date
    Start-ScheduledTask -TaskPath $path -TaskName 'Seal'
    while ($true) {
        $info = Get-ScheduledTaskInfo -TaskPath $path -TaskName 'Seal'
        $state = [string](Get-ScheduledTask -TaskPath $path -TaskName 'Seal').State
        $ran = $info.LastRunTime -ge $started.AddSeconds(-1) -and $info.LastRunTime -ne $before
        if ($ran -and $state -ne 'Running') { break }
        if ([DateTime]::UtcNow -gt $deadline) {
            throw ('Seal did not finish: state {0}, last run {1}' -f $state, $info.LastRunTime)
        }
        Start-Sleep -Seconds 2
    }
}
$info = Get-ScheduledTaskInfo -TaskPath $path -TaskName 'Seal'
$task = Get-ScheduledTask -TaskPath $path -TaskName 'Seal'
$denies = @()
if (Test-Path -LiteralPath $SealedFile) {
    $sid = [System.Security.Principal.SecurityIdentifier]
    $denies = @((Get-Acl -LiteralPath $SealedFile).GetAccessRules($true, $false, $sid) |
            Where-Object { [string]$_.AccessControlType -eq 'Deny' } |
            ForEach-Object { $_.IdentityReference.Value })
}
$user = [string]$task.Principal.UserId
if ($user -notmatch '^S-1-') {
    $account = New-Object System.Security.Principal.NTAccount -ArgumentList $user
    $user = $account.Translate([System.Security.Principal.SecurityIdentifier]).Value
}
$report = [ordered]@{
    last_result = [int64]$info.LastTaskResult
    user_sid = $user
    deny_sids = $denies
}
[System.IO.File]::WriteAllText($OutputPath, ($report | ConvertTo-Json -Depth 4))
"""


def _e2e_api_session() -> str:
    """An administrator with a valid session, created in the installed database (no login flow).

    Uses the API's own helpers (``arcilogger_api.testing``); the KVKK notice is accepted so the
    raw-line view answers. Returns the Cookie header for requests through Caddy.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from arcilogger_api.auth.accounts import accept_privacy, privacy_version
    from arcilogger_api.security import CSRF_COOKIE, SESSION_COOKIE, create_session
    from arcilogger_api.testing import make_user
    from arcilogger_db.models import User

    user = urllib.parse.quote(os.environ["ARCILOGGER_E2E_PGUSER"], safe="")
    password = urllib.parse.quote(os.environ["ARCILOGGER_E2E_PGPASSWORD"], safe="")
    engine = create_engine(f"postgresql+psycopg://{user}:{password}@127.0.0.1:5432/arcilogger")
    try:
        factory = sessionmaker(engine)
        admin = make_user(factory, "admin", username=f"e2e-{uuid.uuid4().hex[:8]}")
        with factory() as session:
            accept_privacy(session, admin.id, privacy_version(session), ip=None)
            issued = create_session(
                session, session.get_one(User, admin.id), mfa_passed=True, user_agent="e2e"
            )
            session.commit()
    finally:
        engine.dispose()
    return f"{SESSION_COOKIE}={issued.token}; {CSRF_COOKIE}={issued.csrf_token}"


def _e2e_database_locale() -> tuple[str, str, str]:
    """Encoding, collation and character type of the installed database (runner superuser)."""
    from sqlalchemy import create_engine, text

    user = urllib.parse.quote(os.environ["ARCILOGGER_E2E_PGUSER"], safe="")
    password = urllib.parse.quote(os.environ["ARCILOGGER_E2E_PGPASSWORD"], safe="")
    engine = create_engine(f"postgresql+psycopg://{user}:{password}@127.0.0.1:5432/postgres")
    try:
        with engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT pg_encoding_to_char(encoding), datcollate, datctype "
                    "FROM pg_database WHERE datname = 'arcilogger'"
                )
            ).one()
    finally:
        engine.dispose()
    return str(row[0]), str(row[1]), str(row[2])


def _https_get(path: str, cafile: Path, cookie: str) -> tuple[int, str]:
    """GET https://localhost<path> through Caddy; (status, body) also for error answers."""
    context = ssl.create_default_context(cafile=str(cafile))
    request = urllib.request.Request(f"https://localhost{path}", headers={"Cookie": cookie})
    try:
        with urllib.request.urlopen(request, context=context, timeout=60) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")


def _https_send(
    method: str, path: str, cafile: Path, cookie: str, body: Any = None
) -> tuple[int, str]:
    """POST/PUT/DELETE https://localhost<path> through Caddy as the web interface sends it: a
    JSON body and the session's CSRF token in its header (double submit); (status, body)."""
    from arcilogger_api.security import CSRF_COOKIE, CSRF_HEADER

    csrf = next(
        part.split("=", 1)[1] for part in cookie.split("; ") if part.startswith(f"{CSRF_COOKIE}=")
    )
    headers = {"Cookie": cookie, CSRF_HEADER: csrf, "Content-Type": "application/json"}
    data = b"" if body is None else json.dumps(body).encode("utf-8")
    context = ssl.create_default_context(cafile=str(cafile))
    request = urllib.request.Request(
        f"https://localhost{path}", data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(request, context=context, timeout=60) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")


def _https_upload(kind: str, name: str, data: bytes, cafile: Path, cookie: str) -> tuple[int, str]:
    """POST https://localhost/api/v1/admin/uploads?kind=<kind> through Caddy as the web
    interface sends a file: multipart/form-data, field ``file``; (status, body)."""
    from arcilogger_api.security import CSRF_COOKIE, CSRF_HEADER

    csrf = next(
        part.split("=", 1)[1] for part in cookie.split("; ") if part.startswith(f"{CSRF_COOKIE}=")
    )
    boundary = f"----arcilogger-e2e-{uuid.uuid4().hex}"
    body = b"".join([
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{name}"\r\n'.encode(),
        b"Content-Type: application/octet-stream\r\n\r\n",
        data,
        f"\r\n--{boundary}--\r\n".encode(),
    ])  # fmt: skip
    headers = {
        "Cookie": cookie,
        CSRF_HEADER: csrf,
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }
    context = ssl.create_default_context(cafile=str(cafile))
    request = urllib.request.Request(
        f"https://localhost/api/v1/admin/uploads?kind={kind}", data=body, headers=headers,
        method="POST",
    )  # fmt: skip
    try:
        with urllib.request.urlopen(request, context=context, timeout=60) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")


#: The failure text of an end-to-end check, built only when the check fails: the last installer
#: run and what the server side says then (``_e2e_server_side``).
Log = Callable[[], str]
#: The services whose logs a failed end-to-end check prints, and how many of their last lines.
#: WinSW 2.12 (``roll-by-size``) writes ``<id>.out.log``, ``<id>.err.log`` and
#: ``<id>.wrapper.log`` into ``{{LOG_DIR}}``, the data root's ``logs`` folder; an unhandled
#: error of the API (its 500 ``internal_error``) is logged with its traceback in
#: ``ArciApi.err.log``.
E2E_SERVICE_LOGS = ("ArciApi", "ArciAdmin", "ArciWorker")
E2E_LOG_SUFFIXES = (".err.log", ".out.log", ".wrapper.log")
E2E_LOG_LINES = 200
#: The newest files of ``admin\status`` (heartbeat, request statuses) a failed check prints.
E2E_STATUS_FILES = 10


def _e2e_tail(path: Path, lines: int = E2E_LOG_LINES) -> str:
    """The last ``lines`` lines of ``path``; never raises (it builds a failure message)."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - lines * 1000))
            data = handle.read()
    except FileNotFoundError:
        return "(none)"
    except OSError as exc:
        return f"({type(exc).__name__}: {exc})"
    return "\n".join(data.decode("utf-8", "replace").splitlines()[-lines:])


def _e2e_newest(folder: Path, pattern: str, count: int) -> list[Path]:
    """The ``count`` newest files of ``folder`` (by modification time); never raises."""

    def changed(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    try:
        found = [path for path in folder.glob(pattern) if path.is_file()]
    except OSError:
        return []
    return sorted(found, key=changed, reverse=True)[:count]


def _e2e_server_side(data: Path, program_data: Path) -> str:
    """What the server side says when an end-to-end check fails, so that the CI log shows its
    cause: the last lines of the ArciApi, ArciAdmin and ArciWorker service logs, the newest
    files of ``admin\\status`` (the agent's heartbeat, request statuses, alerts), ApplySystem's
    status and journal and the newest lines of the agent's journal. Read as the runner's
    administrator (full control on both folders); a missing file is said so."""
    admin = program_data / "admin"
    files = [
        data / "logs" / f"{name}{suffix}"
        for name in E2E_SERVICE_LOGS
        for suffix in E2E_LOG_SUFFIXES
    ]
    files += _e2e_newest(admin / "status", "*.json", E2E_STATUS_FILES)
    files += [admin / "status" / "alerts.jsonl", admin / "system" / "status.json"]
    files += [admin / "system" / "journal.jsonl"]
    files += _e2e_newest(admin / "journal", "*.jsonl", 2)
    parts = ["", "===== server side (service logs, admin\\status, journals) ====="]
    for path in files:
        parts.append(f"----- {path} (last {E2E_LOG_LINES} lines) -----\n{_e2e_tail(path)}")
    return "\n".join(parts) + "\n"


def _e2e_follow(accepted: str, cafile: Path, cookie: str, timeout: int, log: Log) -> dict[str, Any]:
    """The request a 202 answered (its ``status_url``) until it ends or ``timeout`` seconds
    passed: the last answer of ``GET /admin/requests/{id}``."""
    status_url = json.loads(accepted)["status_url"]
    deadline = time.monotonic() + timeout
    while True:
        status, body = _https_get(status_url, cafile, cookie)
        assert status == 200, (status_url, status, body, log())
        request: dict[str, Any] = json.loads(body)
        if request["terminal"] or time.monotonic() > deadline:
            return request
        time.sleep(3)


def _e2e_database_checks(
    powershell: str, tmp_path: Path, data: Path, program_data: Path, marker: str, log: Log
) -> str:
    """The database services, the API's rights and the Seal task under their real accounts.
    Returns the Cookie header of the administrator's session."""
    state = _e2e_state(powershell, tmp_path)
    services = {service["name"]: service for service in state["services"]}
    for name in ("ArciIngest", "ArciApi", "ArciWorker"):
        assert services[name]["state"] == "Running", (name, log())
        assert services[name]["account"] == f"NT SERVICE\\{name}", services[name]
    # The installer created the database: UTF8 with the C locale (no Windows locale name).
    assert _e2e_database_locale() == ("UTF8", "C", "C"), log()
    cafile = program_data / "caddy-root.crt"
    status, body = _https_get("/api/v1/health", cafile, "")
    assert status == 200, (status, body, log())
    assert json.loads(body)["status"] == "ok", body
    cookie = _e2e_api_session()
    # Today's raw line, read by NT SERVICE\ArciApi from the spool (the day is not sealed yet).
    spool = data / "spool" / "local"
    today_file = next(f for f in spool.glob("*.log") if marker.encode() in f.read_bytes())
    today = date.fromisoformat(today_file.stem)
    status, body = _https_get(f"/api/v1/raw?source=local&day={today}&line=1", cafile, cookie)
    assert status == 200, ("raw line of today", status, body, log())
    assert "arcilogger-e2e-" in body, body
    # The sealing calendar lists the spool for every unsealed day (this month and the last).
    previous_month = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    for month in (today.strftime("%Y-%m"), previous_month):
        _e2e_calendar(month, cafile, cookie, log)

    # Yesterday's spool day, sealed by "Şimdi mühürle" (contract 3, Windows CI): its last
    # attempt failed and the next one is hours away, so the Seal task's own 5-minute runs leave
    # it alone. The API checks the day, ArciAdmin signs the task request and wakes the Seal task
    # (Event 4110), which runs as LOCAL SERVICE and takes the request once.
    yesterday = today - timedelta(days=1)
    now = timeutil.utc_now()
    state_file = data / "state" / "seal" / f"{yesterday}.json"
    failed_attempt = {
        "day": yesterday.isoformat(),
        "status": "pending",
        "attempts": 1,
        "last_attempt_at": timeutil.isoformat_site(now - timedelta(minutes=5), "seconds"),
        "last_error": "the time-stamp server did not answer",
        "last_error_code": "tsa_unavailable",
        "next_attempt_at": timeutil.isoformat_site(now + timedelta(hours=3), "seconds"),
    }
    state_file.write_text(json.dumps(failed_attempt), encoding="utf-8")
    received = datetime(
        yesterday.year, yesterday.month, yesterday.day, 12, 0, tzinfo=timeutil.SITE_TZ
    )
    message = f"<134>arcilogger-e2e-seal {uuid.uuid4().hex}".encode()
    day_file = spool / f"{yesterday}.log"
    day_file.write_bytes(format_line(received, "127.0.0.1", message))
    quiet = received.replace(hour=23, minute=59)
    os.utime(day_file, (quiet.timestamp(), quiet.timestamp()))
    vault_day = data / "vault" / f"{yesterday:%Y}" / f"{yesterday:%m}" / f"{yesterday:%d}"
    sealed = vault_day / sealedfile.log_name("local", "xz")  # the installed default (W5-H)
    _e2e_wait_for_agent(cafile, cookie, log)
    status, body = _https_send("POST", f"/api/v1/seals/{yesterday}/seal", cafile, cookie)
    assert status == 202, ("seal now", status, body, log())
    # The Seal task takes a request at once, or in its next 5-minute run when one was busy.
    seal_now = _e2e_follow(body, cafile, cookie, timeout=900, log=log)
    alerts = data / "state" / "alerts.jsonl"
    detail = alerts.read_text(encoding="utf-8")[-4000:] if alerts.is_file() else "(no alerts)"
    assert seal_now["state"] == "succeeded", (seal_now, detail, log())
    assert seal_now["result"]["status"] == "sealed", seal_now
    script = write_script(tmp_path / "e2e-seal.ps1", _E2E_SEAL_SCRIPT)
    out = tmp_path / "e2e-seal.json"
    result = run_powershell(
        powershell, script, "-SealedFile", str(sealed), "-OutputPath", str(out), "-NoStart",
        timeout=900,
    )  # fmt: skip
    assert result.returncode == 0, (result.stdout + result.stderr, log())
    report = read_json(out)
    assert report["user_sid"] == "S-1-5-19", report  # LOCAL SERVICE
    assert report["last_result"] == 0, (report, detail)
    assert sealed.is_file(), (sorted(p.name for p in vault_day.glob("*")), detail)
    assert (vault_day / f"manifest-{yesterday}.json").is_file()
    assert (vault_day / f"manifest-{yesterday}.json.zd").is_file()
    seal_state = json.loads(state_file.read_text("utf-8"))
    assert seal_state["status"] == "sealed", seal_state
    assert seal_state["requested"], "the day records the seal request it served"
    assert not day_file.exists(), "the sealed spool day is removed"
    assert "S-1-1-0" in report["deny_sids"], "the sealed file carries the Everyone deny entry"
    # The API reads the sealed day from the vault, and its seal state from state\seal.
    status, body = _https_get(f"/api/v1/raw?source=local&day={yesterday}&line=1", cafile, cookie)
    assert status == 200, ("raw line of the sealed day", status, body, log())
    assert "arcilogger-e2e-seal" in body, body
    cells = _e2e_calendar(yesterday.strftime("%Y-%m"), cafile, cookie, log)
    assert cells[yesterday.isoformat()]["state"] in {"sealed", "verified", "late"}, cells
    status, body = _https_get(f"/api/v1/seals/{yesterday}", cafile, cookie)
    assert status == 200, ("sealed day", status, body, log())
    assert json.loads(body)["problems"] == [], body
    return cookie


def _e2e_calendar(month: str, cafile: Path, cookie: str, log: Log) -> dict[str, dict[str, Any]]:
    """The sealing calendar of ``month`` through Caddy, read without a single problem.

    The API answers 200 even when NT SERVICE\\ArciApi may not list the spool or read a state
    file: it reports that in ``problems`` and marks the day "erişilemiyor". Both must be absent,
    or the check would not notice a missing NTFS right. Returns the days by date.
    """
    status, body = _https_get(f"/api/v1/seals/calendar?month={month}", cafile, cookie)
    assert status == 200, ("sealing calendar", month, status, body, log())
    calendar = json.loads(body)
    problems = calendar["problems"]
    assert problems == [], ("sealing calendar", month, problems, log())
    unreadable = [
        day for day in calendar["days"] if "erişilemiyor" in (day.get("message_tr") or "")
    ]
    assert not unreadable, ("sealing calendar", month, unreadable, log())
    return {str(day["day"]): day for day in calendar["days"]}


_E2E_STATE_SCRIPT = r"""
param([string]$OutputPath)
Remove-TypeData -TypeName System.Array -ErrorAction SilentlyContinue
# Piped straight from the commands: a variable holding "nothing" would pipe one $null.
$services = @(Get-CimInstance -ClassName Win32_Service -Filter "Name LIKE 'Arci%'" |
        Where-Object { $_ } | ForEach-Object {
            [ordered]@{
                name = $_.Name; state = $_.State; account = $_.StartName; start = $_.StartMode
            }
        })
$tasks = @(Get-ScheduledTask -TaskPath '\ARCILOGGER\' -ErrorAction SilentlyContinue |
        Where-Object { $_ } | ForEach-Object {
            [ordered]@{ name = $_.TaskName; state = [string]$_.State }
        })
$rules = @(Get-NetFirewallRule -Group 'ARCILOGGER' -ErrorAction SilentlyContinue |
        Where-Object { $_ } | ForEach-Object { [string]$_.DisplayName })
# The inbound allow rules for the remote desktop port other than ARCILOGGER's, and the addresses
# ARCILOGGER's own remote desktop rule allows.
$rdpFilters = @(Get-NetFirewallPortFilter -All |
        Where-Object { $_ -and (@($_.LocalPort) -contains '3389') })
$rdpRules = @(if ($rdpFilters.Count -gt 0) {
        $rdpFilters | Get-NetFirewallRule | Where-Object {
            $_.Group -ne 'ARCILOGGER' -and [string]$_.Direction -eq 'Inbound' -and
                [string]$_.Action -eq 'Allow'
        } | ForEach-Object { [string]$_.Name }
    })
$rdpRemote = @(Get-NetFirewallRule -Group 'ARCILOGGER' -ErrorAction SilentlyContinue |
        Where-Object { $_ -and [string]$_.DisplayName -eq 'ARCILOGGER RDP' } |
        Get-NetFirewallAddressFilter | ForEach-Object { @($_.RemoteAddress) } |
        ForEach-Object { [string]$_ })
$report = [ordered]@{
    services = $services; tasks = $tasks; rules = $rules; rdp_rules = $rdpRules
    rdp_remote = $rdpRemote
}
[System.IO.File]::WriteAllText($OutputPath, ($report | ConvertTo-Json -Depth 4))
"""


# The rights and registrations of the browser administration (contract 2.2, 2.16) as Windows
# reports them: the allow entries of each path, whether it is protected, the event source and the
# events written under it, the accounts and last results of the Requests, ApplySystem and Seal
# tasks, and the senders of the two syslog rules (RemoteAddress).
_E2E_ADMIN_SCRIPT = r"""
param([string[]]$Paths, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Remove-TypeData -TypeName System.Array -ErrorAction SilentlyContinue
# One text through -File: the paths are separated by commas.
$Paths = @($Paths | ForEach-Object { $_ -split ',' } | Where-Object { $_ })
$sid = [System.Security.Principal.SecurityIdentifier]
$acl = [ordered]@{}
foreach ($path in $Paths) {
    if (-not (Test-Path -LiteralPath $path)) { $acl[$path] = $null; continue }
    $security = Get-Acl -LiteralPath $path
    $rules = @($security.GetAccessRules($true, $true, $sid) | Where-Object { $_ })
    $entries = @($rules | ForEach-Object {
            [ordered]@{
                sid = $_.IdentityReference.Value; rights = [int64][int]$_.FileSystemRights
                allow = ([string]$_.AccessControlType -eq 'Allow'); inherited = [bool]$_.IsInherited
            }
        })
    $protected = [bool]$security.AreAccessRulesProtected
    $owner = $security.GetOwner($sid).Value
    $acl[$path] = [ordered]@{ protected = $protected; owner = $owner; entries = $entries }
}
$source = 'ARCILOGGER-Admin'
$log = $null
if ([System.Diagnostics.EventLog]::SourceExists($source)) {
    $log = [System.Diagnostics.EventLog]::LogNameFromSourceName($source, '.')
}
$events = @()
if ($log) {
    $events = @(Get-WinEvent -FilterHashtable @{ LogName = $log; ProviderName = $source } `
            -MaxEvents 1000 -ErrorAction SilentlyContinue | Where-Object { $_ } |
            ForEach-Object { [int]$_.Id })
}
$principals = [ordered]@{}
$results = [ordered]@{}
foreach ($name in @('Requests', 'ApplySystem', 'Seal')) {
    $task = Get-ScheduledTask -TaskPath '\ARCILOGGER\' -TaskName $name -ErrorAction SilentlyContinue
    if (-not $task) { $principals[$name] = $null; $results[$name] = $null; continue }
    $user = [string]$task.Principal.UserId
    if ($user -notmatch '^S-1-') {
        $account = New-Object System.Security.Principal.NTAccount -ArgumentList $user
        $user = $account.Translate($sid).Value
    }
    $principals[$name] = $user
    $info = Get-ScheduledTaskInfo -TaskPath '\ARCILOGGER\' -TaskName $name
    $results[$name] = [int64]$info.LastTaskResult
}
$syslog = [ordered]@{}
foreach ($name in @('ARCILOGGER Syslog UDP', 'ARCILOGGER Syslog TCP')) {
    $rules = @(Get-NetFirewallRule -Group 'ARCILOGGER' -ErrorAction SilentlyContinue |
            Where-Object { $_ -and [string]$_.DisplayName -eq $name })
    $syslog[$name] = @($rules | Get-NetFirewallAddressFilter |
            ForEach-Object { @($_.RemoteAddress) } | Where-Object { $_ } |
            ForEach-Object { [string]$_ })
}
$report = [ordered]@{
    acl = $acl; event_log = $log; events = $events; principals = $principals; results = $results
    syslog = $syslog
}
[System.IO.File]::WriteAllText($OutputPath, ($report | ConvertTo-Json -Depth 6))
"""

#: FileSystemRights that change a file or a folder's contents.
E2E_WRITE_RIGHTS = (
    0x2 | 0x4 | 0x10 | 0x40 | 0x100 | 0x10000 | 0x40000 | 0x80000 | 0x10000000 | 0x40000000
)


def _e2e_admin_state(powershell: str, tmp_path: Path, paths: list[Path]) -> dict[str, Any]:
    script = write_script(tmp_path / "e2e-admin.ps1", _E2E_ADMIN_SCRIPT)
    out = tmp_path / f"e2e-admin-{time.monotonic_ns()}.json"
    # An empty text after -Paths would not reach a -File script as an argument at all.
    names = ["-Paths", ",".join(str(path) for path in paths)] if paths else []
    result = run_powershell(powershell, script, *names, "-OutputPath", str(out))
    assert result.returncode == 0, result.stdout + result.stderr
    state: dict[str, Any] = read_json(out)
    return state


def _e2e_check_admin_rights(
    powershell: str, tmp_path: Path, program_data: Path, data: Path, log: Log
) -> None:
    """Contract 2.2 on the real NTFS: the API cannot write the configuration, the secrets, the
    Zamane folder or the vault; ArciAdmin writes the configuration and the secret store through
    explicit file entries and nothing of the private key of the API; each private key has one
    reader; install\\ is protected; the worker reads policy.json (its heartbeat check); the data
    root record is protected, owned by administrators and written by nobody else; the event
    source belongs to the Application log; Requests runs as LOCAL SERVICE and ApplySystem as
    SYSTEM. Checked after the installation stored the database password and so replaced
    secrets.json: the installer gives ArciAdmin its entry back (Restore-ConfigFileAccess)."""
    keys = program_data / "admin" / "keys"
    paths = [
        program_data / "arcilogger.toml", program_data / "secrets.json",
        program_data / "secret.key", program_data / "zamane", program_data / "install",
        keys / "api-ed25519.key", keys / "agent-ed25519.key", data / "vault",
        program_data / "admin" / "policy.json", program_data / "data-root.txt",
    ]  # fmt: skip
    state = _e2e_admin_state(powershell, tmp_path, paths)
    acl = {Path(path).name: facts for path, facts in state["acl"].items()}
    assert all(facts is not None for facts in acl.values()), (acl, log())
    api, agent = service_sid("ArciApi"), service_sid("ArciAdmin")

    def writes(name: str, sid: str, *, explicit: bool = False) -> bool:
        return any(
            entry["allow"] and entry["sid"] == sid and entry["rights"] & E2E_WRITE_RIGHTS
            and not (explicit and entry["inherited"])
            for entry in acl[name]["entries"]
        )  # fmt: skip

    for name in ("arcilogger.toml", "secrets.json", "secret.key", "zamane", "vault"):
        assert not writes(name, api), (name, acl[name], log())
    for name in ("arcilogger.toml", "secrets.json"):
        assert writes(name, agent, explicit=True), (name, acl[name], log())
    assert not writes("secret.key", agent), (acl["secret.key"], log())
    owners = {WELL_KNOWN["system"], WELL_KNOWN["admins"]}
    for name, reader in (("api-ed25519.key", api), ("agent-ed25519.key", agent)):
        sids = {entry["sid"] for entry in acl[name]["entries"] if entry["allow"]}
        assert sids == owners | {reader}, (name, acl[name], log())
    assert acl["install"]["protected"] is True, (acl["install"], log())
    worker = service_sid("ArciWorker")
    assert any(
        entry["allow"] and entry["sid"] == worker and entry["rights"] & 0x1
        for entry in acl["policy.json"]["entries"]
    ), (acl["policy.json"], log())
    record = acl["data-root.txt"]
    assert record["protected"] is True, (record, log())
    assert record["owner"] in {WELL_KNOWN["system"], WELL_KNOWN["admins"]}, (record, log())
    for sid in (agent, api, worker, WELL_KNOWN["local_service"]):
        assert not writes("data-root.txt", sid), (sid, record, log())
    assert state["event_log"] == "Application", (state, log())
    assert state["principals"] == {
        "Requests": WELL_KNOWN["local_service"],
        "ApplySystem": WELL_KNOWN["system"],
        "Seal": WELL_KNOWN["local_service"],
    }, (state, log())


#: The organisation's name and the log source the real installation test sets in the browser
#: (the fictional example network's firewall: nothing sends from it on the runner).
E2E_SITE_NAME = "Örnek A.Ş. (Windows CI)"
E2E_SOURCE = {
    "name": "firewall-01",
    "type": "fortigate",
    "address": "172.20.10.1",
    "heartbeat_minutes": 15,
    "expected": False,
    "transport": "any",
    "enabled": True,
}
#: The senders the runner's installation allows (-SourceNetwork, admin\policy.json): its one
#: source sends from 127.0.0.1, which RFC 1918 alone would leave out of the syslog rules.
E2E_SOURCE_NETWORKS = "127.0.0.1/32,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"


def _e2e_json(path: str, cafile: Path, cookie: str, log: Log) -> dict[str, Any]:
    status, body = _https_get(path, cafile, cookie)
    assert status == 200, (path, status, body, log())
    found: dict[str, Any] = json.loads(body)
    return found


def _e2e_config(cafile: Path, cookie: str, log: Log) -> dict[str, Any]:
    """``GET /admin/config`` through Caddy, read without a file the API could not read.

    The API answers 200 even when NT SERVICE\\ArciApi may not read the roots folder, the Zamane
    client, the SMTP CA file, the secret names or their meta, the agent's heartbeat or
    ApplySystem's ``status.json``: each is a warning problem (``admin_file_unreadable``, the path
    as its key) and what depends on it is left out, a source's firewall column among them. The
    check looks at the problems, or it would not notice a missing NTFS right."""
    from arcilogger_api.admin_channel import TEXTS

    document = _e2e_json("/api/v1/admin/config", cafile, cookie, log)
    message_en = TEXTS["admin_file_unreadable"][1]
    unreadable = [item for item in document["problems"] if item["message_en"] == message_en]
    assert not unreadable, ("admin config: NT SERVICE\\ArciApi cannot read", unreadable, log())
    return document


def _e2e_source_open(name: str, cafile: Path, cookie: str, log: Log, timeout: int = 120) -> None:
    """The settings page shows the source's syslog rule ``open`` within ``timeout`` seconds:
    ApplySystem's ``admin\\system\\status.json`` lists its sender and NT SERVICE\\ArciApi reads
    it (``pending`` until then, for ever when the API cannot read the report)."""
    deadline = time.monotonic() + timeout
    while True:
        sources = _e2e_config(cafile, cookie, log)["sections"]["sources"]
        source = next((source for source in sources if source["name"] == name), None)
        if source is not None and source["firewall"] == "open":
            return
        assert time.monotonic() < deadline, ("source firewall", name, source, log())
        time.sleep(5)


def _e2e_wait_for_agent(cafile: Path, cookie: str, log: Log) -> None:
    """ArciAdmin's heartbeat is fresh (``GET /admin/status``): until then the API answers
    ``admin_agent_unavailable`` (contract 2.16)."""
    deadline = time.monotonic() + 120
    while True:
        agent = _e2e_json("/api/v1/admin/status", cafile, cookie, log)["agent"]
        if agent["state"] == "ok":
            return
        assert time.monotonic() < deadline, (agent, log())
        time.sleep(5)


def _e2e_browser_administration(
    powershell: str, tmp_path: Path, data: Path, program_data: Path, cookie: str, log: Log
) -> None:
    """Contract 3, Windows CI: the browser administration through Caddy and the API, applied
    by ArciAdmin, ApplySystem and the Requests task under their real accounts and rights."""
    cafile = program_data / "caddy-root.crt"
    config = program_data / "arcilogger.toml"
    _e2e_wait_for_agent(cafile, cookie, log)

    def submit(method: str, path: str, body: Any = None) -> str:
        status, text = _https_send(method, path, cafile, cookie, body)
        assert status == 202, (method, path, status, text, log())
        return text

    def etag(section: str) -> str:
        found: str = _e2e_config(cafile, cookie, log)["etags"][section]
        return found

    # 1. The site name: ArciAdmin replaces arcilogger.toml (ReplaceFileW), the API and the worker
    #    load it without a restart, and the file keeps ArciAdmin's explicit entry.
    before = sha256_bytes(config.read_bytes())
    accepted = submit(
        "PUT", "/api/v1/admin/config/general",
        {"etag": etag("general"), "site_name": E2E_SITE_NAME},
    )  # fmt: skip
    done = _e2e_follow(accepted, cafile, cookie, timeout=300, log=log)
    assert done["state"] == "active", (done, log())
    assert tomllib.loads(config.read_text(encoding="utf-8"))["site_name"] == E2E_SITE_NAME
    assert sha256_bytes(config.read_bytes()) != before
    assert _e2e_json("/api/v1/auth/me", cafile, cookie, log)["site_name"] == E2E_SITE_NAME
    _e2e_check_admin_rights(powershell, tmp_path, program_data, data, log)
    # NT SERVICE\ArciAdmin writes the Application log: its start and the applied change.
    events = set(_e2e_admin_state(powershell, tmp_path, [])["events"])
    assert {int(Event.AGENT_STARTED), int(Event.CHANGE_APPLIED)} <= events, (events, log())

    # 2. A log source: the collector takes it without a restart (its status reports the new
    #    file), and ApplySystem then adds the sender to both syslog rules, in place, within two
    #    minutes of the request.
    address = str(E2E_SOURCE["address"])
    syslog = _e2e_admin_state(powershell, tmp_path, [])["syslog"]
    assert all(address not in senders for senders in syslog.values()), (syslog, log())
    started = time.monotonic()
    accepted = submit(
        "POST", "/api/v1/admin/config/sources", {"etag": etag("sources"), "source": E2E_SOURCE}
    )
    while not all(address in senders for senders in syslog.values()):
        assert time.monotonic() - started < 120, (syslog, log())
        time.sleep(5)
        syslog = _e2e_admin_state(powershell, tmp_path, [])["syslog"]
    assert all("127.0.0.1" in senders for senders in syslog.values()), (syslog, log())
    collector = json.loads((data / "state" / "collector-status.json").read_bytes())
    assert collector["config"]["sha256"] == sha256_bytes(config.read_bytes()), collector
    done = _e2e_follow(accepted, cafile, cookie, timeout=300, log=log)
    assert done["state"] == "active", (done, log())
    steps = {step["step"]: step["state"] for step in done["steps"]}
    assert (steps["reload.collector"], steps["system.firewall"]) == ("done", "done"), steps
    # The settings page says so too: the API reads the firewall from ApplySystem's report.
    _e2e_source_open(str(E2E_SOURCE["name"]), cafile, cookie, log)

    # 3. "Kontör sorgula": the Requests task (LOCAL SERVICE, Event 4111) asks the mock provider.
    accepted = submit("POST", "/api/v1/credits/query")
    done = _e2e_follow(accepted, cafile, cookie, timeout=900, log=log)
    assert done["state"] == "succeeded", (done, log())
    assert done["result"]["credits"] >= 0, done
    state = _e2e_admin_state(powershell, tmp_path, [])
    assert state["results"]["Requests"] == 0, (state["results"], log())
    expected = {int(Event.SEAL_REQUESTED), int(Event.TASK_REQUESTED), int(Event.SYSTEM_SYNC_RESULT)}
    assert expected <= set(state["events"]), (state["events"], log())

    # 4. A Zamane client sent from the browser (Ayarlar → Zaman damgası): NT SERVICE\ArciApi
    #    writes it into admin\inbox\uploads and reads it back for the preview. With the
    #    inbox's earlier rights that read was "access denied" and the answer a 500.
    jar = io.BytesIO()
    with zipfile.ZipFile(jar, "w") as archive:
        archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        archive.writestr("ornek/Istemci.class", b"e2e")
    status, text = _https_upload("zamane_client", "tss-client.jar", jar.getvalue(), cafile, cookie)
    assert status == 201, (status, text, log())
    preview = json.loads(text)
    assert preview["sha256"] == sha256_bytes(jar.getvalue()), (preview, log())
    assert (preview["zamane"]["kind"], preview["zamane"]["known"]) == ("jar", False), preview
    _e2e_config(cafile, cookie, log)  # nothing became unreadable for NT SERVICE\ArciApi meanwhile


def _e2e_state(powershell: str, tmp_path: Path) -> dict[str, Any]:
    script = write_script(tmp_path / "e2e-state.ps1", _E2E_STATE_SCRIPT)
    out = tmp_path / f"e2e-state-{time.monotonic_ns()}.json"
    result = run_powershell(powershell, script, "-OutputPath", str(out))
    assert result.returncode == 0, result.stdout + result.stderr
    state: dict[str, Any] = read_json(out)
    return state


def _bundle_variant(source: Path, target: Path, readme: str, *, broken: bool = False) -> Path:
    """Another bundle (another fingerprint); ``broken``: a Caddyfile that caddy adapt refuses."""
    shutil.copytree(source, target)
    with (target / "README.txt").open("a", encoding="utf-8") as handle:
        handle.write(readme + "\n")
    if broken:
        with (target / "caddy" / "Caddyfile").open("a", encoding="utf-8") as handle:
            handle.write("\nthis is { not a valid site block\n")
    (target / "SHA256SUMS").unlink()
    write_sums(target)
    return target


def _wait_for_marker(spool: Path, marker: bytes, seconds: int = 60) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if any(marker in file.read_bytes() for file in spool.glob("*.log")):
            return True
        time.sleep(1)
    return False


@contextlib.contextmanager
def _udp_ticker(label: str, every: float = 0.05) -> Iterator[dict[int, datetime]]:
    """A sender of the source ``local`` that sends ``<134>arcilogger-gap-<label>-<n>.`` every
    ``every`` seconds while the block runs: the send time of each ``n`` (a datagram the stopped
    collector could not take is lost; a send error of Windows' ICMP answer counts as sent)."""
    sent: dict[int, datetime] = {}
    done = threading.Event()

    def send() -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            n = 0
            while not done.is_set():
                sent[n] = datetime.now(UTC)
                with contextlib.suppress(OSError):
                    sock.sendto(f"<134>arcilogger-gap-{label}-{n}.".encode(), ("127.0.0.1", 514))
                n += 1
                done.wait(every)

    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    try:
        yield sent
    finally:
        done.set()
        thread.join(30)


def _e2e_check_gap(
    data: Path,
    label: str,
    sent: dict[int, datetime],
    operation: str,
    last: Callable[[], str],
) -> None:
    """The real gap of an installer run (sales-readiness audit C5): the run's record in
    ``state/collector-maintenance.jsonl`` names the operation and closes every stop, and each
    datagram the ticker lost was sent inside a recorded stop (0.5 s for the collector's read
    loop at the edges). Prints the measured gap."""
    run = last_maintenance(Layout(data))
    assert run is not None, last()
    assert run.operation == operation, (run, last())
    assert run.stops, (run, last())
    assert all(stop.started is not None for stop in run.stops), (run, last())
    spool = data / "spool" / "local"
    final = f"arcilogger-gap-{label}-{max(sent)}.".encode()
    assert _wait_for_marker(spool, final), last()
    raw = b"".join(file.read_bytes() for file in spool.glob("*.log"))
    lost = [n for n in sorted(sent) if f"arcilogger-gap-{label}-{n}.".encode() not in raw]
    edge = timedelta(seconds=0.5)
    windows = [(stop.stopped - edge, (stop.started or stop.stopped) + edge) for stop in run.stops]
    outside = [n for n in lost if not any(a <= sent[n] <= b for a, b in windows)]
    lengths = [(stop.started or stop.stopped) - stop.stopped for stop in run.stops]
    recorded = sum(lengths, timedelta())
    print(
        f"C5 {label}: {len(run.stops)} stop(s), {recorded.total_seconds():.3f} s recorded; "
        f"{len(lost)} of {len(sent)} datagrams lost; outside a recorded stop: {outside}",
        flush=True,
    )
    assert lost, ("the collector was stopped: some datagrams must be lost", run, last())
    assert outside == [], (outside, run, last())


def test_a_failed_end_to_end_check_prints_the_server_side(tmp_path: Path) -> None:
    """The real installation's 500 of ``GET /admin/config`` came with no server-side cause in
    the CI log: a failed check now prints the last 200 lines of each service log (the API's
    traceback is in ``ArciApi.err.log``), the newest files of ``admin\\status`` and the
    journals, and says which of them are missing."""
    data, program_data = tmp_path / "data", tmp_path / "ProgramData"
    logs = data / "logs"
    logs.mkdir(parents=True)
    lines = [f"satır {number}" for number in range(250)]
    traceback = "PermissionError: [WinError 5] Access is denied: 'install\\\\firewall-state.json'"
    (logs / "ArciApi.err.log").write_text("\n".join([*lines, traceback]) + "\n", "utf-8")
    (logs / "ArciWorker.wrapper.log").write_bytes(b"\xff not UTF-8\n")
    status = program_data / "admin" / "status"
    status.mkdir(parents=True)
    (status / "agent.json").write_text('{"state": "idle"}', encoding="utf-8")
    request = status / f"{'a' * 32}.json"
    request.write_text('{"state": "failed", "error": {"code": "acl_drift"}}', encoding="utf-8")
    journal = program_data / "admin" / "journal"
    journal.mkdir()
    (journal / "2026-10-26.jsonl").write_text('{"state": "applied"}\n', encoding="utf-8")

    text = _e2e_server_side(data, program_data)
    assert traceback in text
    assert "satır 51\n" in text  # the last 200 lines of 251
    assert "satır 50\n" not in text
    assert f"----- {logs / 'ArciAdmin.err.log'} (last 200 lines) -----\n(none)" in text
    assert "� not UTF-8" in text
    for found in ('{"state": "idle"}', '"acl_drift"', '{"state": "applied"}'):
        assert found in text, found
    assert f"----- {program_data / 'admin' / 'system' / 'status.json'}" in text


def test_the_end_to_end_settings_checks_read_what_the_api_could_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The settings page answers 200 even when NT SERVICE\\ArciApi may not read a file it
    needs (a warning problem ``admin_file_unreadable``): the Windows job's checks fail on such
    a problem, and the new source's firewall column must turn ``open``, never stay
    ``pending``, as when the API cannot read ApplySystem's ``status.json``."""
    from arcilogger_api.admin_channel import TEXTS

    message_tr, message_en = TEXTS["admin_file_unreadable"]
    status = r"C:\ProgramData\ARCILOGGER\admin\system\status.json"
    denied = {"level": "warning", "key": status, "message_tr": message_tr, "message_en": message_en}
    other = {"level": "warning", "key": "tsa.provider", "message_tr": "Mock", "message_en": "Mock"}
    answers: list[dict[str, Any]] = []

    def config(firewall: str, *problems: dict[str, str]) -> dict[str, Any]:
        source = {"name": E2E_SOURCE["name"], "firewall": firewall}
        return {"etags": {}, "problems": list(problems), "sections": {"sources": [source]}}

    def get(path: str, cafile: Path, cookie: str) -> tuple[int, str]:
        assert path == "/api/v1/admin/config", path
        return 200, json.dumps(answers.pop(0))

    def log() -> str:
        return "server side"

    monkeypatch.setattr(sys.modules[__name__], "_https_get", get)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    name, cafile = str(E2E_SOURCE["name"]), Path("caddy-root.crt")
    answers[:] = [config("pending", other), config("open", other)]
    _e2e_source_open(name, cafile, "", log)
    assert answers == []
    answers[:] = [config("open", other, denied)]
    with pytest.raises(AssertionError, match="server side") as failed:
        _e2e_config(cafile, "", log)
    assert status.replace("\\", "\\\\") in str(failed.value)
    answers[:] = [config("pending", other)]
    with pytest.raises(AssertionError, match="source firewall"):
        _e2e_source_open(name, cafile, "", log, timeout=0)


#: 0.4.0 P1: the end-to-end job of the bundled PostgreSQL (installer.yml) runs on a runner whose own
#: PostgreSQL service it deleted first.
E2E_BUNDLED_PG = os.environ.get("ARCILOGGER_E2E_BUNDLED_PG") == "1"

# Starts the installer without any PostgreSQL credential (setup installs its own) and with the
# switches of -Switches (comma-separated) and -ConfirmRemoveData.
_E2E_BUNDLED_PG_SCRIPT = r"""
param([string]$Installer, [string]$PlanPath, [string]$Switches, [string]$Confirm)
$ErrorActionPreference = 'Stop'
$parameters = @{
    SkipTimeSetup = $true; MinFreeGB = 1; HealthWaitSeconds = 60; PlanPath = $PlanPath
    ServerAddress = '127.0.0.1'; AdminAddress = @('192.0.2.10')
    SourceNetwork = @('127.0.0.1/32', '10.0.0.0/8')
}
foreach ($switch in @($Switches -split ',' | Where-Object { $_ })) { $parameters[$switch] = $true }
if ($Confirm) { $parameters['ConfirmRemoveData'] = $Confirm }
& $Installer @parameters
exit $LASTEXITCODE
"""

_E2E_PG_SERVICE_SCRIPT = r"""
param([string]$OutputPath)
$service = Get-CimInstance -ClassName Win32_Service -Filter "Name LIKE 'postgresql%'"
$report = @($service | ForEach-Object {
    [ordered]@{ name = $_.Name; state = $_.State; account = $_.StartName; path = $_.PathName } })
$rules = @()
$data = $env:ARCILOGGER_E2E_PGDATA
if ($data -and (Test-Path -LiteralPath $data)) {
    $type = [System.Security.Principal.SecurityIdentifier]
    $rules = @((Get-Acl -LiteralPath $data).GetAccessRules($true, $true, $type) | ForEach-Object {
        [ordered]@{ sid = $_.IdentityReference.Value; rights = [string]$_.FileSystemRights
                    inherited = $_.IsInherited } })
}
$document = [ordered]@{ services = $report; acl = $rules }
[System.IO.File]::WriteAllText($OutputPath, (ConvertTo-Json $document -Depth 4))
"""


@pytest.mark.skipif(
    not (E2E_BUNDLE and E2E_BUNDLED_PG), reason="needs the bundled-PostgreSQL end-to-end job"
)
def test_real_install_with_the_bundled_postgres(tmp_path: Path) -> None:
    r"""0.4.0 P1 on a real Windows server without PostgreSQL (contract 2.1, S2): the setup
    installs PostgreSQL 16 as NETWORK SERVICE with its cluster in <data root>\pgdata, asks for no
    password and shows it nowhere; a later run reads it from the secret store; -RemoveData
    removes the service, the binaries and the cluster."""
    powershell = _windows_admin_powershell()
    assert E2E_BUNDLE is not None
    bundle = Path(E2E_BUNDLE)
    program = Path(os.environ["PROGRAMFILES"]) / "ARCILOGGER"
    postgres = Path(os.environ["PROGRAMFILES"]) / "ARCILOGGER-PostgreSQL" / "16"
    program_data = Path(os.environ["PROGRAMDATA"]) / "ARCILOGGER"
    data = Path(os.environ.get("RUNNER_TEMP", "D:/")) / "ARCILOGGER"
    cluster = data / "pgdata"
    program_data.mkdir(parents=True, exist_ok=True)
    (program_data / "arcilogger.toml").write_text(
        f'site_name = "CI"\ndata_dir = "{data.as_posix()}"\n\n'
        '[[sources]]\nname = "local"\ntype = "generic"\naddress = "127.0.0.1"\n\n'
        '[collector]\nbind = "127.0.0.1"\nudp_port = 514\ntcp_port = 514\n\n'
        '[tsa]\nprovider = "mock"\n',
        encoding="utf-8",
    )
    wrapper = write_script(tmp_path / "e2e-bundled-pg.ps1", _E2E_BUNDLED_PG_SCRIPT)
    probe = write_script(tmp_path / "e2e-pg-service.ps1", _E2E_PG_SERVICE_SCRIPT)
    outputs: list[str] = []

    def run(label: str, switches: str = "", confirm: str = "") -> dict[str, Any]:
        plan = tmp_path / f"plan-{len(outputs)}.json"
        arguments = ["-Installer", str(bundle / "installer" / "Install-Arcilogger.ps1")]
        arguments += ["-PlanPath", str(plan), "-Switches", switches, "-Confirm", confirm]
        result = run_powershell(powershell, wrapper, *arguments, timeout=1800)
        text = f"===== {label}: exit code {result.returncode} =====\n"
        text += f"{result.stdout}\n{result.stderr}"
        outputs.append(text + (plan.read_text(encoding="utf-8-sig") if plan.is_file() else ""))
        print(text, flush=True)
        assert result.returncode in (0, 1), text + _e2e_server_side(data, program_data)
        found: dict[str, Any] = read_json(plan)
        return found

    def server() -> dict[str, Any]:
        output = tmp_path / "pg-service.json"
        os.environ["ARCILOGGER_E2E_PGDATA"] = str(cluster)
        result = run_powershell(powershell, probe, "-OutputPath", str(output))
        assert result.returncode == 0, result.stdout + result.stderr
        found: dict[str, Any] = read_json(output)
        return found

    assert server()["services"] == [], "the job deletes the runner's own PostgreSQL service first"
    plan = run("install")
    items = {item["id"]: item for item in plan["items"]}
    assert items["preflight.postgresql"]["status"] == "ok", items["preflight.postgresql"]
    assert items["postgres.install"]["status"] == "done", items.get("postgres.install")
    facts = server()
    assert [s["name"] for s in facts["services"]] == ["postgresql-x64-16"], facts
    service = facts["services"][0]
    assert service["state"] == "Running", service
    assert "networkservice" in service["account"].lower().replace(" ", ""), service
    assert str(postgres / "bin" / "pg_ctl.exe").lower() in service["path"].lower(), service
    rights = {rule["sid"]: rule for rule in facts["acl"] if not rule["inherited"]}
    assert "Modify" in rights["S-1-5-20"]["rights"], facts["acl"]
    assert all(not rule["inherited"] for rule in facts["acl"]), "inheritance is off"
    state = json.loads((program_data / "install" / "state.json").read_text(encoding="utf-8-sig"))
    assert state["postgres"]["bundled"] is True, state
    assert Path(state["postgres"]["data"]) == cluster, state
    checked = json.loads((program_data / "install" / "selftest.json").read_text("utf-8-sig"))
    statuses = {row["id"]: row["status"] for row in checked["rows"]}
    assert statuses["database"] == "ok", checked

    # The password: generated, stored, readable only into a pipe, and nowhere in any output.
    python = program / "venv" / "Scripts" / "python.exe"
    config = program_data / "arcilogger.toml"
    secret = subprocess.run(
        [str(python), "-P", "-m", "arcilogger_core", "--config", str(config), "secret", "get",
         "postgres.superuser"],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    password = secret.stdout
    assert re.fullmatch(r"[A-Za-z0-9]{32}", password), "32 letters and digits"
    psql = subprocess.run(
        [str(postgres / "bin" / "psql.exe"), "-h", "127.0.0.1", "-U", "postgres", "-d", "postgres",
         "-w", "-t", "-A", "-c",
         "SELECT current_setting('listen_addresses') || ' ' || current_setting('port') || ' '"
         " || (SELECT count(*) FROM pg_database WHERE datname = 'arcilogger')"],
        capture_output=True, text=True, env={**os.environ, "PGPASSWORD": password}, check=False,
    )  # fmt: skip
    assert psql.returncode == 0, psql.stderr
    assert psql.stdout.strip() == "localhost 5432 1", psql.stdout

    # A later run reads the password from the store: -ResetDatabasePassword needs the superuser.
    plan = run("repair, new role password", "ResetDatabasePassword")
    items = {item["id"]: item for item in plan["items"]}
    assert items["database.provision"]["status"] == "done", items.get("database.provision")
    assert "postgres.install" not in items, "the service exists now"
    for text in outputs:
        assert password not in text

    # -RemoveData: the service, the binaries and the cluster go.
    plan = run("remove with the data", "Uninstall,RemoveData", "CI")
    items = {item["id"]: item for item in plan["items"]}
    assert items["postgres.remove"]["status"] == "done", items.get("postgres.remove")
    assert "database.remove" not in items, "no SQL for the PostgreSQL setup installed"
    assert server()["services"] == []
    assert not postgres.exists()
    assert not cluster.exists()
    for text in outputs:
        assert password not in text


@pytest.mark.skipif(not E2E_BUNDLE, reason="needs the real bundle the end-to-end job builds")
def test_real_install_upgrade_rollback_and_uninstall(tmp_path: Path) -> None:
    from arcilogger_db.migrate import head_revisions

    powershell = _windows_admin_powershell()
    assert E2E_BUNDLE is not None
    first = Path(E2E_BUNDLE)
    program = Path(os.environ["PROGRAMFILES"]) / "ARCILOGGER"
    program_data = Path(os.environ["PROGRAMDATA"]) / "ARCILOGGER"
    data = Path(os.environ.get("RUNNER_TEMP", "D:/")) / "ARCILOGGER"
    program_data.mkdir(parents=True, exist_ok=True)
    # The runner has none of the example network's devices: one local sender, the mock
    # time-stamp provider, an organisation name (required) and no local time source (a warning).
    (program_data / "arcilogger.toml").write_text(
        f'site_name = "CI"\ndata_dir = "{data.as_posix()}"\n\n'
        '[[sources]]\nname = "local"\ntype = "generic"\naddress = "127.0.0.1"\n\n'
        '[collector]\nbind = "127.0.0.1"\nudp_port = 514\ntcp_port = 514\n\n'
        '[tsa]\nprovider = "mock"\n',
        encoding="utf-8",
    )
    wrapper = write_script(tmp_path / "e2e-install.ps1", _E2E_INSTALL_SCRIPT)
    runs: list[str] = []
    plans: list[dict[str, Any]] = []

    def record(label: str, result: subprocess.CompletedProcess[str]) -> str:
        text = (
            f"===== Install-Arcilogger.ps1 {label}: exit code {result.returncode} =====\n"
            f"{result.stdout}\n----- stderr -----\n{result.stderr}\n"
        )
        runs.append(text)
        # pytest prints the captured output of a failed test: every installer run is in the log,
        # whatever the exit code (an exit code of 0 or 1 alone proves nothing).
        print(text, flush=True)
        return text

    def run(
        bundle: Path, mode: str = "", server: str = "", admin: str = "", networks: str = ""
    ) -> subprocess.CompletedProcess[str]:
        script = bundle / "installer" / "Install-Arcilogger.ps1"
        plan = tmp_path / f"e2e-plan-{len(plans)}.json"
        arguments = ["-Installer", str(script), "-PlanPath", str(plan)]
        if mode:
            arguments += ["-Mode", mode]
        if server:
            arguments += ["-ServerAddress", server]
        if admin:
            arguments += ["-AdminAddress", admin]
        if networks:
            arguments += ["-SourceNetwork", networks]
        result = run_powershell(powershell, wrapper, *arguments, timeout=1800)
        record(f"-{mode}" if mode else "(install)", result)
        plans.append(read_json(plan) if plan.is_file() else {"warnings": [], "missing": True})
        return result

    def check(check_id: str) -> dict[str, Any]:
        """A preflight check of the last run's plan."""
        items = {item["id"]: item for item in plans[-1].get("items", [])}
        assert f"preflight.{check_id}" in items, (check_id, last())
        found: dict[str, Any] = items[f"preflight.{check_id}"]
        return found

    def health_warnings() -> list[str]:
        """Warnings of the last run about services, the API or Caddy (not, e.g., PG's version)."""
        warnings = [str(w) for w in plans[-1].get("warnings", [])]
        services = ("ArciCollector", "ArciIngest", "ArciApi", "ArciWorker", "ArciWeb", "ArciAdmin")
        prefixes = ("API health", "HTTPS health", "Caddy root", *(f"{s}:" for s in services))
        return [w for w in warnings if w.startswith(prefixes) or "[failed to start]" in w]

    def last() -> str:
        """The failure text: the last installer run and what the server side says now (the
        service logs, admin\\status, the journals: ``_e2e_server_side``)."""
        installer = runs[-1] if runs else "(the installer has not run)"
        return installer + _e2e_server_side(data, program_data)

    def fingerprint() -> str:
        version = program / "VERSION.json"
        assert version.is_file(), f"{version} missing after the installer run\n{last()}"
        document = json.loads(version.read_text(encoding="utf-8-sig"))
        assert document["product"] == "ARCILOGGER"
        return str(document["fingerprint"])

    def siblings(prefix: str) -> list[Path]:
        return [p for p in program.parent.iterdir() if p.name.startswith(f"ARCILOGGER.{prefix}")]

    removal: subprocess.CompletedProcess[str] | None = None
    try:
        # 1. Fresh installation from the bundle the build produced. The runner's adapters are not
        #    known in advance, so the address is given (later runs use the remembered one); the
        #    admin PC has no default either (a documentation address: nobody connects from it);
        #    the source networks of the browser administration include the local sender.
        result = run(first, server="127.0.0.1", admin="192.0.2.10", networks=E2E_SOURCE_NETWORKS)
        assert result.returncode in (0, 1), last()
        assert check("site-name")["status"] == "ok", last()
        assert check("ntp-server")["status"] == "warn", last()
        first_fingerprint = sha256_bytes((first / "SHA256SUMS").read_bytes())
        assert fingerprint() == first_fingerprint, last()
        # The configuration's bind (127.0.0.1) can be listened on: a warning, never a stop.
        assert check("collector-bind")["status"] == "warn", last()
        install_state = json.loads(
            (program_data / "install" / "state.json").read_text(encoding="utf-8-sig")
        )
        assert install_state["server_address"] == "127.0.0.1", install_state
        assert install_state["server_name"] == "arcilogger.internal", install_state
        assert not (program / "INSTALL-IN-PROGRESS.json").exists(), last()
        assert (program / "licenses" / "winsw-LICENSE.txt").is_file(), last()
        state = _e2e_state(powershell, tmp_path)
        services = {service["name"]: service for service in state["services"]}
        # ArciAdmin needs no database: it runs in both modes (contract 2.16).
        for name in ("ArciCollector", "ArciWeb", "ArciAdmin"):
            assert name in services, (name, state, last())
            assert services[name]["state"] == "Running", (name, last())
            assert services[name]["account"] == f"NT SERVICE\\{name}", services[name]
        assert {task["name"] for task in state["tasks"]} >= {
            "Seal", "VerifyDaily", "Replica", "Requests", "ApplySystem",
        }  # fmt: skip
        _e2e_check_admin_rights(powershell, tmp_path, program_data, data, last)
        policy = parse_document(AdminPolicy, (program_data / "admin" / "policy.json").read_bytes())
        assert policy.enabled is True, last()
        assert ",".join(policy.source_networks) == E2E_SOURCE_NETWORKS, last()
        # 0.4.0 D5: a policy written now caps the browser's stamp tests at 20 (was 3).
        assert policy.tsa_test_per_day == 20, last()
        recorded = (program_data / "data-root.txt").read_text(encoding="utf-8").strip()
        assert Path(recorded) == data, (recorded, last())
        assert {"ARCILOGGER Syslog UDP", "ARCILOGGER HTTPS"} <= set(state["rules"]), last()
        # The remote desktop is never closed (owner decision 2026-11-07): ARCILOGGER's rule allows
        # every address, and no rule of Windows for its port is among those the step disabled.
        assert state["rdp_remote"] == ["Any"], (state["rdp_remote"], last())
        firewall_state = json.loads(
            (program_data / "install" / "firewall-state.json").read_text(encoding="utf-8-sig")
        )
        disabled = {
            entry["name"] if isinstance(entry, dict) else entry
            for entry in firewall_state["disabled_rules"]
        }
        assert not disabled & set(state["rdp_rules"]), (disabled, state["rdp_rules"], last())
        # TÜRKTRUST's H7 root ships with the product (0.3.1): the file TÜRKTRUST publishes, in the
        # roots folder, its fingerprint one the core counts as a legal root.
        shipped = program_data / "kamusm-roots" / TURKTRUST_H7_FILE
        assert shipped.is_file(), last()
        assert sha256_bytes(shipped.read_bytes()) in TURKTRUST_ROOT_FINGERPRINTS, last()
        # 0.4.0 P3: the setup ran the self-test and kept its rows for Setup's finish page.
        checked = read_json(program_data / "install" / "selftest.json")
        assert [row["id"] for row in checked["rows"]] == list(SELFTEST_ROWS), (checked, last())
        statuses = {row["id"]: row["status"] for row in checked["rows"]}
        assert statuses["config"] == "ok", (statuses, last())
        assert statuses["roots"] in ("ok", "skip"), (checked, last())
        if E2E_DB:
            assert statuses["database"] == "ok", (checked, last())
        # A syslog message reaches the raw spool through the service and its NTFS rights.
        marker = f"arcilogger-e2e-{uuid.uuid4().hex}"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.sendto(f"<134>{marker}".encode(), ("127.0.0.1", 514))
        assert _wait_for_marker(data / "spool" / "local", marker.encode()), last()
        # The web interface over HTTPS, trusted through Caddy's own root certificate only.
        context = ssl.create_default_context(cafile=str(program_data / "caddy-root.crt"))
        with urllib.request.urlopen("https://localhost/", context=context, timeout=30) as page:
            assert page.status == 200
            assert "default-src 'self'" in page.headers["Content-Security-Policy"]
            assert b"<html" in page.read().lower()
        if E2E_DB:
            # With the database every service must be healthy (a version warning is fine).
            assert health_warnings() == [], last()
            cookie = _e2e_database_checks(powershell, tmp_path, data, program_data, marker, last)
            _e2e_browser_administration(powershell, tmp_path, data, program_data, cookie, last)

        # 2. Upgrade to another bundle: the previous version is kept. The collector stops while
        #    the program files and the rights are replaced: a sender of 20 datagrams a second
        #    measures the gap, which the record of the collector's stops must hold (C5).
        second = _bundle_variant(first, tmp_path / "second", "second")
        with _udp_ticker("upgrade") as ticks:
            result = run(second, "Upgrade")
        assert result.returncode in (0, 1), last()
        _e2e_check_gap(data, "upgrade", ticks, "upgrade", last)
        assert "[remembered]" in check("server-address")["text"], last()
        assert fingerprint() == sha256_bytes((second / "SHA256SUMS").read_bytes()), last()
        previous = json.loads(
            (Path(f"{program}.previous") / "VERSION.json").read_text(encoding="utf-8-sig")
        )
        assert previous["fingerprint"] == first_fingerprint, last()
        if E2E_DB:
            # Backed up first; the database services run again on the migrated schema.
            assert list((data / "backups" / "db").glob("*.dump")), last()
            assert health_warnings() == [], last()

        # 3. Rollback to it, as to a version from before the browser administration (contract
        #    2.16): the kept program loses the agent's service definition, its two tasks and
        #    ApplySystem's script. The rollback stops and removes ArciAdmin, the tasks follow the
        #    restored program, and sealing goes on.
        kept = Path(f"{program}.previous")
        for part in (
            "services/ArciAdmin.exe", "services/ArciAdmin.xml", "tasks/Requests.xml",
            "tasks/ApplySystem.xml", "scripts/Sync-ArciSystem.ps1",
        ):  # fmt: skip
            (kept / part).unlink()
        # Issue #81: the lease step is skipped for a previous program whose arcilogger_db has
        # lease_rollback.py where pip installed the wheel, as this one has. As a version from
        # before FortiGate DHCP, the kept program loses that file; a compiled copy beside it (a
        # sourceless module, compiled with the kept venv's python.exe: the same Python version
        # in both bundles) keeps its own imports of the module working.
        module = kept / "venv" / "Lib" / "site-packages" / "arcilogger_db" / "lease_rollback.py"
        assert module.is_file(), last()
        code = "import py_compile, sys; py_compile.compile(*sys.argv[1:], doraise=True)"
        python = kept / "venv" / "Scripts" / "python.exe"
        arguments = [str(python), "-I", "-c", code, str(module), str(module.with_suffix(".pyc"))]
        compiled = subprocess.run(
            arguments, capture_output=True, text=True, timeout=120, check=False
        )
        assert compiled.returncode == 0, compiled.stdout + compiled.stderr
        module.unlink()
        with _udp_ticker("rollback") as ticks:
            result = run(second, "Rollback")
        assert result.returncode in (0, 1), last()
        _e2e_check_gap(data, "rollback", ticks, "rollback", last)
        assert fingerprint() == first_fingerprint, last()
        assert siblings("rolled-back-"), last()
        warnings = [str(warning) for warning in plans[-1].get("warnings", [])]
        assert any(warning.startswith("ArciAdmin:") for warning in warnings), last()
        items = {item["id"]: item for item in plans[-1].get("items", [])}
        assert items["leases.prepare-rollback"]["detail"]["previous_has_module"] is False, last()
        # Issue #122: both bundles ship the same revisions, read from the wheels' files in both
        # venvs: no schema downgrade, recorded as skipped.
        downgrade = items[DOWNGRADE]
        assert downgrade["status"] == "skipped", last()
        heads = (downgrade["detail"]["installed_head"], downgrade["detail"]["previous_head"])
        assert heads == (head_revisions()[0],) * 2, last()
        if E2E_DB:
            # Contract 2.2.1: before the swap, this version lowered its FortiGate leases (this
            # site has none) and printed the count.
            assert items["leases.prepare-rollback"]["status"] == "done", last()
            assert items["leases.prepare-rollback"]["detail"]["lowered"] == 0, last()
            lowered = _unwrapped("[FortiGate leases lowered to low confidence]: 0")
            assert lowered in _unwrapped(result.stdout), last()
        else:
            # -SkipDatabase (the wrapper's runs without a database): skipped, with the warning
            # that the FortiGate leases were not lowered.
            assert items["leases.prepare-rollback"]["status"] == "skipped", last()
            (warning,) = [w for w in warnings if w.startswith("FortiGate")]
            assert "(-SkipDatabase)" in warning, last()
            assert LEASES_NOT_LOWERED in warning, last()
        state = _e2e_state(powershell, tmp_path)
        services = {service["name"]: service for service in state["services"]}
        assert "ArciAdmin" not in services, (services, last())
        assert services["ArciCollector"]["state"] == "Running", last()
        tasks = {task["name"]: task["state"] for task in state["tasks"]}
        assert not {"Requests", "ApplySystem"} & set(tasks), (tasks, last())
        assert tasks["Seal"] != "Disabled", (tasks, last())
        script = write_script(tmp_path / "e2e-seal.ps1", _E2E_SEAL_SCRIPT)
        out = tmp_path / "e2e-seal-rollback.json"
        sealing = run_powershell(
            powershell, script, "-SealedFile", str(tmp_path / "none"), "-OutputPath", str(out),
            timeout=900,
        )  # fmt: skip
        assert sealing.returncode == 0, sealing.stdout + sealing.stderr
        assert read_json(out)["last_result"] == 0, (read_json(out), last())

        # 4. A broken upgrade puts the running version back by itself; its stops are recorded.
        third = _bundle_variant(first, tmp_path / "third", "third", broken=True)
        with _udp_ticker("failed-upgrade") as ticks:
            result = run(third, "Upgrade")
        assert result.returncode == 3, last()
        _e2e_check_gap(data, "failed-upgrade", ticks, "upgrade", last)
        assert fingerprint() == first_fingerprint, last()
        assert siblings("failed-"), last()
        assert not Path(f"{program}.previous").exists(), last()
        state = _e2e_state(powershell, tmp_path)
        services = {service["name"]: service for service in state["services"]}
        assert services["ArciCollector"]["state"] == "Running", last()
        assert services["ArciWeb"]["state"] == "Running", last()
        assert all(task["state"] != "Disabled" for task in state["tasks"]), last()
        marker = f"arcilogger-e2e-{uuid.uuid4().hex}"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.sendto(f"<134>{marker}".encode(), ("127.0.0.1", 514))
        assert _wait_for_marker(data / "spool" / "local", marker.encode()), last()
    finally:
        # 5. Removal, also after a failure above: programs, services, tasks, rules go.
        installed = program / "installer" / "Install-Arcilogger.ps1"
        script = (
            installed if installed.is_file() else first / "installer" / "Install-Arcilogger.ps1"
        )
        removal = run_powershell(powershell, script, "-Uninstall", timeout=1800)
        record("-Uninstall", removal)
    assert removal.returncode in (0, 1), last()
    assert not [p for p in program.parent.iterdir() if p.name.startswith("ARCILOGGER")], last()
    state = _e2e_state(powershell, tmp_path)
    assert state["services"] == []
    assert state["tasks"] == []
    assert state["rules"] == []
    # Data and configuration are never deleted; the event source goes, the admin folder stays.
    assert any((data / "spool" / "local").glob("*.log"))
    assert (program_data / "arcilogger.toml").is_file()
    assert (program_data / "secret.key").is_file()
    assert (program_data / "admin" / "policy.json").is_file()
    assert _e2e_admin_state(powershell, tmp_path, [program_data])["event_log"] is None


# --- firewall ------------------------------------------------------------------------------------


def _firewall(
    engine: str,
    tmp_path: Path,
    config_text: str,
    *extra: str,
    state: Any = None,
    admin_address: str | None = ADMIN_ADDRESS,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any] | None]:
    """A dry run of Set-ArciFirewall.ps1; -AdminAddress (no default) unless ``admin_address``
    is None or the arguments name one."""
    config = tmp_path / "arcilogger.toml"
    config.write_text(config_text, encoding="utf-8")
    plan = tmp_path / "firewall.json"
    state_file = tmp_path / "firewall-state.json"
    if state is not None:
        state_file.write_text(json.dumps(state), encoding="utf-8")
    result = run_powershell(
        engine,
        WINDOWS / "scripts" / "Set-ArciFirewall.ps1",
        "-ConfigPath",
        str(config),
        "-Python",
        sys.executable,
        "-StateFile",
        str(state_file),
        "-DryRun",
        "-PlanPath",
        str(plan),
        *extra,
        *_setup_arguments(extra, None, admin_address),
    )
    return result, (read_json(plan) if plan.is_file() else None)


STRICT_CONFIG = (
    'data_dir = "x"\n'
    '[[sources]]\nname = "fortigate"\ntype = "fortigate"\naddress = "172.31.255.1"\n'
    '[clock]\nntp_server = "172.20.10.1"\nfallback_server = "10.0.0.9"\n'
    '[replica]\nenabled = true\ntarget = "//10.0.0.4/arcilogger-worm"\n'
)
# IP addresses only, so the plan never depends on DNS.
STRICT_ARGS = (
    "-DnsServer",
    "172.20.20.53",
    "-KamuSmHost",
    "10.0.0.1",
    "-KamuSmCertificateHost",
    "10.0.0.2",
    "-SmtpServer",
    "10.0.0.3:587",
)


def test_firewall_says_it_is_reading_the_rules_before_the_slow_part() -> None:
    """Windows answers the rule queries one rule at a time: on a server with many rules the
    remote desktop and allow-rule scans take minutes, and the owner took the silent window for a
    frozen one (2026-11-09). A line is printed before the first of them."""
    script = (WINDOWS / "scripts" / "Set-ArciFirewall.ps1").read_text(encoding="utf-8-sig")
    line = "Write-ArciInfo 'Güvenlik duvarı kuralları okunuyor; kural sayısına göre birkaç dakika"
    assert line in script
    assert script.index(line) < script.index("$RdpRuleNames = @(Get-RdpRuleNames)")


def test_firewall_plan_from_sources(engine: str, tmp_path: Path) -> None:
    text = with_example_sources((WINDOWS / "arcilogger.example.toml").read_text(encoding="utf-8"))
    result, plan = _firewall(engine, tmp_path, text)
    assert result.returncode == 0, result.stdout + result.stderr
    assert plan is not None
    config = tomllib.loads(text)
    senders = [source["address"] for source in config["sources"]]
    rules = {rule["name"]: rule for rule in plan["rules"]}
    assert set(rules) == {
        "ARCILOGGER Syslog UDP",
        "ARCILOGGER Syslog TCP",
        "ARCILOGGER HTTPS",
        "ARCILOGGER RDP",
        "ARCILOGGER RDP UDP",
    }
    for name, protocol in (("ARCILOGGER Syslog UDP", "UDP"), ("ARCILOGGER Syslog TCP", "TCP")):
        assert rules[name]["protocol"] == protocol
        assert rules[name]["ports"] == ["514"]
        assert rules[name]["remote_address"] == senders
        assert rules[name]["direction"] == "Inbound"
    assert rules["ARCILOGGER HTTPS"]["ports"] == ["443"]
    assert rules["ARCILOGGER RDP"]["ports"] == rules["ARCILOGGER RDP UDP"]["ports"] == ["3389"]
    assert rules["ARCILOGGER RDP UDP"]["protocol"] == "UDP"
    assert rules["ARCILOGGER HTTPS"]["remote_address"] == ["172.20.10.37"]
    # The remote desktop is never closed (owner decision 2026-11-07): from every address, and
    # no rule for its port is switched off.
    for name in ("ARCILOGGER RDP", "ARCILOGGER RDP UDP"):
        assert rules[name]["remote_address"] == ["Any"], name
    assert plan["remote_desktop"]["port"] == 3389
    assert plan["remote_desktop"]["remote_address"] == "Any"
    assert plan["default_inbound"] == "Block"
    assert plan["default_outbound"] == "Allow"
    assert plan["strict_outbound"] is False
    assert plan["strict_outbound_source"] == "default"
    # Everything else inbound is closed: other allow rules (e.g. WinRM on 5985) are switched off,
    # except Core Networking (DHCP, neighbour discovery, ICMP errors).
    assert plan["other_inbound_rules"].startswith("disabled")
    assert plan["other_outbound_rules"] == "unchanged"
    assert plan["keep_rule_groups"] == ["@FirewallAPI.dll,-25000", "Core Networking"]
    assert all(rule["action"] == "Allow" for rule in plan["rules"])
    if plan["would_disable"] is None:
        assert plan["kept_group_rules"] is None, "no firewall cmdlets off Windows"
    else:
        # Windows: the rules this run would switch off, read from the real firewall.
        assert plan["kept_group_rules"] > 0, "the Core Networking group exists"
        kept = set(plan["keep_rule_groups"])
        remote_desktop = set(plan["remote_desktop"]["kept_rules"])
        for rule in plan["would_disable"]:
            assert rule["direction"] == "Inbound", rule
            assert rule["group"] not in kept, rule
            assert rule["group"] != "ARCILOGGER", rule
            assert rule["name"] not in remote_desktop, rule


def test_firewall_without_sources_keeps_514_closed(engine: str, tmp_path: Path) -> None:
    """A new installation has no [[sources]] (the example's are commented out): a valid state.
    No syslog rule is made, so the default Block keeps 514 closed (nothing is opened in its
    place); the web and remote desktop rules are made as always and the script says what to
    add. The ARCILOGGER rules of an earlier run are replaced by this set (``Remove-NetFirewallRule
    -Group``), so removing the last source closes 514 again."""
    text = (WINDOWS / "arcilogger.example.toml").read_text(encoding="utf-8")
    assert "sources" not in tomllib.loads(text)
    result, plan = _firewall(engine, tmp_path, text)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert plan is not None
    assert {rule["name"] for rule in plan["rules"]} == {
        "ARCILOGGER HTTPS",
        "ARCILOGGER RDP",
        "ARCILOGGER RDP UDP",
    }
    assert plan["default_inbound"] == "Block"
    remote = {rule["name"]: rule["remote_address"] for rule in plan["rules"]}
    assert remote == {
        "ARCILOGGER HTTPS": [ADMIN_ADDRESS],
        "ARCILOGGER RDP": ["Any"],
        "ARCILOGGER RDP UDP": ["Any"],
    }
    # Windows PowerShell 5.1 wraps warnings at the console width: compare the words.
    words = " ".join(output.split())
    assert "[no syslog sender configured: UDP/TCP 514 stays closed" in words
    assert "[[sources]]" in words
    assert "docs\\DEVICE-SETUP.md" in words
    script = (WINDOWS / "scripts" / "Set-ArciFirewall.ps1").read_text(encoding="utf-8-sig")
    assert (
        "Get-NetFirewallRule -Group $Group -ErrorAction SilentlyContinue | Remove-NetFirewallRule"
        in (script)
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Defender Firewall only")
def test_core_networking_group_resource_name(engine: str, tmp_path: Path) -> None:
    """The group kept open is found by its locale-independent resource name (English runner)."""
    script = write_script(
        tmp_path / "group.ps1",
        "param([string]$OutputPath)\n"
        "$rule = Get-NetFirewallRule -DisplayGroup 'Core Networking' | Select-Object -First 1\n"
        "[System.IO.File]::WriteAllText($OutputPath, [string]$rule.Group)\n",
    )
    out = tmp_path / "group.txt"
    result = run_powershell(engine, script, "-OutputPath", str(out))
    assert result.returncode == 0, result.stdout + result.stderr
    assert out.read_text(encoding="utf-8-sig") == "@FirewallAPI.dll,-25000"


def test_firewall_allows_winrm_only_from_the_admin_pc_on_request(
    engine: str, tmp_path: Path
) -> None:
    text = 'data_dir = "x"\n[[sources]]\nname = "a"\ntype = "generic"\naddress = "172.31.255.1"\n'
    result, plan = _firewall(
        engine, tmp_path, text, "-AllowWinRM", "-AdminAddress", "172.20.10.0/28"
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert plan is not None
    rules = {rule["name"]: rule for rule in plan["rules"]}
    assert rules["ARCILOGGER WinRM"]["ports"] == ["5985"]
    assert rules["ARCILOGGER WinRM"]["remote_address"] == ["172.20.10.0/28"]


def test_firewall_strict_outbound_plan(engine: str, tmp_path: Path) -> None:
    result, plan = _firewall(
        engine,
        tmp_path,
        STRICT_CONFIG,
        "-StrictOutbound",
        *STRICT_ARGS,
        "-AdminAddress",
        "172.20.10.37",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert plan is not None
    assert plan["default_outbound"] == "Block"
    assert plan["other_outbound_rules"].startswith("disabled")
    outbound = {r["name"]: r for r in plan["rules"] if r["direction"] == "Outbound"}
    assert outbound["ARCILOGGER Out NTP"]["remote_address"] == ["172.20.10.1", "10.0.0.9"]
    assert outbound["ARCILOGGER Out NTP"]["protocol"] == "UDP"
    assert outbound["ARCILOGGER Out DNS UDP"]["remote_address"] == ["172.20.20.53"]
    assert outbound["ARCILOGGER Out Kamu SM"]["ports"] == ["80"]
    assert outbound["ARCILOGGER Out Kamu SM"]["remote_address"] == ["10.0.0.1"]
    assert outbound["ARCILOGGER Out Kamu SM certificates"]["ports"] == ["80", "443"]
    assert outbound["ARCILOGGER Out SMTP"]["ports"] == ["587"]
    assert outbound["ARCILOGGER Out Replica"]["remote_address"] == ["10.0.0.4"]
    assert outbound["ARCILOGGER Out Replica"]["ports"] == ["445"]


def test_firewall_strict_outbound_follows_the_tsa_settings(engine: str, tmp_path: Path) -> None:
    text = (
        STRICT_CONFIG + '[tsa]\nprovider = "rfc3161"\nurl = "http://10.0.0.7:8080"\nport = 8080\n'
    )
    result, plan = _firewall(engine, tmp_path, text, "-StrictOutbound", *STRICT_ARGS)
    assert result.returncode == 0, result.stdout + result.stderr
    assert plan is not None
    kamusm = next(r for r in plan["rules"] if r["name"] == "ARCILOGGER Out Kamu SM")
    assert kamusm["remote_address"] == ["10.0.0.1", "10.0.0.7"]
    assert kamusm["ports"] == ["8080"]


TURKTRUST_CONFIG = (
    '[tsa]\nprovider = "turktrust"\nurl = "https://10.0.0.11/"\nport = 443\n'
    'crl_urls = ["http://10.0.0.12/root.crl", "https://10.0.0.13/tsa.crl", '
    '"http://10.0.0.12/sub.crl"]\n'
)


def _outbound(plan: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    assert plan is not None
    return {r["name"]: r for r in plan["rules"] if r["direction"] == "Outbound"}


def test_firewall_strict_outbound_opens_turktrust_and_the_crl_hosts(
    engine: str, tmp_path: Path
) -> None:
    """Wave 5 contract 2.4, #98: TÜRKTRUST's host on 443 and the hosts of [tsa] crl_urls on 80
    and 443 (signed lists, D8); Kamu SM's rules stay, without the TÜRKTRUST host."""
    result, plan = _firewall(
        engine, tmp_path, STRICT_CONFIG + TURKTRUST_CONFIG, "-StrictOutbound", *STRICT_ARGS
    )
    assert result.returncode == 0, result.stdout + result.stderr
    outbound = _outbound(plan)
    assert outbound["ARCILOGGER Out TURKTRUST"]["remote_address"] == ["10.0.0.11"]
    assert outbound["ARCILOGGER Out TURKTRUST"]["ports"] == ["443"]
    assert outbound["ARCILOGGER Out CRL"]["remote_address"] == ["10.0.0.12", "10.0.0.13"]
    assert outbound["ARCILOGGER Out CRL"]["ports"] == ["80", "443"]
    assert outbound["ARCILOGGER Out Kamu SM"]["remote_address"] == ["10.0.0.1"]
    assert outbound["ARCILOGGER Out Kamu SM"]["ports"] == ["80"]
    assert "ARCILOGGER Out Proxy" not in outbound


def test_firewall_strict_outbound_turktrust_over_plain_http(engine: str, tmp_path: Path) -> None:
    """TCP 80 instead of 443 with [tsa] allow_plain_http (contract 2.4)."""
    text = STRICT_CONFIG + (
        '[tsa]\nprovider = "turktrust"\nurl = "http://10.0.0.11/"\nport = 80\n'
        "allow_plain_http = true\n"
    )
    result, plan = _firewall(engine, tmp_path, text, "-StrictOutbound", *STRICT_ARGS)
    assert result.returncode == 0, result.stdout + result.stderr
    outbound = _outbound(plan)
    assert outbound["ARCILOGGER Out TURKTRUST"]["ports"] == ["80"]
    assert "ARCILOGGER Out CRL" not in outbound  # no crl_urls: nothing is opened by itself


def test_firewall_strict_outbound_the_proxy_replaces_turktrust_and_the_crls(
    engine: str, tmp_path: Path
) -> None:
    """With [network] https_proxy, its host:port replaces the TÜRKTRUST and CRL rules (D13);
    the Zamane client takes no proxy, so the Kamu SM rules stay."""
    text = STRICT_CONFIG + TURKTRUST_CONFIG + '[network]\nhttps_proxy = "http://10.0.0.14:3128"\n'
    result, plan = _firewall(engine, tmp_path, text, "-StrictOutbound", *STRICT_ARGS)
    assert result.returncode == 0, result.stdout + result.stderr
    outbound = _outbound(plan)
    assert outbound["ARCILOGGER Out Proxy"]["remote_address"] == ["10.0.0.14"]
    assert outbound["ARCILOGGER Out Proxy"]["ports"] == ["3128"]
    assert "ARCILOGGER Out TURKTRUST" not in outbound
    assert "ARCILOGGER Out CRL" not in outbound
    assert outbound["ARCILOGGER Out Kamu SM"]["remote_address"] == ["10.0.0.1"]


def test_firewall_strict_outbound_warns_when_the_proxy_does_not_resolve(
    engine: str, tmp_path: Path
) -> None:
    """#204 review: a proxy host that does not resolve leaves no path for stamps and revocation
    lists (no Proxy, TURKTRUST or CRL rule); the script says so instead of staying silent."""
    text = (
        STRICT_CONFIG
        + TURKTRUST_CONFIG
        + '[network]\nhttps_proxy = "http://proxy.ornek.invalid:3128"\n'
    )
    result, plan = _firewall(engine, tmp_path, text, "-StrictOutbound", *STRICT_ARGS)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    outbound = _outbound(plan)
    for name in ("ARCILOGGER Out Proxy", "ARCILOGGER Out TURKTRUST", "ARCILOGGER Out CRL"):
        assert name not in outbound, name
    # Windows PowerShell 5.1 wraps warnings at the console width: compare the words.
    words = " ".join(output.split())
    assert "Vekil sunucu (proxy.ornek.invalid) çözümlenemedi" in words
    assert "[the proxy host does not resolve: in strict outbound mode no path is opened" in words


SMTP_CONFIG = '[smtp]\nenabled = true\nhost = "10.0.0.8"\nport = 465\nsecurity = "ssl"\n'
SMTP_FREE_ARGS = STRICT_ARGS[: STRICT_ARGS.index("-SmtpServer")]


def _smtp_rules(plan: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    assert plan is not None
    return {r["name"]: r for r in plan["rules"] if r["name"].startswith("ARCILOGGER Out SMTP")}


def test_firewall_strict_outbound_follows_the_smtp_settings(engine: str, tmp_path: Path) -> None:
    """The alert e-mail server of [smtp] keeps its rule on every run (an upgrade passes no
    -SmtpServer): only when enabled = true and host is set; port default 587."""
    text = STRICT_CONFIG + SMTP_CONFIG
    result, plan = _firewall(engine, tmp_path, text, "-StrictOutbound", *SMTP_FREE_ARGS)
    assert result.returncode == 0, result.stdout + result.stderr
    smtp = _smtp_rules(plan)
    assert list(smtp) == ["ARCILOGGER Out SMTP"]
    assert smtp["ARCILOGGER Out SMTP"]["remote_address"] == ["10.0.0.8"]
    assert smtp["ARCILOGGER Out SMTP"]["ports"] == ["465"]
    assert smtp["ARCILOGGER Out SMTP"]["protocol"] == "TCP"
    # Another server named with -SmtpServer gets a rule of its own (never host A on port B).
    result, plan = _firewall(engine, tmp_path, text, "-StrictOutbound", *STRICT_ARGS)
    assert result.returncode == 0, result.stdout + result.stderr
    smtp = _smtp_rules(plan)
    assert [(r["remote_address"], r["ports"]) for r in smtp.values()] == [
        (["10.0.0.8"], ["465"]),
        (["10.0.0.3"], ["587"]),
    ]
    for config, expected in (
        ('[smtp]\nenabled = false\nhost = "10.0.0.8"\n', {}),
        ('[smtp]\nenabled = true\nhost = ""\n', {}),
        ('[smtp]\nenabled = true\nhost = "10.0.0.8"\n', {"ARCILOGGER Out SMTP": ["587"]}),
        ("", {}),  # no [smtp] section at all
    ):
        result, plan = _firewall(
            engine, tmp_path, STRICT_CONFIG + config, "-StrictOutbound", *SMTP_FREE_ARGS
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert {name: rule["ports"] for name, rule in _smtp_rules(plan).items()} == expected
    # Not in strict mode: no outbound rule at all.
    result, plan = _firewall(engine, tmp_path, text, *SMTP_FREE_ARGS)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _smtp_rules(plan) == {}


SNMP_CONFIG = (
    '[[sources]]\nname = "fw-1"\ntype = "fortigate"\naddress = "172.31.255.2"\n'
    '[sources.snmp]\nenabled = true\nuser = "arcilogger"\ninterfaces = ["wan1"]\n'
    '[[sources]]\nname = "fw-2"\ntype = "fortigate"\naddress = "172.31.255.3"\n'
    '[sources.snmp]\nenabled = true\nport = 1161\nuser = "arcilogger"\ninterfaces = ["wan1"]\n'
    '[[sources]]\nname = "fw-off"\ntype = "fortigate"\naddress = "172.31.255.4"\n'
    '[sources.snmp]\nenabled = false\nuser = "arcilogger"\ninterfaces = ["wan1"]\n'
    '[[sources]]\nname = "fw-disabled"\ntype = "fortigate"\naddress = "172.31.255.5"\n'
    "enabled = false\n"
    '[sources.snmp]\nenabled = true\nuser = "arcilogger"\ninterfaces = ["wan1"]\n'
)


def test_firewall_strict_outbound_opens_snmp_to_its_sources_only(
    engine: str, tmp_path: Path
) -> None:
    """Wave 5 §6 N3: one UDP rule per enabled single-address source with SNMP on, named
    ``ARCILOGGER SNMP <source>``, to its own address and SNMP port; none in normal mode."""
    text = STRICT_CONFIG + SNMP_CONFIG
    result, plan = _firewall(engine, tmp_path, text, "-StrictOutbound", *SMTP_FREE_ARGS)
    assert result.returncode == 0, result.stdout + result.stderr
    assert plan is not None
    snmp = {r["name"]: r for r in plan["rules"] if r["name"].startswith("ARCILOGGER SNMP ")}
    assert {name: (r["direction"], r["protocol"], r["ports"], r["remote_address"])
            for name, r in snmp.items()} == {
        "ARCILOGGER SNMP fw-1": ("Outbound", "UDP", ["161"], ["172.31.255.2"]),
        "ARCILOGGER SNMP fw-2": ("Outbound", "UDP", ["1161"], ["172.31.255.3"]),
    }  # fmt: skip
    result, plan = _firewall(engine, tmp_path, text, *SMTP_FREE_ARGS)
    assert result.returncode == 0, result.stdout + result.stderr
    assert plan is not None
    assert not [r for r in plan["rules"] if r["name"].startswith("ARCILOGGER SNMP ")]


WEBHOOK_URL = "https://203.0.113.30/webhookb2/Gizli-Yol?sig=Gizli-Imza"
WEBHOOK_CONFIG = (
    '[[webhooks]]\nname = "siem"\nurl = "https://198.51.100.20:8443/arcilogger?kanal=guvenlik"\n'
    '[[webhooks]]\nname = "teams-bt"\nformat = "teams"\n'
    '[[webhooks]]\nname = "slack-bt"\nformat = "slack"\n'
    '[[webhooks]]\nname = "kapali"\nurl = "https://198.51.100.21/hook"\nenabled = false\n'
)


def _webhook_rules(plan: dict[str, Any] | None) -> dict[str, tuple[str, list[str], list[str]]]:
    assert plan is not None
    return {
        r["name"]: (r["protocol"], r["ports"], r["remote_address"])
        for r in plan["rules"]
        if r["name"].startswith("ARCILOGGER Out Webhook ")
    }


def test_firewall_strict_outbound_opens_the_webhooks(engine: str, tmp_path: Path) -> None:
    """T-H4 (Wave 6 §2.4.1, manager's answer 3 on #266): ``ARCILOGGER Out Webhook <name>``, TCP
    to the host and port of each enabled webhook's URL. A Teams or Slack URL comes from the
    secret store (``arcilogger-core secret get webhook.<name>.url``); only its host and port are
    used, and the URL is never printed. One that is not stored gets no rule and a warning naming
    the webhook. Through [network] https_proxy, and in normal mode, there is none."""
    SecretStore.create_key(tmp_path / "secret.key")
    store = SecretStore(tmp_path / "secret.key", tmp_path / "secrets.json")
    store.set("webhook.teams-bt.url", WEBHOOK_URL)
    head = f'data_dir = "{(tmp_path / "data").as_posix()}"\n'
    text = head + STRICT_CONFIG.split("\n", 1)[1] + WEBHOOK_CONFIG
    result, plan = _firewall(engine, tmp_path, text, "-StrictOutbound", *SMTP_FREE_ARGS)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert _webhook_rules(plan) == {
        "ARCILOGGER Out Webhook siem": ("TCP", ["8443"], ["198.51.100.20"]),
        "ARCILOGGER Out Webhook teams-bt": ("TCP", ["443"], ["203.0.113.30"]),
    }
    assert _unwrapped("[the URL of webhook slack-bt cannot be read from the secret store") in (
        _unwrapped(output)
    )
    for never in ("Gizli-Yol", "Gizli-Imza", "kanal=guvenlik"):
        assert never not in output
        assert never not in (tmp_path / "firewall.json").read_text(encoding="utf-8")
    proxied = text + '[network]\nhttps_proxy = "http://172.20.10.5:3128"\n'
    result, plan = _firewall(engine, tmp_path, proxied, "-StrictOutbound", *SMTP_FREE_ARGS)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _webhook_rules(plan) == {}
    result, plan = _firewall(engine, tmp_path, text, *SMTP_FREE_ARGS)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _webhook_rules(plan) == {}


def test_firewall_remembers_the_smtp_server(engine: str, tmp_path: Path) -> None:
    state = {
        "schema": 1, "strict_outbound": True, "smtp_server": "10.0.0.3:2525",
        "disabled_rules": [], "previous_profiles": [],
    }  # fmt: skip
    result, plan = _firewall(engine, tmp_path, STRICT_CONFIG, *SMTP_FREE_ARGS, state=state)
    assert result.returncode == 0, result.stdout + result.stderr
    assert plan is not None
    assert plan["smtp_server"] == "10.0.0.3:2525"
    assert _smtp_rules(plan)["ARCILOGGER Out SMTP"]["ports"] == ["2525"]
    # A parameter given on the command line wins over the remembered value.
    result, plan = _firewall(engine, tmp_path, STRICT_CONFIG, *STRICT_ARGS, state=state)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _smtp_rules(plan)["ARCILOGGER Out SMTP"]["remote_address"] == ["10.0.0.3"]
    assert _smtp_rules(plan)["ARCILOGGER Out SMTP"]["ports"] == ["587"]
    invalid = ("-StrictOutbound", *SMTP_FREE_ARGS, "-SmtpServer", "10.0.0.3:99999")
    result, _ = _firewall(engine, tmp_path, STRICT_CONFIG, *invalid)
    assert result.returncode != 0
    assert _unwrapped("[invalid SMTP port]") in _unwrapped(result.stdout + result.stderr)


_FORGET_SMTP = (
    "param($Engine, $Script, $Config, $Python, $Plan, $State, [switch]$UseFile)\n"
    "# How Windows PowerShell 5.1 passes arguments to a program: an empty one is dropped.\n"
    "$PSNativeCommandArgumentPassing = 'Legacy'\n"
    "if ($UseFile) {\n"
    "    & $Engine -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $Script "
    "-ConfigPath $Config -Python $Python -DryRun -PlanPath $Plan -StateFile $State EXTRA "
    "-SmtpServer ''\n"
    "}\n"
    "else {\n"
    "    $command = \"& '$Script' -ConfigPath '$Config' -Python '$Python' -DryRun \" +\n"
    "        \"-PlanPath '$Plan' -StateFile '$State' EXTRA -SmtpServer ''\"\n"
    "    & $Engine -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command $command\n"
    "}\n"
    "exit $LASTEXITCODE\n"
)
FORGET_SMTP_COMMAND = (
    "powershell -ExecutionPolicy Bypass -Command \"& 'C:\\Program Files\\ARCILOGGER\\scripts\\"
    "Set-ArciFirewall.ps1' -SmtpServer ''\""
)


def test_firewall_forgets_the_smtp_server_with_the_documented_command(
    engine: str, tmp_path: Path
) -> None:
    """`-SmtpServer ''` only arrives through powershell.exe -Command: Windows PowerShell 5.1
    drops the empty argument after -File, and the remembered server would stay."""
    state = {
        "schema": 1, "strict_outbound": True, "smtp_server": "10.0.0.3:2525",
        "admin_address": [ADMIN_ADDRESS], "disabled_rules": [], "previous_profiles": [],
    }  # fmt: skip
    config = tmp_path / "arcilogger.toml"
    config.write_text(STRICT_CONFIG, encoding="utf-8")
    state_file = tmp_path / "firewall-state.json"
    state_file.write_text(json.dumps(state), encoding="utf-8")
    # The DNS and Kamu SM addresses as IP addresses (no DNS lookups), as in the other tests.
    text = _FORGET_SMTP.replace("EXTRA", " ".join(SMTP_FREE_ARGS))
    wrapper = write_script(tmp_path / "forget.ps1", text)

    def forget(plan: Path, *mode: str) -> subprocess.CompletedProcess[str]:
        return run_powershell(
            engine, wrapper, "-Engine", engine,
            "-Script", str(WINDOWS / "scripts" / "Set-ArciFirewall.ps1"),
            "-Config", str(config), "-Python", sys.executable, "-Plan", str(plan),
            "-State", str(state_file), *mode,
        )  # fmt: skip

    plan = tmp_path / "command.json"
    result = forget(plan)
    assert result.returncode == 0, result.stdout + result.stderr
    forgotten = read_json(plan)
    assert forgotten["smtp_server"] is None
    assert list(_smtp_rules(forgotten)) == [], "no -SmtpServer rule left"
    # The -File form does not forget it: the script never gets the empty value.
    plan = tmp_path / "file.json"
    result = forget(plan, "-UseFile")
    assert not plan.is_file() or read_json(plan)["smtp_server"] == "10.0.0.3:2525"
    # The docs give the form that works, next to every mention of the empty value.
    for name in ("INSTALL.md", "KURULUM.md", "ALERTS.md", "UYARILAR.md"):
        doc = (REPO / "docs" / name).read_text(encoding="utf-8")
        assert FORGET_SMTP_COMMAND in doc, name
        for line in doc.splitlines():
            if "-SmtpServer ''" in line:
                assert "-Command" in line, (name, line)
    script = (WINDOWS / "scripts" / "Set-ArciFirewall.ps1").read_text(encoding="utf-8-sig")
    assert "-Command \"& '<path>\\Set-ArciFirewall.ps1' -SmtpServer ''\"" in script


def test_firewall_remembers_strict_outbound(engine: str, tmp_path: Path) -> None:
    """An upgrade runs the script without -StrictOutbound: strict mode must stay on."""
    state = {
        "schema": 1, "strict_outbound": True, "admin_address": [ADMIN_ADDRESS],
        "disabled_rules": [], "previous_profiles": [],
    }  # fmt: skip
    result, plan = _firewall(engine, tmp_path, STRICT_CONFIG, *STRICT_ARGS, state=state)
    assert result.returncode == 0, result.stdout + result.stderr
    assert plan is not None
    assert plan["default_outbound"] == "Block"
    assert plan["strict_outbound_source"] == "state file"
    # Switching it off is explicit (splatted like the installer does).
    wrapper = write_script(
        tmp_path / "off.ps1",
        "param($Script, $Config, $Python, $Plan, $State)\n"
        "& $Script -ConfigPath $Config -Python $Python -DryRun -PlanPath $Plan -StateFile $State "
        "-StrictOutbound:$false\n",
    )
    off_plan = tmp_path / "off.json"
    result = run_powershell(
        engine,
        wrapper,
        "-Script",
        str(WINDOWS / "scripts" / "Set-ArciFirewall.ps1"),
        "-Config",
        str(tmp_path / "arcilogger.toml"),
        "-Python",
        sys.executable,
        "-Plan",
        str(off_plan),
        "-State",
        str(tmp_path / "firewall-state.json"),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    off = read_json(off_plan)
    assert off["default_outbound"] == "Allow"
    assert off["strict_outbound_source"] == "parameter"
    assert not [r for r in off["rules"] if r["direction"] == "Outbound"]


def test_firewall_remembers_admin_addresses_winrm_and_kept_rules(
    engine: str, tmp_path: Path
) -> None:
    state = {
        "schema": 1,
        "strict_outbound": False,
        "admin_address": ["172.20.10.0/28"],
        "allow_winrm": True,
        "keep_rules": ["Zabbix Agent (TCP-In)"],
        "disabled_rules": [],
        "previous_profiles": [],
    }
    result, plan = _firewall(engine, tmp_path, STRICT_CONFIG, state=state, admin_address=None)
    assert result.returncode == 0, result.stdout + result.stderr
    assert plan is not None
    rules = {rule["name"]: rule for rule in plan["rules"]}
    assert plan["admin_address"] == ["172.20.10.0/28"]
    assert rules["ARCILOGGER HTTPS"]["remote_address"] == ["172.20.10.0/28"]
    assert rules["ARCILOGGER RDP"]["remote_address"] == ["Any"]  # never closed
    assert rules["ARCILOGGER WinRM"]["remote_address"] == ["172.20.10.0/28"]
    assert plan["keep_rules"] == ["Zabbix Agent (TCP-In)"]
    # A parameter given on the command line wins over the remembered value.
    result, plan = _firewall(
        engine, tmp_path, STRICT_CONFIG, "-AdminAddress", "172.20.10.37", state=state
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert plan is not None
    assert plan["admin_address"] == ["172.20.10.37"]


def test_firewall_reads_the_first_state_format(engine: str, tmp_path: Path) -> None:
    state = ["RemoteDesktop-UserMode-In-TCP"]  # a plain list of disabled inbound rules
    result, plan = _firewall(engine, tmp_path, STRICT_CONFIG, state=state)
    assert result.returncode == 0, result.stdout + result.stderr
    assert plan is not None
    assert plan["strict_outbound"] is False


@pytest.mark.parametrize(
    "bad", ["172.20.10.300", "example.com", "10.0.0.0/33", "172.20.10", "127.1", "172.20.010.37"]
)
def test_firewall_rejects_invalid_addresses(engine: str, tmp_path: Path, bad: str) -> None:
    text = 'data_dir = "x"\n[[sources]]\nname = "a"\ntype = "generic"\naddress = "172.31.255.1"\n'
    result, _ = _firewall(engine, tmp_path, text, "-AdminAddress", bad)
    assert result.returncode != 0
    assert bad in result.stdout + result.stderr


def test_firewall_rejects_invalid_sources(engine: str, tmp_path: Path) -> None:
    text = 'data_dir = "x"\n[[sources]]\nname = "a"\ntype = "generic"\naddress = "172.31.255"\n'
    result, plan = _firewall(engine, tmp_path, text)
    assert result.returncode != 0
    assert plan is None, "nothing planned from an invalid sender"
    assert "172.31.255" in result.stdout + result.stderr


def test_firewall_needs_the_admin_pc_and_has_no_default(engine: str, tmp_path: Path) -> None:
    """D3: neither given nor remembered and nobody at the console: a stop that says what to give
    (placeholder examples); -Remove needs no admin address."""
    text = 'data_dir = "x"\n[[sources]]\nname = "a"\ntype = "generic"\naddress = "172.31.255.1"\n'
    result, plan = _firewall(engine, tmp_path, text, admin_address=None)
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert plan is None, "nothing planned without the admin PC"
    assert _unwrapped("[no admin PC address]") in _unwrapped(output)
    assert _unwrapped("-AdminAddress 10.0.0.10") in _unwrapped(output)
    assert "172.20." not in output, "no address of the example network as a default"
    result, plan = _firewall(engine, tmp_path, text, "-Remove", admin_address=None)
    assert result.returncode == 0, result.stdout + result.stderr
    assert plan is not None
    assert plan["remove"] is True
    assert plan["rules"] == []


def test_firewall_allows_the_public_time_server_without_a_local_one(
    engine: str, tmp_path: Path
) -> None:
    """D2: no [clock] ntp_server (the default): the fallback, the only time source, stays
    reachable in strict mode."""
    text = 'data_dir = "x"\n[[sources]]\nname = "a"\ntype = "generic"\naddress = "172.31.255.1"\n'
    config = text + '[clock]\nfallback_server = "10.0.0.9"\n'
    result, plan = _firewall(engine, tmp_path, config, "-StrictOutbound", *STRICT_ARGS)
    assert result.returncode == 0, result.stdout + result.stderr
    assert plan is not None
    ntp = next(rule for rule in plan["rules"] if rule["name"] == "ARCILOGGER Out NTP")
    assert ntp["remote_address"] == ["10.0.0.9"]


# --- power settings on desktop Windows (Set-ArciPower.ps1) ---------------------------------------

POWER_SCRIPT = WINDOWS / "scripts" / "Set-ArciPower.ps1"


def _power(engine: str, tmp_path: Path, *args: str) -> Any:
    plan = tmp_path / "power-plan.json"
    state = tmp_path / "power-state.json"
    result = run_powershell(
        engine, POWER_SCRIPT, "-DryRun", "-PlanPath", str(plan), "-StateFile", str(state), *args
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return read_json(plan)


def test_power_plan_switches_sleep_hibernation_and_fast_startup_off(
    engine: str, tmp_path: Path
) -> None:
    plan = _power(engine, tmp_path)
    assert plan["remove"] is False
    assert plan["target"] == {
        "standby_timeout_ac": 0, "hibernate_timeout_ac": 0, "hibernate_enabled": 0,
        "hiberboot_enabled": 0, "network_adapter_power_saving": "Disabled",
    }  # fmt: skip
    assert not (tmp_path / "power-state.json").exists(), "a dry run records nothing"
    if sys.platform != "win32":
        assert plan["current"] is None, "nothing to read without powercfg"


def test_power_plan_keeps_the_values_recorded_first(engine: str, tmp_path: Path) -> None:
    """A later run (an upgrade) and -Remove use the values found before the first change."""
    previous = {
        "scheme": "381b4222-f694-41f0-9685-ff5bb260df2e", "standby_timeout_ac": 1800,
        "hibernate_timeout_ac": 10800, "hibernate_enabled": 1, "hiberboot_enabled": None,
        "adapters": [],
    }  # fmt: skip
    record = {"schema": 1, "previous": previous, "adapters_changed": []}
    (tmp_path / "power-state.json").write_text(json.dumps(record), encoding="utf-8")
    plan = _power(engine, tmp_path)
    assert plan["previous"] == previous
    plan = _power(engine, tmp_path, "-Remove")
    assert plan["remove"] is True
    assert plan["target"] is None
    assert plan["previous"] == previous


def _between(text: str, start: str, end: str) -> str:
    begin = text.index(start)
    return text[begin : text.index(end, begin)]


def _function(text: str, name: str) -> str:
    return _between(text, f"function {name}", "\n}\n")


def test_power_script_records_first_and_restores_what_it_changed() -> None:
    text = POWER_SCRIPT.read_text(encoding="utf-8-sig")
    apply = text[text.index("# --- apply ---") :]
    # Recorded before the first change, so -Remove can always undo what follows.
    assert apply.index("Write-PowerState $state") < apply.index("'/setacvalueindex'")
    assert "[int]$os.ProductType -ne 1" in apply, "Windows Server: nothing changed"
    for change in (
        "@('STANDBYIDLE', 'HIBERNATEIDLE')",
        "'/setactive', $current.scheme",
        "'/hibernate', 'off'",
        "-Name 'HiberbootEnabled' -PropertyType DWord -Value 0",
        "-AllowComputerToTurnOffDevice Disabled -NoRestart",
    ):
        assert change in text, change
    assert "setdcvalueindex" not in text.lower(), "battery (DC) values stay as they are"
    restore = _between(text, "# --- remove ---", "# --- apply ---")
    for undo in (
        "'/setacvalueindex', $scheme, 'SUB_SLEEP', $pair[0]",
        "'/setactive', $scheme",
        "'/hibernate', 'on'",
        "Remove-ItemProperty -LiteralPath $SessionPowerKey -Name 'HiberbootEnabled'",
        "-AllowComputerToTurnOffDevice Enabled -NoRestart",
    ):
        assert undo in restore, undo
    # The record is deleted only once everything was restored.
    assert restore.index("throw (") < restore.index("Remove-Item -LiteralPath $StateFile")


def test_installer_changes_power_settings_only_on_desktop_windows() -> None:
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    assert "$script:IsClientOs = ($script:OsInfo.ProductType -eq 1)" in script
    tail = _function(script, "Invoke-CommonTail")
    guard = tail.index("if ($script:IsClientOs -and -not $SkipPower)")
    assert guard < tail.index("Invoke-Step 'power.configure'")
    assert "-StateFile $PowerStatePath" in tail
    steps = ("time.configure", "power.configure", "firewall.apply", "database.upgrade")
    positions = [tail.index(f"'{step}'") for step in steps]
    assert positions == sorted(positions), "before the migration, the last change"
    removal = _function(script, "Invoke-UninstallMode")
    restore = removal.index("Invoke-Step 'power.restore'")
    assert removal.index("if (Test-Path -LiteralPath $PowerStatePath)") < restore
    assert "Set-ArciPower.ps1') -Remove -StateFile $PowerStatePath" in removal


def test_installer_handles_token_and_kamusm_secrets_after_the_transcript() -> None:
    """Spec: no secret in a log, a file or the plan; the setup token only on the screen."""
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    stop = _function(script, "Stop-Installer")
    order = ("Save-Plan", "Stop-Transcript", "Complete-FirstInstall", "Wait-ForOperator", "exit")
    positions = [stop.index(step) for step in order]
    assert positions == sorted(positions), order
    assert "$script:FreshInstall -and $Code -le 1" in stop
    # The token and the Kamu SM question are reached only from there.
    assert script.count("Show-SetupToken") == 2
    assert script.count("Read-KamuSmCredentials") == 2
    finish = _function(script, "Complete-FirstInstall")
    quiet = finish.index("if (-not (Test-ArciInteractiveConsole)) { return }")
    assert quiet < finish.index("Show-SetupToken")
    # Only a Kamu SM site is asked (0.4.0 D2): TÜRKTRUST's account goes in the browser.
    assert "if ((Get-ConfiguredTsaProvider) -eq 'zamane') { Read-KamuSmCredentials }" in finish
    kamusm = _function(script, "Read-KamuSmCredentials")
    assert "Kamu SM müşteri numarası ve parolasını şimdi girmek ister misiniz? [E/h]" in kamusm
    assert "Read-Host -AsSecureString" in kamusm
    names = f"@(@('{KAMUSM_CUSTOMER}', $customer), @('{KAMUSM_PASSWORD}', $password))"
    assert names in kamusm, "the secret names the core's Kamu SM client reads"
    assert '-StdinText ($pair[1] + "`n") -Redact @($customer, $password)' in kamusm
    token = _function(script, "Show-SetupToken")
    assert "@('setup-token', '--config', $ConfigPath)" in token
    # The indented token line goes past the host (no transcript), the API's other lines do not.
    assert "if ($line -match '^\\s+\\S') {" in token
    assert "[Console]::Out.WriteLine($line)" in token
    assert "Write-Host $result.StdOut" not in token
    assert "elseif ($result.ExitCode -eq 4) {" in token, "an administrator exists: no failure"
    for writer in ("Write-InstallState", "Write-ArciUtf8File", "Out-File", "Set-Content"):
        assert writer not in token + kamusm, writer
    wait = _function(script, "Wait-ForOperator")
    assert "if (-not $Auto -or -not (Test-ArciInteractiveConsole)) { return }" in wait
    assert "Kapatmak için Enter''a basın [press Enter to close]" in wait


def test_installer_remembers_the_server_address_and_name() -> None:
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    resolve = _function(script, "Resolve-ServerIdentity")
    order = (
        "if (-not $script:ServerAddressGiven)",
        "$script:ServerAddressSource = 'remembered'",
        "$script:ServerAddressSource = 'config'",
        "$script:ServerDetection = Select-ArciServerAddress",
    )
    positions = [resolve.index(step) for step in order]
    assert positions == sorted(positions), "parameter, state.json, [collector] bind, detection"
    assert "server_address = $ServerAddress; server_name = $ServerName" in script
    # No default pins an address of a network or a drive: the setup .exe passes only -Auto.
    params = script[: script.index("$ErrorActionPreference = 'Stop'")]
    assert "172.20." not in params
    assert "'D:\\ARCILOGGER'" not in params


@pytest.mark.parametrize(
    ("path", "names"),
    [
        (INSTALL_SCRIPT, ("SiteName", "NtpServer", "AdminAddress")),
        (WINDOWS / "scripts" / "Set-ArciFirewall.ps1", ("AdminAddress",)),
    ],
    ids=lambda value: value.name if isinstance(value, Path) else None,
)
def test_organisation_values_have_no_default(path: Path, names: tuple[str, ...]) -> None:
    """Product decisions D1-D3: the organisation name, its time source and its admin PC are
    asked for or given, never taken from a built-in value."""
    script = path.read_text(encoding="utf-8-sig")
    params = _between(script, "param(", "\n)\n")
    for name in names:
        declaration = re.search(rf"\[string(?:\[\])?\]\${name}\b([^,\n]*)", params)
        assert declaration is not None, name
        assert "=" not in declaration.group(1), (name, declaration.group(0))
    assert not re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", params), "no address as a default"


def test_time_script_has_no_built_in_time_source() -> None:
    """Set-ArciTime.ps1: the local source comes from [clock] ntp_server (or -Primary); without
    one the public fallback is the only source, never an address of some network."""
    script = (WINDOWS / "scripts" / "Set-ArciTime.ps1").read_text(encoding="utf-8-sig")
    params = _between(script, "param(", "\n)\n")
    assert '[string]$Primary = ""' in params
    assert not re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", params)
    assert "$peers = Get-ArciTimePeerList -Primary $Primary -Fallback $Fallback" in script
    assert script.index("Get-ArciTimePeerList") < script.index("Set-TimeZone"), "checked first"
    assert '/manualpeerlist:"$peers"' in script
    installer = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    assert "-Path 'clock.ntp_server' -Default '')" in installer
    firewall = (WINDOWS / "scripts" / "Set-ArciFirewall.ps1").read_text(encoding="utf-8-sig")
    assert "-Path 'clock.ntp_server' -Default '')" in firewall


def test_example_configuration_carries_no_organisation_values() -> None:
    """D5: the template of a new arcilogger.toml has no organisation name and no time source
    of its own; its devices are marked as the fictional example network's."""
    text = (WINDOWS / "arcilogger.example.toml").read_text(encoding="utf-8")
    example = tomllib.loads(text)
    assert example["site_name"] == ""
    assert example["clock"]["ntp_server"] == ""
    assert example["clock"]["fallback_server"] == "time.ume.tubitak.gov.tr"
    assert example["collector"]["bind"] == WILDCARD, "the installer writes the server address"
    assert "EXAMPLE (ÖRNEK)" in text
    # Its devices are commented out: a first installation configures no device of the example
    # network (they would be alerted as silent and take the parser of a real sender).
    assert "sources" not in example
    assert "#[[sources]]" in text
    assert tomllib.loads(with_example_sources(text))["sources"][0]["name"] == "fortigate"
    assert "<NAS>" in example["replica"]["target"], "a placeholder, not a host name"
    assert example["replica"]["enabled"] is False


def test_setup_and_tasks_name_no_organisation() -> None:
    """D6: the setup's publisher is the product; task descriptions name no host or address."""
    iss = (INSTALLER / "ARCILOGGER.iss").read_bytes()[len(BOM) :].decode("utf-8")
    assert re.search(r"(?m)^AppPublisher=ARCILOGGER\r?$", iss)
    for task in sorted((WINDOWS / "tasks").glob("*.xml")):
        description = re.search(r"<Description>(.*)</Description>", task.read_text("utf-8"))
        assert description is not None, task.name
        assert not re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", description.group(1)), task.name


def test_new_configuration_gets_the_server_address_as_collector_bind() -> None:
    """The bind line of the example's [collector] is the one the installer rewrites."""
    text = (WINDOWS / "arcilogger.example.toml").read_text(encoding="utf-8")
    example = tomllib.loads(text)
    assert "bind" in example["collector"]
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    copy = _between(script, "Invoke-Step 'config.copy'", "\n    }\n")
    assert "Set-ExampleCollectorBind -Text $text -Address $bindValue" in copy
    assert "$bindValue = [string]$ServerAddress" in script


_BIND_REWRITE_SCRIPT = r"""
param([string]$ModulePath, [string]$InputPath, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
Import-Module $ModulePath -Force
{function}
# Assigned first: Windows PowerShell 5.1 passes a JSON array on as one object.
$texts = [System.IO.File]::ReadAllText($InputPath) | ConvertFrom-Json
$results = @(foreach ($text in $texts) {
        try {
            $new = Set-ExampleCollectorBind -Text $text -Address '192.0.2.9'
            [ordered]@{ text = $new; error = $null }
        }
        catch { [ordered]@{ text = $null; error = $_.Exception.Message } }
    })
[System.IO.File]::WriteAllText($OutputPath, (ConvertTo-Json -InputObject $results -Depth 3))
"""


def test_installer_rewrites_only_the_collector_bind(engine: str, tmp_path: Path) -> None:
    """Another section's bind key (a later version may add one) is left alone."""
    function = _function(INSTALL_SCRIPT.read_text(encoding="utf-8-sig"), "Set-ExampleCollectorBind")
    example = (WINDOWS / "arcilogger.example.toml").read_text(encoding="utf-8")
    texts = [
        example,
        '[api]\nbind = "198.51.100.1"\n\n[collector]\nbind = "0.0.0.0"\nudp_port = 514\n\n'
        '[seal]\nbind = "198.51.100.2"\n',
        '[api]\nbind = "198.51.100.1"\n\n[collector]\nudp_port = 514\n',
        '[collector]\nbind = "0.0.0.0"\nbind = "0.0.0.0"\n',
    ]
    path = tmp_path / "bind-in.json"
    path.write_text(json.dumps(texts), encoding="utf-8")
    output = tmp_path / "bind-out.json"
    script = write_script(
        tmp_path / "bind.ps1", _BIND_REWRITE_SCRIPT.replace("{function}", function + "\n}")
    )
    arguments = ["-ModulePath", str(MODULE), "-InputPath", str(path), "-OutputPath", str(output)]
    result = run_powershell(engine, script, *arguments)
    assert result.returncode == 0, result.stdout + result.stderr
    rewritten, sections, missing, twice = read_json(output)
    expected = tomllib.loads(example)
    expected["collector"]["bind"] = "192.0.2.9"
    assert tomllib.loads(rewritten["text"]) == expected, "only [collector] bind changes"
    assert tomllib.loads(sections["text"]) == {
        "api": {"bind": "198.51.100.1"},
        "collector": {"bind": "192.0.2.9", "udp_port": 514},
        "seal": {"bind": "198.51.100.2"},
    }
    for case in (missing, twice):
        assert case["text"] is None
        assert "[expected one bind line in [collector]]" in case["error"]


_SETUP_REWRITE_SCRIPT = r"""
param([string]$ModulePath, [string]$InputPath, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
Import-Module $ModulePath -Force
{function}
$text = [System.IO.File]::ReadAllText($InputPath, [System.Text.Encoding]::UTF8)
$results = [ordered]@{
    both = (Set-ConfigSetupValues -Text $text -SiteName 'Örnek "Kalite" A.Ş.' -NtpServer '10.0.0.1')
    none = (Set-ConfigSetupValues -Text $text)
    empty = (Set-ConfigSetupValues -Text $text -SiteName 'Kurum' -NtpServer '')
}
$utf8 = New-Object System.Text.UTF8Encoding -ArgumentList $false
[System.IO.File]::WriteAllText($OutputPath, ($results | ConvertTo-Json), $utf8)
"""


def test_new_configuration_gets_the_organisation_values(engine: str, tmp_path: Path) -> None:
    """D1, D2: config.copy writes site_name and [clock] ntp_server into the example's text,
    nothing else changes; the step gets them from -SiteName / -NtpServer or the console."""
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    copy = _between(script, "Invoke-Step 'config.copy'", "\n    }\n")
    assert "Set-ConfigSetupValues -Text $text -SiteName $siteValue -NtpServer $ntpValue" in copy
    assert "$siteValue = $script:SiteNameValue" in script
    function = _function(script, "Set-ConfigSetupValues")
    path = tmp_path / "example.toml"
    path.write_bytes(EXAMPLE_TEXT.encode("utf-8"))  # as in the bundle: no newline translation
    output = tmp_path / "rewritten.json"
    text = _SETUP_REWRITE_SCRIPT.replace("{function}", function + "\n}")
    rewrite = write_script(tmp_path / "rewrite.ps1", text)
    arguments = ["-ModulePath", str(MODULE), "-InputPath", str(path), "-OutputPath", str(output)]
    result = run_powershell(engine, rewrite, *arguments)
    assert result.returncode == 0, result.stdout + result.stderr
    rewritten = read_json(output)
    example = tomllib.loads(EXAMPLE_TEXT)
    both = tomllib.loads(rewritten["both"])
    assert both == {
        **example,
        "site_name": 'Örnek "Kalite" A.Ş.',
        "clock": {**example["clock"], "ntp_server": "10.0.0.1"},
    }
    assert rewritten["none"] == EXAMPLE_TEXT, "nothing given, nothing changed"
    assert tomllib.loads(rewritten["empty"]) == {**example, "site_name": "Kurum"}


def test_messages_name_the_real_data_folder() -> None:
    """A desktop has no D: drive: no message may send the operator there."""
    iss = (INSTALLER / "ARCILOGGER.iss").read_bytes()[len(BOM) :].decode("utf-8")
    assert "D:\\ARCILOGGER" not in iss
    for language in ("turkish", "english"):
        message = re.search(rf"(?m)^{language}\.InstallerFailed=(.+)$", iss)
        assert message is not None
        assert "%%TEMP%%\\ARCILOGGER-*.log" in message.group(1), "the log before data exists"
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    assert "veri klasörü D:\\ARCILOGGER\\db" not in script
    assert "(Join-Path $DataRoot 'db')" in script
    assert "Kurulum günlüğü [install log]: {0}" in _function(script, "Stop-Installer")


def test_auditpol_fallback_works_on_every_edition() -> None:
    """Windows 11 Home has no Local Security Policy: the message gives the command itself."""
    text = (WINDOWS / "scripts" / "Set-ArciVaultAcl.ps1").read_text(encoding="utf-8-sig")
    fallback = _between(text, "if ($LASTEXITCODE -ne 0) {", "\n    }\n")
    assert "auditpol /set /subcategory:" in fallback
    assert "/success:enable /failure:enable" in fallback
    assert "Home" in fallback
    assert "Yerel Güvenlik İlkesi ile açın" not in fallback


_RENAME_SCRIPT = r"""
param([string]$ModulePath, [string]$Root, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
Import-Module $ModulePath -Force
# A virus scanner holding a file open: the first renames are refused, as Windows does.
$global:ArciRefusals = 0
function global:Rename-Item {
    param([string]$LiteralPath, [string]$NewName, $ErrorAction)
    if ($global:ArciRefusals -gt 0) {
        $global:ArciRefusals--
        $text = "Access to the path '$LiteralPath' is denied."
        throw [System.UnauthorizedAccessException]::new($text)
    }
    Microsoft.PowerShell.Management\Rename-Item -LiteralPath $LiteralPath -NewName $NewName `
        -ErrorAction Stop
}
$out = [ordered]@{}

[void](New-Item -ItemType Directory -Path (Join-Path $Root 'a'))
$global:ArciRefusals = 2
Rename-ArciFolder -LiteralPath (Join-Path $Root 'a') -NewName 'b' -DelayMilliseconds 10
$out['retried'] = [ordered]@{
    renamed = (Test-Path -LiteralPath (Join-Path $Root 'b')); refusals_left = $global:ArciRefusals
}

$global:ArciRefusals = 1000
try {
    Rename-ArciFolder -LiteralPath (Join-Path $Root 'b') -NewName 'c' -TimeoutSeconds 0 `
        -DelayMilliseconds 10
    $out['persistent'] = 'renamed'
}
catch { $out['persistent'] = $_.Exception.GetType().Name }
$out['persistent_kept'] = (Test-Path -LiteralPath (Join-Path $Root 'b'))

$global:ArciRefusals = 0
$started = [DateTime]::UtcNow
try {
    Rename-ArciFolder -LiteralPath (Join-Path $Root 'missing') -NewName 'd' -TimeoutSeconds 30
    $out['missing'] = 'renamed'
}
catch { $out['missing'] = 'failed' }
$out['missing_seconds'] = ([DateTime]::UtcNow - $started).TotalSeconds

$out | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $OutputPath -Encoding UTF8
"""


def test_a_folder_in_use_is_renamed_once_windows_lets_go(engine: str, tmp_path: Path) -> None:
    """A broken upgrade failed to put the previous version back: right after the failed run a
    file in the new program folder was still open, and Windows refused the rename. The installer
    now retries every folder swap for a while; a missing folder still fails at once."""
    root = tmp_path / "folders"
    root.mkdir()
    output = tmp_path / "rename-out.json"
    script = write_script(tmp_path / "rename.ps1", _RENAME_SCRIPT)
    result = run_powershell(
        engine, script, "-ModulePath", str(MODULE), "-Root", str(root), "-OutputPath", str(output)
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report: dict[str, Any] = read_json(output)
    assert report["retried"] == {"renamed": True, "refusals_left": 0}
    assert "Klasör kullanımda, bekleniyor [folder in use, waiting]" in result.stdout
    assert report["persistent"] == "UnauthorizedAccessException"
    assert report["persistent_kept"] is True
    assert report["missing"] == "failed"
    assert report["missing_seconds"] < 5


def test_the_installer_swaps_program_folders_with_retries() -> None:
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    assert "Rename-Item" not in script
    # six program-folder swaps, and the bundled PostgreSQL's binaries out and back (0.4.0 P1)
    assert script.count("Rename-ArciFolder -LiteralPath") == 8


# --- browser administration (ADR-0014; contract 2.2, 2.4.1, 2.8.3, 2.16) ------------------------

AGENT = service_sid("ArciAdmin")
CREATOR_OWNER = "S-1-3-0"
LIST_ONLY = "ListDirectory, ReadAttributes, Traverse"


def _plan_by_path(document: dict[str, Any], root: Path) -> dict[str, dict[str, Any]]:
    """The ACL plan's entries by their path below ``root`` (forward slashes), in plan order."""
    return {
        Path(entry["Path"].replace("\\", "/")).relative_to(root).as_posix(): entry
        for entry in document["entries"]
    }


def _scope(entry: dict[str, Any], ace: dict[str, Any]) -> str:
    if entry["Kind"] == "File":
        return "file"
    if not ace["Inherit"]:
        return "this folder"
    parts = ["folders" if ace["FoldersOnly"] else "files" if ace["FilesOnly"] else "all"]
    parts += ["inherit-only"] * ace["InheritOnly"] + ["one level"] * ace["OneLevel"]
    return " ".join(parts)


def _grants(entry: dict[str, Any], sid: str) -> set[tuple[str, str]]:
    return {(ace["Rights"], _scope(entry, ace)) for ace in entry["Aces"] if ace["Sid"] == sid}


def _granted(entries: dict[str, dict[str, Any]], sid: str) -> dict[str, set[tuple[str, str]]]:
    return {path: grants for path, e in entries.items() if (grants := _grants(e, sid))}


WRITE_WORDS = ("FullControl", "Modify", "Write", "WriteData", "CreateFiles", "AppendData", "Delete")


def _writes(entries: dict[str, dict[str, Any]], sid: str) -> set[str]:
    return {
        path
        for path, entry in entries.items()
        for rights, _ in _grants(entry, sid)
        if any(word in rights for word in WRITE_WORDS)
    }


def test_acl_plan_gives_the_administration_agent_exactly_its_rights(
    engine: str, tmp_path: Path
) -> None:
    """Every row of contract 2.2 for ArciAdmin (NT SERVICE\\ArciAdmin) and for CREATOR OWNER,
    and nothing else: the agent writes the configuration and the secret store through explicit
    file entries, may only add files where an administrator keeps files (kamusm-roots, smtp-ca,
    the configuration folder itself) and has no right on the spool, the vault, the exports, the
    backups or the evidence-job state."""
    entries = _plan_by_path(_acl_plan(engine, tmp_path), tmp_path)
    paths = list(entries)
    for i, path in enumerate(paths):
        assert not any(path.startswith(child + "/") for child in paths[i + 1 :]), path
    read = "ReadAndExecute"
    assert _granted(entries, AGENT) == {
        "program": {(read, "all")},
        "programdata": {(read, "all"), ("CreateFiles", "this folder")},
        "programdata/arcilogger.toml": {("Modify", "file")},
        "programdata/secrets.json": {("Modify", "file")},
        "programdata/data-root.txt": {("Read", "file")},
        "programdata/secret.key": {("Read", "file")},
        "programdata/kamusm-roots": {("CreateFiles", "this folder")},
        "programdata/smtp-ca": {("CreateFiles", "this folder")},
        "programdata/zamane/web": {("Modify", "all")},
        "programdata/zamane/approved": {(read, "all")},
        "programdata/install": {(read, "all")},
        "programdata/admin": {(LIST_ONLY, "this folder")},
        "programdata/admin/policy.json": {("Read", "file")},
        "programdata/admin/keys/agent-ed25519.key": {("Read", "file")},
        "programdata/admin/keys/keys.json": {("Read", "file")},
        "programdata/admin/inbox": {("Modify", "all")},
        "programdata/admin/work": {("Modify", "all")},
        "programdata/admin/pending": {("Modify", "all")},
        "programdata/admin/state": {("Modify", "all")},
        "programdata/admin/versions": {("Modify", "all")},
        "programdata/admin/status": {("Modify", "all")},
        "programdata/admin/journal": {("Modify", "all")},
        "programdata/admin/system": {(read, "all")},
        "data": {(read, "this folder")},
        "data/state": {(read, "all")},
        "data/state/requests": {("ReadAndExecute, CreateFiles, WriteData", "all")},
        "data/logs": {("Modify", "all")},
    }
    # Whoever created a file may delete it, nothing else: the agent's temporary files of an
    # apply (files of the configuration folder only), its added roots and CA files, the API's
    # own inbox files and the agent's task requests.
    assert _granted(entries, CREATOR_OWNER) == {
        "programdata": {("Delete", "files inherit-only one level")},
        "programdata/kamusm-roots": {("Delete", "files inherit-only")},
        "programdata/smtp-ca": {("Delete", "files inherit-only")},
        "programdata/admin/inbox": {("Delete", "all inherit-only")},
        "data/state/requests": {("Delete", "all inherit-only")},
    }
    for protected in (
        "programdata/install", "programdata/admin", "programdata/admin/keys",
        "programdata/admin/keys/agent-ed25519.key", "programdata/admin/keys/api-ed25519.key",
        "programdata/admin/keys/keys.json", "programdata/zamane/web", "programdata/zamane/approved",
        "data/state/requests", "programdata/data-root.txt",
    ):  # fmt: skip
        assert entries[protected]["Protect"] is True, protected
        assert _rights(entries[protected], WELL_KNOWN["system"]) == {"FullControl"}, protected
        assert _rights(entries[protected], WELL_KNOWN["admins"]) == {"FullControl"}, protected
    # The explicit file entries sit on top of the folder's inherited read rights.
    for unprotected in (
        "programdata/arcilogger.toml", "programdata/secrets.json", "programdata/admin/policy.json",
        "programdata/kamusm-roots", "programdata/smtp-ca", "programdata/admin/inbox",
    ):  # fmt: skip
        assert entries[unprotected]["Protect"] is False, unprotected
    assert "programdata/zamane" not in entries, "zamane\\ keeps the configuration folder's read"
    # The data root record (Day 0 note D0-2): every service and task reads it, nobody but the
    # owners writes it (ArciAdmin may create files in the folder, so the installer re-creates it).
    record = entries["programdata/data-root.txt"]
    readers = {
        service_sid(name) for name in ("ArciCollector", "ArciIngest", "ArciApi", "ArciWorker")
    } | {AGENT, WELL_KNOWN["local_service"]}
    owners = {WELL_KNOWN["system"], WELL_KNOWN["admins"]}
    assert {ace["Sid"] for ace in record["Aces"]} - owners == readers
    assert all(ace["Rights"] == "Read" for ace in record["Aces"] if ace["Sid"] in readers)
    # The worker reads the guard rails: whether the agent's heartbeat is expected (WP3-3).
    assert _grants(entries["programdata/admin/policy.json"], service_sid("ArciWorker")) == {
        ("Read", "file")
    }


def test_acl_plan_gives_the_renew_and_crlfetch_tasks_their_rights(
    engine: str, tmp_path: Path
) -> None:
    """Each right of the Renew task (LOCAL SERVICE, contract D3; A4 on #103) and of CrlFetch.

    Renew creates and writes its records in vault\\renewals, modifies renewal.json and
    renewal.lock in state\\renewal, reads exports\\reports and reads the vault days, the
    deletion records and state\\crl; CrlFetch writes state\\crl only (contract 0.1 rule 2).
    vault\\renewals has no entry of its own: its right is the inherited Modify of vault.
    state\\renewal is protected like state\\crl (W5-E-4): the two files have no entry of their
    own, since every run replaces renewal.json with a new file (atomic write), which carries
    only the folder's inherited entries. No entry gives a write right below vault: sealed days
    and deletion records keep the deny entries of ``immutability.lock``
    (``test_acl_applied_keeps_sealed_file_deny_entries``)."""
    entries = _plan_by_path(_acl_plan(engine, tmp_path), tmp_path)
    tasks, api, worker = (
        WELL_KNOWN["local_service"],
        service_sid("ArciApi"),
        service_sid("ArciWorker"),
    )
    owners = {WELL_KNOWN["system"], WELL_KNOWN["admins"]}
    modify, read = ("Modify", "all"), ("ReadAndExecute", "all")
    # the owner of state\crl or state\renewal (a service that created it before the upgrade)
    # reads its permissions and cannot change them (W5-E-9)
    owner = {("ReadPermissions", "all")}
    state_sids = owners | {tasks, api, worker, OWNER_RIGHTS_SID}
    # vault\renewals (records, tokens, their lock), the days and deletion records it reads.
    assert _grants(entries["data/vault"], tasks) == {modify}
    assert [path for path in entries if path.startswith("data/vault/")] == []
    # state\renewal (renewal.json, renewal.lock): protected, the tasks write it, the API and
    # the worker read it, nothing for the collector or ingest (W5-E-4); no entry for the files.
    renewal = entries["data/state/renewal"]
    assert (renewal["Kind"], renewal["Protect"]) == ("Directory", True)
    assert {ace["Sid"] for ace in renewal["Aces"]} == state_sids
    assert _grants(renewal, tasks) == {modify}
    assert _grants(renewal, OWNER_RIGHTS_SID) == owner
    assert _grants(renewal, api) == _grants(renewal, worker) == {read}
    for service in ("ArciCollector", "ArciIngest"):
        assert _grants(renewal, service_sid(service)) == set(), service
    assert [path for path in entries if path.startswith("data/state/renewal")] == [
        "data/state/renewal"
    ]
    assert entries["data/state"]["Protect"] is False
    assert _grants(entries["data/state"], tasks) == {modify}
    # state\crl: protected; the tasks write it, the API and the worker read it.
    crl = entries["data/state/crl"]
    assert (crl["Kind"], crl["Protect"]) == ("Directory", True)
    assert {ace["Sid"] for ace in crl["Aces"]} == state_sids
    assert _grants(crl, tasks) == {modify}
    assert _grants(crl, OWNER_RIGHTS_SID) == owner
    assert _grants(crl, api) == _grants(crl, worker) == {read}
    # exports\reports: read, inherited by the reports and their tokens, nothing more.
    reports = entries["data/exports/reports"]
    assert (reports["Kind"], reports["Protect"]) == ("Directory", False)
    assert _grants(reports, tasks) == {read}
    assert "data/exports" not in _granted(entries, tasks)
    # Where the tasks may write: the folders of the earlier tasks and state\crl, nothing else.
    assert _writes(entries, tasks) == {
        "data/spool", "data/spool/_audit", "data/vault", "data/state", "data/state/seal",
        "data/state/replica", "data/state/verify", "data/state/clock", "data/state/crl",
        "data/state/renewal", "data/state/requests", "data/logs", "data/backups/scheduled",
    }  # fmt: skip
    # Parents before children: Set-ArciVaultAcl.ps1 creates state\crl, state\renewal and
    # exports\reports.
    paths = list(entries)
    assert paths.index("data/state") < paths.index("data/state/crl")
    assert paths.index("data/state") < paths.index("data/state/renewal")
    assert paths.index("data/exports") < paths.index("data/exports/reports")


def test_acl_plan_resets_the_owner_of_the_two_protected_state_folders_only(
    engine: str, tmp_path: Path
) -> None:
    """W5-E-9 (answer to Q4 on #158): only state\\crl and state\\renewal ask Set-ArciAclEntry
    to make Administrators their owner and to leave the items below them with inherited entries
    only. A service could have created both folders, and a renewal.lock that holds every Renew
    run, under an earlier release. Every other entry keeps its owner: the tasks unlock the sealed
    files they own by the owner's right to change their entries."""
    entries = _plan_by_path(_acl_plan(engine, tmp_path), tmp_path)
    assert all(isinstance(entry["ResetOwner"], bool) for entry in entries.values())
    reset = [path for path, entry in entries.items() if entry["ResetOwner"]]
    assert reset == ["data/state/crl", "data/state/renewal"]
    for path in reset:
        assert (entries[path]["Kind"], entries[path]["Protect"]) == ("Directory", True), path


def test_only_the_acl_script_passes_reset_owner() -> None:
    """Set-ArciAclEntry -ResetOwner is opt-in (W5-E-9): Set-ArciVaultAcl.ps1, which the
    installer's ACL step runs, passes each plan entry's ResetOwner; the installer's own calls
    (admin\\ and admin\\keys before the keys exist, the configuration files after a secret was
    stored) pass none and never write an owner."""
    calls = {
        path.name: re.findall(r"Set-ArciAclEntry -Entry[^\r\n}]*", path.read_text("utf-8-sig"))
        for path in sorted(WINDOWS.rglob("*.ps1"))
    }
    assert calls["Set-ArciVaultAcl.ps1"] == [
        "Set-ArciAclEntry -Entry $entry -ResetOwner:$entry.ResetOwner"
    ]
    assert [call.strip() for call in calls[INSTALL_SCRIPT.name]] == [
        "Set-ArciAclEntry -Entry $entry"
    ] * 2
    assert {name for name, found in calls.items() if found} == {
        "Set-ArciVaultAcl.ps1",
        INSTALL_SCRIPT.name,
    }


def test_acl_script_checks_both_protected_state_folders_for_links_first() -> None:
    """#170 N1 (W5-E-11): Set-ArciVaultAcl.ps1 checks state\\crl and state\\renewal (the plan's
    ResetOwner entries) and everything below them for links after its Windows and administrator
    checks and before its write loop, so that a link stops it with nothing written. The check
    is the module's, the one Set-ArciAclEntry -ResetOwner runs again on the folder before its
    entries and on each item below before its reset. On Windows:
    test_acl_step_finds_a_link_before_it_writes_any_entry."""
    script = (WINDOWS / "scripts" / "Set-ArciVaultAcl.ps1").read_text("utf-8-sig")
    # The code after the help, without its comments (they name the commands too).
    code = "\n".join(
        line
        for line in script[script.index("#>") :].splitlines()
        if not line.lstrip().startswith("#")
    )
    preflight = (
        "foreach ($entry in @($plan | Where-Object { $_.ResetOwner })) {\n"
        "    if (Test-Path -LiteralPath $entry.Path) {\n"
        "        Confirm-ArciNoLink -Item (Get-Item -LiteralPath $entry.Path -Force)"
        " -Folder $entry.Path -Below\n"
    )
    assert code.count(preflight) == 1
    assert code.count("Confirm-ArciNoLink") == 1
    write_loop = "foreach ($entry in $plan) {\n    if (-not (Test-Path -LiteralPath $entry.Path))"
    assert code.count(write_loop) == 1
    administrator = "if (-not (Test-ArciAdministrator)) { throw"
    first_write = min(
        code.index(write) for write in ("Set-ArciAclEntry", "New-Item", "Set-ArciVaultAudit")
    )
    assert code.index(administrator) < code.index(preflight) < code.index(write_loop)
    assert code.index(write_loop) < first_write
    module = MODULE.read_text("utf-8-sig")
    assert "Assert-NoLink" not in module
    exported = module[module.index("\nExport-ModuleMember -Function @(") :]
    assert "'Confirm-ArciNoLink'" in exported
    entry = _function(module, "Set-ArciAclEntry")
    folder_check = "Confirm-ArciNoLink -Item $item -Folder $item.FullName -Below"
    child_check = "Confirm-ArciNoLink -Item $child -Folder $item.FullName\n"
    assert entry.index(folder_check) < entry.index("Set-ArciAccessControl -Item $item")
    assert entry.index(child_check) < entry.index("Set-ArciAccessControl -Item $child")


_LAUNCHER_SCRIPT = r"""
param([string]$ModulePath, [string]$Folder, [string]$Packages, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
$module = Import-Module $ModulePath -Force -PassThru
$scripts = Join-Path $Folder 'Scripts'
$cases = [ordered]@{
    core = Join-Path $scripts 'arcilogger-core.exe'
    db = Join-Path $scripts 'arcilogger-db.exe'
    api_upper = Join-Path $scripts 'ARCILOGGER-API.EXE'
    pip = Join-Path $scripts 'pip.exe'
    lonely = Join-Path (Join-Path $Folder 'NoPython') 'arcilogger-core.exe'
    bare = 'arcilogger-core.exe'
    sc = 'sc.exe'
}
$out = [ordered]@{}
foreach ($name in $cases.Keys) {
    $resolved = & $module { param($Path) Resolve-ArciLauncher -FilePath $Path } $cases[$name]
    $out[$name] = [ordered]@{ file = $resolved.FilePath; prefix = @($resolved.Prefix) }
}
if ($Packages) {
    $arguments = @('--config', 'C:\a b\arcilogger.toml', 'secret', 'init')
    $run = Invoke-ArciProcess -FilePath $cases.core -ArgumentList $arguments `
        -Environment @{ PYTHONPATH = $Packages }
    $out['run'] = $run.StdOut.Trim()
}
[System.IO.File]::WriteAllText($OutputPath, (ConvertTo-Json -InputObject $out -Depth 4))
"""


def test_setup_pages_ask_on_a_first_installation_only() -> None:
    """0.4.0 D2: the organisation page (name, time server, admin address) and the time-stamping
    page (TÜRKTRUST first and chosen) are skipped when VERSION.json says ARCILOGGER is installed;
    their values reach the script quoted, each as one argument, on a first installation only."""
    iss = _iss()
    wizard = _pascal(iss, "procedure InitializeWizard")
    assert "CreateInputQueryPage(wpWelcome" in wizard
    for prompt in ("SiteNamePrompt", "NtpServerPrompt", "AdminAddressPrompt"):
        assert f"OrganisationPage.Add(CustomMessage('{prompt}'), False);" in wizard
    order = [wizard.index(f"ProviderPage.Add(CustomMessage('{name}'))") for name in (
        "ProviderTurktrust", "ProviderZamane")]  # fmt: skip
    assert order == sorted(order)
    assert "ProviderPage.SelectedValueIndex := 0;" in wizard
    # a configuration kept by a removal (the data stayed) is no first installation
    first = _pascal(iss, "function FirstInstallation")
    assert "Result := not FileExists(VersionFile()) and" in first
    kept = "ExpandConstant('{commonappdata}\\ARCILOGGER\\arcilogger.toml')"
    assert f"not FileExists({kept});" in first
    skip = _pascal(iss, "function ShouldSkipPage")
    assert "and not FirstInstallation()" in skip
    params = _pascal(iss, "function InstallerParameters")
    assert params.index("if not FirstInstallation() then") < params.index("-SiteName")
    assert "' -SiteName \"' + Name + '\"'" in params
    assert "' -NtpServer \"' + Ntp + '\"'" in params
    # an empty quoted argument does not always survive -File: the empty field is a switch
    assert "if Ntp = '' then\n    Result := Result + ' -NoNtpServer'" in params
    assert "' -AdminAddress \"' + Admin + '\"'" in params
    assert "' -TimeStampProvider \"zamane\"'" in params
    assert "SafeArgument(Name)" in params
    check = _pascal(iss, "function NextButtonClick")
    assert "WizardSilent()" in check  # a silent setup lets the script ask at its console
    for language in ("turkish", "english"):
        for key in ("OrganisationTitle", "SiteNamePrompt", "NtpServerPrompt", "AdminAddressPrompt",
                    "ProviderTitle", "ProviderTurktrust", "ProviderZamane", "FieldRequired",
                    "FieldCharacters", "FieldAddresses", "SetupValuesRefused"):  # fmt: skip
            assert f"\n{language}.{key}=" in iss.replace("\r\n", "\n"), (language, key)
    assert "turkish.ProviderTurktrust=TÜRKTRUST (önerilen)" in iss
    # the script splits the page's comma-separated list as its console prompt does
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    effective = script[script.index("function Get-EffectiveAdminAddress {") :]
    assert ".Split([char[]]@(',', ';', ' ', \"`t\")" in effective[: effective.index("\n}")]


_TSA_PROVIDER_SCRIPT = r"""
param([string]$ModulePath, [string]$ExamplePath, [string]$OutputDir)
$ErrorActionPreference = 'Stop'
Import-Module $ModulePath -Force
$text = [System.IO.File]::ReadAllText($ExamplePath, [System.Text.Encoding]::UTF8)
foreach ($provider in @('turktrust', 'zamane')) {
    $out = Set-ArciExampleTsaProvider -Text $text -Provider $provider
    Write-ArciUtf8File -Path (Join-Path $OutputDir ($provider + '.toml')) -Text $out
}
$crlf = Set-ArciExampleTsaProvider -Text ($text -replace "`r?`n", "`r`n") -Provider 'zamane'
Write-ArciUtf8File -Path (Join-Path $OutputDir 'zamane-crlf.toml') -Text $crlf
$refused = $null
try { [void](Set-ArciExampleTsaProvider -Text "[tsa]`nprovider = `"mock`"`n" -Provider 'zamane') }
catch { $refused = $_.Exception.Message }
Write-Host ('refused: ' + $refused)
"""

#: The Kamu SM keys -TimeStampProvider zamane turns on (0.4.0 D3): today's test-server lines.
KAMUSM_KEYS = ("provider", "url", "port", "java", "zamane_jar", "zamane_verify_flag")


def kamusm_example(text: str) -> str:
    """What Set-ArciExampleTsaProvider -Provider zamane makes of the example, step by step."""
    head, rest = text.split("\n[tsa]\n", 1)
    body, tail = rest.split("\n[", 1)
    for line in ('provider = "turktrust"\n', 'url = "https://zd.turktrust.com.tr/"\n'):
        assert body.count(line) == 1, line
        body = body.replace(line, "")
    for key in KAMUSM_KEYS:
        assert len(re.findall(rf"(?m)^#{key} = ", body)) == 1, key
        body = re.sub(rf"(?m)^#(?={key} = )", "", body)
    return f"{head}\n[tsa]\n{body}\n[{tail}"


def test_a_new_configuration_is_turktrust_unless_kamu_sm_is_chosen(tmp_path: Path) -> None:
    """0.4.0 D3: the example names TÜRKTRUST (no Java, no Zamane client; H7 is built in), and its
    commented Kamu SM lines are the test-server configuration of today, valid once turned on."""
    text = (WINDOWS / "arcilogger.example.toml").read_text(encoding="utf-8")
    turktrust = tomllib.loads(text)["tsa"]
    assert (turktrust["provider"], turktrust["url"]) == (
        "turktrust",
        "https://zd.turktrust.com.tr/",
    )
    assert not {"java", "zamane_jar", "port", "zamane_verify_flag"} & set(turktrust)
    kamusm = tomllib.loads(kamusm_example(text))["tsa"]
    assert (kamusm["provider"], kamusm["url"], kamusm["port"]) == (
        "zamane",
        "http://tzd.kamusm.gov.tr",
        80,
    )
    assert kamusm["java"] == ["C:/Program Files/Eclipse Adoptium/jre-8/bin/java.exe"]
    assert kamusm["zamane_verify_flag"] == "-CC"
    # every other key of the section is the same for both
    assert {k: v for k, v in kamusm.items() if k not in KAMUSM_KEYS} == {
        k: v for k, v in turktrust.items() if k not in KAMUSM_KEYS
    }
    path = tmp_path / "arcilogger.toml"
    path.write_text(kamusm_example(text), encoding="utf-8")
    loaded = load_config(path)
    assert (loaded.tsa.provider, loaded.tsa.legal_grade) == ("zamane", False)  # the test server


def test_the_setup_turns_on_the_kamu_sm_lines_as_the_test_does(engine: str, tmp_path: Path) -> None:
    """Set-ArciExampleTsaProvider: turktrust leaves the example as it is, zamane gives what
    kamusm_example gives (also with CRLF), and a [tsa] that is not as shipped is refused."""
    example = WINDOWS / "arcilogger.example.toml"
    script = write_script(tmp_path / "tsa-provider.ps1", _TSA_PROVIDER_SCRIPT)
    result = run_powershell(
        engine,
        script,
        "-ModulePath",
        str(MODULE),
        "-ExamplePath",
        str(example),
        "-OutputDir",
        str(tmp_path),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "refused: Örnek yapılandırmanın [tsa] bölümü beklenen biçimde değil" in result.stdout
    text = example.read_text(encoding="utf-8")
    assert (tmp_path / "turktrust.toml").read_text(encoding="utf-8") == text
    assert (tmp_path / "zamane.toml").read_text(encoding="utf-8") == kamusm_example(text)
    crlf = (tmp_path / "zamane-crlf.toml").read_bytes().decode("utf-8")
    assert crlf.replace("\r\n", "\n") == kamusm_example(text)


# --- 0.4.0 P1: the PostgreSQL that setup installs ---------------------------------------------

_PG_CHECKS_SCRIPT = r"""
param([string]$Installer, [string]$Base, [string]$DataRoot, [string]$Scenario, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
$parameters = @{
    InstallDir = (Join-Path $Base 'program/ARCILOGGER')
    ProgramDataDir = (Join-Path $Base 'programdata/ARCILOGGER')
    DataRoot = $DataRoot; BundleRoot = (Join-Path $Base 'bundle'); ServerAddress = '172.20.20.15'
}
if ($Scenario -eq 'upgrade') { $parameters['Upgrade'] = $true }
if ($Scenario -eq 'service-name') { $parameters['PgServiceName'] = 'postgresql-x64-16' }
. $Installer @parameters
$component = [pscustomobject]@{
    name = 'postgresql_binaries'; version = '16.15'; sha256 = '00'
    path = 'thirdparty/postgresql_binaries/postgresql-16.15-windows-x64-server.zip'
}
$listed = @($(if ($Scenario -ne 'no-bundle') { $component }))
$script:Manifest = [pscustomobject]@{ components = $listed }
function Find-PostgresService {
    if ($Scenario -notin @('service', 'service-bundled')) { return $null }
    # A path of this machine: Join-Path refuses a drive that does not exist (C: on Linux).
    $bin = Join-Path $Base 'pg/16/bin'
    $path = '"{0}" runservice -N "postgresql-x64-16" -D "{1}" -w' -f (Join-Path $bin 'pg_ctl.exe'),
        (Join-Path $Base 'pgdata')
    [pscustomobject]@{ Name = 'postgresql-x64-16'; State = 'Running'; PathName = $path }
}
function Get-BundledPostgresRecord {
    if ($Scenario -ne 'service-bundled') { return $null }
    [pscustomobject]@{ bundled = $true; version = '16.15'; data = (Join-Path $Base 'pgdata') }
}
function Get-PortOwners([string]$Protocol, [int]$Port) {
    if ($Scenario -eq 'port-taken' -and $Protocol -eq 'TCP' -and $Port -eq 5432) {
        return , @([pscustomobject]@{ Pid = 4242; Name = 'postgres'; Path = $null })
    }
    , @()
}
if ($Scenario -like 'data-*') {
    $folder = Join-Path $DataRoot 'pgdata'
    [void](New-Item -ItemType Directory -Path $folder -Force)
    $name = $(if ($Scenario -eq 'data-cluster') { 'PG_VERSION' } else { 'notes.txt' })
    [System.IO.File]::WriteAllText((Join-Path $folder $name), '16')
}
Add-PostgresChecks
$report = [ordered]@{
    bundle = $script:PgBundle; bin = $script:PgBin
    checks = @($script:Plan | ForEach-Object {
        [ordered]@{ id = $_.id; status = $_.status; text = $_.text } })
}
$utf8 = New-Object System.Text.UTF8Encoding -ArgumentList $false
[System.IO.File]::WriteAllText($OutputPath, ($report | ConvertTo-Json -Depth 4), $utf8)
"""

PG_CHECK_CASES = [
    # (scenario, the path taken, the checks and their status)
    ("fresh", "install", {"preflight.postgresql": "ok"}),
    ("port-taken", "install", {"preflight.postgresql": "ok", "preflight.postgresql-port": "fail"}),
    ("data-taken", "install", {"preflight.postgresql": "ok", "preflight.postgresql-data": "fail"}),
    # a cluster without its stored password (no secret store on this new server)
    ("data-cluster", "install",
     {"preflight.postgresql": "ok", "preflight.postgresql-data": "fail"}),
    # an operator's -PgServiceName, an upgrade or a bundle without PostgreSQL keep today's path
    ("no-bundle", None, {"preflight.postgresql": "fail"}),
    ("upgrade", None, {"preflight.postgresql": "fail"}),
    ("service-name", "-", {}),
    ("service", None, {"preflight.postgresql": "ok"}),
    ("service-bundled", "present", {"preflight.postgresql": "ok"}),
]  # fmt: skip


@pytest.mark.parametrize(
    ("scenario", "path", "checks"), PG_CHECK_CASES, ids=[case[0] for case in PG_CHECK_CASES]
)
def test_setup_installs_postgres_only_where_there_is_none(
    engine: str, tmp_path: Path, scenario: str, path: str | None, checks: dict[str, str]
) -> None:
    r"""0.4.0 D1: a new installation on a server without any PostgreSQL service installs the
    bundled one; port 5432 in use or a foreign <data root>\pgdata stop it in the preflight (code
    2, nothing changed). A server with a service, -PgServiceName, an upgrade, or a bundle
    without PostgreSQL keep today's path; a service setup installed earlier is recognised."""
    base = tmp_path / "base"
    make_fake_bundle(base)
    data_root = base / "data" / "ARCILOGGER"
    data_root.mkdir(parents=True)
    output = tmp_path / "checks.json"
    script = write_script(tmp_path / "pg-checks.ps1", _PG_CHECKS_SCRIPT)
    result = run_powershell(
        engine, script, "-Installer", str(INSTALL_SCRIPT), "-Base", str(base),
        "-DataRoot", str(data_root), "-Scenario", scenario, "-OutputPath", str(output),
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    report = read_json(output)
    found = {check["id"]: check["status"] for check in report["checks"]}
    if path == "-":  # -PgServiceName names a service this server does not have
        assert report["bundle"] is None
        assert found["preflight.postgresql"] == "fail"
        return
    assert report["bundle"] == path
    for check, status in checks.items():
        assert found.get(check) == status, (check, report["checks"])
    texts = {check["id"]: check["text"] for check in report["checks"]}
    if path == "install":
        assert report["bin"].replace("\\", "/").endswith("program/ARCILOGGER-PostgreSQL/16/bin")
        assert "kurulumla gelir [comes with the setup]" in texts["preflight.postgresql"]
    if scenario == "port-taken":
        assert "postgres (pid 4242)" in texts["preflight.postgresql-port"]
    if path is None and scenario != "service":
        assert "PostgreSQL 16 bulunamadı" in texts["preflight.postgresql"]


def test_the_bundled_postgres_password_never_leaves_the_secret_store() -> None:
    """Contract 2.1.2: the generated superuser password goes to the secret store on stdin, to
    initdb in a file only the installing account can open (deleted in finally), and back into the
    installer only through `secret get` into a pipe; the step's plan detail names paths only."""
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    install = script[script.index("function Install-BundledPostgres {") :]
    install = install[: install.index("\nfunction ")]
    assert "New-ArciRandomPassword -Length 32" in install
    stored = "'postgres.superuser') -StdinText ($password + \"`n\") -Redact @($password)"
    assert stored in install
    assert "New-ArciPrivateFile -Path $passwordFile -Text $password -UserSid $user" in install
    initdb = "('--pwfile=' + $passwordFile), '-E', 'UTF8', '--locale=C') -Redact @($password)"
    assert initdb in install
    assert "finally { Remove-Item -LiteralPath $passwordFile" in install
    assert "'-A', 'scram-sha-256'" in install
    assert "listen_addresses = 'localhost'`r`nport = 5432" in install
    register = "'register', '-N', $BundledPgService, '-D', $data, '-S', 'auto', '-U', "
    assert register + "'NT AUTHORITY\\NetworkService'" in install
    assert "Set-ArciPostgresDataAcl -Path $data -UserSid $user" in install
    # the password is in no Write-*, no plan item and no step detail
    for line in install.splitlines():
        if "$password" in line:
            assert not re.search(r"Write-|Add-PlanItem|Invoke-Step", line), line
    credential = script[script.index("function Get-PgCredential {") :]
    credential = credential[: credential.index("\nfunction ")]
    assert "'secret', 'get', 'postgres.superuser') -AllowFailure" in credential
    assert credential.index("'secret', 'get'") < credential.index("Read-Host")
    tail = script[script.index("function Invoke-CommonTail {") :]
    tail = tail[: tail.index("\nfunction ")]
    steps = ("Invoke-ConfigSteps", "'postgres.install'", "Invoke-AclSteps", "'database.provision'")
    order = [tail.index(step) for step in steps]
    assert order == sorted(order), "after the secret store exists, before rights and database"
    detail = "@{ bin = $BundledPgHome; data = (Get-BundledPgData); service = $BundledPgService })"
    assert detail in tail
    newer = "-Installed ([string]$record.version) -Offered ([string]$component.version)"
    assert f"Test-ArciNewerVersion {newer}" in tail
    home = "(Join-Path (Split-Path -Parent $InstallDir) 'ARCILOGGER-PostgreSQL') '16'"
    assert f"$BundledPgHome = Join-Path {home}" in script
    assert "$BundledPgService = 'postgresql-x64-16'" in script


def test_the_bundled_postgres_is_updated_and_removed_whole() -> None:
    """Contract 2.1.3: a later 16.x minor swaps the binaries and puts the previous ones back when
    the server does not answer; -RemoveData removes the service, the cluster and the binaries of
    the PostgreSQL setup installed without SQL, and only its ARCILOGGER database and role of an
    operator's PostgreSQL; -SkipDatabase keeps both."""
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    update = script[script.index("function Update-BundledPostgres(") :]
    update = update[: update.index("\nfunction ")]
    steps = [update.index(part) for part in (
        "Stop-Service -Name $BundledPgService", "Rename-ArciFolder -LiteralPath $BundledPgHome",
        "Install-BundledPostgresBinaries $Component", "Wait-BundledPostgres")]  # fmt: skip
    assert steps == sorted(steps)
    back = update[update.index("catch {") :]
    assert "-LiteralPath $previous -NewName (Split-Path -Leaf $BundledPgHome)" in back
    assert "throw (" in back
    remove = script[script.index("function Remove-BundledPostgres(") :]
    remove = remove[: remove.index("\nfunction ")]
    assert "@('delete', $name)" in remove
    assert "Remove-ArciDataFolder -Path ([string]$Record.data)" in remove
    removal = script[script.index("function Initialize-DataRemoval {") :]
    removal = removal[: removal.index("\nfunction ")]
    assert "if ($null -ne $bundledPg -and -not $SkipDatabase) { $removePg = $bundledPg }" in removal
    assert "if (-not $SkipDatabase -and $null -eq $removePg) {" in removal
    assert "Postgres = $removePg" in removal
    data_steps = script[script.index("function Invoke-DataRemovalSteps(") :]
    data_steps = data_steps[: data_steps.index("\nfunction ")]
    assert "Invoke-Step 'postgres.remove'" in data_steps
    targets = data_steps.index("foreach ($target in @($Removal.Plan.Targets))")
    assert data_steps.index("'postgres.remove'") < targets


def test_setup_says_no_postgres_password_is_asked_on_the_bundled_path() -> None:
    """Contract 2.1.4: the status text loses "and the PostgreSQL password" when setup installed or
    installs PostgreSQL itself, which Setup knows before the window opens."""
    iss = _iss()
    path = _pascal(iss, "function BundledPostgresPath")
    assert "DirExists(ExpandConstant('{commonpf64}\\ARCILOGGER-PostgreSQL\\16'))" in path
    assert "DirExists(ExpandConstant('{tmp}\\bundle\\thirdparty\\postgresql_binaries'))" in path
    assert "RegGetSubkeyNames(HKLM, 'SYSTEM\\CurrentControlSet\\Services', Names)" in path
    assert "Pos('postgresql', Lowercase(Names[I])) = 1" in path
    run = _pascal(iss, "procedure RunArciInstaller")
    assert "if BundledPostgresPath() then" in run
    assert iss.index("function BundledPostgresPath()") < iss.index("procedure RunArciInstaller")
    text = iss.replace("\r\n", "\n")
    for language in ("turkish", "english"):
        key = f"{language}.RunInstallerBundled="
        line = next(x for x in text.splitlines() if x.startswith(key)).lower()
        assert "parola" not in line
        assert "password" not in line


_PG_VERSION_SCRIPT = r"""
param([string]$ModulePath)
$ErrorActionPreference = 'Stop'
Import-Module $ModulePath -Force
$cases = @(@('16.15', '16.16'), @('16.15', '16.15'), @('16.16', '16.15'), @('16.9', '16.10'),
    @('', '16.15'), @('16.15', 'x'))
foreach ($case in $cases) {
    $later = Test-ArciNewerVersion -Installed $case[0] -Offered $case[1]
    Write-Host ('{0}|{1}={2}' -f $case[0], $case[1], $later)
}
"""


def test_only_a_later_postgres_minor_replaces_the_binaries(engine: str, tmp_path: Path) -> None:
    script = write_script(tmp_path / "pg-version.ps1", _PG_VERSION_SCRIPT)
    result = run_powershell(engine, script, "-ModulePath", str(MODULE))
    assert result.returncode == 0, result.stdout + result.stderr
    for line in ("16.15|16.16=True", "16.15|16.15=False", "16.16|16.15=False",
                 "16.9|16.10=True", "|16.15=False", "16.15|x=False"):  # fmt: skip
        assert line in result.stdout, result.stdout


def test_the_setup_takes_the_time_stamp_provider() -> None:
    """-TimeStampProvider (turktrust by default) reaches only a new arcilogger.toml; another value
    stops in the preflight (code 2), not at parameter binding (code 1)."""
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    assert "[string]$TimeStampProvider = 'turktrust'," in script
    assert "ValidateSet('turktrust', 'zamane')][string]$TimeStampProvider" not in script
    preflight = script[script.index("function Invoke-SetupPreflight {") :]
    preflight = preflight[: preflight.index("\nfunction ")]
    assert "Add-Check 'tsa-provider' 'fail'" in preflight
    copy = script[script.index("Invoke-Step 'config.copy'") :]
    copy = copy[: copy.index("Write-ArciUtf8File -Path $ConfigPath")]
    assert "Set-ArciExampleTsaProvider -Text $text -Provider $providerValue" in copy


_SELFTEST_SCRIPT = r"""
param([string]$ModulePath, [string]$InputPath, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Import-Module $ModulePath -Force
$json = [System.IO.File]::ReadAllText($InputPath)
$result = ConvertTo-ArciSelfTestResult -Json $json
Write-ArciUtf8File -Path $OutputPath -Text ($result | ConvertTo-Json -Depth 4)
$refused = $null
try { [void](ConvertTo-ArciSelfTestResult -Json '{"rows":[{"id":"x","status":"maybe"}]}') }
catch { $refused = $_.Exception.Message }
Write-Host ('refused: ' + $refused)
"""


def test_the_self_test_result_is_counted_and_keeps_only_its_texts(
    engine: str, tmp_path: Path
) -> None:
    """0.4.0 P3: the setup keeps the counts first (the finish page of Setup reads them from the
    top of install\\selftest.json) and a row's id, status and fixed texts only: a field the
    command might add later never reaches the file."""
    secret = "Ornek-Gizli-Deger-55"  # gitleaks:allow (fake value that must not reach the file)
    rows = [
        {"id": "config", "status": "ok", "message_tr": "Yapılandırma okundu.", "message_en": "ok"},
        {"id": "secrets", "status": "warn", "message_tr": "Kayıtlı değil", "message_en": "x"},
        {"id": "database", "status": "fail", "message_tr": "Veritabanı", "message_en": "y"},
        {"id": "smtp", "status": "skip", "message_tr": "kapalı", "message_en": "off",
         "detail": secret},
    ]  # fmt: skip
    source = tmp_path / "selftest-in.json"
    source.write_text(json.dumps({"rows": rows}, ensure_ascii=False), encoding="utf-8")
    output = tmp_path / "selftest.json"
    script = write_script(tmp_path / "selftest.ps1", _SELFTEST_SCRIPT)
    result = run_powershell(
        engine,
        script,
        "-ModulePath",
        str(MODULE),
        "-InputPath",
        str(source),
        "-OutputPath",
        str(output),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "refused: selftest: unknown status maybe" in result.stdout
    raw = output.read_bytes()
    assert not raw.startswith(BOM)
    text = raw.decode("utf-8")
    assert secret not in text
    report = json.loads(text)
    assert (report["ok"], report["warn"], report["fail"], report["skip"]) == (1, 1, 1, 1)
    assert [set(row) for row in report["rows"]] == [
        {"id", "status", "message_tr", "message_en"}
    ] * 4
    assert report["rows"][0]["message_tr"] == "Yapılandırma okundu."
    # what SelfTestCount of ARCILOGGER.iss reads: the first "key": number of the file
    for key, value in (("ok", 1), ("warn", 1), ("fail", 1)):
        found = re.search(rf'"{key}":\s*(\d+)', text)
        assert found is not None
        assert int(found.group(1)) == value
        assert found.start() < text.index('"rows"')


def test_the_setup_runs_the_self_test_and_shows_its_counts() -> None:
    """0.4.0 P3: the health check ends with `selftest --json`; its warnings end the run with
    code 1 and never fail it; the run removes an earlier result first; Setup's finish page names
    the counts in both languages."""
    script = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    health = script[script.index("function Invoke-HealthCheck {") :]
    health = health[: health.index("\nfunction ")]
    assert "if (-not (Invoke-SelfTest)) { $healthy = $false }" in health
    selftest = script[script.index("function Invoke-SelfTest {") :]
    selftest = selftest[: selftest.index("\nfunction ")]
    assert "@('--config', $ConfigPath, 'selftest', '--json')" in selftest
    assert "-AllowFailure" in selftest
    assert "ConvertTo-ArciSelfTestResult -Json $answer.StdOut" in selftest
    assert "Write-ArciUtf8File -Path $SelfTestPath" in selftest
    assert "Stop-Installer" not in selftest  # never a failure of the installation
    assert "$SelfTestPath = Join-Path $StateDir 'selftest.json'" in script
    main = script[script.rindex("    switch ($Mode) {") - 400 :]
    assert "Remove-Item -LiteralPath $SelfTestPath" in main
    iss = _iss()
    page = _pascal(iss, "procedure CurPageChanged")
    assert "wpFinished" in page
    assert "LoadStringFromFile(SelfTestFile(), Content)" in page
    # only this run's result, and only when the run ended with 0 or 1 (an earlier upgrade's
    # file must not show after a refused or failed run)
    assert "not InstallerSucceeded" in page
    run = _pascal(iss, "procedure RunArciInstaller")
    assert run.index("DeleteFile(SelfTestFile());") < run.index("Exec(PowerShellPath()")
    assert run.index("InstallerSucceeded := False;") < run.index("Exec(PowerShellPath()")
    assert run.index("InstallerSucceeded := True;") > run.index("BundleIsInstalled(Fingerprint)")
    assert iss.index("function SelfTestFile()") < iss.index("procedure RunArciInstaller")
    assert "ExpandConstant('{commonappdata}\\ARCILOGGER\\install\\selftest.json')" in iss
    assert "turkish.SelfTestLine=Denetim: %1 tamam, %2 uyarı/eksik" in iss
    assert "english.SelfTestLine=Self-test: %1 ok, %2 warnings/missing" in iss


def test_the_installer_runs_the_venv_launchers_as_python(engine: str, tmp_path: Path) -> None:
    """0.3.3: on a site with Windows' application control on, the upgrade to 0.3.2 stopped at
    "secret init": "An Application Control policy has blocked this file" for the venv's
    arcilogger-core.exe, a launcher pip writes unsigned during the installation, while the
    venv's python.exe (the signed interpreter the services and tasks run) had just worked.
    Invoke-ArciProcess and Invoke-ArciExe therefore run arcilogger-<name>.exe as the python.exe
    beside it with "-P -m arcilogger_<name>"; the arguments stay as they are, and anything
    else (or a launcher without a python.exe beside it) runs unchanged. Off Windows the run
    itself is checked too, with a stand-in package that prints what it received."""
    venv = tmp_path / "venv"
    scripts = venv / "Scripts"
    scripts.mkdir(parents=True)
    for name in ("arcilogger-core.exe", "arcilogger-db.exe", "ARCILOGGER-API.EXE", "pip.exe"):
        (scripts / name).write_bytes(b"not a program\n")
    (venv / "NoPython").mkdir()
    (venv / "NoPython" / "arcilogger-core.exe").write_bytes(b"not a program\n")
    packages = ""
    if sys.platform == "win32":
        (scripts / "python.exe").write_bytes(b"")  # only its presence is checked here
    else:
        (scripts / "python.exe").symlink_to(os.path.realpath(sys.executable))
        stand_in = tmp_path / "packages" / "arcilogger_core"
        stand_in.mkdir(parents=True)
        (stand_in / "__init__.py").write_text("", encoding="utf-8")
        (stand_in / "__main__.py").write_text(
            "import json, sys\n"
            "print(json.dumps({'argv': sys.argv[1:], 'safe_path': sys.flags.safe_path}))\n",
            encoding="utf-8",
        )
        packages = str(tmp_path / "packages")
    script = write_script(tmp_path / "launchers.ps1", _LAUNCHER_SCRIPT)
    out = tmp_path / "launchers.json"
    result = run_powershell(
        engine, script, "-ModulePath", str(MODULE), "-Folder", str(venv),
        "-Packages", packages, "-OutputPath", str(out),
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    report = read_json(out)
    python = scripts / "python.exe"
    for case, module in (("core", "core"), ("db", "db"), ("api_upper", "api")):
        assert Path(report[case]["file"]) == python, report[case]
        assert report[case]["prefix"] == ["-P", "-m", f"arcilogger_{module}"], report[case]
    assert Path(report["pip"]["file"]) == scripts / "pip.exe"
    assert Path(report["lonely"]["file"]) == venv / "NoPython" / "arcilogger-core.exe"
    assert report["bare"]["file"] == "arcilogger-core.exe"
    assert report["sc"]["file"] == "sc.exe"
    for case in ("pip", "lonely", "bare", "sc"):
        assert report[case]["prefix"] == [], report[case]
    if packages:
        assert json.loads(report["run"]) == {
            "argv": ["--config", "C:\\a b\\arcilogger.toml", "secret", "init"],
            "safe_path": True,
        }
    module = MODULE.read_text(encoding="utf-8-sig")
    for helper in ("Invoke-ArciProcess", "Invoke-ArciExe"):
        assert "Resolve-ArciLauncher -FilePath $FilePath" in _function(module, helper), helper


_ITEM_GONE_SCRIPT = r"""
param([string]$ModulePath, [string]$Folder, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
$module = Import-Module $ModulePath -Force -PassThru
$missing = New-Object System.IO.FileInfo -ArgumentList (Join-Path $Folder 'gone.json')
$missingFolder = New-Object System.IO.DirectoryInfo -ArgumentList (Join-Path $Folder 'gone')
$present = New-Object System.IO.FileInfo -ArgumentList (Join-Path $Folder 'kept.json')
[System.IO.File]::WriteAllText($present.FullName, '{}')
$below = Join-Path $missingFolder.FullName 'inner.json'
$missingBelow = New-Object System.IO.FileInfo -ArgumentList $below
# Made by the test through the \\?\ prefix on Windows; taken from the listing, which keeps
# the trailing dot (a path made from the name would lose it).
$names = @($present.Directory.GetFileSystemInfos())
$listed = @($names | Where-Object { $_.Name -ceq 'dotted.json.' })
if ($listed.Count -ne 1) {
    $shown = @($names | ForEach-Object { "'" + $_.Name + "'" }) -join ', '
    throw ('dotted.json. not listed: {0}' -f $shown)
}
$dotted = $listed[0]
function Get-Record([scriptblock]$Fail) {
    try { & $Fail } catch { return $_ }
    throw 'the stand-in call did not fail'
}
# A Win32 error in a wrapper, as PowerShell's LinkType reports one (the code: 2 file not found,
# 3 path not found, 5 access denied).
function New-Wrapped([int]$Code) {
    $inner = New-Object System.ComponentModel.Win32Exception -ArgumentList $Code
    New-Object System.Management.Automation.RuntimeException -ArgumentList 'stand-in', $inner
}
$readMissing = { [void][System.IO.File]::ReadAllBytes($missing.FullName) }
$listMissing = { [void]$missingFolder.GetFileSystemInfos() }
$getMissing = { Get-Item -LiteralPath $missing.FullName -ErrorAction Stop }
$denied = { throw (New-Object System.UnauthorizedAccessException) }
$wrapped3 = { throw (New-Wrapped 3) }
$cases = @(
    [pscustomobject]@{ name = 'net_file'; target = $missing; call = $readMissing }
    [pscustomobject]@{ name = 'net_folder'; target = $missingFolder; call = $listMissing }
    [pscustomobject]@{ name = 'get_item'; target = $missing; call = $getMissing }
    [pscustomobject]@{ name = 'win32_file'; target = $missing; call = { throw (New-Wrapped 2) } }
    [pscustomobject]@{ name = 'win32_path'; target = $missingFolder; call = $wrapped3 }
    [pscustomobject]@{ name = 'still_there'; target = $present; call = $readMissing }
    [pscustomobject]@{ name = 'below_gone'; target = $missingBelow; call = $readMissing }
    [pscustomobject]@{ name = 'dotted_there'; target = $dotted; call = $readMissing }
    [pscustomobject]@{ name = 'denied'; target = $missing; call = $denied }
    [pscustomobject]@{ name = 'win32_denied'; target = $missing; call = { throw (New-Wrapped 5) } }
)
$out = [ordered]@{}
foreach ($case in $cases) {
    $record = Get-Record $case.call
    $gone = & $module { param($Item, $Record) Test-ArciItemGone $Item $Record } $case.target $record
    $out[$case.name] = [ordered]@{ gone = $gone; error = $record.Exception.GetType().FullName }
}
[System.IO.File]::WriteAllText($OutputPath, (ConvertTo-Json -InputObject $out -Depth 4))
"""


def test_acl_owner_reset_skips_only_an_item_that_is_gone(engine: str, tmp_path: Path) -> None:
    """#170 N2: Test-ArciItemGone, with which the link check and the owner reset of state\\crl
    and state\\renewal skip an item removed since it was listed. A not-found error (a .NET call's
    FileNotFoundException or DirectoryNotFoundException, wrapped in a MethodInvocationException;
    Get-Item's ItemNotFoundException; a wrapped Win32 "file or path not found", as PowerShell's
    LinkType reports it) for an item that is gone: skipped. The same error while the item is
    still there, access denied, or another Win32 error: not skipped, the step stops. Gone means
    that the item's folder no longer lists its exact name (#170, review of round 2): an item in
    a folder that is gone too is gone, and "dotted.json.", still there, is not, though a path
    made from its name loses the trailing dot on Windows (Test-Path would call it gone). On
    Windows the step itself: test_acl_step_skips_an_item_removed_after_its_listing and
    test_acl_step_still_stops_at_an_item_it_cannot_reset."""
    script = write_script(tmp_path / "gone.ps1", _ITEM_GONE_SCRIPT)
    folder, out = tmp_path / "items", tmp_path / "gone.json"
    folder.mkdir()
    made = [_extended(folder, "dotted.json.")]
    try:
        with made[0].open("xb") as dotted:
            dotted.write(b"{}")
        assert "dotted.json." in _names(folder), _names(folder)
        result = run_powershell(
            engine, script, "-ModulePath", str(MODULE), "-Folder", str(folder),
            "-OutputPath", str(out),
        )  # fmt: skip
    finally:
        _remove_extended(made)
    assert result.returncode == 0, result.stdout + result.stderr
    report = read_json(out)
    gone = {name: case["gone"] for name, case in report.items()}
    assert gone == {
        "net_file": True, "net_folder": True, "get_item": True, "win32_file": True,
        "win32_path": True, "still_there": False, "below_gone": True, "dotted_there": False,
        "denied": False, "win32_denied": False,
    }, report  # fmt: skip


def test_acl_owner_reset_checks_vanished_items_where_it_lists_and_resets() -> None:
    """#170 N2: where the link check and the owner reset read an item listed earlier (its
    attributes and link type, its listing, its entries), a not-found error for an item that is
    gone skips it (Test-ArciItemGone) and every other error still throws the take-over error.
    The folder's own reset stays as it was: an error there always stops the step."""
    module = MODULE.read_text("utf-8-sig")
    gone = _function(module, "Test-ArciItemGone")
    for cause in (
        "[System.IO.FileNotFoundException]",
        "[System.IO.DirectoryNotFoundException]",
        "[System.Management.Automation.ItemNotFoundException]",
        "[System.ComponentModel.Win32Exception] -and @(2, 3) -contains $exception.NativeErrorCode",
        "$exception = $exception.InnerException",
    ):
        assert cause in gone, cause
    assert gone.rstrip().endswith("$notFound -and -not (Test-ArciItemListed $Item)")
    # Gone is confirmed by the folder's listing, never by a path made from the name.
    listed = _function(module, "Test-ArciItemListed")
    code = [line for line in (gone + listed).splitlines() if not line.lstrip().startswith("#")]
    assert not [line for line in code if "Test-Path" in line], code
    assert "foreach ($listed in @($folder.GetFileSystemInfos())) { $listed.Name }" in listed
    assert "catch { return (-not (Test-ArciItemGone $folder $_)) }" in listed
    assert listed.rstrip().endswith("$names -contains $Item.Name")
    check = _function(module, "Confirm-ArciNoLink")
    assert check.count("Test-ArciItemGone $checked $_") == 2
    assert "if (Test-ArciItemGone $checked $_) { continue }\n" in check
    entry = _function(module, "Set-ArciAclEntry")
    below = "if (-not (Test-ArciItemGone $Folder $_)) { throw (Get-TakeOverError $Folder $_) }"
    assert entry.count(below) == 1
    child = (
        "        catch {\n"
        "            # Removed since the listing: skipped, and what was below it with it.\n"
        "            if (Test-ArciItemGone $child $_) { continue }\n"
        "            throw (Get-TakeOverError $child $_)\n"
        "        }\n"
    )
    assert entry.count(child) == 1
    assert entry.index("Set-ArciAccessControl -Item $child") < entry.index(child)
    assert "if ($ResetOwner) { throw (Get-TakeOverError $item $_) }" in entry
    assert entry[entry.index("#>") :].count("Test-ArciItemGone") == 2


_NAME_CHECK_SCRIPT = r"""
param([string]$ModulePath, [string]$Folder, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Import-Module $ModulePath -Force
# Each item as the listing gives it (a path made from the name would lose a trailing dot).
$out = @()
$folderItem = New-Object System.IO.DirectoryInfo -ArgumentList $Folder
foreach ($item in @($folderItem.GetFileSystemInfos())) {
    $failure = $null
    try { Confirm-ArciNoLink -Item $item -Folder $Folder }
    catch { $failure = [string]$_.Exception.Message }
    $out += [pscustomobject]@{ name = $item.Name; failure = $failure }
}
[System.IO.File]::WriteAllText($OutputPath, (ConvertTo-Json -InputObject @($out) -Depth 4))
"""


def test_acl_link_check_stops_at_a_name_windows_cannot_open_by_its_path(
    engine: str, tmp_path: Path
) -> None:
    """#170, review of round 2: a name that ends in a dot or a space, which Windows drops from a
    path, or that is a device name (NUL, also with an extension), made through the \\\\?\\
    prefix, stops the link check of state\\crl and state\\renewal with its own error: its path
    opens another item or none, so its link type and its entries cannot be read. Names that
    only look alike pass. On Windows the step itself:
    test_acl_step_stops_at_a_name_windows_cannot_open_by_its_path."""
    script = write_script(tmp_path / "names.ps1", _NAME_CHECK_SCRIPT)
    folder, out = tmp_path / "names", tmp_path / "names.json"
    folder.mkdir()
    # One of each kind (answer 5 on #170): a trailing dot, a trailing space, and every device
    # name, bare or with an extension.
    stopped = [
        "renewal.lock.", "old ", "CON", "prn.txt", "AUX .txt", "NUL", "NUL.txt", "nul.json",
        "COM1", "COM9", "com\u00b9.log", "LPT1", "lpt9.log", "CONIN$", "conout$.txt",
    ]  # fmt: skip
    passed = [
        "renewal.json", "NULL", "console.log", "COM10", "COM", "LPT", "AUXILIARY.txt",
        "CONIN", ".abcdefgh.tmp", "a. b",
    ]  # fmt: skip
    made: list[Path] = []
    try:
        for name in [*stopped, *passed]:
            made.append(_extended(folder, name))
            if name == "old ":
                made[-1].mkdir()
            else:
                made[-1].touch(exist_ok=False)
        assert _names(folder) == sorted([*stopped, *passed]), _names(folder)
        result = run_powershell(
            engine, script, "-ModulePath", str(MODULE), "-Folder", str(folder),
            "-OutputPath", str(out),
        )  # fmt: skip
    finally:
        _remove_extended(made)
    assert result.returncode == 0, result.stdout + result.stderr
    report = {case["name"]: case["failure"] for case in read_json(out)}
    assert sorted(report) == sorted([*stopped, *passed]), report
    for name in stopped:
        failure = report[name]
        assert failure, (name, report)
        assert _UNOPENABLE_NAME in failure, (name, report)
        assert failure.endswith(os.sep + name), (name, report)
    assert {name: report[name] for name in passed} == dict.fromkeys(passed), report


def test_acl_link_check_reads_nothing_of_a_name_windows_cannot_open() -> None:
    """The name check comes first in Confirm-ArciNoLink, before the attributes and the link type
    are read and before a folder is listed, and its error is its own (not the take-over error,
    whose takeown remedy would not help), Turkish first with English beside it."""
    check = _function(MODULE.read_text("utf-8-sig"), "Confirm-ArciNoLink")
    name_check = (
        "if ($checked.Name -match '[. ]$' -or $checked.Name -match"
        " '^(CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³]|CONIN\\$|CONOUT\\$) *(\\.|$)') {\n"
        '            throw ("Korunan durum klasöründe'
    )
    assert check.count(name_check) == 1
    for read in ("$checked.Attributes", "$checked.LinkType", "$checked.GetFileSystemInfos()"):
        assert check.index(name_check) < check.index(read), read
    error = check[check.index(name_check) :].split("\n")[1]
    assert error.index("Korunan durum") < error.index(_UNOPENABLE_NAME) < error.index("-f $checked")
    assert "takeown" not in error


def test_acl_script_help_lists_every_state_folder_of_the_plan() -> None:
    """Answer to Q11 on #158: the rights table of Set-ArciVaultAcl.ps1's help has a row for
    every folder of Get-ArciAclPlan under state, state\\requests too, and the state row names
    ArciAdmin's read, as the plan gives it."""
    plan = _function(MODULE.read_text("utf-8-sig"), "Get-ArciAclPlan")
    folders = re.findall(r"\(\$DataRoot \+ \$p \+ 'state' \+ \$p \+ '(\w+)'\)", plan)
    assert {"crl", "renewal", "requests"} <= set(folders)
    help_text = _between(
        (WINDOWS / "scripts" / "Set-ArciVaultAcl.ps1").read_text("utf-8-sig"),
        ".DESCRIPTION",
        ".PARAMETER",
    )
    table = help_text.split("\n\n")[1].split("\n")[2:]
    rows: dict[str, str] = {}
    folder = ""
    for line in table:
        if line[:42].strip():
            folder = line[:42].strip()
            rows[folder] = line[42:]
        else:
            rows[folder] += " " + line[42:]
    named = " ".join(rows)
    for name in folders:
        assert re.search(rf"\\{name}\b", named), f"state\\{name} has no row"
    state = _between(plan, "(New-Entry ($DataRoot + $p + 'state') ", "\n        (New-Entry")
    assert "'NT SERVICE\\ArciAdmin' -Rights $read" in state
    assert "ArciAdmin read" in rows["<data>\\state"]
    requests = _between(plan, "+ $p + 'requests') ", "\n        (New-Entry")
    assert "'NT SERVICE\\ArciAdmin' -Rights $requestWriter" in requests
    assert "-Rights $modify" in requests
    assert "ArciAdmin read, create and write" in rows["<data>\\state\\requests"]
    assert "LOCAL SERVICE modify" in rows["<data>\\state\\requests"]


#: FileSystemRights bits (System.Security.AccessControl) of the names the ACL plan uses.
FILE_RIGHTS = {
    "ReadData": 0x1, "ListDirectory": 0x1, "WriteData": 0x2, "CreateFiles": 0x2,
    "AppendData": 0x4, "CreateDirectories": 0x4, "ReadExtendedAttributes": 0x8,
    "WriteExtendedAttributes": 0x10, "ExecuteFile": 0x20, "Traverse": 0x20,
    "ReadAttributes": 0x80, "WriteAttributes": 0x100, "Delete": 0x10000,
    "ReadPermissions": 0x20000, "Read": 0x20089, "ReadAndExecute": 0x200A9,
}  # fmt: skip
#: What opening a file for reading asks for (FILE_GENERIC_READ without SYNCHRONIZE, which .NET
#: adds to every allow entry): Python's open() and Path.read_bytes() ask for all of it.
GENERIC_READ_BITS = 0x20089


def _mask(rights: str) -> int:
    mask = 0
    for name in rights.split(","):
        mask |= FILE_RIGHTS[name.strip()]
    return mask


def test_the_api_can_read_back_the_uploads_it_writes(engine: str, tmp_path: Path) -> None:
    """A root certificate or a Zamane client sent from the browser is written into
    admin\\inbox\\uploads and read back for its preview (``Channel.stage_upload``). With only
    ReadData and ReadAttributes on the inbox, Windows refused that read ("access denied") and the
    upload ended in a 500 on the real installation: the API's entry must hold every bit of a
    read."""
    entries = _plan_by_path(_acl_plan(engine, tmp_path), tmp_path)
    api = service_sid("ArciApi")
    ((rights, scope),) = _grants(entries["programdata/admin/inbox"], api)
    assert scope == "all"  # files in inbox\uploads inherit it
    assert _mask(rights) & GENERIC_READ_BITS == GENERIC_READ_BITS, rights
    before = _mask("CreateFiles, WriteData, ReadData, ReadAttributes, ListDirectory")
    assert before & GENERIC_READ_BITS != GENERIC_READ_BITS  # the entry before this fix


def test_acl_plan_keeps_the_api_and_the_tasks_out_of_the_configuration(
    engine: str, tmp_path: Path
) -> None:
    """ArciApi writes the inbox and nothing of the configuration, secret.key, secrets.json or
    zamane\\; each private key is readable by its one service; LOCAL SERVICE reads the public
    keys, the policy and jars.json and works in state\\requests, never in the staging folder."""
    entries = _plan_by_path(_acl_plan(engine, tmp_path), tmp_path)
    api, worker, tasks = (
        service_sid("ArciApi"),
        service_sid("ArciWorker"),
        WELL_KNOWN["local_service"],
    )
    assert _writes(entries, api) == {
        "programdata/admin/inbox", "data/spool/_audit", "data/exports", "data/logs",
    }  # fmt: skip
    inbox = _grants(entries["programdata/admin/inbox"], api)
    assert inbox == {("CreateFiles, WriteData, Read", "all")}
    for path, readers in (
        ("programdata/admin/keys/agent-ed25519.key", {AGENT}),
        ("programdata/admin/keys/api-ed25519.key", {api}),
        ("programdata/admin/keys/keys.json", {AGENT, api, tasks}),
        ("programdata/admin/keys", set()),
        ("programdata/admin/policy.json", {AGENT, api, worker, tasks}),
    ):
        owners = {WELL_KNOWN["system"], WELL_KNOWN["admins"]}
        assert {ace["Sid"] for ace in entries[path]["Aces"]} - owners == readers, path
    assert _granted(entries, api).keys() >= {
        "programdata/admin", "programdata/admin/status", "programdata/admin/journal",
        "programdata/admin/system", "programdata/zamane/web", "programdata/zamane/approved",
    }  # fmt: skip
    for hidden in ("work", "pending", "state", "versions"):
        assert not _grants(entries[f"programdata/admin/{hidden}"], api), hidden
    assert not _grants(entries["data/state/requests"], api)
    assert not _grants(entries["programdata/install"], api)
    assert set(_granted(entries, worker)) >= {
        "programdata/admin", "programdata/admin/status", "programdata/admin/journal",
        "programdata/admin/system",
    }  # fmt: skip
    assert _grants(entries["data/state/requests"], tasks) == {("Modify", "all")}
    assert _grants(entries["programdata/admin/system"], tasks) == {("ReadAndExecute", "all")}
    assert _grants(entries["programdata/zamane/approved"], tasks) == {("ReadAndExecute", "all")}
    staging = {ace["Sid"] for ace in entries["programdata/zamane/web"]["Aces"]}
    assert staging == {WELL_KNOWN["system"], WELL_KNOWN["admins"], AGENT, api}, "no task right"
    for path in ("programdata/install", "programdata/zamane/web", "programdata/admin/keys"):
        assert not _grants(entries[path], tasks), path
    for sid in (api, worker, tasks):
        assert _grants(entries["programdata/admin"], sid) == {(LIST_ONLY, "this folder")}


_ACE_FLAGS_SCRIPT = r"""
param([string]$ModulePath, [string]$Root, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Import-Module $ModulePath -Force
$plan = Get-ArciAclPlan -DataRoot (Join-Path $Root 'data') `
    -ProgramDataDir (Join-Path $Root 'programdata') -InstallDir (Join-Path $Root 'program')
$out = @(foreach ($entry in $plan) {
        foreach ($ace in $entry.Aces) {
            $flags = Get-ArciAceFlags -Kind $entry.Kind -Ace $ace
            [pscustomobject]@{
                path = $entry.Path; sid = $ace.Sid; rights = $ace.Rights
                inheritance = $flags.Inheritance; propagation = $flags.Propagation
            }
        }
    })
[System.IO.File]::WriteAllText($OutputPath, (ConvertTo-Json -InputObject $out -Depth 4))
"""


def test_acl_entries_become_the_windows_inheritance_flags(engine: str, tmp_path: Path) -> None:
    """What Set-ArciAclEntry writes (Get-ArciAceFlags): CREATOR OWNER's Delete reaches the files
    of the configuration folder only (ObjectInherit, InheritOnly, NoPropagateInherit: without
    the last one it would reach the files of every sub-folder, secret.key's folder included),
    a file entry inherits nothing, the worker's list right reaches folders only."""
    output = tmp_path / "flags.json"
    script = write_script(tmp_path / "flags.ps1", _ACE_FLAGS_SCRIPT)
    result = run_powershell(
        engine,
        script,
        "-ModulePath",
        str(MODULE),
        "-Root",
        str(tmp_path),
        "-OutputPath",
        str(output),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    flags = {
        (
            Path(item["path"].replace("\\", "/")).relative_to(tmp_path).as_posix(),
            item["sid"],
            item["rights"],
        ): (
            item["inheritance"],
            item["propagation"],
        )
        for item in read_json(output)
    }
    assert flags[("programdata", CREATOR_OWNER, "Delete")] == (
        "ObjectInherit",
        "InheritOnly, NoPropagateInherit",
    )
    assert flags[("programdata/kamusm-roots", CREATOR_OWNER, "Delete")] == (
        "ObjectInherit",
        "InheritOnly",
    )
    assert flags[("programdata/admin/inbox", CREATOR_OWNER, "Delete")] == (
        "ContainerInherit, ObjectInherit",
        "InheritOnly",
    )
    assert flags[("programdata", AGENT, "CreateFiles")] == ("None", "None")
    assert flags[("programdata/arcilogger.toml", AGENT, "Modify")] == ("None", "None")
    assert flags[("data/spool", service_sid("ArciWorker"), LIST_ONLY)] == (
        "ContainerInherit",
        "None",
    )
    assert flags[("programdata/admin/inbox", AGENT, "Modify")] == (
        "ContainerInherit, ObjectInherit",
        "None",
    )


_ACL_PIPELINE_SCRIPT = r"""
param([string]$ModulePath, [string]$Root, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Import-Module $ModulePath -Force
$parameters = @{
    DataRoot = (Join-Path $Root 'data'); ProgramDataDir = (Join-Path $Root 'programdata')
    InstallDir = (Join-Path $Root 'program')
}
function Get-Shape($Object) {
    $pathType = $(if ($null -eq $Object.Path) { $null } else { $Object.Path.GetType().FullName })
    [ordered]@{ type = $Object.GetType().FullName; path_type = $pathType; path = $Object.Path }
}
$config = Join-Path $parameters.ProgramDataDir 'arcilogger.toml'
$assigned = Get-ArciAclPlan @parameters
$out = [ordered]@{
    # As Restore-ConfigFileAccess uses it: straight into the pipeline.
    piped = @(Get-ArciAclPlan @parameters | ForEach-Object { Get-Shape $_ })
    selected = @(Get-ArciAclPlan @parameters | Where-Object { $_.Path -eq $config } |
            ForEach-Object { Get-Shape $_ })
    # As Invoke-AdminSteps and Set-ArciVaultAcl.ps1 use it: assigned first.
    assigned = @(foreach ($entry in $assigned) { Get-Shape $entry })
    config = $config
}
[System.IO.File]::WriteAllText($OutputPath, (ConvertTo-Json -InputObject $out -Depth 4))
"""


def test_acl_plan_goes_down_the_pipeline_one_entry_with_one_path_at_a_time(
    engine: str, tmp_path: Path
) -> None:
    """Get-ArciAclPlan | Where-Object selects plan entries. Written as one array (``, $entries``)
    the pipeline carried the whole plan as a single object: $_.Path was every path, the -eq
    filter let the plan through, and Set-ArciAclEntry's Get-Item returned an array (the first
    real installation stopped in Restore-ConfigFileAccess: "Cannot convert System.Object[] to
    System.IO.FileSystemInfo"). Every entry has one path, and no path has two entries."""
    output = tmp_path / "pipeline.json"
    script = write_script(tmp_path / "pipeline.ps1", _ACL_PIPELINE_SCRIPT)
    result = run_powershell(
        engine, script, "-ModulePath", str(MODULE), "-Root", str(tmp_path),
        "-OutputPath", str(output),
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    shapes = read_json(output)
    piped = shapes["piped"]
    assert len(piped) > 30, "one pipeline object per entry, not the plan as one object"
    assert piped == shapes["assigned"], "the same entries however the plan is taken"
    for shape in piped:
        assert shape["type"] == "System.Management.Automation.PSCustomObject", shape
        assert shape["path_type"] == "System.String", shape
    paths = [shape["path"] for shape in piped]
    assert len(set(paths)) == len(paths), "one entry per path"
    assert shapes["selected"] == [
        {"type": "System.Management.Automation.PSCustomObject", "path_type": "System.String",
         "path": shapes["config"]},
    ]  # fmt: skip


_CONFIG_FILE_ACCESS_SCRIPT = r"""
param([string]$Installer, [string]$Base, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
$programData = [System.IO.Path]::Combine($Base, 'programdata', 'ARCILOGGER')
$dataRoot = [System.IO.Path]::Combine($Base, 'data', 'ARCILOGGER')
[void](New-Item -ItemType Directory -Path (Join-Path $programData 'install') -Force)
. $Installer -InstallDir ([System.IO.Path]::Combine($Base, 'program', 'ARCILOGGER')) `
    -ProgramDataDir $programData -DataRoot $dataRoot -BundleRoot (Join-Path $Base 'bundle') `
    -SkipFirewall -SkipTimeSetup
# The two files a "secret set" has just replaced, on Windows (elsewhere the function returns).
[System.IO.File]::WriteAllText($ConfigPath, '')
[System.IO.File]::WriteAllText($SecretsFile, '{}')
function Test-ArciWindows { $true }
# The real Set-ArciAclEntry hands what Get-Item returns for the entry's path to
# Get-ArciAccessControl, whose -Item is a [System.IO.FileSystemInfo]: the same two steps, without
# the Windows ACL calls. An entry with more than one path fails here as it did on Windows.
function Get-BoundItem {
    param([Parameter(Mandatory = $true)][System.IO.FileSystemInfo]$Item)
    $Item
}
$script:Applied = New-Object System.Collections.Generic.List[object]
function Set-ArciAclEntry {
    param([Parameter(Mandatory = $true)]$Entry)
    $item = Get-BoundItem -Item (Get-Item -LiteralPath $Entry.Path -Force)
    $aces = @($Entry.Aces | ForEach-Object { [ordered]@{ sid = $_.Sid; rights = $_.Rights } })
    $script:Applied.Add([ordered]@{
            path = $Entry.Path; path_type = $Entry.Path.GetType().FullName; item = $item.FullName
            kind = $Entry.Kind; aces = $aces
        })
}
Restore-ConfigFileAccess
$out = [ordered]@{
    config = $ConfigPath; secrets = $SecretsFile; applied = $script:Applied.ToArray()
}
[System.IO.File]::WriteAllText($OutputPath, (ConvertTo-Json -InputObject $out -Depth 5))
"""


def test_config_file_access_is_restored_one_file_at_a_time(engine: str, tmp_path: Path) -> None:
    """Restore-ConfigFileAccess (after "secret set" replaced secrets.json) applies exactly the
    plan's two file entries, arcilogger.toml and secrets.json with ArciAdmin's Modify, each as
    one entry with one path (the real installation's dot-sourced function; only the Windows ACL
    calls are left out)."""
    output = tmp_path / "access.json"
    script = write_script(tmp_path / "access.ps1", _CONFIG_FILE_ACCESS_SCRIPT)
    base = tmp_path / "base"
    base.mkdir()
    result = run_powershell(
        engine, script, "-Installer", str(INSTALL_SCRIPT), "-Base", str(base),
        "-OutputPath", str(output),
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    document = read_json(output)
    assert [entry["path"] for entry in document["applied"]] == [
        document["config"],
        document["secrets"],
    ]
    for entry in document["applied"]:
        assert entry["path_type"] == "System.String", entry
        assert entry["item"] == entry["path"]
        assert entry["kind"] == "File"
        assert entry["aces"] == [{"sid": AGENT, "rights": "Modify"}]


_POLICY_SCRIPT = r"""
param([string]$ModulePath, [string]$Folder, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Import-Module $ModulePath -Force
$java = 'D:\Tools\java\bin\java.exe'
$trusted = @(
    [pscustomobject]@{ path = $java; sha256 = ('A' * 64); argv = @($java, '-Xmx256m') },
    [pscustomobject]@{ path = 'E:\pg\bin\pg_dump.exe'; sha256 = ('b' * 64); argv = $null }
)
Write-ArciUtf8File -Path (Join-Path $Folder 'default.json') -Text (New-ArciAdminPolicy)
$custom = New-ArciAdminPolicy -Enabled $false -SourceNetwork @('172.20.0.0/16', '10.0.0.1') `
    -HoldHours 2 -JarHoldHours 48 -TrustedExecutable $trusted -WrittenAt '2026-10-25T10:00:00+03:00'
Write-ArciUtf8File -Path (Join-Path $Folder 'custom.json') -Text $custom
$refused = $null
try { [void](New-ArciAdminPolicy -SourceNetwork @('172.20.0.1/16')) }
catch { $refused = $_.Exception.Message }
$read = [ordered]@{}
foreach ($file in Get-ChildItem -LiteralPath $Folder -Filter '*.json' | Sort-Object Name) {
    $policy = Read-ArciAdminPolicy -Path $file.FullName
    $read[$file.Name] = [ordered]@{
        valid = $policy.Valid; enabled = $policy.Enabled; problem = $policy.Problem
        sha256 = $policy.Sha256; source_networks = @($policy.SourceNetworks)
        hold_hours = $policy.HoldHours; jar_hold_hours = $policy.JarHoldHours
        executable_roots = @($policy.ExecutableRoots); trusted = @($policy.TrustedExecutables).Count
    }
}
$missing = Read-ArciAdminPolicy -Path (Join-Path $Folder 'none.json')
$report = [ordered]@{
    refused = $refused; read = $read
    missing = [ordered]@{
        exists = $missing.Exists; valid = $missing.Valid; enabled = $missing.Enabled
    }
}
[System.IO.File]::WriteAllText($OutputPath, ($report | ConvertTo-Json -Depth 5))
"""


def _policy_document(**changes: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "schema": "arcilogger.admin-policy/1", "enabled": True,
        "source_networks": ["172.16.0.0/12"], "min_prefix_v4": 16, "max_sources": 500,
        "hold_hours": 0, "jar_hold_hours": 24, "executable_roots": ["C:\\Program Files"],
        "trusted_executables": [], "tsa_test_per_day": 3,
        "written_at": "2026-10-25T10:00:00+03:00", "written_by": "installer",
    }  # fmt: skip
    for key, value in changes.items():
        if value is None:
            document.pop(key)
        else:
            document[key] = value
    return document


#: policy.json files the installer's reader must judge as arcilogger_core.admin.contract does.
POLICY_SAMPLES: dict[str, bytes] = {
    "ok-hand-edited.json": json.dumps(_policy_document(max_sources=50)).encode(),
    "extra-key.json": json.dumps(_policy_document(comment="x")).encode(),
    "float.json": json.dumps(_policy_document())
    .replace('"hold_hours": 0', '"hold_hours": 1.5')
    .encode(),
    "bom.json": BOM + json.dumps(_policy_document()).encode(),
    "range.json": json.dumps(_policy_document(min_prefix_v4=40)).encode(),
    "host-bits.json": json.dumps(_policy_document(source_networks=["172.16.0.1/12"])).encode(),
    "no-writer.json": json.dumps(_policy_document(written_by=None)).encode(),
    "schema.json": json.dumps(_policy_document(schema="arcilogger.admin-policy/2")).encode(),
    "no-schema.json": json.dumps(_policy_document(schema=None)).encode(),
    "bad-sha.json": json.dumps(
        _policy_document(trusted_executables=[{"path": "D:\\java.exe", "sha256": "abc"}])
    ).encode(),
    "string-bool.json": json.dumps(_policy_document(enabled="true")).encode(),
    "jar-hold-zero.json": json.dumps(_policy_document(jar_hold_hours=0)).encode(),
    "naive-time.json": json.dumps(_policy_document(written_at="2026-10-25T10:00:00")).encode(),
    "not-json.json": b"{enabled: true",
}


def test_admin_policy_is_written_and_read_as_the_core_reads_it(engine: str, tmp_path: Path) -> None:
    """New-ArciAdminPolicy writes what arcilogger_core.admin.contract.AdminPolicy accepts
    strictly (contract 2.4.1); Read-ArciAdminPolicy (ApplySystem, the installer) judges every
    file as the core does, and a missing or invalid file means browser administration off."""
    folder = tmp_path / "policies"
    folder.mkdir()
    for name, data in POLICY_SAMPLES.items():
        (folder / name).write_bytes(data)
    output = tmp_path / "policy-report.json"
    script = write_script(tmp_path / "policy.ps1", _POLICY_SCRIPT)
    result = run_powershell(
        engine,
        script,
        "-ModulePath",
        str(MODULE),
        "-Folder",
        str(folder),
        "-OutputPath",
        str(output),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = read_json(output)
    default = parse_document(AdminPolicy, (folder / "default.json").read_bytes())
    assert default.enabled is True
    assert default.source_networks == ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    assert (default.hold_hours, default.jar_hold_hours, default.min_prefix_v4) == (0, 24, 16)
    assert default.executable_roots == ("C:\\Program Files", "C:\\Program Files (x86)")
    assert default.trusted_executables == ()
    assert default.written_by == "installer"
    assert default.written_at.utcoffset() is not None
    custom = parse_document(AdminPolicy, (folder / "custom.json").read_bytes())
    assert custom.enabled is False
    assert custom.source_networks == ("172.20.0.0/16", "10.0.0.1/32")
    assert (custom.hold_hours, custom.jar_hold_hours) == (2, 48)
    java, dump = custom.trusted_executables
    assert java.sha256 == "a" * 64, "lower case, as the core compares it"
    assert java.argv == ("D:\\Tools\\java\\bin\\java.exe", "-Xmx256m")
    assert dump.argv is None
    assert "-SourceNetwork '172.20.0.1/16'" in report["refused"]
    for name in ["default.json", "custom.json", *POLICY_SAMPLES]:
        data = (folder / name).read_bytes()
        try:
            parse_document(AdminPolicy, data)
            valid = True
        except DocumentError:
            valid = False
        seen = report["read"][name]
        assert seen["valid"] is valid, (name, seen["problem"])
        assert seen["sha256"] == sha256_bytes(data), name
        if not valid:
            assert seen["enabled"] is False, "an invalid file switches the administration off"
            assert seen["source_networks"] == ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
    assert report["read"]["custom.json"]["enabled"] is False
    assert report["read"]["custom.json"]["trusted"] == 2
    assert report["read"]["ok-hand-edited.json"]["valid"] is True
    assert report["missing"] == {"exists": False, "valid": False, "enabled": False}


_EVENT_SOURCE_SCRIPT = r"""
param([string]$ModulePath, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Import-Module $ModulePath -Force
$calls = New-Object System.Collections.Generic.List[string]
function New-FakeEventLog([bool]$Exists, [string]$Log) {
    @{
        Exists = { param($Source) $calls.Add("exists $Source"); $Exists }.GetNewClosure()
        LogOf  = { param($Source) $Log }.GetNewClosure()
        Create = { param($Source, $LogName) $calls.Add("create $Source $LogName") }
        Delete = { param($Source) $calls.Add("delete $Source") }
        Write  = { param($Source, $Message, $Level, $Id) $calls.Add("write $Source $Id $Level") }
    }
}
$results = [ordered]@{}
$results['new'] = Register-ArciEventSource -EventLog (New-FakeEventLog $false $null)
$results['present'] = Register-ArciEventSource -EventLog (New-FakeEventLog $true 'Application')
$results['moved'] = Register-ArciEventSource -EventLog (New-FakeEventLog $true 'System')
$results['removed'] = Unregister-ArciEventSource -EventLog (New-FakeEventLog $true 'Application')
$results['absent'] = Unregister-ArciEventSource -EventLog (New-FakeEventLog $false $null)
$present = New-FakeEventLog $true 'Application'
$results['written'] = Write-ArciEvent -Id 4106 -Level 'Error' -Message 'x' -EventLog $present
$broken = New-FakeEventLog $false $null
$broken['Write'] = { param($Source, $Message, $Level, $Id) throw 'source not registered' }
$results['not written'] = Write-ArciEvent -Id 4106 -Message 'x' -EventLog $broken
$report = [ordered]@{ results = $results; calls = $calls.ToArray() }
[System.IO.File]::WriteAllText($OutputPath, ($report | ConvertTo-Json -Depth 4))
"""


def test_event_source_is_registered_and_removed_idempotently(engine: str, tmp_path: Path) -> None:
    """Register-ArciEventSource / Unregister-ArciEventSource (contract 2.16) against a fake
    System.Diagnostics.EventLog: ARCILOGGER-Admin for the Application log, created once, moved
    from another log, removed by -Uninstall; Write-ArciEvent never fails its caller."""
    output = tmp_path / "events.json"
    script = write_script(tmp_path / "events.ps1", _EVENT_SOURCE_SCRIPT)
    result = run_powershell(engine, script, "-ModulePath", str(MODULE), "-OutputPath", str(output))
    assert result.returncode == 0, result.stdout + result.stderr
    report = read_json(output)
    assert report["results"] == {
        "new": "created", "present": "present", "moved": "moved", "removed": "removed",
        "absent": "absent", "written": True, "not written": False,
    }  # fmt: skip
    assert report["calls"] == [
        "exists ARCILOGGER-Admin", "create ARCILOGGER-Admin Application",
        "exists ARCILOGGER-Admin",
        "exists ARCILOGGER-Admin", "delete ARCILOGGER-Admin", "create ARCILOGGER-Admin Application",
        "exists ARCILOGGER-Admin", "delete ARCILOGGER-Admin",
        "exists ARCILOGGER-Admin",
        "write ARCILOGGER-Admin 4106 Error",
    ]  # fmt: skip
    module = MODULE.read_text(encoding="utf-8-sig")
    assert "[System.Diagnostics.EventLog]::CreateEventSource($Source, $LogName)" in module
    assert "$script:ArciEventSource = 'ARCILOGGER-Admin'" in module


_ADMIN_HELPERS_SCRIPT = r"""
param([string]$ModulePath, [string]$Root, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
Import-Module $ModulePath -Force
$out = [ordered]@{}
# -InheritOnly: the entry is for what is created below only; -Files: files inherit it (OI).
function Rule(
    [string]$Sid, [int64]$Rights, [bool]$Allow = $true, [switch]$InheritOnly, [switch]$Files
) {
    [pscustomobject]@{
        Sid = $Sid; Rights = $Rights; Allow = $Allow; InheritOnly = [bool]$InheritOnly
        ObjectInherit = [bool]$Files
    }
}
function Fact([string]$Path, [string]$Owner, [object[]]$Rules) {
    [pscustomobject]@{ Path = $Path; Owner = $Owner; Rules = @($Rules) }
}
$users = 'S-1-5-32-545'
$authenticated = 'S-1-5-11'
$facts = @(
    (Fact 'D:\Tools\java\bin\java.exe' 'S-1-5-32-544' @(
            (Rule $users 0x1200a9), (Rule 'S-1-3-0' 0x1f01ff))),
    (Fact 'D:\Tools\java\bin' 'S-1-5-18' @(
            (Rule $users 0x1301bf $false),
            (Rule $authenticated 0x1301bf -InheritOnly -Files),
            (Rule 'S-1-5-32-546' 0x1301bf -InheritOnly))),
    (Fact 'D:\Tools\java' 'S-1-5-21-1-2-3-1001' @()),
    (Fact 'D:\Tools' 'S-1-5-32-544' @(
            (Rule $authenticated 0x4), (Rule $authenticated 0x2), (Rule 'S-1-5-32-547' 0x40))),
    (Fact 'D:\' 'S-1-5-18' @(
            (Rule $users 0x10000000), (Rule $authenticated 0x1301bf -InheritOnly -Files)))
)
$writers = Get-ArciUnsafeWriters -Facts $facts
$out['writers'] = @($writers)
$installer = 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
$rules = @((Rule 'S-1-5-18' 0x1f01ff), (Rule $users 0x1200a9), (Rule 'S-1-15-2-1' 0x1200a9))
$java = 'C:\Program Files\Java\bin\java.exe'
$writers = Get-ArciUnsafeWriters -Facts @((Fact $java $installer $rules))
$out['trusted'] = @($writers)
# The default rights of C:\ and C:\Program Files on Windows 10, 11 and Server 2016+ (icacls),
# with a JDK an installer put below Program Files: they inherit from it.
$admins = 'S-1-5-32-544'
$system = 'S-1-5-18'
$packages = 'S-1-15-2-1'
$restricted = 'S-1-15-2-2'
$readExecute = 0x1200a9
$genericReadExecute = -1610612736   # GENERIC_READ | GENERIC_EXECUTE (0xA0000000)
$driveRoot = @(
    (Rule $admins 0x1f01ff), (Rule $system 0x1f01ff), (Rule $users $readExecute),
    (Rule $authenticated 0x1301bf -InheritOnly -Files), (Rule $authenticated 0x4))
$programFiles = @(
    (Rule $installer 0x1f01ff), (Rule $installer 0x10000000 -InheritOnly),
    (Rule $system 0x1301bf), (Rule $system 0x10000000 -InheritOnly -Files),
    (Rule $admins 0x1301bf), (Rule $admins 0x10000000 -InheritOnly -Files),
    (Rule $users $readExecute), (Rule $users $genericReadExecute -InheritOnly -Files),
    (Rule 'S-1-3-0' 0x10000000 -InheritOnly -Files),
    (Rule $packages $readExecute), (Rule $packages $genericReadExecute -InheritOnly -Files),
    (Rule $restricted $readExecute), (Rule $restricted $genericReadExecute -InheritOnly -Files))
$below = @(
    (Rule $installer 0x1f01ff), (Rule $installer 0x10000000 -InheritOnly),
    (Rule $system 0x1f01ff), (Rule $system 0x10000000 -InheritOnly -Files),
    (Rule $admins 0x1f01ff), (Rule $admins 0x10000000 -InheritOnly -Files),
    (Rule $users $readExecute), (Rule $users $genericReadExecute -InheritOnly -Files),
    (Rule 'S-1-3-0' 0x10000000 -InheritOnly -Files),
    (Rule $packages $readExecute), (Rule $packages $genericReadExecute -InheritOnly -Files),
    (Rule $restricted $readExecute), (Rule $restricted $genericReadExecute -InheritOnly -Files))
$file = @((Rule $system 0x1f01ff), (Rule $admins 0x1f01ff), (Rule $users $readExecute),
    (Rule $packages $readExecute), (Rule $restricted $readExecute))
$jdk = 'C:\Program Files\Eclipse Adoptium\jdk-21'
$writers = Get-ArciUnsafeWriters -Facts @(
    (Fact "$jdk\bin\java.exe" $admins $file), (Fact "$jdk\bin" $admins $below),
    (Fact $jdk $admins $below), (Fact 'C:\Program Files\Eclipse Adoptium' $admins $below),
    (Fact 'C:\Program Files' $installer $programFiles), (Fact 'C:\' $installer $driveRoot))
$out['stock'] = @($writers)
# A program in a folder of its own on C:\: the folder inherits C:\'s Modify for Authenticated Users.
$inherited = @((Rule $authenticated 0x1301bf -Files), (Rule $admins 0x1f01ff))
$writers = Get-ArciUnsafeWriters -Facts @(
    (Fact 'C:\Tools\java.exe' $admins @((Rule $authenticated 0x1301bf))),
    (Fact 'C:\Tools' $admins $inherited), (Fact 'C:\' $installer $driveRoot))
$out['tools on the system drive'] = @($writers)

function Tsa([string[]]$Java) { [pscustomobject]@{ tsa = [pscustomobject]@{ java = $Java } } }
$config = [pscustomobject]@{
    tsa    = [pscustomobject]@{
        java = @('D:\Tools\java\bin\java.exe', '-Xmx256m'); zamane_jar = 'D:\Kamu SM\zamane.jar'
    }
    backup = [pscustomobject]@{
        pg_dump    = 'C:\Program Files\PostgreSQL\17\bin\pg_dump.exe'
        pg_restore = 'E:\pg\bin\pg_restore.exe'
    }
}
$records = [ordered]@{}
foreach ($case in @(
        @('configured', $config),
        @('bare', (Tsa @('java'))),
        @('bare with an argument', (Tsa @('java', '-Xmx256m'))),
        @('below the roots', (Tsa @('C:/Program Files/Eclipse Adoptium/jdk-8/bin/java.exe'))),
        @('outside the roots', (Tsa @('D:\jdk\bin\java.exe'))),
        @('no configuration', $null))) {
    $found = Get-ArciExecutableRecords -Config $case[1]
    $records[$case[0]] = @($found)
}
$out['records'] = $records

$zamane = 'C:\ProgramData\ARCILOGGER\zamane'
$sha = 'a1' * 32
$other = 'b2' * 32
$outside = 'D:\Kamu SM\zamane-1.0.jar'
function Plan([string]$Jar, [string]$Sha256, [string[]]$Recorded = @(), [string]$Target) {
    Get-ArciZamaneJarPlan -Jar $Jar -Sha256 $Sha256 -ZamaneDir $zamane -Recorded $Recorded `
        -TargetSha256 $Target
}
$jar = [ordered]@{}
$jar['none'] = Plan '' ''
$jar['missing file'] = Plan "$zamane\zamane.jar" ''
$jar['recorded'] = Plan "$zamane\zamane.jar" $sha @($sha)
$jar['not recorded'] = Plan "$zamane\zamane.jar" $sha @($other)
$jar['approved'] = Plan "$zamane\approved\$sha.jar" $sha @($sha)
$jar['staged'] = Plan "C:/ProgramData/ARCILOGGER/zamane/web/$sha.jar" $sha @($sha)
$jar['outside'] = Plan $outside $sha
$jar['copied before'] = Plan $outside $sha @() $sha
$jar['another file'] = Plan $outside $sha @() $other
# Resolved before it is compared: zamane\..\admin is not zamane\ (Windows resolves it on open).
$jar['dot dot'] = Plan "$zamane\..\admin\work\x\agent.bin" $sha @()
$jar['dot dot inside'] = Plan "$zamane\approved\..\zamane-1.0.jar" $sha @($sha)
$out['jar'] = $jar

$record = Join-Path $Root 'zamane-jar.sha256'
$text = ([string][char]0xFEFF) + "# zamane-1.0.jar, Kamu SM page`r`n" + ('A1' * 32) + `
    "  zamane-1.0.jar`r`n`r`n  " + $other + " *zamane-0.9.jar`n#" + ('c3' * 32) + "`n"
[System.IO.File]::WriteAllText($record, $text)
$hashes = Read-ArciInstallerHashes -Path $record
$out['hashes'] = @($hashes)
$hashes = Read-ArciInstallerHashes -Path (Join-Path $Root 'none.sha256')
$out['no hashes'] = @($hashes)

$sources = [pscustomobject]@{ sources = @(
        [pscustomobject]@{ name = 'fw'; address = '172.20.10.1' },
        [pscustomobject]@{ name = 'old'; address = '172.20.10.2'; enabled = $false },
        [pscustomobject]@{ name = 'core'; address = '172.20.20.0/24'; enabled = $true }) }
$out['source addresses'] = @(Get-ArciSourceAddresses -Config $sources)
$toml = @(
    '[[sources]]', 'name = "fw"', 'address = "172.20.10.1"', '',
    '[[sources]]', 'name = "old"', 'address = "172.20.10.2"', 'enabled = false  # replaced', '',
    '[[sources]]', 'name = "core"', 'enabled = true', 'address = "172.20.20.0/24"', ''
) -join "`n"
$out['source tables'] = Get-ArciSourceTables -Text $toml

$senders = [ordered]@{}
$allowed = @('172.16.0.0/12', '10.0.0.0/8')
foreach ($value in @('172.20.10.1', '172.20.20.0/24', '10.0.0.0/16', '172.20.20.1/24',
        '172.020.10.1', '198.51.100.7', '172.16.0.0/12', 'any', '2001:db8::1')) {
    $senders[$value] = Get-ArciSyslogSenderProblem -Value $value -SourceNetwork $allowed `
        -MinPrefixV4 16
}
$out['senders'] = $senders
$outbound = [ordered]@{}
foreach ($case in @(
        @('smtp', 'ARCILOGGER Out SMTP', 'smtp.ornek.example', 587),
        @('second smtp', 'ARCILOGGER Out SMTP 2', 'smtp2.ornek.example', 465),
        @('ntp', 'ARCILOGGER Out NTP', '172.20.10.1', 123),
        @('kamu sm', 'ARCILOGGER Out Kamu SM', 'zd.kamusm.gov.tr', 80),
        @('replica', 'ARCILOGGER Out Replica', 'nas.ornek.example', 445),
        @('turktrust', 'ARCILOGGER Out TURKTRUST', 'zd.turktrust.com.tr', 443),
        @('crl', 'ARCILOGGER Out CRL', 'crl.ornek.example', 80),
        @('proxy', 'ARCILOGGER Out Proxy', '172.20.10.5', 3128),
        @('snmp', 'ARCILOGGER SNMP fw-1', '172.20.0.1', 161),
        @('snmp of a bad name', 'ARCILOGGER SNMP Fw 1', '172.20.0.1', 161),
        @('webhook', 'ARCILOGGER Out Webhook siem-2', 'siem.ornek.example', 8443),
        @('webhook of a bad name', 'ARCILOGGER Out Webhook siem.2', 'siem.ornek.example', 443),
        @('web rule', 'ARCILOGGER HTTPS', 'arcilogger.internal', 443),
        @('dns rule', 'ARCILOGGER Out DNS UDP', '172.20.10.1', 53),
        @('tenth smtp', 'ARCILOGGER Out SMTP 10', 'smtp.ornek.example', 587),
        @('command in the host', 'ARCILOGGER Out SMTP',
            'smtp.ornek.example; Remove-NetFirewallRule', 587),
        @('leading hyphen', 'ARCILOGGER Out NTP', '-ntp.ornek.example', 123),
        @('port 0', 'ARCILOGGER Out SMTP', 'smtp.ornek.example', 0),
        @('port 65536', 'ARCILOGGER Out SMTP', 'smtp.ornek.example', 65536))) {
    $outbound[$case[0]] = Get-ArciOutboundProblem -Rule $case[1] -HostName $case[2] -Port $case[3]
}
$out['outbound'] = $outbound
[System.IO.File]::WriteAllText($OutputPath, ($out | ConvertTo-Json -Depth 6))
"""


@pytest.fixture
def admin_helpers(engine: str, tmp_path: Path) -> dict[str, Any]:
    root = tmp_path
    output = root / "report.json"
    script = write_script(root / "helpers.ps1", _ADMIN_HELPERS_SCRIPT)
    result = run_powershell(
        engine, script, "-ModulePath", str(MODULE), "-Root", str(root), "-OutputPath", str(output)
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report: dict[str, Any] = read_json(output)
    return report


def test_unsafe_writers_of_a_program_to_record(admin_helpers: dict[str, Any]) -> None:
    """Day 0 note D0-3: a program is recorded only where nobody but administrators, SYSTEM and
    TrustedInstaller can change it, plant a file next to it or replace a folder above it
    (Get-ArciUnsafeWriters). On its folder an inherit-only entry that files inherit counts (it
    reaches the program's libraries); on a folder above, only delete, permission and owner
    rights (GENERIC_ALL included) count, never an inherit-only entry or the right to create a
    file or folder there; an owner outside them counts everywhere; a deny entry, a read right
    and CREATOR OWNER never."""
    assert admin_helpers["writers"] == [
        "D:\\Tools\\java\\bin: S-1-5-11",
        "D:\\Tools\\java: S-1-5-21-1-2-3-1001 (sahip [owner])",
        "D:\\Tools: S-1-5-32-547",
        "D:\\: S-1-5-32-545",
    ]
    assert admin_helpers["trusted"] == []


def test_unsafe_writers_accept_the_default_rights_of_windows(admin_helpers: dict[str, Any]) -> None:
    """The stock rights of C:\\ (Authenticated Users: AppendData, and Modify inherit-only) and
    C:\\Program Files let a program below Program Files be recorded; a folder of its own on C:\\
    inherits the Modify and is refused, at the program and at its folder, not at C:\\."""
    assert admin_helpers["stock"] == []
    assert admin_helpers["tools on the system drive"] == [
        "C:\\Tools\\java.exe: S-1-5-11",
        "C:\\Tools: S-1-5-11",
    ]


def test_programs_the_installer_records_for_the_tasks(admin_helpers: dict[str, Any]) -> None:
    """Get-ArciExecutableRecords: what execpolicy would refuse after an upgrade unless the
    installer records it (contract 2.16): tsa.java with arguments (as the whole command) or
    outside Program Files, pg_dump / pg_restore outside it; never the Zamane jar."""
    records = admin_helpers["records"]
    assert records["configured"] == [
        {"What": "tsa.java", "Path": "D:\\Tools\\java\\bin\\java.exe",
         "Argv": ["D:\\Tools\\java\\bin\\java.exe", "-Xmx256m"]},
        {"What": "backup.pg_restore", "Path": "E:\\pg\\bin\\pg_restore.exe", "Argv": None},
    ]  # fmt: skip
    assert records["bare"] == []
    assert records["bare with an argument"] == [
        {"What": "tsa.java", "Path": "java", "Argv": ["java", "-Xmx256m"]}
    ]
    assert records["below the roots"] == []
    assert records["outside the roots"] == [
        {"What": "tsa.java", "Path": "D:\\jdk\\bin\\java.exe", "Argv": None}
    ]
    assert records["no configuration"] == []


def _windows_path(value: str | None) -> str | None:
    return None if value is None else value.replace("/", "\\")


def test_zamane_client_plan_of_an_installation_run(admin_helpers: dict[str, Any]) -> None:
    """Day 0 note D0-14: a client runs from zamane\\ only and with a recorded hash; one from
    outside is copied in (the original stays), a staged upload or a different file of the same
    name is refused, never overwritten."""
    plans = {
        name: (plan["Action"], _windows_path(plan["Target"]))
        for name, plan in admin_helpers["jar"].items()
    }
    zamane = "C:\\ProgramData\\ARCILOGGER\\zamane"
    assert plans == {
        "none": ("none", None),
        "missing file": ("none", None),
        "recorded": ("none", None),
        "not recorded": ("record", None),
        "approved": ("none", None),
        "staged": ("refuse", None),
        "outside": ("copy", f"{zamane}\\zamane-1.0.jar"),
        "copied before": ("copy", f"{zamane}\\zamane-1.0.jar"),
        "another file": ("refuse", f"{zamane}\\zamane-1.0.jar"),
        "dot dot": ("copy", f"{zamane}\\agent.bin"),
        "dot dot inside": ("none", None),
    }
    assert "approve-jar" in admin_helpers["jar"]["staged"]["Reason"]
    assert "not overwritten" in admin_helpers["jar"]["another file"]["Reason"]
    assert "the original stays" in admin_helpers["jar"]["outside"]["Reason"]


def test_installer_hash_record_is_read_as_execpolicy_reads_it(
    admin_helpers: dict[str, Any],
) -> None:
    assert admin_helpers["hashes"] == ["a1" * 32, "b2" * 32]
    assert admin_helpers["no hashes"] == []


def test_a_source_switched_off_gets_no_firewall_opening(admin_helpers: dict[str, Any]) -> None:
    """ADR-0014: [[sources]] enabled = false (Ayarlar → Kaynaklar) closes 514 for the source;
    with and without Python the installer leaves it out."""
    assert admin_helpers["source addresses"] == ["172.20.10.1", "172.20.20.0/24"]
    assert admin_helpers["source tables"] == {
        "Tables": 2,
        "Addresses": ["172.20.10.1", "172.20.20.0/24"],
    }


def test_firewall_sync_checks_senders_and_outbound_rules_again(
    admin_helpers: dict[str, Any],
) -> None:
    """Contract 2.8.3 step 3: ApplySystem checks every value of the system plan again before
    it changes a rule (the plan is not trusted for being well formed)."""
    problems = admin_helpers["senders"]
    assert [value for value, problem in problems.items() if problem is None] == [
        "172.20.10.1",
        "172.20.20.0/24",
        "10.0.0.0/16",
    ]
    assert "[a host address, not the network address]" in problems["172.20.20.1/24"]
    assert "[outside the allowed networks]" in problems["198.51.100.7"]
    assert "[wider than the widest network allowed]" in problems["172.16.0.0/12"]
    for value in ("172.020.10.1", "any", "2001:db8::1"):
        assert "[not an IPv4 address or network]" in problems[value], value
    outbound = admin_helpers["outbound"]
    allowed = {name for name, problem in outbound.items() if problem is None}
    assert allowed == {
        "smtp", "second smtp", "ntp", "kamu sm", "replica", "turktrust", "crl", "proxy", "snmp",
        "webhook",
    }  # fmt: skip
    for name in (
        "web rule",
        "dns rule",
        "tenth smtp",
        "snmp of a bad name",
        "webhook of a bad name",
    ):
        assert "[rule not updated by this step]" in outbound[name], name
    for name in ("command in the host", "leading hyphen"):
        assert "[invalid host name]" in outbound[name], name
    for name in ("port 0", "port 65536"):
        assert "[invalid port]" in outbound[name], name


def _policy_detail(plan: dict[str, Any]) -> AdminPolicy:
    items = {item["id"]: item for item in plan["items"]}
    detail = items["admin.policy"]["detail"]
    assert isinstance(detail, dict), detail
    return parse_document(AdminPolicy, json.dumps(detail, ensure_ascii=False).encode())


def test_dry_run_prepares_the_browser_administration(engine: str, tmp_path: Path) -> None:
    """Contract 2.16: the data root record before ArciAdmin may write the configuration
    folder, secrets.json before its file right, admin\\ and admin\\keys\\ protected before the
    keys exist (D0-7), the policy and the Event Log source; then the rights of every reader."""
    bundle = make_fake_bundle(tmp_path)
    result, plan = dry_run(engine, tmp_path, bundle)
    assert_dry_run_exit(result, plan)
    ids = _ids(plan)
    _before(
        ids,
        "config.copy",
        "config.data-root",
        "config.database-section",
        "executables.record",
        "config.validate",
        "secrets.init",
        "secrets.file",
        "admin.protect",
        "admin.keys",
        "admin.policy",
        "admin.event-source",
        "acl.apply",
        "services.install",
    )
    assert "zamane.jar" not in ids
    items = {item["id"]: item for item in plan["items"]}
    data_root = tmp_path / "data" / "ARCILOGGER"
    assert items["config.data-root"]["detail"] == str(data_root)
    assert "data-root.txt" in items["config.data-root"]["text"]
    assert items["preflight.admin-policy"]["status"] == "ok"
    assert "açık [on]" in items["preflight.admin-policy"]["text"]
    protected = items["admin.protect"]["detail"]
    programdata = tmp_path / "programdata" / "ARCILOGGER"
    assert [Path(entry["Path"]) for entry in protected] == [
        programdata / "admin",
        programdata / "admin" / "keys",
    ]
    owners = {WELL_KNOWN["system"], WELL_KNOWN["admins"]}
    readers = {
        AGENT,
        service_sid("ArciApi"),
        service_sid("ArciWorker"),
        WELL_KNOWN["local_service"],
    }
    for entry in protected:
        assert entry["Protect"] is True
        assert {ace["Sid"] for ace in entry["Aces"]} <= owners | readers
    assert {ace["Sid"] for ace in protected[1]["Aces"]} == owners, (
        "admin\\keys: nobody else until the ACL step names each key's one reader"
    )
    policy = _policy_detail(plan)
    assert policy.enabled is True
    assert policy.source_networks == ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    assert (policy.hold_hours, policy.jar_hold_hours) == (0, 24)
    assert policy.trusted_executables == ()
    assert policy.written_by == "installer"
    assert "ArciAdmin" in {Path(name).stem for name in bundle.joinpath("services").glob("*.xml")}
    assert not (tmp_path / "programdata").exists(), "a dry run changes nothing"


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (("-DisableBrowserAdministration",), {"enabled": False}),
        (
            ("-SourceNetwork", "172.20.0.0/16,10.0.0.1", "-AdminChangeHoldHours", "2",
             "-ZamaneHoldHours", "48"),
            {"source_networks": ("172.20.0.0/16", "10.0.0.1/32"), "hold_hours": 2,
             "jar_hold_hours": 48},
        ),
        (("-SourceNetwork", "172.20.0.1/16"), "-SourceNetwork '172.20.0.1/16'"),
        (("-SourceNetwork", "fe80::/10"), "-SourceNetwork 'fe80::/10'"),
        (("-AdminChangeHoldHours", "169"), "-AdminChangeHoldHours 169"),
        (("-ZamaneHoldHours", "0"), "-ZamaneHoldHours 0"),
    ],
    ids=["disabled", "networks-and-holds", "host-bits", "ipv6", "hold-too-long", "no-jar-hold"],
)  # fmt: skip
def test_dry_run_browser_administration_options(
    engine: str, tmp_path: Path, arguments: tuple[str, ...], expected: dict[str, Any] | str
) -> None:
    bundle = make_fake_bundle(tmp_path)
    result, plan = dry_run(engine, tmp_path, bundle, *arguments)
    assert_dry_run_exit(result, plan)
    check = {item["id"]: item for item in plan["items"]}["preflight.admin-policy"]
    if isinstance(expected, str):
        assert check["status"] == "fail", check
        assert expected in check["text"]
        assert result.returncode == 2
        return
    assert check["status"] == "ok", check
    policy = _policy_detail(plan)
    for key, value in expected.items():
        assert getattr(policy, key) == value, key
    if expected.get("enabled") is False:
        assert "kapalı [off] (-DisableBrowserAdministration)" in check["text"]


def _write_policy(tmp_path: Path, **changes: Any) -> Path:
    path = tmp_path / "programdata" / "ARCILOGGER" / "admin" / "policy.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_policy_document(**changes)), encoding="utf-8")
    return path


def test_dry_run_keeps_what_an_administrator_wrote_into_the_policy(
    engine: str, tmp_path: Path
) -> None:
    """A valid policy.json edited by hand keeps its values; a given parameter changes only
    its own key (and the recorded programs stay)."""
    trusted = [{"path": "D:\\Tools\\java\\bin\\java.exe", "sha256": "c3" * 32}]
    _write_policy(
        tmp_path, enabled=False, max_sources=50, hold_hours=4, source_networks=["172.20.0.0/16"],
        executable_roots=["C:\\Program Files", "D:\\Apps"], trusted_executables=trusted,
    )  # fmt: skip
    bundle = make_fake_bundle(tmp_path)
    _, plan = dry_run(engine, tmp_path, bundle)
    policy = _policy_detail(plan)
    assert policy.enabled is False
    assert (policy.max_sources, policy.hold_hours) == (50, 4)
    assert policy.source_networks == ("172.20.0.0/16",)
    assert policy.executable_roots == ("C:\\Program Files", "D:\\Apps")
    assert [entry.path for entry in policy.trusted_executables] == [
        "D:\\Tools\\java\\bin\\java.exe"
    ]
    _, plan = dry_run(engine, tmp_path, bundle, "-AdminChangeHoldHours", "1")
    policy = _policy_detail(plan)
    assert (policy.enabled, policy.max_sources, policy.hold_hours) == (False, 50, 1)


def test_dry_run_rewrites_an_invalid_policy_and_follows_the_remembered_choices(
    engine: str, tmp_path: Path
) -> None:
    """An invalid policy.json (it means browser administration off for every reader) is
    rewritten with a warning; the choices of an earlier run come from install\\state.json."""
    _write_policy(tmp_path, max_sources=0)
    state = tmp_path / "programdata" / "ARCILOGGER" / "install" / "state.json"
    state.parent.mkdir(parents=True)
    remembered = {"enabled": False, "source_networks": ["192.168.10.0/24"], "hold_hours": 3,
                  "jar_hold_hours": 30}  # fmt: skip
    state.write_text(json.dumps({"admin_policy": remembered}), encoding="utf-8")
    bundle = make_fake_bundle(tmp_path)
    result, plan = dry_run(engine, tmp_path, bundle)
    assert_dry_run_exit(result, plan)
    items = {item["id"]: item for item in plan["items"]}
    warning = items["preflight.admin-policy-file"]
    assert warning["status"] == "warn"
    assert "[invalid, rewritten with the defaults]" in warning["text"]
    assert "max_sources" in warning["text"]
    assert warning["text"] in plan["warnings"]
    policy = _policy_detail(plan)
    assert policy.enabled is False
    assert policy.source_networks == ("192.168.10.0/24",)
    assert (policy.hold_hours, policy.jar_hold_hours, policy.max_sources) == (3, 30, 500)


def _upgrade_with_programs(tmp_path: Path, tsa_and_backup: str) -> Path:
    """An installed version whose venv python is the test interpreter and a configuration
    with the given [tsa] / [backup] tables."""
    program = write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    (program / "venv" / "Scripts").mkdir(parents=True)
    (program / "venv" / "Scripts" / "python.exe").symlink_to(sys.executable)
    return _existing_config(
        tmp_path, f'[[sources]]\nname = "fw"\naddress = "172.20.10.1"\n{tsa_and_backup}'
    )


def _programs_toml(java: str, jar: str, pg_dump: str) -> str:
    """[tsa] with java and an argument, a Zamane client, [backup] pg_dump: all outside the
    default trusted folders."""
    lines = [f'java = ["{java}", "-Xmx256m"]', f'zamane_jar = "{jar}"']
    return "[tsa]\n" + "\n".join(lines) + f'\n[backup]\npg_dump = "{pg_dump}"\n'


def _program(path: Path, content: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path.as_posix()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="a symbolic link to the test interpreter acts as the venv python",
)
def test_dry_run_upgrade_plans_the_records_of_the_programs_the_tasks_run(
    engine: str, tmp_path: Path
) -> None:
    """Contract 2.16, D0-14: an upgrade records tsa.java with an argument, a pg_dump outside
    Program Files and copies a Zamane client from outside zamane\\ in, so that sealing, credit
    and the backup keep running under execpolicy; a dry run only says so."""
    java = _program(tmp_path / "tools" / "jdk" / "bin" / "java", b"java")
    pg_dump = _program(tmp_path / "tools" / "pg" / "bin" / "pg_dump.exe", b"pg_dump")
    jar = _program(tmp_path / "downloads" / "zamane-1.0.jar", b"zamane client")
    config = _upgrade_with_programs(
        tmp_path,
        _programs_toml(java, jar, pg_dump),
    )
    before = config.read_bytes()
    bundle = make_fake_bundle(tmp_path, version="9.9.10")
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade", site_name=None)
    assert_dry_run_exit(result, plan)
    items = {item["id"]: item for item in plan["items"]}
    check = items["preflight.executables"]
    assert check["status"] == "ok", check
    assert f"tsa.zamane_jar {jar} (copy)" in check["text"].replace("\\", "/")
    detail = items["executables.record"]["detail"]
    records = {record["what"]: record for record in detail["trusted_executables"]}
    assert set(records) == {"tsa.java", "backup.pg_dump"}
    assert records["tsa.java"]["argv"] == [java, "-Xmx256m"]
    assert records["tsa.java"]["sha256"] == sha256_bytes(b"java")
    assert records["backup.pg_dump"]["sha256"] == sha256_bytes(b"pg_dump")
    copy = detail["zamane_jar"]
    assert copy["Action"] == "copy"
    zamane = tmp_path / "programdata" / "ARCILOGGER" / "zamane"
    assert Path(copy["Target"]) == zamane / "zamane-1.0.jar"
    assert copy["Sha256"] == sha256_bytes(b"zamane client")
    policy = _policy_detail(plan)
    assert {(entry.path, entry.sha256) for entry in policy.trusted_executables} == {
        (java, sha256_bytes(b"java")),
        (pg_dump, sha256_bytes(b"pg_dump")),
    }
    assert config.read_bytes() == before, "a dry run changes nothing"
    assert not zamane.exists()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="a symbolic link to the test interpreter acts as the venv python",
)
@pytest.mark.parametrize("case", ["staged", "another-file"])
def test_dry_run_upgrade_stops_for_a_zamane_client_it_must_not_use(
    engine: str, tmp_path: Path, case: str
) -> None:
    """A staged upload never runs (it waits for approve-jar); a different file of the same
    name in zamane\\ is never overwritten. Either stops the upgrade before any change, with what
    to do, instead of leaving a version that cannot seal."""
    zamane = tmp_path / "programdata" / "ARCILOGGER" / "zamane"
    if case == "staged":
        jar = _program(zamane / "web" / f"{'a1' * 32}.jar", b"uploaded client")
        needle = "approve-jar"
    else:
        _program(zamane / "zamane-1.0.jar", b"another client")
        jar = _program(tmp_path / "downloads" / "zamane-1.0.jar", b"zamane client")
        needle = "[zamane\\zamane-1.0.jar is a different file and is not overwritten"
    _upgrade_with_programs(tmp_path, f'[tsa]\nzamane_jar = "{jar}"\n')
    bundle = make_fake_bundle(tmp_path, version="9.9.10")
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade", site_name=None)
    assert_dry_run_exit(result, plan)
    assert result.returncode == 2
    failures = [f for f in plan["failures"] if f.startswith("tsa.zamane_jar")]
    assert len(failures) == 1, plan["failures"]
    assert needle in failures[0]


def test_dry_run_uninstall_removes_the_event_source(engine: str, tmp_path: Path) -> None:
    bundle = make_fake_bundle(tmp_path)
    write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    result, plan = dry_run(engine, tmp_path, bundle, "-Uninstall")
    assert_dry_run_exit(result, plan)
    ids = _ids(plan)
    _before(ids, "services.remove", "eventlog.remove")
    kept = {item["id"]: item for item in plan["items"] if item["status"] == "kept"}
    assert "admin\\" in kept["keep.config"]["text"]


_RECORD_SCRIPT = r"""
param(
    [string]$Installer, [string]$Base, [string]$NewJar, [string]$NewJarSha256, [string]$OtherJar,
    [string]$OtherJarSha256, [string]$OutputPath
)
$ErrorActionPreference = 'Stop'
$program = Join-Path $Base 'program/ARCILOGGER'
$programData = Join-Path $Base 'programdata/ARCILOGGER'
$dataRoot = Join-Path $Base 'data/ARCILOGGER'
. $Installer -Upgrade -InstallDir $program -ProgramDataDir $programData -DataRoot $dataRoot `
    -ServerAddress '172.20.20.15' -ZamaneJar $NewJar -ZamaneJarSha256 $NewJarSha256
$out = [ordered]@{}
Resolve-AdminPolicyChoice
# The executables.record step of an upgrade, twice (a repair after it changes nothing).
Update-ExecutableRecords
function Get-Recorded {
    $what = @($script:ExecutableRecords | ForEach-Object { $_.what })
    [ordered]@{ action = $script:ZamaneJarPlan.Action; records = $what }
}
$out['first'] = Get-Recorded
Update-ExecutableRecords
$out['second'] = Get-Recorded
# -ZamaneJar of the same run, then the admin.policy step.
Install-ZamaneJar
Install-ZamaneJar
Write-ArciUtf8File -Path $PolicyPath -Text (Get-AdminPolicyText -Records $script:ExecutableRecords)
# Another file of the same name: never overwritten.
$ZamaneJar = $OtherJar
$ZamaneJarSha256 = $OtherJarSha256
try { Install-ZamaneJar; $out['other'] = 'installed' }
catch { $out['other'] = $_.Exception.Message }
$out['warnings'] = @($script:Warnings)
[System.IO.File]::WriteAllText($OutputPath, ($out | ConvertTo-Json -Depth 5))
"""


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="a symbolic link to the test interpreter acts as the venv python",
)
def test_upgrade_records_the_programs_so_the_tasks_keep_running(
    engine: str, tmp_path: Path
) -> None:
    """Contract 2.16, D0-14, end to end: after the executables.record, zamane.jar and
    admin.policy steps of an upgrade, arcilogger_core.execpolicy (what the tasks check before
    they run a program) accepts the configured java command, pg_dump and the Zamane client,
    which now runs from its copy in zamane\\; the original outside it is refused."""
    from arcilogger_core.execpolicy import (
        ExecutableRefusedError,
        TrustAnchors,
        check_executable,
        check_java,
        check_zamane_jar,
    )

    java = _program(tmp_path / "tools" / "jdk" / "bin" / "java", b"java")
    pg_dump = _program(tmp_path / "tools" / "pg" / "bin" / "pg_dump", b"pg_dump")
    jar = _program(tmp_path / "downloads" / "zamane-1.0.jar", b"zamane client 1.0")
    new_jar = _program(tmp_path / "downloads" / "zamane-1.1.jar", b"zamane client 1.1")
    other = _program(tmp_path / "elsewhere" / "zamane-1.1.jar", b"not the client")
    config = _upgrade_with_programs(
        tmp_path,
        _programs_toml(java, jar, pg_dump),
    )
    zamane = config.parent / "zamane"
    zamane.mkdir()
    (config.parent / "admin").mkdir()
    bundle = make_fake_bundle(tmp_path, version="9.9.10")
    output = tmp_path / "records.json"
    script = write_script(tmp_path / "records.ps1", _RECORD_SCRIPT)
    result = run_powershell(
        engine, script, "-Installer", str(bundle / "installer" / "Install-Arcilogger.ps1"),
        "-Base", str(tmp_path), "-NewJar", new_jar,
        "-NewJarSha256", sha256_bytes(b"zamane client 1.1").upper(), "-OtherJar", other,
        "-OtherJarSha256", sha256_bytes(b"not the client"), "-OutputPath", str(output),
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    report = read_json(output)
    assert report["first"] == {"action": "copy", "records": ["tsa.java", "backup.pg_dump"]}
    assert report["second"]["action"] == "none", "the copy is recorded: nothing more to do"
    assert "[a different file, not overwritten: use another file name]" in report["other"]
    copy = zamane / "zamane-1.0.jar"
    assert copy.read_bytes() == b"zamane client 1.0"
    assert Path(jar).is_file(), "the original stays where it is"
    configured = tomllib.loads(config.read_text(encoding="utf-8"))
    assert configured["tsa"]["zamane_jar"] == copy.as_posix()
    assert configured["tsa"]["java"] == [java, "-Xmx256m"], "nothing else is rewritten"
    assert len(list(config.parent.glob("arcilogger.toml.before-*"))) == 1
    lines = (zamane / "zamane-jar.sha256").read_text(encoding="utf-8").splitlines()
    hashes = [line.split()[0] for line in lines if line and not line.startswith("#")]
    assert hashes == [sha256_bytes(b"zamane client 1.0"), sha256_bytes(b"zamane client 1.1")]
    assert (zamane / "zamane-1.1.jar").read_bytes() == b"zamane client 1.1"
    assert any(
        "güvenilen programlara eklendi [recorded as a trusted program]" in w
        for w in report["warnings"]
    )
    anchors = TrustAnchors.of(config)
    assert anchors.policy.written_by == "installer", "policy.json as the installer wrote it"
    assert check_java(configured["tsa"]["java"], anchors) == (java, "-Xmx256m")
    assert check_executable(pg_dump, anchors, what="backup.pg_dump") == pg_dump
    assert check_zamane_jar(configured["tsa"]["zamane_jar"], anchors).path == copy
    assert check_zamane_jar(zamane / "zamane-1.1.jar", anchors).sha256 == sha256_bytes(
        b"zamane client 1.1"
    )
    with pytest.raises(ExecutableRefusedError):
        check_zamane_jar(jar, anchors)
    with pytest.raises(ExecutableRefusedError):
        check_java([java, "-XX:OnError=calc.exe"], anchors)


_PROGRAM_CONFIG_SCRIPT = r"""
param(
    [string]$ModulePath, [string]$Root, [string]$OldPython, [string]$CurrentPython,
    [string]$OutputPath
)
$ErrorActionPreference = 'Stop'
Import-Module $ModulePath -Force
$out = [ordered]@{}
foreach ($name in @('before.toml', 'changed.toml', 'broken.toml')) {
    $file = Join-Path $Root $name
    $out["old $name"] = Test-ArciProgramConfig -Python $OldPython -ConfigPath $file
    $out["current $name"] = Test-ArciProgramConfig -Python $CurrentPython -ConfigPath $file
}
$out['no program'] = Test-ArciProgramConfig -Python (Join-Path $Root 'missing/python') `
    -ConfigPath (Join-Path $Root 'before.toml')
[System.IO.File]::WriteAllText($OutputPath, ($out | ConvertTo-Json -Depth 3))
"""

#: arcilogger_core.config of a version from before the browser administration, as far as the
#: rollback check needs it: its Config refuses a key it does not know (extra="forbid").
_OLD_CONFIG_MODULE = """
import tomllib


def load_config(path):
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    for number, source in enumerate(data.get("sources", [])):
        for key in sorted(set(source) - {"name", "type", "address"}):
            raise ValueError(
                f"1 validation error for Config\\nsources.{number}.{key}\\n"
                "  Extra inputs are not permitted"
            )
    return data
"""


def _old_program(root: Path) -> Path:
    """A venv (the real interpreter, isolated) with the arcilogger_core of an older version."""
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(root)], check=True)
    python = root / "bin" / "python"
    found = subprocess.run(
        [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        check=True, capture_output=True, text=True,
    )  # fmt: skip
    package = Path(found.stdout.strip()) / "arcilogger_core"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text('__version__ = "0.9.0"\n', encoding="utf-8")
    (package / "config.py").write_text(_OLD_CONFIG_MODULE, encoding="utf-8")
    return python


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX venv stands for the old program")
def test_rollback_check_loads_the_configuration_with_the_previous_program(
    engine: str, tmp_path: Path
) -> None:
    """Test-ArciProgramConfig runs the program a rollback puts back on arcilogger.toml before
    its services start (contract 2.16): a key the browser added (enabled = false of a source)
    is refused by the older version, not by this one."""
    old = _old_program(tmp_path / "old-venv")
    data = (tmp_path / "data").as_posix()
    source = '[[sources]]\nname = "fw"\ntype = "fortigate"\naddress = "172.20.10.1"\n'
    (tmp_path / "before.toml").write_text(f'data_dir = "{data}"\n{source}', encoding="utf-8")
    (tmp_path / "changed.toml").write_text(
        f'data_dir = "{data}"\n{source}enabled = false\n', encoding="utf-8"
    )
    (tmp_path / "broken.toml").write_text('data_dir = "unterminated\n', encoding="utf-8")
    output = tmp_path / "program-config.json"
    script = write_script(tmp_path / "program-config.ps1", _PROGRAM_CONFIG_SCRIPT)
    result = run_powershell(
        engine, script, "-ModulePath", str(MODULE), "-Root", str(tmp_path),
        "-OldPython", str(old), "-CurrentPython", sys.executable, "-OutputPath", str(output),
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    report = read_json(output)
    assert report["old before.toml"] is None
    assert report["current before.toml"] is None
    assert report["old changed.toml"] == (
        "1 validation error for Config sources.0.enabled Extra inputs are not permitted"
    )
    assert report["current changed.toml"] is None, "this version knows [[sources]] enabled"
    for program in ("old", "current"):
        assert report[f"{program} broken.toml"], program
        assert "\n" not in report[f"{program} broken.toml"], "one line for the log"
    assert "[could not be run]" in report["no program"]


_FIREWALL_SYNC_SCRIPT = r"""
param([string]$Script, [string]$CasesPath, [string]$Root)
$ErrorActionPreference = 'Stop'
$cases = [System.IO.File]::ReadAllText($CasesPath) | ConvertFrom-Json
foreach ($case in $cases) {
    $arguments = @{
        SyncFromConfig = $true; DryRun = $true; PlanPath = (Join-Path $Root ($case.name + '.json'))
        PolicyPath = (Join-Path $Root $case.policy); StateFile = (Join-Path $Root $case.state)
        SourceAddress = @($case.senders | ForEach-Object { [string]$_ })
        Outbound = @($case.outbound)
    }
    # Sources outside the policy (system-plan's problems) and what the syslog rules hold now.
    $given = $case.PSObject.Properties.Name
    if ($given -contains 'keep') { $arguments['KeepSourceAddress'] = @($case.keep) }
    if ($given -contains 'live') { $arguments['LiveSourceAddress'] = @($case.live) }
    $global:LASTEXITCODE = -1
    & $Script @arguments | Out-Host
    $code = Join-Path $Root ($case.name + '.code')
    [System.IO.File]::WriteAllText($code, [string]$global:LASTEXITCODE)
}
"""


def _firewall_sync(
    engine: str, tmp_path: Path, cases: list[dict[str, Any]]
) -> tuple[subprocess.CompletedProcess[str], dict[str, tuple[int, dict[str, Any]]]]:
    (tmp_path / "cases.json").write_text(json.dumps(cases), encoding="utf-8")
    script = write_script(tmp_path / "sync.ps1", _FIREWALL_SYNC_SCRIPT)
    result = run_powershell(
        engine, script, "-Script", str(WINDOWS / "scripts" / "Set-ArciFirewall.ps1"),
        "-CasesPath", str(tmp_path / "cases.json"), "-Root", str(tmp_path),
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    found = {}
    for case in cases:
        code = int((tmp_path / f"{case['name']}.code").read_text(encoding="utf-8"))
        found[case["name"]] = (code, read_json(tmp_path / f"{case['name']}.json"))
    return result, found


SMTP_OUT = {"rule": "ARCILOGGER Out SMTP", "host": "smtp.ornek.example", "port": 587}
NTP_OUT = {"rule": "ARCILOGGER Out NTP", "host": "172.20.10.1", "port": 123}
WEBHOOK_OUT = {"rule": "ARCILOGGER Out Webhook siem", "host": "198.51.100.20", "port": 8443}


def test_firewall_sync_updates_the_syslog_rules_in_place_and_nothing_else(
    engine: str, tmp_path: Path
) -> None:
    """Set-ArciFirewall.ps1 -SyncFromConfig (contract 2.8.3 step 4): the senders of the plan go
    into the two syslog rules (narrowed, widened within the policy, removed when none is left);
    in strict mode the plan's outbound rules are updated, an unresolvable host keeps its rule.
    It never names another rule, a profile, 443, 3389 or 5985, and refuses before any change."""
    (tmp_path / "policy.json").write_text(
        json.dumps(_policy_document(source_networks=["172.20.0.0/16"])), encoding="utf-8"
    )
    (tmp_path / "off.json").write_text(json.dumps(_policy_document(enabled=False)), "utf-8")
    (tmp_path / "state.json").write_text(json.dumps({"schema": 1}), encoding="utf-8")
    (tmp_path / "strict.json").write_text(
        json.dumps({"schema": 1, "strict_outbound": True}), encoding="utf-8"
    )
    base: dict[str, Any] = {"policy": "policy.json", "state": "state.json", "outbound": []}
    cases: list[dict[str, Any]] = [
        {**base, "name": "narrowed", "senders": ["172.20.10.1"]},
        {**base, "name": "widened", "senders": ["172.20.10.1", "172.20.20.0/24", "172.20.30.7"]},
        {**base, "name": "none-left", "senders": []},
        {**base, "name": "outside", "senders": ["172.20.10.1", "198.51.100.7"]},
        {**base, "name": "too-wide", "senders": ["172.0.0.0/8"]},
        {**base, "name": "twice", "senders": ["172.20.10.1", "172.20.10.1"]},
        {**base, "name": "not-managed", "senders": ["172.20.10.1"], "state": "none.json"},
        {**base, "name": "disabled", "senders": ["172.20.10.1"], "policy": "off.json"},
        {**base, "name": "strict", "senders": ["172.20.10.1"], "state": "strict.json",
         "outbound": [SMTP_OUT, NTP_OUT, WEBHOOK_OUT]},
        {**base, "name": "not-strict", "senders": ["172.20.10.1"], "outbound": [SMTP_OUT]},
        {**base, "name": "bad-rule", "senders": ["172.20.10.1"], "state": "strict.json",
         "outbound": [{"rule": "ARCILOGGER HTTPS", "host": "172.20.10.37", "port": 443}]},
        # Enabled sources the policy leaves out: kept where both rules hold them, never added.
        {**base, "name": "kept", "senders": ["172.20.10.1"],
         "keep": ["198.51.100.7", "203.0.113.0/24", "100.64.0.9"],
         "live": ["172.20.10.1", "198.51.100.7", "203.0.113.0/255.255.255.0"]},
        {**base, "name": "kept-alone", "senders": [], "keep": ["198.51.100.7"],
         "live": ["198.51.100.7"]},
        {**base, "name": "not-open", "senders": [], "keep": ["198.51.100.7"], "live": []},
    ]  # fmt: skip
    result, found = _firewall_sync(engine, tmp_path, cases)
    codes = {name: code for name, (code, _) in found.items()}
    assert codes == {
        "narrowed": 0, "widened": 0, "none-left": 0, "outside": 2, "too-wide": 2, "twice": 2,
        "not-managed": 3, "disabled": 2, "strict": 0, "not-strict": 0, "bad-rule": 2,
        "kept": 0, "kept-alone": 0, "not-open": 0,
    }  # fmt: skip
    for name, (code, plan) in found.items():
        assert plan["mode"] == "sync", name
        assert plan["exit_code"] == code, name
        assert (plan["profiles"], plan["other_rules"], plan["would_disable"]) == (
            "unchanged", "unchanged", None,
        ), name  # fmt: skip
        named = {change["rule"] for change in plan["changes"]}
        assert named <= {"ARCILOGGER Syslog UDP", "ARCILOGGER Syslog TCP",
                         "ARCILOGGER Out SMTP", "ARCILOGGER Out NTP",
                         "ARCILOGGER Out Webhook siem"}, name  # fmt: skip
        ports = {port for change in plan["changes"] for port in change["ports"]}
        assert not ports & {"443", "3389", "5985"}, name
        if code != 0:
            assert plan["changes"] == [], f"{name}: refused before any change"

    def syslog(name: str) -> list[tuple[str, str, list[str]]]:
        changes = found[name][1]["changes"]
        return [(c["protocol"], c["operation"], c["remote_address"]) for c in changes
                if c["direction"] == "Inbound"]  # fmt: skip

    assert syslog("narrowed") == [("UDP", "set", ["172.20.10.1"]), ("TCP", "set", ["172.20.10.1"])]
    widened = ["172.20.10.1", "172.20.20.0/24", "172.20.30.7"]
    assert syslog("widened") == [("UDP", "set", widened), ("TCP", "set", widened)]
    assert syslog("none-left") == [("UDP", "remove", []), ("TCP", "remove", [])]
    assert any("198.51.100.7" in p and "[outside the allowed networks]" in p
               for p in found["outside"][1]["problems"])  # fmt: skip
    assert (
        "[browser administration off or policy.json invalid]" in found["disabled"][1]["problems"][0]
    )
    assert _unwrapped("[firewall not managed by ARCILOGGER]") in _unwrapped(result.stdout)
    strict = {c["rule"]: c for c in found["strict"][1]["changes"] if c["direction"] == "Outbound"}
    assert strict["ARCILOGGER Out NTP"]["operation"] == "set"
    assert strict["ARCILOGGER Out NTP"]["remote_address"] == ["172.20.10.1"]
    assert strict["ARCILOGGER Out NTP"]["protocol"] == "UDP"
    assert strict["ARCILOGGER Out SMTP"]["operation"] == "keep", "offline DNS keeps the rule"
    assert strict["ARCILOGGER Out SMTP"]["ports"] == ["587"]
    webhook = strict["ARCILOGGER Out Webhook siem"]  # Wave 6 §2.4.1: TCP to its host and port
    assert (webhook["operation"], webhook["protocol"], webhook["ports"]) == ("set", "TCP", ["8443"])
    assert webhook["remote_address"] == ["198.51.100.20"]
    assert any("[not resolved]" in w for w in found["strict"][1]["warnings"])
    assert [c["direction"] for c in found["not-strict"][1]["changes"]] == ["Inbound", "Inbound"]
    assert any("[strict outbound mode is off" in w for w in found["not-strict"][1]["warnings"])
    assert "[rule not updated by this step]" in found["bad-rule"][1]["problems"][0]
    kept = ["172.20.10.1", "198.51.100.7", "203.0.113.0/24"]
    assert syslog("kept") == [("UDP", "set", kept), ("TCP", "set", kept)]
    assert found["kept"][1]["kept"] == ["198.51.100.7", "203.0.113.0/24"]
    assert found["kept"][1]["not_kept"] == ["100.64.0.9"]
    assert any("100.64.0.9" in w and "[outside the policy networks: not opened]" in w
               for w in found["kept"][1]["warnings"])  # fmt: skip
    assert syslog("kept-alone") == [
        ("UDP", "set", ["198.51.100.7"]),
        ("TCP", "set", ["198.51.100.7"]),
    ]
    assert syslog("not-open") == [("UDP", "remove", []), ("TCP", "remove", [])]
    assert found["not-open"][1]["not_kept"] == ["198.51.100.7"]
    # What the rules hold is read from the rules themselves: the test input only in a dry run.
    refused = run_powershell(
        engine, WINDOWS / "scripts" / "Set-ArciFirewall.ps1", "-SyncFromConfig",
        "-StateFile", str(tmp_path / "state.json"), "-PolicyPath", str(tmp_path / "policy.json"),
        "-LiveSourceAddress", "198.51.100.7",
    )  # fmt: skip
    assert refused.returncode != 0
    needle = _unwrapped("[only with -SyncFromConfig -DryRun]")
    assert needle in _unwrapped(refused.stdout + refused.stderr)
    source = (WINDOWS / "scripts" / "Set-ArciFirewall.ps1").read_text(encoding="utf-8-sig")
    sync = source[
        source.index("function Invoke-SyncFromConfig") : source.index("if ($SyncFromConfig)")
    ]
    for forbidden in ("Set-NetFirewallProfile", "Disable-NetFirewallRule", "Read-Host",
                      "Write-FirewallState"):  # fmt: skip
        assert forbidden not in sync, forbidden
    assert "Set-NetFirewallAddressFilter" in sync


# --- ApplySystem: Sync-ArciSystem.ps1 (contract 2.8.3) -------------------------------------------

SYNC_SCRIPT = WINDOWS / "scripts" / "Sync-ArciSystem.ps1"
KNOWN_CLIENT = b"a Zamane client release (test bytes)"
KNOWN_SHA = sha256_bytes(KNOWN_CLIENT)


def test_firewall_sync_applies_the_turktrust_crl_and_proxy_rules(
    engine: str, tmp_path: Path
) -> None:
    """W5-T-3: in strict mode ApplySystem's plan may name ARCILOGGER Out TURKTRUST, CRL and
    Proxy; they are set (created when missing) over TCP on the plan's ports, like Set-ArciFirewall
    makes them, and nothing else is named."""
    (tmp_path / "policy.json").write_text(
        json.dumps(_policy_document(source_networks=["172.20.0.0/16"])), encoding="utf-8"
    )
    (tmp_path / "strict.json").write_text(
        json.dumps({"schema": 1, "strict_outbound": True}), encoding="utf-8"
    )
    outbound = [
        {"rule": "ARCILOGGER Out TURKTRUST", "host": "172.20.10.11", "port": 443},
        {"rule": "ARCILOGGER Out CRL", "host": "172.20.10.12", "port": 80},
        {"rule": "ARCILOGGER Out CRL", "host": "172.20.10.12", "port": 443},
        {"rule": "ARCILOGGER Out CRL", "host": "172.20.10.13", "port": 80},
        {"rule": "ARCILOGGER Out CRL", "host": "172.20.10.13", "port": 443},
        {"rule": "ARCILOGGER Out Proxy", "host": "172.20.10.5", "port": 3128},
    ]
    cases = [{"name": "wave5", "policy": "policy.json", "state": "strict.json",
              "senders": ["172.20.10.1"], "outbound": outbound}]  # fmt: skip
    _, found = _firewall_sync(engine, tmp_path, cases)
    code, plan = found["wave5"]
    assert code == 0, plan["problems"]
    changes = {c["rule"]: c for c in plan["changes"] if c["direction"] == "Outbound"}
    assert set(changes) == {
        "ARCILOGGER Out TURKTRUST",
        "ARCILOGGER Out CRL",
        "ARCILOGGER Out Proxy",
    }
    expected = {
        "ARCILOGGER Out TURKTRUST": (["443"], ["172.20.10.11"]),
        "ARCILOGGER Out CRL": (["80", "443"], ["172.20.10.12", "172.20.10.13"]),
        "ARCILOGGER Out Proxy": (["3128"], ["172.20.10.5"]),
    }
    for name, (ports, addresses) in expected.items():
        change = changes[name]
        assert (change["operation"], change["protocol"]) == ("set", "TCP"), name
        assert (change["ports"], change["remote_address"]) == (ports, addresses), name


def _system_plan_sample() -> dict[str, Any]:
    """The example system plan of contract 2.8.3, as core/tests/test_admin_contract.py keeps it
    (the fixture of these dry runs)."""
    spec = importlib.util.spec_from_file_location(
        "_admin_contract_examples", REPO / "core" / "tests" / "test_admin_contract.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    plan: dict[str, Any] = module.system_plan_sample()
    parse_document(SystemPlan, json.dumps(plan).encode())
    return plan


class SyncSite:
    """A configuration folder as ApplySystem finds it: policy.json (172.20.0.0/16), the
    firewall's state file (strict outbound) and the example plan, its promoted client staged in
    this folder's zamane\\web."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path
        self.programdata = tmp_path / "programdata" / "ARCILOGGER"
        self.system = self.programdata / "admin" / "system"
        self.system.mkdir(parents=True)
        self.web = self.programdata / "zamane" / "web"
        self.web.mkdir(parents=True)
        self.policy = self.programdata / "admin" / "policy.json"
        self.write_policy()
        state = self.programdata / "install" / "firewall-state.json"
        state.parent.mkdir()
        state.write_text(json.dumps({"schema": 1, "strict_outbound": True}), encoding="utf-8")
        self.firewall_state = state
        self.staged = self.web / f"{KNOWN_SHA}.jar"
        self.staged.write_bytes(KNOWN_CLIENT)
        self.plan = _system_plan_sample()
        promotion = self.plan["jars"]["promote"][0]
        promotion["sha256"] = KNOWN_SHA
        promotion["staged"] = str(self.staged)

    def write_policy(self, **changes: Any) -> None:
        document = _policy_document(source_networks=["172.20.0.0/16"], **changes)
        self.policy.write_text(json.dumps(document), encoding="utf-8")

    def write(self, name: str, document: dict[str, Any]) -> None:
        (self.system / name).write_text(json.dumps(document), encoding="utf-8")

    def sync_state(self, staged: list[str] | None = None) -> dict[str, Any]:
        """sync-state.json as a successful run of the current plan leaves it."""
        return {
            "config_sha256": self.plan["config_sha256"],
            "collector_ack_sha256": self.plan["collector_ack_sha256"],
            "policy_sha256": sha256_bytes(self.policy.read_bytes()),
            "staged": [self.staged.name] if staged is None else staged,
        }

    def run(
        self, engine: str, *extra: str, plan: bool = True
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
        plan_path = self.root / "system-plan.json"
        plan_path.write_text(json.dumps(self.plan), encoding="utf-8")
        report_path = self.root / f"sync-{len(list(self.root.glob('sync-*.json')))}.json"
        arguments = ["-ConfigPath", str(self.programdata / "arcilogger.toml")]
        arguments += ["-DryRun", "-PlanPath", str(plan_path)] if plan else []
        result = run_powershell(
            engine, SYNC_SCRIPT, *arguments, "-ReportPath", str(report_path), *extra
        )
        report: dict[str, Any] = read_json(report_path) if report_path.is_file() else {}
        if report:
            assert report["exit_code"] == result.returncode, result.stdout + result.stderr
        return result, report


def _steps(report: dict[str, Any]) -> dict[str, tuple[str, str | None]]:
    return {step["step"]: (step["state"], step["code"]) for step in report["steps"]}


def _events(report: dict[str, Any]) -> list[tuple[int, str]]:
    return [(event["id"], event["level"]) for event in report["events"]]


def _system_status(report: dict[str, Any]) -> SystemStatus:
    return parse_document(SystemStatus, json.dumps(report["status"], ensure_ascii=False).encode())


def _journal(report: dict[str, Any]) -> list[SystemJournalLine]:
    return [
        parse_document(SystemJournalLine, json.dumps(line, ensure_ascii=False).encode())
        for line in report["journal"]
    ]


def _sync_changes(report: dict[str, Any]) -> dict[str, tuple[str, list[str]]]:
    return {c["rule"]: (c["operation"], c["remote_address"]) for c in report["firewall"]["changes"]}


def test_system_sync_dry_run_applies_the_example_plan(engine: str, tmp_path: Path) -> None:
    """The example plan of contract 2.8.3: the two senders into the syslog rules, the strict
    outbound rules (an offline host keeps its rule), the known client promoted; the documents
    the run would write are those of the contract, and a dry run writes none of them. The
    source the plan left out (source_outside_policy) is not opened (the rules do not hold it)
    and is reported: the status code and an R20-admin alert."""
    site = SyncSite(tmp_path)
    result, report = site.run(engine)
    assert result.returncode == 0, result.stdout + result.stderr
    assert report["dry_run"] is True
    assert report["fast_path"] is False
    assert _steps(report) == {
        "plan": ("done", None), "check": ("done", None), "system.firewall": ("done", None),
        "system.time": ("skipped", None), "jar.promotion": ("done", None),
    }  # fmt: skip
    senders = ["172.20.10.1", "172.20.20.0/24"]
    changes = _sync_changes(report)
    assert changes["ARCILOGGER Syslog UDP"] == ("set", senders)
    assert changes["ARCILOGGER Syslog TCP"] == ("set", senders)
    assert changes["ARCILOGGER Out NTP"] == ("set", ["172.20.10.1"])
    assert changes["ARCILOGGER Out SMTP"][0] == "keep"
    assert report["jars"]["promote"] == [
        {"sha256": KNOWN_SHA, "staged": str(site.staged),
         "target": str(site.programdata / "zamane" / "approved" / f"{KNOWN_SHA}.jar"),
         "result": "promote"},
    ]  # fmt: skip
    assert _events(report) == [(4107, "Warning"), (4106, "Information")]
    assert report["plan_problems"] == [{"code": "source_outside_policy", "value": "198.51.100.7"}]
    assert report["firewall"]["kept"] == []
    assert report["firewall"]["not_kept"] == ["198.51.100.7"]
    status = _system_status(report)
    assert status.ok is True
    assert status.code == "source_outside_policy"
    assert status.applied_config_sha256 == site.plan["config_sha256"]
    assert status.collector_ack_sha256 == site.plan["collector_ack_sha256"]
    assert status.firewall.managed
    assert status.firewall.strict_outbound
    assert status.firewall.syslog_addresses == tuple(senders)
    assert status.firewall.outbound_hosts == ("smtp.ornek.example", "172.20.10.1")
    assert status.time.peers == "172.20.10.1,0x8 time.ume.tubitak.gov.tr,0xA"
    assert (status.jars.staged, status.jars.promoted) == (0, 1)
    journal = _journal(report)
    assert [line.change for line in journal] == ["firewall", "jar"]
    assert journal[0].firewall is not None
    assert (journal[0].firewall.syslog_addresses_count, journal[0].firewall.outbound_rules) == (
        2,
        2,
    )
    assert journal[1].jar is not None
    assert journal[1].jar.approved_by == "known"
    assert report["alerts"] == [
        {"details": {"section": "tsa", "paths": ["tsa.zamane_jar"]}, "rule": "R20-config-change",
         "severity": "high", "message": "Zamane istemcisi onaylandı [Zamane client promoted]",
         "time": report["alerts"][0]["time"]},
        {"details": {"code": "source_outside_policy"}, "rule": "R20-admin", "severity": "high",
         "message": "Sistem eşitlemesi: log kaynakları yönetim politikasının ağlarının dışında "
                    "[system sync: log sources outside the policy networks]: 198.51.100.7 "
                    "(açılmadı [not opened])",
         "time": report["alerts"][1]["time"]},
    ]  # fmt: skip
    assert sorted(path.name for path in site.system.iterdir()) == [], "a dry run writes nothing"
    assert not (site.programdata / "zamane" / "approved").exists()


def test_system_sync_takes_the_fast_path_when_nothing_changed(engine: str, tmp_path: Path) -> None:
    """The inputs of the last successful run (configuration, collector acknowledgement,
    policy, staged clients) unchanged: nothing is checked or applied, no event is written.
    status.json is written again with what it said and a new time: ArciAdmin's start-up ping
    (Event 4101) is answered by that change (agent.json ``system_task``)."""
    site = SyncSite(tmp_path)
    previous = {
        "schema": "arcilogger.admin-system/1", "at": "2026-10-25T10:10:00+03:00", "ok": True,
        "code": "source_outside_policy", "applied_config_sha256": site.plan["config_sha256"],
        "collector_ack_sha256": site.plan["collector_ack_sha256"],
        "firewall": {"managed": True, "strict_outbound": True,
                     "syslog_addresses": ["172.20.10.1"], "outbound_hosts": ["172.20.10.1"]},
        "time": {"peers": "172.20.10.1,0x8", "changed_at": "2026-10-24T09:00:00+03:00"},
        "jars": {"staged": 0, "promoted": 0},
    }  # fmt: skip
    site.write("status.json", previous)
    site.write("sync-state.json", site.sync_state())
    result, report = site.run(engine)
    assert result.returncode == 0, result.stdout + result.stderr
    assert report["fast_path"] is True
    assert _steps(report) == {"plan": ("done", None)}
    assert report["events"] == []
    assert report["journal"] == []
    assert report["alerts"] == []
    status = _system_status(report)
    before = parse_document(SystemStatus, json.dumps(previous).encode())
    assert status.at > before.at
    assert status.model_copy(update={"at": before.at}) == before
    for changed in ("policy", "staged", "config", "status"):
        site = SyncSite(tmp_path / changed)
        if changed != "status":  # without status.json the run is a full one
            site.write("status.json", previous)
        site.write("sync-state.json", site.sync_state())
        if changed == "policy":
            site.write_policy(hold_hours=1)
        elif changed == "staged":
            (site.web / f"{'c3' * 32}.jar").write_bytes(b"another upload")
        else:
            site.plan["config_sha256"] = "d4" * 32
        _, report = site.run(engine)
        assert report["fast_path"] is False, changed


@pytest.mark.parametrize(
    ("before", "senders", "journal"),
    [
        (["172.20.10.1", "172.20.20.0/24", "172.20.30.0/24"], ["172.20.10.1"], 1),
        (["172.20.10.1"], ["172.20.10.1", "172.20.20.0/24", "172.20.40.7"], 3),
        (["172.20.10.1", "172.20.20.0/24"], ["172.20.10.1", "172.20.20.0/24"], None),
        (["172.20.10.1"], [], 0),
    ],
    ids=["narrowed", "widened", "unchanged", "last-source-off"],
)
def test_system_sync_moves_the_syslog_senders_with_the_configuration(
    engine: str, tmp_path: Path, before: list[str], senders: list[str], journal: int | None
) -> None:
    """Contract 2.8.3: what the senders were (status.json) and what they become; a firewall
    journal line only when they change (imported as admin.system)."""
    site = SyncSite(tmp_path)
    previous = {
        "schema": "arcilogger.admin-system/1", "at": "2026-10-25T10:10:00+03:00", "ok": True,
        "code": None, "applied_config_sha256": "e5" * 32, "collector_ack_sha256": None,
        "firewall": {"managed": True, "strict_outbound": True, "syslog_addresses": before,
                     "outbound_hosts": ["smtp.ornek.example", "172.20.10.1"]},
        "time": {"peers": "172.20.10.1,0x8 time.ume.tubitak.gov.tr,0xA", "changed_at": None},
        "jars": {"staged": 0, "promoted": 0},
    }  # fmt: skip
    parse_document(SystemStatus, json.dumps(previous).encode())
    site.write("status.json", previous)
    site.plan["firewall"]["syslog_addresses"] = senders
    site.plan["jars"]["promote"] = []
    result, report = site.run(engine)
    assert result.returncode == 0, result.stdout + result.stderr
    operation = "set" if senders else "remove"
    assert _sync_changes(report)["ARCILOGGER Syslog UDP"] == (operation, senders)
    assert _system_status(report).firewall.syslog_addresses == tuple(senders)
    lines = [line for line in _journal(report) if line.change == "firewall"]
    if journal is None:
        assert lines == []
    else:
        assert len(lines) == 1
        assert lines[0].firewall is not None
        assert lines[0].firewall.syslog_addresses_count == journal


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (
            "outside-policy",
            "198.51.100.7: izin verilen ağların dışında [outside the allowed networks]",
        ),
        ("too-wide", "172.0.0.0/8: /8, izin verilen en geniş ağ /16"),
        ("bad-host", "[invalid host name]: smtp.ornek.example;calc"),
        ("bad-time", "time.primary: -ntp.ornek.example"),
        ("other-installation", "[not in this installation's zamane\\web]"),
        ("not-known", f"jars.promote: {KNOWN_SHA}"),
    ],
)
def test_system_sync_refuses_a_plan_value_before_any_change(
    engine: str, tmp_path: Path, change: str, problem: str
) -> None:
    """Step 3: every value is checked again; one refused value stops the run before the
    firewall, the time or a client changes (system_plan_invalid, Event 4106 error, R20-admin),
    and status.json keeps the blocks that are still in force."""
    site = SyncSite(tmp_path)
    firewall = site.plan["firewall"]
    if change == "outside-policy":
        firewall["syslog_addresses"] = [*firewall["syslog_addresses"], "198.51.100.7"]
    elif change == "too-wide":
        firewall["syslog_addresses"] = ["172.0.0.0/8"]
    elif change == "bad-host":
        firewall["outbound"][0]["host"] = "smtp.ornek.example;calc"
    elif change == "bad-time":
        site.plan["time"]["primary"] = "-ntp.ornek.example"
    elif change == "other-installation":
        site.plan["jars"]["promote"][0]["staged"] = (
            f"C:\\ProgramData\\ARCILOGGER\\zamane\\web\\{KNOWN_SHA}.jar"
        )
    else:
        site.plan["jars"]["promote"][0]["reason"] = "hold"
    result, report = site.run(engine)
    assert result.returncode == 1, result.stdout + result.stderr
    assert report["code"] == "system_plan_invalid"
    assert _steps(report) == {"plan": ("done", None), "check": ("failed", "system_plan_invalid")}
    assert any(problem in found for found in report["problems"]), report["problems"]
    assert report["firewall"] is None
    assert report["journal"] == []
    assert _events(report) == [(4106, "Error")]
    assert [(a["rule"], a["details"]) for a in report["alerts"]] == [
        ("R20-admin", {"code": "system_plan_invalid"})
    ]
    status = _system_status(report)
    assert (status.ok, status.code) == (False, "system_plan_invalid")
    assert status.firewall.managed is False, "nothing applied yet: what status.json said"


def test_system_sync_reports_a_plan_it_cannot_read(engine: str, tmp_path: Path) -> None:
    site = SyncSite(tmp_path)
    site.plan = {"schema": "arcilogger.system-plan/2"}
    result, report = site.run(engine)
    assert result.returncode == 1
    assert report["code"] == "system_plan_failed"
    assert "[is not arcilogger.system-plan/1]" in report["problems"][0]
    status = _system_status(report)
    assert (status.ok, status.code) == (False, "system_plan_failed")
    assert _events(report) == [(4106, "Error")]
    assert report["alerts"][0]["rule"] == "R20-admin"


def test_system_sync_does_nothing_while_browser_administration_is_off(
    engine: str, tmp_path: Path
) -> None:
    """-DisableBrowserAdministration (or an invalid policy.json): no plan, no change, exit 0;
    the installer's firewall, time and client stay as they are."""
    site = SyncSite(tmp_path)
    site.write_policy(enabled=False)
    result, report = site.run(engine)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _steps(report) == {"policy": ("skipped", None)}
    assert report["status"] is None
    assert report["events"] == []
    site.policy.write_text("{", encoding="utf-8")
    result, report = site.run(engine)
    assert (result.returncode, _steps(report)) == (0, {"policy": ("skipped", None)})


def test_system_sync_reads_a_plan_file_only_in_a_dry_run(engine: str, tmp_path: Path) -> None:
    """The real task always takes its plan from system-plan, never from a file."""
    site = SyncSite(tmp_path)
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(site.plan), encoding="utf-8")
    result, report = site.run(engine, "-PlanPath", str(plan), plan=False)
    assert result.returncode != 0
    needle = _unwrapped("-PlanPath yalnızca -DryRun ile [only with -DryRun]")
    assert needle in _unwrapped(result.stdout + result.stderr)
    assert report == {}


def test_system_sync_skips_a_firewall_it_does_not_manage(engine: str, tmp_path: Path) -> None:
    """An installation with -SkipFirewall: the step is skipped (firewall_not_managed, a
    warning), the rest of the plan is applied."""
    site = SyncSite(tmp_path)
    site.firewall_state.unlink()
    result, report = site.run(engine)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _steps(report)["system.firewall"] == ("skipped", "firewall_not_managed")
    assert report["firewall"] is None
    status = _system_status(report)
    assert (status.ok, status.code, status.firewall.managed) == (
        True,
        "firewall_not_managed",
        False,
    )
    assert _steps(report)["jar.promotion"] == ("done", None)


def test_system_sync_applies_a_changed_time_source(engine: str, tmp_path: Path) -> None:
    site = SyncSite(tmp_path)
    site.plan["time"] = {"primary": "ntp.ornek.example", "fallback": "time.ume.tubitak.gov.tr",
                         "changed": True}  # fmt: skip
    result, report = site.run(engine)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _steps(report)["system.time"] == ("done", None)
    peers = "ntp.ornek.example,0x8 time.ume.tubitak.gov.tr,0xA"
    assert report["time"]["peers"] == peers
    status = _system_status(report)
    assert status.time.peers == peers
    assert status.time.changed_at is not None
    times = [line.time for line in _journal(report) if line.change == "time"]
    assert len(times) == 1
    assert times[0] is not None
    assert times[0].peers == peers


@pytest.mark.skipif(sys.platform == "win32", reason="a symbolic link needs a privilege on Windows")
def test_system_sync_refuses_a_staged_client_behind_a_link(engine: str, tmp_path: Path) -> None:
    """A reparse point (a symbolic link or junction) in zamane\\web could make the copy read
    a file elsewhere: the promotion is refused, the run reports system_sync_failed."""
    site = SyncSite(tmp_path)
    elsewhere = tmp_path / "elsewhere.jar"
    elsewhere.write_bytes(KNOWN_CLIENT)
    site.staged.unlink()
    site.staged.symlink_to(elsewhere)
    result, report = site.run(engine)
    assert result.returncode == 1
    assert report["code"] == "system_sync_failed"
    assert report["jars"]["promote"][0]["result"] == "refused: missing or a reparse point"
    assert _steps(report)["jar.promotion"] == ("failed", "system_sync_failed")
    assert _steps(report)["system.firewall"] == ("done", None), "the other steps still run"
    status = _system_status(report)
    assert (status.ok, status.code) == (False, "system_sync_failed")
    assert status.applied_config_sha256 is None, "not applied: what status.json said before"
    assert [a["details"] for a in report["alerts"]] == [{"code": "system_sync_failed"}]
    assert (4107, "Warning") not in _events(report)


def test_system_sync_records_a_new_upload_and_never_runs_it(engine: str, tmp_path: Path) -> None:
    """A staged client that is no known release is only recorded (first_seen, Event 4104);
    it runs after approve-jar on the console. One approved before stays approved, one whose
    content does not match its name is not recorded and reported (payload_mismatch, R20-admin)."""
    site = SyncSite(tmp_path)
    site.plan["problems"] = []
    upload = b"an uploaded client nobody knows"
    (site.web / f"{sha256_bytes(upload)}.jar").write_bytes(upload)
    (site.web / f"{'f6' * 32}.jar").write_bytes(b"content of another hash")
    approved = site.programdata / "zamane" / "approved" / f"{KNOWN_SHA}.jar"
    site.write("jars.json", {
        "schema": "arcilogger.admin-jars/1", "staged": [],
        "approved": [{"sha256": KNOWN_SHA, "path": str(approved),
                      "approved_at": "2026-10-20T09:00:00+03:00",
                      "approved_by": "console:bt-yonetici"}],
    })  # fmt: skip
    parse_document(JarsFile, (site.system / "jars.json").read_bytes())
    result, report = site.run(engine)
    assert result.returncode == 0, result.stdout + result.stderr
    assert report["jars"]["promote"][0]["result"] == "approved already"
    assert report["jars"]["staged"] == [{"sha256": sha256_bytes(upload)}]
    assert [event for event in _events(report) if event[0] != 4106] == [(4104, "Warning")]
    assert "approve-jar" in report["events"][0]["message"]
    assert any("f6f6" in problem and "[not recorded" in problem for problem in report["problems"])
    status = _system_status(report)
    assert (status.ok, status.jars.staged, status.jars.promoted) == (True, 1, 1)
    assert status.code == "payload_mismatch"
    assert [line.change for line in _journal(report)] == ["firewall"]
    assert [(a["rule"], a["details"]) for a in report["alerts"]] == [
        ("R20-admin", {"code": "payload_mismatch"})
    ]
    assert "f6f6" in report["alerts"][0]["message"]


_PROMOTION_SCRIPT = r"""
param([string]$ModulePath, [string]$Root, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
Import-Module $ModulePath -Force
$out = [ordered]@{}
$staged = Join-Path $Root 'staged.jar'
[System.IO.File]::WriteAllBytes($staged, [byte[]](1..64))
$sha = Get-ArciFileSha256 -Path $staged
$approved = Join-Path $Root 'approved'
$target = Join-Path $approved "$sha.jar"
$out['copied'] = Copy-ArciApprovedJar -Source $staged -Target $target -Sha256 $sha
$out['copy hash'] = Get-ArciFileSha256 -Path $target
$out['again'] = Copy-ArciApprovedJar -Source $staged -Target $target -Sha256 $sha
# The staged file changed after it was hashed: the copy does not match and is deleted.
$other = 'ab' * 32
$out['changed'] = Copy-ArciApprovedJar -Source $staged -Target (Join-Path $approved "$other.jar") `
    -Sha256 $other
$out['left'] = @(Get-ChildItem -LiteralPath $approved -Force | ForEach-Object { $_.Name } |
        Sort-Object)
# A file under the hash's name with other content is replaced, never run.
$second = Join-Path $Root 'approved2'
[void](New-Item -ItemType Directory -Path $second)
[System.IO.File]::WriteAllBytes((Join-Path $second "$sha.jar"), [byte[]](9, 9, 9))
$out['replaced'] = Copy-ArciApprovedJar -Source $staged -Target (Join-Path $second "$sha.jar") `
    -Sha256 $sha
$out['replaced hash'] = Get-ArciFileSha256 -Path (Join-Path $second "$sha.jar")

# jars.json: approve-jar wrote meanwhile; both writers' entries stay, the one on disk wins.
function Staged([string]$Sha, [string]$Seen) {
    [pscustomobject][ordered]@{ sha256 = $Sha; first_seen = $Seen }
}
function Approved([string]$Sha, [string]$By) {
    [pscustomobject][ordered]@{
        sha256 = $Sha; path = "C:\z\$Sha.jar"; approved_at = '2026-10-25T10:00:00+03:00'
        approved_by = $By
    }
}
$a = 'a1' * 32
$b = 'b2' * 32
$c = 'c3' * 32
$written = [pscustomobject]@{
    staged = @((Staged $a '2026-10-24T09:00:00+03:00'))
    approved = @((Approved $a 'console:bt-yonetici'))
}
$merged = Merge-ArciJarsDocument -Written $written `
    -Staged @((Staged $a '2026-10-25T09:00:00+03:00'), (Staged $b '2026-10-25T09:05:00+03:00')) `
    -Approved @((Approved $c 'known'), (Approved $a 'known'))
$out['merged'] = $merged
$out['alone'] = Merge-ArciJarsDocument -Written $null `
    -Staged @((Staged $b '2026-10-25T09:05:00+03:00')) -Approved @()

# data-root.txt as the core reads it (config.recorded_data_root), and who may own it.
$data = Join-Path $Root 'data'
$records = [ordered]@{}
function Record([string]$Name, [byte[]]$Bytes, [string]$Owner) {
    $path = Join-Path $Root $Name
    if ($null -ne $Bytes) { [System.IO.File]::WriteAllBytes($path, $Bytes) }
    $arguments = @{ Path = $path }
    if ($Owner) { $arguments['Owner'] = $Owner }
    $found = Read-ArciDataRootRecord @arguments
    $records[$Name] = [ordered]@{
        exists = $found.Exists; value = $found.Value; problem = $found.Problem
    }
}
$utf8 = New-Object System.Text.UTF8Encoding -ArgumentList $false
# The owner as Windows would report it for a file the installer wrote (elevated: Administrators).
$admins = 'S-1-5-32-544'
Record 'good.txt' ([byte[]](@(0xEF, 0xBB, 0xBF) + $utf8.GetBytes("$data`r`n"))) $admins
Record 'two-lines.txt' $utf8.GetBytes("$data`n$data`n") $admins
Record 'relative.txt' $utf8.GetBytes("data`n") $admins
Record 'empty.txt' ([byte[]]@()) $admins
# As Notepad saves "Unicode": UTF-16 with its byte order mark.
$utf16 = [System.Text.Encoding]::Unicode
Record 'utf16.txt' ([byte[]](@($utf16.GetPreamble()) + @($utf16.GetBytes("$data`n")))) $admins
Record 'agent-owned.txt' $utf8.GetBytes("$data`n") (Get-ArciServiceSid 'ArciAdmin')
Record 'missing.txt' $null $admins
$out['records'] = $records

function Facts([string]$Value, [string]$Problem) {
    [pscustomobject]@{ Path = 'data-root.txt'; Exists = $true; Value = $Value; Problem = $Problem }
}
$none = [pscustomobject]@{ Path = 'data-root.txt'; Exists = $false; Value = $null; Problem = $null }
$resolved = [ordered]@{}
foreach ($case in @(
        @('record', (Facts 'D:\ARCILOGGER' $null), 'd:/arcilogger/', '', $false),
        @('moved by the agent', (Facts 'D:\ARCILOGGER' $null), 'E:\ELSEWHERE', '', $false),
        @('moved on purpose', (Facts 'D:\ARCILOGGER' $null), 'E:\ELSEWHERE', 'E:\ELSEWHERE',
            $false),
        @('given differs from the configuration', $none, 'E:\ELSEWHERE', 'F:\OTHER', $false),
        @('record unusable', (Facts $null 'UTF-8 değil [not UTF-8]'), 'D:\ARCILOGGER', '', $false),
        @('record unusable, given', (Facts $null 'UTF-8 değil [not UTF-8]'), 'D:\ARCILOGGER',
            'D:\ARCILOGGER', $false),
        @('before the browser administration', $none, 'D:\ARCILOGGER', '', $false),
        @('record removed', $none, 'D:\ARCILOGGER', '', $true),
        @('first installation', $none, '', '', $false))) {
    $result = Resolve-ArciDataRoot -Record $case[1] -Configured $case[2] -Given $case[3] `
        -AdminInstalled:$case[4]
    $resolved[$case[0]] = [ordered]@{
        path = $result.Path; source = $result.Source; problem = $result.Problem
        replaces = $result.Replaces
    }
}
$out['resolved'] = $resolved

$senders = [ordered]@{}
foreach ($value in @('172.20.10.1', '172.20.10.5/24', '172.20.10.1/32', '10.0.0.0/8',
        ' 172.20.10.1', 'any', '2001:db8::1', '172.20.10')) {
    $senders[$value] = ConvertTo-ArciSyslogSender -Value $value
}
$out['senders'] = $senders
[System.IO.File]::WriteAllText($OutputPath, ($out | ConvertTo-Json -Depth 6))
"""


@pytest.fixture
def promotion(engine: str, tmp_path: Path) -> dict[str, Any]:
    output = tmp_path / "report.json"
    script = write_script(tmp_path / "promotion.ps1", _PROMOTION_SCRIPT)
    result = run_powershell(
        engine, script, "-ModulePath", str(MODULE), "-Root", str(tmp_path), "-OutputPath",
        str(output),
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    report: dict[str, Any] = read_json(output)
    return report


def test_jar_promotion_copies_and_checks_the_copy(promotion: dict[str, Any]) -> None:
    """Contract 2.8.3 step 6 (Copy-ArciApprovedJar): the copy is hashed before it gets its
    name; one that does not match (the staged file changed after it was hashed) is deleted and
    the run fails; a file of other content under the hash's name is replaced."""
    sha = sha256_bytes(bytes(range(1, 65)))
    assert promotion["copied"] is None
    assert promotion["copy hash"] == sha
    assert promotion["again"] is None
    assert "[the copy does not match, deleted]" in promotion["changed"]
    assert promotion["left"] == [f"{sha}.jar"], "no copy and no temporary file stays"
    assert promotion["replaced"] is None
    assert promotion["replaced hash"] == sha


def test_jars_file_keeps_the_entries_of_both_writers(promotion: dict[str, Any]) -> None:
    """Day 0 note D0-16 (Merge-ArciJarsDocument): ApplySystem re-reads jars.json right before
    it writes; an approval approve-jar recorded meanwhile stays, with its approved_by, and so
    does every entry of either side, one per SHA-256."""
    merged = promotion["merged"]
    parse_document(JarsFile, json.dumps(merged).encode())
    a, b, c = "a1" * 32, "b2" * 32, "c3" * 32
    assert [(e["sha256"], e["first_seen"]) for e in merged["staged"]] == [
        (a, "2026-10-24T09:00:00+03:00"), (b, "2026-10-25T09:05:00+03:00"),
    ]  # fmt: skip
    assert [(e["sha256"], e["approved_by"]) for e in merged["approved"]] == [
        (a, "console:bt-yonetici"), (c, "known"),
    ]  # fmt: skip
    assert [e["sha256"] for e in promotion["alone"]["staged"]] == [b]
    assert promotion["alone"]["approved"] == []


def test_data_root_record_is_read_as_the_core_reads_it(
    promotion: dict[str, Any], tmp_path: Path
) -> None:
    """data-root.txt (Day 0 notes D0-2, WP2-1): one line with an absolute path, UTF-8 with or
    without a BOM; anything else fails closed. A record ArciAdmin owns (it may create files in
    that folder) cannot be used either: an owner can change the file's rights."""
    records = promotion["records"]
    data = str(tmp_path / "data")
    assert records["good.txt"] == {"exists": True, "value": data, "problem": None}
    for name in ("two-lines.txt", "relative.txt", "empty.txt"):
        assert "[not one line with an absolute path]" in records[name]["problem"], name
    assert records["utf16.txt"]["problem"] == "UTF-8 değil [not UTF-8]"
    assert "[not owned by Administrators or SYSTEM]" in records["agent-owned.txt"]["problem"]
    assert records["missing.txt"] == {"exists": False, "value": None, "problem": None}


def test_data_root_comes_from_the_record_not_from_the_configuration(
    promotion: dict[str, Any],
) -> None:
    """Resolve-ArciDataRoot: ArciAdmin can write data_dir, so a run never follows a changed one;
    only -DataRoot moves the record, and the record decides when it exists."""
    resolved = promotion["resolved"]
    assert resolved["record"] == {
        "path": "D:\\ARCILOGGER",
        "source": "record",
        "problem": None,
        "replaces": None,
    }
    moved = resolved["moved by the agent"]
    assert moved["path"] is None
    assert "E:\\ELSEWHERE" in moved["problem"]
    assert "D:\\ARCILOGGER" in moved["problem"]
    assert '-DataRoot "E:\\ELSEWHERE"' in moved["problem"]
    assert resolved["moved on purpose"] == {
        "path": "E:\\ELSEWHERE", "source": "parameter", "problem": None,
        "replaces": "D:\\ARCILOGGER",
    }  # fmt: skip
    assert (
        "[differs from data_dir in arcilogger.toml]"
        in (resolved["given differs from the configuration"]["problem"])
    )
    assert "[cannot be used]" in resolved["record unusable"]["problem"]
    assert resolved["record unusable, given"]["path"] == "D:\\ARCILOGGER"
    assert resolved["record unusable, given"]["replaces"] == "(UTF-8 değil [not UTF-8])"
    assert resolved["before the browser administration"]["source"] == "config"
    assert "[the data root record is missing" in resolved["record removed"]["problem"]
    assert resolved["first installation"] == {
        "path": None,
        "source": "auto",
        "problem": None,
        "replaces": None,
    }


def test_source_addresses_as_system_plan_gives_them_to_the_firewall(
    promotion: dict[str, Any],
) -> None:
    """ConvertTo-ArciSyslogSender follows arcilogger_core.admin.systemplan: host bits cleared,
    a /32 as the address; anything but IPv4 is no sender."""
    assert promotion["senders"] == {
        "172.20.10.1": "172.20.10.1", "172.20.10.5/24": "172.20.10.0/24",
        "172.20.10.1/32": "172.20.10.1", "10.0.0.0/8": "10.0.0.0/8",
        " 172.20.10.1": "172.20.10.1", "any": None, "2001:db8::1": None, "172.20.10": None,
    }  # fmt: skip


def _record_setup(root: Path, record: str | None, *, admin: bool = False) -> Path:
    """A bundle and a kept configuration (data_dir = <root>/data/ARCILOGGER), with data-root.txt
    naming ``record`` and, ``admin``, the folder of the browser administration."""
    bundle = make_fake_bundle(root)
    _existing_config(root, 'site_name = "Kurum A.Ş."\n[clock]\nntp_server = "10.0.0.1"\n')
    programdata = root / "programdata" / "ARCILOGGER"
    if record is not None:
        (programdata / "data-root.txt").write_text(record + "\n", encoding="utf-8")
    if admin:
        (programdata / "admin").mkdir()
    return bundle


def test_dry_run_takes_the_data_root_from_its_record(engine: str, tmp_path: Path) -> None:
    """Day 0 note D0-2: ArciAdmin can write data_dir, the record only administrators. A run never
    follows a data_dir that differs from data-root.txt (it would re-record it and point the
    services and tasks at it): it stops before any change and names both; only -DataRoot moves
    the record, and a record removed while the browser administration is installed needs it."""
    data = str(tmp_path / "moved" / "data" / "ARCILOGGER")
    elsewhere = str(tmp_path / "moved" / "elsewhere")
    bundle = _record_setup(tmp_path / "moved", elsewhere)
    result, plan = dry_run(engine, tmp_path / "moved", bundle, data_root=False)
    assert_dry_run_exit(result, plan)
    problem = next(text for text in plan["failures"] if "data-root.txt" in text)
    assert data in problem
    assert elsewhere in problem
    assert f'-DataRoot "{data}"' in problem
    assert plan["paths"]["data_root"] == elsewhere, "the preflight looks at the recorded root"
    # The same move, made deliberately: -DataRoot equal to data_dir writes the record anew.
    result, plan = dry_run(engine, tmp_path / "moved", bundle)
    assert_dry_run_exit(result, plan)
    assert not [text for text in plan["failures"] if "data-root.txt" in text]
    items = {item["id"]: item for item in plan["items"]}
    assert items["preflight.data-root"]["status"] == "warn"
    assert elsewhere in items["preflight.data-root"]["text"]
    assert items["config.data-root"]["detail"] == data
    # The record and data_dir agree: the record decides, nothing is said but where it came from.
    same = tmp_path / "same"
    bundle = _record_setup(same, str(same / "data" / "ARCILOGGER"))
    result, plan = dry_run(engine, same, bundle, data_root=False)
    assert_dry_run_exit(result, plan)
    assert not [text for text in plan["failures"] if "data-root.txt" in text]
    assert plan["paths"]["data_root"] == str(same / "data" / "ARCILOGGER")
    items = {item["id"]: item for item in plan["items"]}
    assert items["preflight.data-root"]["status"] == "ok"
    # A record that cannot be used, or none although the administration folder exists.
    for name, record, admin, words in (
        ("broken", "relative/path", False, "[cannot be used]"),
        ("removed", None, True, "[the data root record is missing"),
    ):
        root = tmp_path / name
        bundle = _record_setup(root, record, admin=admin)
        result, plan = dry_run(engine, root, bundle, data_root=False)
        assert_dry_run_exit(result, plan)
        assert any(words in text for text in plan["failures"]), (name, plan["failures"])


def test_installer_creates_the_data_root_record_anew() -> None:
    """WP6 Day 0 note: the record is deleted and written again (owner: Administrators), never
    rewritten in place: a record ArciAdmin created while it was missing would stay its own."""
    text = INSTALL_SCRIPT.read_text(encoding="utf-8-sig")
    step = _between(text, "Invoke-Step 'config.data-root'", "} $DataRoot")
    assert step.index("Remove-Item -LiteralPath $DataRootRecord") < step.index(
        "Write-ArciUtf8File -Path $DataRootRecord"
    )


# The preflight reads the sources with the installed venv's python.exe. On Windows a link to the
# test interpreter cannot run as one (exit 106, "No pyvenv.cfg file"): the sources check fails
# and the check this test is about never runs. The dry run's exit code in that case is checked
# on every platform by test_dry_run_upgrade_with_a_venv_python_that_cannot_start.
@pytest.mark.skipif(
    sys.platform == "win32",
    reason="a symbolic link to the test interpreter acts as the venv python",
)
@pytest.mark.parametrize(
    ("sources", "extra", "status"),
    [
        (["172.20.10.1", "198.51.100.7"], (), "fail"),
        (["10.0.0.0/8"], (), "fail"),
        (
            ["172.20.10.1", "198.51.100.7"],
            ("-SourceNetwork", "172.16.0.0/12,198.51.100.0/24"),
            None,
        ),
        (["172.20.10.5/24"], (), None),
        (["198.51.100.7"], ("-DisableBrowserAdministration",), "warn"),
        (["198.51.100.7"], ("-SkipFirewall",), "warn"),
    ],
    ids=["outside", "too-wide", "given-networks", "host-bits", "administration-off", "no-firewall"],
)
def test_dry_run_stops_for_a_source_outside_the_policy_networks(
    engine: str, tmp_path: Path, sources: list[str], extra: tuple[str, ...], status: str | None
) -> None:
    """ApplySystem opens 514 only to the senders policy.json allows: an enabled source outside
    the chosen networks (or wider than /16) would lose its opening at the first run after the
    upgrade, with no change in the browser. The preflight stops before any change and names the
    -SourceNetwork to give; where ApplySystem cannot narrow the rule it only warns."""
    bundle = make_fake_bundle(tmp_path, version="9.9.10")
    program = write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    (program / "venv" / "Scripts").mkdir(parents=True)
    (program / "venv" / "Scripts" / "python.exe").symlink_to(sys.executable)
    body = 'site_name = "Kurum A.Ş."\n[clock]\nntp_server = "10.0.0.1"\n'
    for i, address in enumerate(sources):
        body += f'[[sources]]\nname = "s{i}"\ntype = "fortigate"\naddress = "{address}"\n'
    body += '[[sources]]\nname = "off"\ntype = "generic"\naddress = "203.0.113.9"\n'
    body += "enabled = false\n"
    _existing_config(tmp_path, body)
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade", *extra, site_name=None)
    assert_dry_run_exit(result, plan)
    checks = [i for i in plan["items"] if i["id"] == "preflight.admin-policy-sources"]
    if status is None:
        assert checks == []
        return
    assert [check["status"] for check in checks] == [status]
    text = checks[0]["text"]
    assert "203.0.113.9" not in text, "a source switched off gets no opening anyway"
    if sources == ["10.0.0.0/8"]:
        assert "10.0.0.0/8: /8" in text
        assert "min_prefix_v4" in text
        assert "-SourceNetwork 10.0.0.0/8,172.16.0.0/12,192.168.0.0/16." in text
    else:
        assert "198.51.100.7: izin verilen ağların dışında" in text
        if status == "fail":
            assert "-SourceNetwork 10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,198.51.100.7" in text
    assert (text in plan["failures"]) == (status == "fail")


def test_dry_run_upgrade_with_a_venv_python_that_cannot_start(engine: str, tmp_path: Path) -> None:
    """The installed venv's python.exe does not run (here a file that is no program; on Windows
    also a venv that lost its pyvenv.cfg, exit 106): the preflight cannot read arcilogger.toml,
    so a real upgrade stops there with exit 2 before any change. The dry run plans on past its
    preflight failures and trips over the same file (the API's address for the service
    definitions): it names the error and still returns 2, what the real run would, never 3 (a
    change that failed)."""
    bundle = make_fake_bundle(tmp_path, version="9.9.10")
    program = write_version(tmp_path / "program" / "ARCILOGGER", "9.9.9", "1" * 64)
    (program / "venv" / "Scripts").mkdir(parents=True)
    (program / "venv" / "Scripts" / "python.exe").write_bytes(b"not a program\n")
    body = 'site_name = "Kurum A.Ş."\n[clock]\nntp_server = "10.0.0.1"\n'
    _existing_config(tmp_path, body + _FW_SOURCE.format("172.20.10.1"))
    result, plan = dry_run(engine, tmp_path, bundle, "-Upgrade", site_name=None, incomplete=True)
    assert_dry_run_exit(result, plan)
    assert result.returncode == 2, "the preflight failed"
    items = {item["id"]: item for item in plan["items"]}
    assert items["preflight.sources"]["status"] == "fail"
    assert items["preflight.sources"]["text"].startswith("arcilogger.toml okunamadı [unreadable]: ")
    assert items["preflight.sources"]["text"] in plan["failures"]
    stop = items["plan.incomplete"]
    assert stop["status"] == "fail"
    assert stop["text"], "the error the plan stopped at"
    stdout = _unwrapped(result.stdout)
    assert _unwrapped(f"HATA [error]: {stop['text']}") in stdout
    assert _unwrapped("[dry run stopped at this error; a real run would stop at the preflight") in (
        stdout
    )
    assert _unwrapped("[failed; fix the error and run again]") not in stdout


def test_dry_run_returns_3_for_an_error_in_its_preflight(engine: str, tmp_path: Path) -> None:
    """An error the preflight itself does not catch (here in the data drive checks; on Windows
    also a CIM call or the port owners) stops the real run with 3 (failed, run again), whether
    or not a check failed before it. The dry run runs the same preflight and returns the same:
    only planning on past the preflight's failures returns 2 when it stops at an error."""
    bundle = make_fake_bundle(tmp_path)
    module = bundle / "installer" / "ArciInstall.psm1"
    anchor = "\nExport-ModuleMember -Function @("
    text = module.read_text(encoding="utf-8-sig")
    assert text.count(anchor) == 1
    broken = "\nfunction Get-ArciDataDriveChecks { throw 'simulated drive error' }\n"
    module.write_text(text.replace(anchor, broken + anchor), encoding="utf-8-sig")
    write_sums(bundle)
    # A first installation without -SiteName: that check fails before the drive checks run.
    result, plan = dry_run(engine, tmp_path, bundle, site_name=None)
    items = {item["id"]: item for item in plan["items"]}
    assert items["preflight.site-name"]["status"] == "fail"
    assert items["preflight.site-name"]["text"] in plan["failures"]
    assert "preflight.drive" not in items
    assert "preflight.postgresql" not in items, "the preflight stopped at the error"
    assert result.returncode == 3, result.stdout + result.stderr
    assert plan["exit_code"] == 3
    stdout = _unwrapped(result.stdout)
    assert _unwrapped("HATA [error]: simulated drive error") in stdout
    assert _unwrapped("[failed; fix the error and run again]") in stdout
    assert _unwrapped("[dry run stopped at this error") not in stdout
