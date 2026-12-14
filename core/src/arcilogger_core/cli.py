"""``arcilogger-core`` command line.

Windows Task Scheduler runs these commands for the evidence jobs; none of them needs the database
or the web application::

    arcilogger-core seal [--day YYYY-MM-DD]          seal closed days (default: everything due)
    arcilogger-core verify [--day D | --last N | --all] [--deep] [--json]
    arcilogger-core replica [--day D] [--test]       copy sealed days to the second location
    arcilogger-core retention [--dry-run]            delete days past retention (if enabled)
    arcilogger-core credit                           Kamu SM credit (kontör)
    arcilogger-core clock-check                      SNTP offset sample
    arcilogger-core tsa-test                         stamp and verify a random 1 KB file
    arcilogger-core requests run                     the browser administration's signed
                                                     requests: credit query, TSA test,
                                                     replica test (ADR-0014)
    arcilogger-core secret init|set|list|delete      encrypted credentials (Kamu SM, TÜRKTRUST,
                                                     database, replica, SMTP, webhooks)
    arcilogger-core secret get postgres.superuser    the bundled PostgreSQL's superuser password,
                                                     into a pipe only (the installer, 0.4.0 P1)
    arcilogger-core secret get webhook.<name>.url    a Teams/Slack webhook's URL, into a pipe
                                                     only (Set-ArciFirewall.ps1, Wave 6)
    arcilogger-core status                           summary for monitoring
    arcilogger-core config-check [--json]            what a production configuration still
                                                     lacks (organisation name, time source)
    arcilogger-core web-tls-check [--host NAME …] [--json]
                                                     the web interface's own certificate and
                                                     key ([web]); exit 1: Caddy must not use it
    arcilogger-core crl fetch [--json] | crl status  revocation lists (SİL) of the time-stamp
                                                     certificates: download, verify, store
    arcilogger-core renew [--dry-run] [--json]       re-stamp the time stamps whose TSA
                                                     certificate comes due (the Renew task)
    arcilogger-core evidence build --from D --to D [--source S …] [--extract FILE.json]
                    [--password] [--out DIR] [--pdf FILE] [--include-audit-log]
                                                     evidence package (Kanıt Paketi)
    arcilogger-core evidence verify PATH [--quick] [--json]  standalone verifier, no config
    arcilogger-core evidence purge [--keep-days 30]  delete old packages from exports/
    arcilogger-core version | info

``seal`` also runs the browser administration's signed seal requests ("Şimdi mühürle"). Every
command refuses a configuration whose ``secrets_dir`` or ``data_dir`` is not the installation's
own folder (:func:`arcilogger_core.config.check_fixed_location`).

Exit codes: 0 success, 1 a problem that needs attention, 2 usage or configuration error;
``renew`` also 3: the time-stamp server failed (retryable).
"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import platform
import secrets as pysecrets
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from functools import cached_property
from pathlib import Path
from typing import Any, cast

from pydantic import ValidationError

from arcilogger_core import PRODUCT_NAME, __version__, selftest
from arcilogger_core.admin.contract import (
    ActionResult,
    AdminLayout,
    CreditResult,
    ReplicaTestResult,
    SealResult,
    TaskKind,
    TaskRequest,
    TaskResult,
    TsaTestResult,
)
from arcilogger_core.alerts import raise_alert
from arcilogger_core.backupmirror import (
    MirrorOutcome,
    backup_folder,
    mirror_backups,
)
from arcilogger_core.backupmirror import summary as mirror_summary
from arcilogger_core.backupmirror import write_state as write_mirror_state
from arcilogger_core.chain import sealed_days, verify_range
from arcilogger_core.clockcheck import check_clock
from arcilogger_core.config import (
    WEBHOOK_SECRET_NAME,
    Config,
    ConfigLocationError,
    check_fixed_location,
    default_config_path,
    load_config,
    setup_problems,
)
from arcilogger_core.credit import check_credit
from arcilogger_core.crl import (
    CRL_SUFFIX,
    Crl,
    CrlError,
    crl_options,
    fetch,
    load_stored,
    read_index,
)
from arcilogger_core.evidence import (
    DEFAULT_KEEP_DAYS,
    EvidenceError,
    build_package,
    extract_archive,
    is_encrypted,
    load_refs,
    package_days,
    purge_expired,
    run_verifier,
)
from arcilogger_core.execpolicy import TrustAnchors
from arcilogger_core.fmt import format_bytes, format_datetime
from arcilogger_core.fsutil import atomic_write_text
from arcilogger_core.layout import Layout
from arcilogger_core.renewal import (
    LastRun,
    Outcome,
    RenewalBusyError,
    RenewalError,
    RenewalLegalRootsError,
    RenewalLockError,
    RenewalNotNeeded,
    RenewalReport,
    RenewalRun,
    RenewalStampInvalidError,
    one_run,
    renew_before_days,
    renew_held,
    renewal_status,
    write_state,
)
from arcilogger_core.replica import (
    RecordsOutcome,
    probe,
    replicate_day,
    replicate_due,
    replicate_records,
)
from arcilogger_core.retention import run_retention
from arcilogger_core.seal import DELETED, SEALED, SKIPPED, Sealer, SealOutcome, config_alert
from arcilogger_core.secretstore import (
    DATABASE_PASSWORD,
    KAMUSM_CUSTOMER,
    KAMUSM_PASSWORD,
    POSTGRES_SUPERUSER,
    REPLICA_PASSWORD,
    SMTP_PASSWORD,
    TURKTRUST_PASSWORD,
    TURKTRUST_USERNAME,
    USAGE_PSEUDONYM_KEY,
    SecretStore,
    SecretStoreError,
    record_change,
)
from arcilogger_core.smbshare import connected, unc_root
from arcilogger_core.taskrequests import clean, finish, take, task_result
from arcilogger_core.timeutil import SITE_TZ_NAME, isoformat_site, site_day, utc_now
from arcilogger_core.tsa import TsaExecutableError, make_provider, trusted_roots
from arcilogger_core.tsa.base import (
    TsaConfigurationError,
    TsaError,
    TsaNoCreditError,
    TsaRejectedError,
    TsaResponseError,
    TsaUnavailableError,
)
from arcilogger_core.tsa.verify import confirmed_legal_grade, verify_token
from arcilogger_core.webtls import check_web_tls

SECRET_NAMES = (
    KAMUSM_CUSTOMER,
    KAMUSM_PASSWORD,
    TURKTRUST_USERNAME,
    TURKTRUST_PASSWORD,
    DATABASE_PASSWORD,
    REPLICA_PASSWORD,
    SMTP_PASSWORD,
    USAGE_PSEUDONYM_KEY,
    POSTGRES_SUPERUSER,
)
#: The secrets ``secret get`` gives back: only the one the installer generated for the PostgreSQL
#: it installed and needs again on an upgrade (0.4.0 P1), and a Teams or Slack webhook's URL,
#: whose host ``Set-ArciFirewall.ps1`` opens in strict outbound mode (Wave 6 §2.4.1, manager's
#: answer 3 on #266). Every other secret is write-only.
READABLE_SECRETS = (POSTGRES_SUPERUSER,)


def _settable(name: str) -> bool:
    """A fixed secret name, or ``webhook.<name>.secret`` / ``webhook.<name>.url`` (W6-H)."""
    return name in SECRET_NAMES or WEBHOOK_SECRET_NAME.fullmatch(name) is not None


def _readable(name: str) -> bool:
    return name in READABLE_SECRETS or (
        WEBHOOK_SECRET_NAME.fullmatch(name) is not None and name.endswith(".url")
    )


log = logging.getLogger("arcilogger.cli")


class UsageError(Exception):
    pass


class SealConfigError(Exception):
    """Sealing cannot start: ``cause`` is a key of :data:`arcilogger_core.seal.CONFIG_CAUSES`."""

    def __init__(self, cause: str, error: BaseException) -> None:
        super().__init__(str(error))
        self.cause = cause
        self.error = error


class App:
    """Lazily built context for one command run."""

    def __init__(self, config_path: Path | None) -> None:
        self.config_path = config_path or default_config_path()
        self.config: Config = load_config(self.config_path)
        check_fixed_location(self.config, self.config_path)
        self.layout = Layout(self.config.data_dir)
        self.secrets = SecretStore(
            self.config.secrets_dir / "secret.key", self.config.secrets_dir / "secrets.json"
        )

    @cached_property
    def anchors(self) -> TrustAnchors:
        """What the executable policy trusts: the folder of the fixed configuration path and
        its ``admin\\policy.json``, read once per run (ADR-0014, Day 0 note D0-2)."""
        return TrustAnchors.of(self.config_path)

    @property
    def keys_dir(self) -> Path:
        """``admin\\keys`` of the installation folder: they verify the task requests."""
        return AdminLayout(self.anchors.root / "admin").keys

    def provider(self) -> Any:
        return make_provider(self.config, self.layout, self.secrets, anchors=self.anchors)

    def roots(self) -> Any:
        return trusted_roots(self.config, self.layout)


def _day(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {text!r}") from exc


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


# -- commands -------------------------------------------------------------------------------------


def cmd_info(_: argparse.Namespace) -> int:
    now = utc_now()
    print(
        "\n".join(
            [
                f"{PRODUCT_NAME} core {__version__}",
                f"Python      : {platform.python_version()} ({sys.executable})",
                f"Platform    : {platform.platform()}",
                f"Time zone   : {SITE_TZ_NAME}",
                f"UTC now     : {now.isoformat(timespec='seconds')}",
                f"Site now    : {isoformat_site(now, 'seconds')}  ({format_datetime(now)})",
                f"Config      : {default_config_path()}",
            ]
        )
    )
    return 0


def _provider_cause(app: App) -> str:
    """Why :func:`arcilogger_core.tsa.make_provider` refused the configuration."""
    tsa = app.config.tsa
    if tsa.provider == "zamane":
        if tsa.zamane_jar is None:
            return "zamane-jar"
        needed = {KAMUSM_CUSTOMER, KAMUSM_PASSWORD}
    elif tsa.provider == "turktrust":  # as tsa.preflight says for TÜRKTRUST's account
        needed = {TURKTRUST_USERNAME, TURKTRUST_PASSWORD}
    else:
        return "provider"
    try:
        stored = set(app.secrets.names())
    except (OSError, ValueError, SecretStoreError):
        return "secret-store"
    return "credentials" if not needed <= stored else "provider"


def _sealer(app: App) -> Sealer:
    """The sealer, or :class:`SealConfigError` when sealing cannot start at all."""
    try:
        provider = app.provider()
    except SecretStoreError as exc:
        raise SealConfigError("secret-store", exc) from exc
    except TsaExecutableError as exc:
        raise SealConfigError("executable", exc) from exc
    except TsaConfigurationError as exc:
        raise SealConfigError(_provider_cause(app), exc) from exc
    try:
        roots = app.roots()
    except TsaConfigurationError as exc:
        raise SealConfigError("roots", exc) from exc
    return Sealer(app.config, provider=provider, roots=roots)


def _seal_requests(app: App) -> list[TaskRequest]:
    """The browser's signed seal requests ("Şimdi mühürle"). They are optional for the Seal
    task: whatever goes wrong with their folders is logged, and the run seals every due day as
    it would without them (the 5651 pipeline never waits for the administration channel)."""
    try:
        return take(app.layout, "seal", app.keys_dir)
    except Exception:  # take() handles the file errors itself; this is for anything else
        log.exception("seal requests not taken; sealing goes on without them")
        return []


def cmd_seal(args: argparse.Namespace, app: App) -> int:
    # The browser's seal requests ("Şimdi mühürle"); a run for one --day leaves them waiting.
    requests = [] if args.day else _seal_requests(app)
    started = utc_now()
    try:
        sealer = _sealer(app)
    except SealConfigError as exc:
        # Every 5 minutes the same error: the alert is raised once a day per cause, the log
        # line every time (logs\core.log, Task Scheduler result 0x1).
        log.error("command seal failed: %s", exc)
        try:
            config_alert(app.layout, exc.cause, exc.error)
        except OSError as write_error:
            log.error("could not write alert R20-seal-config: %s", write_error)
        code = "executable_refused" if exc.cause == "executable" else "seal_failed"
        for request in requests:
            finish(app.layout, request, task_result(request, started_at=started, code=code))
        print(f"Hata: {exc}", file=sys.stderr)
        return 1
    if args.day:
        outcomes = [sealer.seal_day(args.day)]
    else:
        wanted = {request.params.day: request.id for request in requests if request.params.day}
        outcomes = sealer.seal_due(requested=wanted)
        for request in requests:
            try:
                result = _seal_result(sealer, request, outcomes, started)
            except (OSError, ValueError) as exc:  # the day state cannot be read back
                log.error("seal request %s: %s", request.id, exc)
                result = task_result(request, started_at=started, code="seal_failed")
            finish(app.layout, request, result)
        clean(app.layout)
    if not outcomes:
        print("Mühürlenecek kapanmış gün yok.")
        return 0
    for outcome in outcomes:
        print(f"{outcome.day.isoformat()}  {outcome.status:8}  {outcome.message}")
    return 0 if all(o.status == "sealed" for o in outcomes) else 1


def _seal_result(
    sealer: Sealer, request: TaskRequest, outcomes: Sequence[SealOutcome], started: datetime
) -> TaskResult:
    """What this run did with the requested day; when it did not reach the day, why: the day
    was sealed (or skipped, deleted) before, or an earlier day still waits."""
    day = request.params.day
    if day is None:  # pragma: no cover - a seal request always names its day (the model)
        raise ValueError(f"seal request {request.id} names no day")
    state = sealer.state(day)
    outcome = next((o for o in outcomes if o.day == day), None)
    if outcome is None:
        status = str(state.get("status"))
        outcome = (
            SealOutcome(day, status, f"{day} is {status}")
            if status in (SEALED, SKIPPED, DELETED)
            else SealOutcome(day, "waiting", "an earlier day is not sealed yet")
        )
    sealed = outcome.status == SEALED
    message = outcome.message
    if outcome.status in ("pending", "failed"):
        # The attempt's error text may name a file (the vault, the Zamane client) and a result
        # never does (contract 2.4.6): its code instead; the day's page shows the error.
        code = state.get("last_error_code") or "unknown"
        message = f"the sealing attempt failed ({code}); the day's details have the error"
    result = SealResult.model_validate(
        {
            "day": day,
            "status": outcome.status,
            "message": message,
            "serial": state.get("serial") if sealed else None,
            "gen_time": state.get("gen_time") if sealed else None,
        }
    )
    if not sealed:
        return task_result(request, started_at=started, code="seal_failed", result=result)
    texts = (
        f"{day.strftime('%d.%m.%Y')} günü mühürlendi ve doğrulandı.",
        f"{day.isoformat()} was sealed and verified.",
    )
    return task_result(request, started_at=started, result=result, texts=texts)


def cmd_verify(args: argparse.Namespace, app: App) -> int:
    available = sealed_days(app.layout)
    if args.day:
        days = [args.day]
    elif args.all:
        days = available
    else:
        days = available[-args.last :] if args.last else available[-1:]
    if not days:
        print("Doğrulanacak mühürlü gün yok.")
        return 0
    checks = verify_range(
        app.layout,
        days,
        app.roots(),
        deep=args.deep,
        legal_roots=app.config.tsa.legal_root_fingerprints,
    )
    ok = all(check.ok for check in checks)
    summary = {
        "at": isoformat_site(utc_now(), "seconds"),
        "from": days[0].isoformat(),
        "to": days[-1].isoformat(),
        "days": len(checks),
        "deep": args.deep,
        "ok": ok,
        "failed_days": [c.day.isoformat() for c in checks if not c.ok],
    }
    kind = "full" if args.all else "day" if args.day else f"last-{len(days)}"
    atomic_write_text(
        app.layout.state / "verify" / f"last-{kind}.json",
        json.dumps(
            {**summary, "checks": [c.as_json() for c in checks]}, ensure_ascii=False, indent=2
        )
        + "\n",
    )
    if args.all:  # the monthly full-chain result is sealed into the next manifest
        atomic_write_text(
            app.layout.state / "verify" / "pending-chain-check.json",
            json.dumps(summary, ensure_ascii=False) + "\n",
        )
    if not ok:
        raise_alert(
            app.layout.alerts,
            "R20-verify",
            "critical",
            f"Zincir doğrulaması başarısız: {', '.join(summary['failed_days'])}",
            summary,
        )
    if args.json:
        _print_json([c.as_json() for c in checks])
    else:
        for check in checks:
            state = "OK " if check.ok else "HATA"
            print(f"{check.day.isoformat()}  {state}  {'; '.join(check.errors or check.warnings)}")
    return 0 if ok else 1


def cmd_replica(args: argparse.Namespace, app: App) -> int:
    target = app.config.replica.target
    if not app.config.replica.enabled or target is None:
        print("Replika kapalı (replica.enabled = false).")
        return 0
    user = app.config.replica.user
    try:
        password = app.secrets.get(REPLICA_PASSWORD) if user else None
    except SecretStoreError as exc:
        print(f"Hata: {exc}", file=sys.stderr)
        return 2
    mirrored: MirrorOutcome | None = None
    records: RecordsOutcome | None = None
    try:
        with connected(target, user, password):
            if args.test:
                print(f"Replika bağlantısı çalışıyor: {probe(target)}")
                return 0
            outcomes = (
                [replicate_day(app.layout, args.day, target)]
                if args.day
                else replicate_due(app.layout, target)
            )
            if not args.day:
                # The deletion and renewal records go along (BACKUP.md section 5).
                records = replicate_records(app.layout, target)
    except OSError as exc:  # ShareError is an OSError; never contains the password
        raise_alert(
            app.layout.alerts,
            "R20-replica",
            "high",
            f"Replika hedefine bağlanılamadı: {exc}",
            {"target": str(target), "user": user or ""},
        )
        print(f"Replika hedefine bağlanılamadı: {exc}", file=sys.stderr)
        return 1
    for outcome in outcomes:
        print(
            f"{outcome.day.isoformat()}  {outcome.status:10}  {outcome.copied} dosya  "
            f"{outcome.message}"
        )
    if records is not None:
        print(f"{'kayıtlar':10}  {records.status:10}  {records.copied} dosya  {records.message}")
    mirror = app.config.backup.mirror_target
    if mirror is not None and not args.day:
        # A share of its own on the replica's host, with the replica's user (C6).
        try:
            with connected(mirror, user, password):
                mirrored = mirror_backups(backup_folder(app.config), mirror)
        except OSError as exc:  # ShareError: never the password; the address is taken out
            reason = (exc.strerror or str(exc)).replace(unc_root(mirror) or "\0", "<share>")
            mirrored = MirrorOutcome(error=f"the share cannot be connected: {reason}")
    if mirrored is not None:
        write_mirror_state(app.layout, mirrored, finished=utc_now())
        print(mirror_summary(mirrored))
        if not mirrored.ok:
            raise_alert(
                app.layout.alerts,
                "R20-replica",
                "medium",
                mirror_summary(mirrored),
                {"part": "backup-mirror"},
            )
    replicated = all(o.status != "failed" for o in outcomes) and (
        records is None or records.status != "failed"
    )
    return 0 if replicated and (mirrored is None or mirrored.ok) else 1


def cmd_retention(args: argparse.Namespace, app: App) -> int:
    result = run_retention(
        app.config, provider=app.provider(), roots=app.roots(), dry_run=args.dry_run
    )
    if not result.enabled:
        print(f"Saklama/imha kapalı. Süresi dolan gün sayısı: {len(result.candidates)}")
        return 0
    if args.dry_run:
        print(
            f"Silinecek günler (< {result.cutoff}): "
            + (", ".join(d.isoformat() for d in result.candidates) or "yok")
        )
        return 0
    if result.error:
        print(f"HATA: {result.error}")
        return 1
    print(f"Silinen gün: {len(result.deleted)}; imha tutanağı: {result.record or '-'}")
    return 0


def cmd_credit(_: argparse.Namespace, app: App) -> int:
    credits = check_credit(app.provider(), app.layout, app.config.tsa.credit_alert_threshold)
    if credits is None:
        print("Kontör bilgisi alınamadı ya da sağlayıcıda kontör yok.")
        return 1 if app.config.tsa.provider == "zamane" else 0
    years = credits / 365
    print(f"Kalan kontör: {credits} (~{years:.1f} yıl, günde 1 damga)")
    return 0 if credits >= app.config.tsa.credit_alert_threshold else 1


def cmd_clock(_: argparse.Namespace, app: App) -> int:
    sample = check_clock(app.config)
    if sample.get("warning"):
        log.warning("clock-check: %s", sample["warning"])
    _print_json(sample)
    offset = sample.get("offset_us")
    within = isinstance(offset, int) and abs(offset) <= app.config.clock.alert_offset_ms * 1000
    return 0 if sample.get("ok") and within else 1


@dataclass(frozen=True)
class TsaTest:
    """One stamp test: ``report`` is the JSON of ``arcilogger-core tsa-test``, None when no
    stamp was obtained (``error`` says why)."""

    report: dict[str, Any] | None
    error: str | None = None

    @property
    def verified(self) -> bool:
        return self.report is not None and self.report["verified"] is True


def run_tsa_test(app: App) -> TsaTest:
    """Stamp a random 1 KB file and verify the token independently (uses 1 credit). Shared by
    ``tsa-test`` and the browser's "Damga testi" (Requests task). A configuration that cannot
    stamp at all (no provider, no pinned roots) raises, as before."""
    folder = app.layout.state / "tsa-test"
    folder.mkdir(parents=True, exist_ok=True)
    stamp_name = utc_now().strftime("%Y%m%dT%H%M%SZ")
    sample = folder / f"tsa-test-{stamp_name}.bin"
    sample.write_bytes(pysecrets.token_bytes(1024))
    provider = app.provider()
    try:
        stamp = provider.stamp(sample)
    except TsaError as exc:
        return TsaTest(None, str(exc))
    try:  # C19: a TSA certificate already on a stored list shows here as crl-revoked
        crls: Sequence[Crl] | None = load_stored(app.layout)
    except CrlError as exc:
        log.warning("tsa-test: revocation not checked: %s", exc)
        crls = None
    result = verify_token(
        stamp.token_path.read_bytes(),
        roots=app.roots(),
        file_path=sample,
        require_critical_eku=app.config.tsa.require_critical_eku,
        crls=crls,
    )
    info = result.info
    return TsaTest(
        {
            "provider": provider.name,
            # The configuration points at the Kamu SM production server …
            "legal_grade_claimed": provider.legal_grade,
            # … and the verified chain ends at a root listed in tsa.legal_root_fingerprints.
            "legal_grade": confirmed_legal_grade(
                provider.legal_grade, result, app.config.tsa.legal_root_fingerprints
            ),
            # Compare with Kamu SM's published value before listing it as a legal root.
            "root_sha256": result.details.get("root_sha256") or None,
            "root": result.details.get("root") or None,
            "verified": result.ok,
            "errors": list(result.errors),
            "warnings": list(result.warnings),
            "gen_time": info.gen_time.isoformat() if info else None,
            "serial": info.serial if info else None,
            "tsa": info.tsa_name if info else None,
            "tsa_cert_not_after": info.tsa_cert_not_after if info else None,
            "container": info.container if info else None,
            "token": str(stamp.token_path),
        }
    )


def cmd_tsa_test(_: argparse.Namespace, app: App) -> int:
    """Connection test: stamp a random 1 KB file and verify it (uses 1 credit)."""
    test = run_tsa_test(app)
    if test.report is None:
        print(f"Zaman damgası alınamadı: {test.error}")
        return 1
    _print_json(test.report)
    return 0 if test.verified else 1


# -- the Requests task (ADR-0014; contract 2.9) ---------------------------------------------------


@dataclass(frozen=True)
class TaskDone:
    """What a task request did: ``code`` is None when it succeeded, ``texts`` then say what
    (Turkish, English); ``result`` holds the facts (never a secret or a file path)."""

    code: str | None
    result: ActionResult | None = None
    texts: tuple[str, str] | None = None


#: The code of a request of each kind that failed for a reason of its own.
FAILURE_CODES: dict[TaskKind, str] = {
    "seal": "seal_failed",
    "credit": "credit_query_failed",
    "tsa_test": "tsa_test_failed",
    "replica_test": "replica_test_failed",
}


def _not_started(exc: Exception, kind: TaskKind) -> TaskDone:
    """A request whose provider could not be built: refused by the executable policy, or the
    kind's own failure (credentials, secret store, configuration; the log has the detail)."""
    log.error("%s request: %s", kind, exc)
    refused = isinstance(exc, TsaExecutableError)
    return TaskDone("executable_refused" if refused else FAILURE_CODES[kind])


def run_credit_request(app: App) -> TaskDone:
    """The credit query ("Kontör sorgula"): the daily credit check, now (``credit.jsonl``,
    ``R20-credit``)."""
    threshold = app.config.tsa.credit_alert_threshold
    try:
        provider = app.provider()
    except (TsaError, SecretStoreError) as exc:
        return _not_started(exc, "credit")
    credits = check_credit(provider, app.layout, threshold)
    if credits is None:
        return TaskDone("credit_query_failed")
    return TaskDone(
        None,
        CreditResult(credits=credits, threshold=threshold, below_threshold=credits < threshold),
        (
            f"Kalan kontör: {credits} (uyarı eşiği {threshold}).",
            f"Credits left: {credits} (alert threshold {threshold}).",
        ),
    )


def run_tsa_test_request(app: App) -> TaskDone:
    """The stamp test ("Damga testi", 1 credit): ``tsa-test``, its JSON without the token's
    path as the result."""
    try:
        test = run_tsa_test(app)
    except (TsaError, SecretStoreError) as exc:
        return _not_started(exc, "tsa_test")
    if test.report is None:
        log.warning("tsa_test request: no time stamp: %s", test.error)
        return TaskDone("tsa_test_failed")
    facts = TsaTestResult.model_validate(
        {key: value for key, value in test.report.items() if key != "token"}
    )
    if not test.verified:
        return TaskDone("tsa_test_failed", facts)
    return TaskDone(
        None,
        facts,
        (
            "Zaman damgası alındı ve bağımsız olarak doğrulandı.",
            "A time stamp was obtained and verified independently.",
        ),
    )


def _replica_problem(exc: Exception, target: Path) -> str:
    """What went wrong, without a path: a result never names one (contract 2.4.6)."""
    if isinstance(exc, SecretStoreError):
        return "the stored replica.password cannot be read (secret store)"
    if isinstance(exc, OSError) and exc.strerror:  # the file name is not part of it
        return exc.strerror
    text = str(exc)
    for path in {str(target), target.as_posix(), unc_root(target) or ""} - {""}:
        text = text.replace(path, "<replica>")
    return text


def run_replica_test_request(app: App) -> TaskDone:
    """The replica test ("Replika testi"), as ``replica --test``: connect to the share with
    ``replica.user`` and its stored password, write, read back and delete a probe file. The
    saved target is tested whether the replica is enabled yet or not."""
    target = app.config.replica.target
    if target is None:
        return TaskDone(
            "replica_test_failed", ReplicaTestResult(ok=False, message="replica.target is not set")
        )
    user = app.config.replica.user
    try:
        password = app.secrets.get(REPLICA_PASSWORD) if user else None
        with connected(target, user, password):
            probe(target)
    except (OSError, SecretStoreError) as exc:  # ShareError is an OSError, never the password
        log.warning("replica_test request: %s", exc)
        problem = _replica_problem(exc, target)
        return TaskDone("replica_test_failed", ReplicaTestResult(ok=False, message=problem))
    return TaskDone(
        None,
        ReplicaTestResult(ok=True, message="write, read back and delete work"),
        (
            "Replika paylaşımına bağlanıldı; deneme dosyası yazıldı, okundu ve silindi.",
            "The replica share was reached; a probe file was written, read back and deleted.",
        ),
    )


def cmd_requests(_: argparse.Namespace, app: App) -> int:
    """``requests run``: every valid request of ``state\\requests\\tasks``, oldest first (the
    task ``\\ARCILOGGER\\Requests``, woken by Event 4111 and every 5 minutes). Exit 0 when there
    is none or all succeeded, 1 when one failed (its result says why)."""
    runners = {
        "credit": run_credit_request,
        "tsa_test": run_tsa_test_request,
        "replica_test": run_replica_test_request,
    }
    failed = 0
    for request in take(app.layout, "tasks", app.keys_dir):  # never a seal request (its queue)
        started = utc_now()
        try:
            done = runners[request.kind](app)
        except Exception:  # one broken request must not keep the next one from running
            log.exception("task request %s (%s) failed", request.id, request.kind)
            done = TaskDone(FAILURE_CODES[request.kind])
        result = task_result(
            request, started_at=started, code=done.code, result=done.result, texts=done.texts
        )
        finish(app.layout, request, result)
        log.info("task request %s (%s): %s", request.id, request.kind, done.code or "ok")
        print(f"{request.id}  {request.kind:12}  {done.code or 'ok'}")
        failed += done.code is not None
    clean(app.layout)
    return 1 if failed else 0


def cmd_secret(args: argparse.Namespace, app: App) -> int:
    store = app.secrets
    action = args.secret_command
    if action == "init":
        key = app.config.secrets_dir / "secret.key"
        if key.exists():
            print(f"Anahtar zaten var: {key}")
            return 0
        SecretStore.create_key(key)
        print(f"Anahtar oluşturuldu: {key} (dosya izinlerini kısıtlayın)")
        return 0
    if action == "list":
        for name in store.names():
            print(f"{name}  (kayıtlı ✓)")
        return 0
    if not _settable(args.name):
        allowed = ", ".join((*SECRET_NAMES, "webhook.<name>.secret", "webhook.<name>.url"))
        raise UsageError(f"unknown secret {args.name!r}; allowed: {allowed}")
    if action == "get":
        return _reveal_secret(app, args.name)
    if action == "delete":
        deleted = store.delete(args.name)
        print("silindi" if deleted else "kayıtlı değildi")
        return _record_secret_change(app, args.name, "delete", "deleted" if deleted else "absent")
    value = getpass.getpass(f"{args.name}: ") if sys.stdin.isatty() else sys.stdin.readline()
    # A pipe from Windows PowerShell 5.1 may start with a UTF-8 BOM; it is never part of a secret.
    store.set(args.name, value.removeprefix("\ufeff").rstrip("\r\n"))
    print(f"{args.name} kaydedildi.")
    return _record_secret_change(app, args.name, "set", "stored")


def _reveal_secret(app: App, name: str) -> int:
    """The value of a readable secret on stdout, for the installer that reads it through a pipe
    (never a console, never with a line end). The read is recorded first: a read that cannot be
    recorded gives nothing."""
    if not _readable(name):
        readable = ", ".join((*READABLE_SECRETS, "webhook.<name>.url"))
        raise UsageError(f"{name!r} is write-only; readable: {readable}")
    if sys.stdout.isatty():
        raise UsageError("secret get writes only into a pipe (the installer), not to a console")
    value = app.secrets.get(name)
    if value is None:
        print(f"{name}: kayıtlı değil [not stored]", file=sys.stderr)
        return 1
    try:
        record_change(
            app.layout.secret_changes, name=name, action="read", result="read", operator=_operator()
        )
    except OSError as exc:
        print(
            f"Okuma denetim kaydına yazılamadı; değer verilmedi ({app.layout.secret_changes}: "
            f"{exc.strerror or exc}) [the read cannot be recorded; nothing given].",
            file=sys.stderr,
        )
        return 1
    log.info("secret %s: read by %s", name, _operator())
    sys.stdout.write(value)
    sys.stdout.flush()
    return 0


def _record_secret_change(app: App, name: str, action: str, result: str) -> int:
    """Credential changes are audited (spec 6.10, 8.5): the worker copies this line into the
    audit log. A change that cannot be recorded is reported, never silently accepted."""
    try:
        record_change(
            app.layout.secret_changes,
            name=name,
            action=action,
            result=result,
            operator=_operator(),
        )
    except OSError as exc:
        print(
            f"UYARI: değişiklik denetim kaydı için yazılamadı ({app.layout.secret_changes}: "
            f"{exc.strerror or exc}). Değişiklik yapıldı; bunu yöneticiye bildirin.",
            file=sys.stderr,
        )
        return 1
    log.info("secret %s: %s (%s) by %s", name, action, result, _operator())
    return 0


def cmd_status(_: argparse.Namespace, app: App) -> int:
    layout = app.layout
    days = sealed_days(layout)
    today = site_day(utc_now())
    pending = [
        d.isoformat()
        for d in Sealer(app.config, provider=_NoProvider(), roots=[]).closed_unsealed_days()
    ]

    def last_line(path: Path) -> Any:
        if not path.exists():
            return None
        lines = path.read_text(encoding="utf-8").splitlines()
        return json.loads(lines[-1]) if lines else None

    status = {
        "version": __version__,
        "tsa_provider": app.config.tsa.provider,
        "legal_grade": app.config.tsa.legal_grade,
        "last_sealed_day": days[-1].isoformat() if days else None,
        "yesterday_sealed": (today - timedelta(days=1)) in days,
        "pending_days": pending,
        "credit": last_line(layout.credit_log),
        "clock": last_line(layout.clock_samples(today)),
        "retention_enabled": app.config.retention.enabled,
        "replica_enabled": app.config.replica.enabled,
    }
    _print_json(status)
    return 0 if not pending or pending == [(today - timedelta(days=1)).isoformat()] else 1


def cmd_config_check(args: argparse.Namespace, app: App) -> int:
    """The pre-flight check of a production configuration (:func:`setup_problems`): exit code 1
    while a required value is missing, warnings alone keep 0."""
    problems = setup_problems(app.config)
    failed = any(problem.level == "error" for problem in problems)
    if args.json:
        _print_json({"ok": not failed, "problems": [asdict(problem) for problem in problems]})
    else:
        for problem in problems:
            label = "HATA [ERROR]" if problem.level == "error" else "UYARI [WARNING]"
            print(f"{label}  {problem.key}: {problem.message}")
        if not problems:
            print("Yapılandırma tamam [the configuration is complete].")
    return 1 if failed else 0


def cmd_web_tls_check(args: argparse.Namespace, app: App) -> int:
    """The installer's check of ``[web]``'s certificate and key (:mod:`arcilogger_core.webtls`)
    for the server names ``--host``: exit code 1 on an error (the installer then refuses to give
    the pair to Caddy), warnings alone keep 0. Without ``[web]`` Caddy's internal CA is used."""
    report = check_web_tls(app.config, hosts=tuple(args.host or ()), now=utc_now())
    if args.json:
        _print_json(report.as_json())
        return 0 if report.ok else 1
    if report.mode == "internal":
        print(
            "[web] sertifika vermiyor: Caddy kendi iç CA'sını kullanır (tls internal) [no own "
            "certificate in [web]: Caddy uses its internal CA (tls internal)]."
        )
        return 0
    leaf = report.certificate
    if leaf is not None:
        print(f"Sertifika [certificate]: {leaf.subject}  ({leaf.issuer})")
        print(f"  Geçerlilik [valid]: {leaf.not_before.isoformat()} - {leaf.not_after.isoformat()}")
        print(f"  Adlar [names]: {', '.join(leaf.names) or '-'}")
        print(f"  SHA-256: {leaf.sha256}")
    for problem in report.problems:
        label = "HATA [ERROR]" if problem.level == "error" else "UYARI [WARNING]"
        print(f"{label}  {problem.code}: {problem.message}")
    if report.ok and not report.problems:
        print("Sertifika ve anahtar tamam [certificate and key are fine].")
    return 0 if report.ok else 1


def cmd_selftest(args: argparse.Namespace) -> int:
    """The check after setup (0.4.0 P3, :mod:`arcilogger_core.selftest`): exit 0 all ok or
    skipped, 1 a warning, 2 a failure. It changes nothing."""
    rows = selftest.run(args.config or default_config_path())
    if args.json:
        _print_json(selftest.as_json(rows))
    else:
        print(selftest.render(rows))
    return selftest.exit_code(rows)


def cmd_crl(args: argparse.Namespace, app: App) -> int:
    """``crl fetch``: download, verify and store the revocation lists (the ``CrlFetch`` task;
    exit 0 all stored, 1 some failed and are recorded in the index, 2 no URL known).
    ``crl status``: the index and how many lists the folder holds (none is ever deleted)."""
    if args.crl_command == "status":
        return _crl_status(app)
    try:
        options = crl_options(app.config)
    except CrlError as exc:
        print(f"Yapılandırma hatası [configuration error]: {exc}", file=sys.stderr)
        return 2
    try:
        roots = app.roots()
    except TsaConfigurationError:  # no pinned root: no list can verify, the URLs are still tried
        roots = []
    try:
        run = fetch(options, app.layout, roots, utc_now())
    except CrlError as exc:
        print(f"Hata [error]: {exc}", file=sys.stderr)
        return 1
    if args.json:
        _print_json(run.as_json())
        return run.exit_code
    if not run.urls:
        print(
            "Bilinen SİL adresi yok: tsa.crl_urls boş ve sertifikalarda http/https dağıtım "
            "noktası yok [no CRL URL known: tsa.crl_urls is empty and no certificate names an "
            "http/https distribution point]."
        )
    for entry in run.lists:
        print(f"SİL doğrulandı, saklandı [CRL verified, stored]: {entry['url']} → {entry['file']}")
    for failure in run.failures:
        print(f"SİL alınamadı [CRL failed]: {failure.url} ({failure.error})")
    return run.exit_code


def _crl_status(app: App) -> int:
    """The index of ``state/crl`` with the count and total size of the stored lists (Q4)."""
    try:
        index = read_index(app.layout)
    except CrlError as exc:
        print(f"Hata [error]: {exc}", file=sys.stderr)
        return 1
    folder = app.layout.crl_dir
    files = sorted(folder.glob(f"*{CRL_SUFFIX}")) if folder.is_dir() else []
    size = sum(path.stat().st_size for path in files)
    _print_json(
        {
            "index": index,
            "files": len(files),
            "bytes": size,
            "size": f"{format_bytes(size)} ({format_bytes(size, 'en')})",
        }
    )
    return 0


#: ``last_run.error`` of ``state/renewal/renewal.json`` for a time-stamp server error without a
#: code of its own (the renewal errors carry theirs: ``renewal_stamp_invalid``,
#: ``renewal_lock_failed``).
_TSA_ERROR_CODES: tuple[tuple[type[TsaError], str], ...] = (
    (TsaUnavailableError, "tsa_unavailable"),
    (TsaNoCreditError, "tsa_no_credit"),
    (TsaRejectedError, "tsa_rejected"),
    (TsaResponseError, "tsa_response"),
)


@dataclass(frozen=True)
class _RenewError:
    """Why a ``renew`` run stopped: a code (``last_run.error``) and the TR/EN texts."""

    code: str
    message_tr: str
    message_en: str

    @classmethod
    def of(cls, exc: BaseException) -> _RenewError:
        if isinstance(exc, RenewalError | RenewalStampInvalidError):
            return cls(exc.code, exc.message_tr, exc.message_en)
        if isinstance(exc, TsaError):
            code = next((code for kind, code in _TSA_ERROR_CODES if isinstance(exc, kind)), "tsa")
            return cls(
                code,
                f"Zaman damgası alınamadı; kayıt yazılmadı: {exc}",
                f"The time stamp could not be taken; no record was written: {exc}",
            )
        return cls(
            "io_error",
            "Yeniden damgalama bir dosya hatasıyla durdu; sonraki çalışma yarım kalanı "
            f"toplar: {exc}",
            f"Re-stamping stopped on a file error; the next run tidies what is left: {exc}",
        )

    @classmethod
    def refused(cls, cause: str, exc: BaseException) -> _RenewError:
        # An error with texts of its own gives each language its own (its str() is "TR [EN]").
        text_tr = text_en = str(exc)
        if isinstance(exc, RenewalLegalRootsError):
            text_tr, text_en = exc.message_tr, exc.message_en
        return cls(
            cause,
            f"Yapılandırma yeniden damgalamaya izin vermiyor ({cause}): {text_tr}",
            f"The configuration refuses re-stamping ({cause}): {text_en}",
        )

    def as_json(self) -> dict[str, str]:
        return asdict(self)


def _renew_cause(app: App, exc: BaseException) -> str:
    """Why the run is refused: the provider cannot be made (the causes of :func:`_sealer`), or
    it claims legal grade while no listed root is pinned, or the stamp's own root is not listed
    (W5-A-13)."""
    if isinstance(exc, SecretStoreError):
        return "secret-store"
    if isinstance(exc, TsaExecutableError):
        return "executable"
    if isinstance(exc, RenewalLegalRootsError):  # legal-roots, before or after the stamp (W5-A-13)
        return exc.cause
    return _provider_cause(app)


def _fresh_status(app: App, roots: Sequence[Any] | None, now: datetime) -> RenewalReport | None:
    """The statuses after a run that wrote nothing: computed afresh when the roots are known
    (time passes while the server fails: a token turns uncovered), else None (the last known
    ones are kept)."""
    if roots is None:
        return None
    try:
        return renewal_status(app.layout, app.config, roots, now)
    except OSError as exc:
        log.warning("renew: the statuses cannot be computed: %s", exc)
        return None


def _due(report: RenewalReport | None) -> list[str]:
    tokens = report.tokens if report is not None else ()
    return [token.path for token in tokens if token.status in ("due", "uncovered")]


def cmd_renew(args: argparse.Namespace, app: App) -> int:
    """``renew``: re-stamp every time stamp that is due with one renewal record (the ``Renew``
    task, contract 2.1.3). Exit 0: renewed, or nothing was due; 1: renewed, but some token is
    still ``uncovered``; 2: the configuration refused (no provider credentials, no usable pinned
    root, a provider that cannot run); 3: the time-stamp server failed, or the run did
    (retryable; also when another run holds ``state/renewal/renewal.lock``). ``--dry-run`` takes
    no stamp and writes no record: it computes the statuses and exits 0 or 1 by the same rule.

    Every run but a busy one writes ``state/renewal/renewal.json`` (W5-A-2), also after a
    failure: ``last_run`` and ``failures_in_a_row`` are what W5-E's "Renew failed twice in a row"
    reads. A dry run writes the statuses and keeps ``last_run``; while only an earlier release's
    ``state/renewal.json`` exists it writes nothing (W5-E-8). The whole run, the state write
    included, holds ``state/renewal/renewal.lock``, so two runs never write the file over each
    other; a run that finds the lock held writes nothing. The errors are caught here: ``main``
    would turn every :class:`TsaError` into exit 1.
    """
    now = utc_now()
    try:
        with one_run(app.layout):
            return _renew_held(args, app, now)
    except RenewalBusyError as exc:
        return _renew_done(args, app, "busy", 3, now=now, error=_RenewError.of(exc))
    except RenewalLockError as exc:
        # No run can hold the lock: the failure is still recorded for the alerts.
        return _renew_done(args, app, "failed", 3, now=now, error=_RenewError.of(exc))


def _renew_held(args: argparse.Namespace, app: App, now: datetime) -> int:
    """:func:`cmd_renew` while it holds ``state/renewal/renewal.lock``."""
    try:
        roots = app.roots()
    except (TsaConfigurationError, ValueError, OSError) as exc:  # none pinned, or unreadable
        return _renew_refused(args, app, now, None, "roots", exc)
    if args.dry_run:
        try:
            report = renewal_status(app.layout, app.config, roots, now)
        except OSError as exc:
            return _renew_done(args, app, "failed", 3, now=now, error=_RenewError.of(exc))
        code = 1 if report.totals["uncovered"] else 0
        return _renew_done(args, app, "dry_run", code, now=now, report=report, due=_due(report))
    try:
        provider = app.provider()
    except (SecretStoreError, TsaConfigurationError) as exc:
        return _renew_refused(args, app, now, roots, _renew_cause(app, exc), exc)
    try:
        run = renew_held(app.layout, app.config, provider, roots, now)
    except RenewalNotNeeded as exc:
        return _renew_done(args, app, "not_needed", 0, now=now, report=exc.report)
    except TsaConfigurationError as exc:
        # Found only at stamp time: no Java, no client, or legal-roots (no listed root pinned
        # before the stamp, or the stamp's own root not listed after it; W5-A-13).
        return _renew_refused(args, app, now, roots, _renew_cause(app, exc), exc)
    except (TsaError, RenewalError, OSError, subprocess.SubprocessError) as exc:
        log.error("renew failed: %s", exc)
        fresh = _fresh_status(app, roots, now)
        return _renew_done(
            args,
            app,
            "failed",
            3,
            now=now,
            report=fresh,
            due=_due(fresh),
            error=_RenewError.of(exc),
        )
    code = 1 if run.report_after.totals["uncovered"] else 0
    return _renew_done(
        args,
        app,
        "renewed",
        code,
        now=now,
        report=run.report_after,
        due=_due(run.report_before),
        run=run,
    )


def _renew_refused(
    args: argparse.Namespace,
    app: App,
    now: datetime,
    roots: Sequence[Any] | None,
    cause: str,
    exc: BaseException,
) -> int:
    report = _fresh_status(app, roots, now)
    return _renew_done(
        args,
        app,
        "refused",
        2,
        now=now,
        report=report,
        due=_due(report),
        error=_RenewError.refused(cause, exc),
    )


def _renew_done(
    args: argparse.Namespace,
    app: App,
    outcome: str,
    code: int,
    *,
    now: datetime,
    report: RenewalReport | None = None,
    due: Sequence[str] = (),
    run: RenewalRun | None = None,
    error: _RenewError | None = None,
) -> int:
    """Write ``state/renewal/renewal.json``, print the outcome and return the exit code.

    A busy run writes nothing (the run holding the lock writes the file), nor does a dry run
    without statuses or while only an earlier release's file exists (W5-E-8); every other call
    holds ``state/renewal/renewal.lock`` (or found it unusable). A state file that cannot be
    written fails the run (exit 3): the alerts and the Sistem page judge from it."""
    written = False
    dry_run = bool(args.dry_run)
    if outcome != "busy" and (report is not None or not dry_run):
        last_run = None
        if not dry_run:
            last_run = LastRun(
                at=now,
                outcome=cast(Outcome, outcome),  # never "busy" or "dry_run" here
                exit_code=code,
                record=run.record_path if run is not None else None,
                error=error.code if error is not None else None,
            )
        try:
            state = write_state(
                app.layout,
                report,
                at=now,
                renew_before=renew_before_days(app.config),
                last_run=last_run,
            )
            written = state is not None
        except OSError as exc:
            log.error("renew: state/renewal/renewal.json not written: %s", exc)
            print(
                f"Hata [error]: state/renewal/renewal.json yazılamadı [cannot be written]: {exc}",
                file=sys.stderr,
            )
            code = 3
    if error is not None:
        print(f"Hata [error]: {error.message_tr} [{error.message_en}]", file=sys.stderr)
    if args.json:
        _print_json(
            {
                "outcome": outcome,
                "exit_code": code,
                "dry_run": dry_run,
                "record": run.record_path if run is not None else None,
                "reason": run.reason if run is not None else None,
                "due": list(due),
                "renewed": list(run.renewed) if run is not None else [],
                "discarded": list(run.discarded) if run is not None else [],
                "error": error.as_json() if error is not None else None,
                "state_written": written,
                "report": report.as_json() if report is not None else None,
            }
        )
    else:
        _print_renewal(outcome, report, due, run)
    return code


def _print_renewal(
    outcome: str, report: RenewalReport | None, due: Sequence[str], run: RenewalRun | None
) -> None:
    if outcome == "dry_run":
        print(
            "Deneme: damga alınmadı, kayıt yazılmadı [dry run: no stamp taken, no record written]."
        )
        if due:
            print(f"Yeniden damgalanacak damgalar [stamps to re-stamp] ({len(due)}):")
            for path in due:
                print(f"  {path}")
    if run is not None:
        print(
            f"Yenileme kaydı yazıldı [renewal record written]: {run.record_path} "
            f"({len(run.renewed)} damga [stamp(s)])"
        )
        if run.reason == "test":
            print(
                "UYARI [WARNING]: sağlayıcı yasal geçerli damga beyan etmiyor; bu kayıt yeniden "
                "damgalama sayılmaz (reason: test) [the provider does not claim legal grade; this "
                "record never counts as re-stamping]."
            )
    if report is None:
        return
    if outcome in ("not_needed", "dry_run") and not due:
        print("Yeniden damgalanması gereken damga yok [no time stamp is due for re-stamping].")
    totals = ", ".join(f"{status} {count}" for status, count in report.totals.items())
    print(f"Durum [status]: {totals}")
    uncovered = [token.path for token in report.tokens if token.status == "uncovered"]
    if uncovered:
        count = len(uncovered)
        print(
            f"UYARI [WARNING]: {count} damganın sertifikası yeniden damgalanmadan sona erdi; "
            "damgalar geçerliliğini korur, ancak uzun süreli kanıt için yeniden damgalama "
            f"önerilir. [{count} stamp certificate(s) expired without re-stamping; the stamps "
            "stay valid, but re-stamping is recommended for long-term evidence.]"
        )
        for path in uncovered:
            print(f"  {path}")
    for label, paths in (
        ("okunamayan damgalar [unreadable stamps]", report.unreadable),
        (
            "damgaladığı dosyayla eşleşmeyen damgalar [stamps that do not match their file]",
            report.mismatched,
        ),
    ):
        if paths:
            print(f"UYARI [WARNING]: {label}: {', '.join(paths)}")
    for note in report.notes:
        print(f"NOT [NOTE]: {note.message_tr} [{note.message_en}]")


def _operator() -> str:
    try:
        return f"cli:{getpass.getuser()}"
    except (KeyError, OSError):  # no user name in the environment (service account)
        return "cli"


def cmd_evidence(args: argparse.Namespace, app: App) -> int:
    if args.evidence_command == "purge":
        deleted = purge_expired(app.layout, args.keep_days)
        for path in deleted:
            print(f"silindi: {path.name}")
        print(f"{len(deleted)} eski kanıt paketi silindi ({args.keep_days} günden eski).")
        return 0
    try:
        refs = load_refs(args.extract) if args.extract else []
        report = args.pdf.read_bytes() if args.pdf else None
        info = build_package(
            app.layout,
            package_days(args.first, args.last),
            roots=app.roots(),
            sources=args.source,
            extract=refs,
            out_dir=args.out,
            encrypt=args.password,
            report_pdf=report,
            report_name=args.pdf.name if args.pdf else "rapor.pdf",
            created_by=args.creator or _operator(),
            lookup_id=args.lookup_id,
            reference=args.reference,
            site_name=app.config.site_name,
            crl_dir=args.crl_dir or app.layout.crl_dir,
            include_audit_log=args.include_audit_log,
            legal_root_fingerprints=app.config.tsa.legal_root_fingerprints,
        )
    except (EvidenceError, OSError) as exc:
        print(f"Kanıt paketi oluşturulamadı: {exc}", file=sys.stderr)
        return 1
    if args.json:
        data = info.as_json()
        if info.password:
            data["password"] = info.password
        _print_json(data)
        return 0
    print(f"Kanıt paketi oluşturuldu: {info.path}")
    print(f"  Paket          : {info.package_id}")
    print(f"  SHA-256        : {info.sha256}")
    print(f"  Boyut          : {format_bytes(info.size)} ({info.file_count} dosya)")
    print(f"  Günler         : {', '.join(day.isoformat() for day in info.days)}")
    print(f"  paket.json     : SHA-256 {info.index_sha256}")
    print(f"  verify.py      : SHA-256 {info.verifier_sha256} (alıcıya paketten ayrı iletin)")
    if info.legal_grade_claimed and not info.legal_grade:
        print(
            "  NOT            : günler Kamu SM üretim damgası beyan ediyor ve damgalar doğrulandı; "
            "kök sertifikanın parmak izi tsa.legal_root_fingerprints listesinde olmadığı için "
            "yasal geçerli olarak gösterilmiyor (kökün parmak izini Kamu SM'nin yayımladığı "
            "değerle karşılaştırın)"
        )
    elif not info.legal_grade:
        print("  UYARI          : yasal geçerliliği olmayan test damgalı gün(ler) var")
    if info.password:
        print(f"  Parola         : {info.password}")
        print("  Parola yalnızca şimdi gösteriliyor ve hiçbir yerde saklanmıyor.")
    return 0


def cmd_evidence_verify(args: argparse.Namespace) -> int:
    """Run ARCILOGGER's own copy of verify.py (never the package's) in an isolated Python."""
    target: Path = args.path
    extra = [flag for flag, on in (("--hizli", args.quick), ("--json", args.json)) if on]
    if args.roots is not None:
        extra += ["--kokler", str(args.roots)]
    try:
        encrypted = target.is_file() and zipfile.is_zipfile(target) and is_encrypted(target)
    except (OSError, zipfile.BadZipFile):
        encrypted = False
    if not encrypted:
        return run_verifier(target, *extra, capture=False).returncode
    if sys.stdin.isatty():
        password = getpass.getpass("Paket parolası: ")
    else:
        password = sys.stdin.readline().rstrip("\r\n")
    with tempfile.TemporaryDirectory(prefix="arcilogger-kanit-") as folder:
        try:
            extract_archive(target, Path(folder), password)
        except EvidenceError as exc:
            print(f"Paket açılamadı: {exc}", file=sys.stderr)
            return 2
        return run_verifier(Path(folder), *extra, capture=False).returncode


class _NoProvider:
    name = "none"
    legal_grade = False

    def stamp(self, file_path: Path) -> Any:  # pragma: no cover - never called by status
        raise TsaError("status does not stamp")

    def credits(self) -> int | None:  # pragma: no cover
        return None


# -- parser ---------------------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="arcilogger-core",
        description=f"{PRODUCT_NAME} core — sealing, verification and retention tools.",
    )
    parser.add_argument("--version", action="version", version=f"{PRODUCT_NAME} {__version__}")
    parser.add_argument("--config", type=Path, default=None, help="path to arcilogger.toml")
    commands = parser.add_subparsers(dest="command", metavar="<command>")
    commands.add_parser("version", help="print the version")
    commands.add_parser("info", help="print version, platform and current site time")

    seal = commands.add_parser("seal", help="seal closed days (default: all that are due)")
    seal.add_argument("--day", type=_day)

    verify = commands.add_parser("verify", help="verify sealed days and the chain")
    group = verify.add_mutually_exclusive_group()
    group.add_argument("--day", type=_day)
    group.add_argument("--last", type=int, metavar="N")
    group.add_argument("--all", action="store_true", help="the whole chain")
    verify.add_argument("--deep", action="store_true", help="also decompress and hash raw data")
    verify.add_argument("--json", action="store_true")

    replica = commands.add_parser("replica", help="copy sealed days to the second location")
    replica.add_argument("--day", type=_day)
    replica.add_argument(
        "--test", action="store_true", help="connect, write, read and delete a probe file only"
    )

    retention = commands.add_parser("retention", help="delete days past the retention period")
    retention.add_argument("--dry-run", action="store_true")

    commands.add_parser("credit", help="query the Kamu SM credit")
    commands.add_parser("clock-check", help="measure the clock offset (SNTP)")
    commands.add_parser("tsa-test", help="stamp and verify a random file (uses 1 credit)")
    requests = commands.add_parser(
        "requests", help="signed requests of the browser administration (Requests task)"
    )
    request_commands = requests.add_subparsers(dest="requests_command", required=True)
    request_commands.add_parser(
        "run", help="run the waiting credit query, TSA test and replica test requests"
    )
    commands.add_parser("status", help="summary for monitoring")
    config_check = commands.add_parser(
        "config-check", help="what a production configuration still lacks (exit 1: incomplete)"
    )
    config_check.add_argument("--json", action="store_true")
    web_tls = commands.add_parser(
        "web-tls-check", help="check [web]'s own certificate and key (exit 1: refused)"
    )
    web_tls.add_argument(
        "--host", action="append", help="a name or address users open (repeatable)"
    )
    web_tls.add_argument("--json", action="store_true")
    selftest = commands.add_parser(
        "selftest",
        help="check the installation: configuration, secrets, database, roots, time-stamp "
        "server, e-mail and clock (exit 1: a warning, 2: a failure)",
    )
    selftest.add_argument("--json", action="store_true")
    crl = commands.add_parser("crl", help="revocation lists (SİL/CRL) of the time stamps")
    crl_commands = crl.add_subparsers(dest="crl_command", required=True)
    crl_fetch = crl_commands.add_parser("fetch", help="download, verify and store the lists")
    crl_fetch.add_argument("--json", action="store_true")
    crl_commands.add_parser("status", help="the index, and the count and size of the lists")
    renew_cmd = commands.add_parser(
        "renew", help="re-stamp the time stamps whose TSA certificate comes due (Renew task)"
    )
    renew_cmd.add_argument(
        "--dry-run", action="store_true", help="only the statuses: no stamp, no record"
    )
    renew_cmd.add_argument("--json", action="store_true")

    secret = commands.add_parser("secret", help="encrypted credentials")
    secret_commands = secret.add_subparsers(dest="secret_command", required=True)
    secret_commands.add_parser("init", help="create the encryption key")
    secret_commands.add_parser("list", help="names of stored secrets")
    set_cmd = secret_commands.add_parser("set", help="store a secret (read from the console)")
    set_cmd.add_argument("name")
    delete_cmd = secret_commands.add_parser("delete", help="remove a secret")
    delete_cmd.add_argument("name")
    get_cmd = secret_commands.add_parser(
        "get",
        help="print postgres.superuser or webhook.<name>.url into a pipe (installer, firewall)",
    )
    get_cmd.add_argument("name")

    evidence = commands.add_parser("evidence", help="evidence packages (Kanıt Paketi)")
    evidence_commands = evidence.add_subparsers(dest="evidence_command", required=True)
    build = evidence_commands.add_parser("build", help="build an evidence package (ZIP)")
    build.add_argument("--from", dest="first", type=_day, required=True, metavar="YYYY-MM-DD")
    build.add_argument("--to", dest="last", type=_day, required=True, metavar="YYYY-MM-DD")
    build.add_argument(
        "--source", action="append", metavar="NAME", help="only these sources (repeatable)"
    )
    build.add_argument(
        "--extract",
        type=Path,
        metavar="FILE.json",
        help='raw lines to extract: [{"day": "YYYY-MM-DD", "source": "…", "line": N}, …]',
    )
    build.add_argument(
        "--password",
        action="store_true",
        help="AES-256 encrypted ZIP; a random password is printed once and not stored",
    )
    build.add_argument("--out", type=Path, metavar="DIR", help="output folder (default exports/)")
    build.add_argument("--pdf", type=Path, metavar="FILE", help="report to include (PDF)")
    build.add_argument("--creator", help="who builds the package (default: the OS user)")
    build.add_argument("--lookup-id", help="5651 lookup the package belongs to")
    build.add_argument("--reference", help="request reference, e.g. the authority's file number")
    build.add_argument("--crl-dir", type=Path, metavar="DIR", help="CRL folder (default state/crl)")
    build.add_argument(
        "--include-audit-log",
        action="store_true",
        help="also include each day's ARCILOGGER audit log (left out by default: it holds other "
        "requests and staff data; for internal audits only)",
    )
    build.add_argument("--json", action="store_true")
    verify_package = evidence_commands.add_parser(
        "verify", help="verify a package with the standalone verifier (needs no configuration)"
    )
    verify_package.add_argument("path", type=Path, help="package folder or ZIP file")
    verify_package.add_argument("--quick", action="store_true", help="skip decompression")
    verify_package.add_argument("--roots", type=Path, metavar="DIR", help="trust only these roots")
    verify_package.add_argument("--json", action="store_true")
    purge = evidence_commands.add_parser("purge", help="delete old packages from exports/")
    purge.add_argument("--keep-days", type=int, default=DEFAULT_KEEP_DAYS, metavar="N")
    return parser


HANDLERS = {
    "seal": cmd_seal,
    "verify": cmd_verify,
    "replica": cmd_replica,
    "retention": cmd_retention,
    "credit": cmd_credit,
    "clock-check": cmd_clock,
    "tsa-test": cmd_tsa_test,
    "requests": cmd_requests,
    "secret": cmd_secret,
    "status": cmd_status,
    "config-check": cmd_config_check,
    "web-tls-check": cmd_web_tls_check,
    "crl": cmd_crl,
    "renew": cmd_renew,
    "evidence": cmd_evidence,
}


def _setup_logging(app: App) -> None:
    logs = app.layout.logs
    logs.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(logs / "core.log", encoding="utf-8")],
        force=True,
    )


def _utf8_console() -> None:
    """Turkish text (ı, ş, ğ) must not crash on a cp1252 Windows console or pipe."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point; returns the process exit code."""
    _utf8_console()
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "version":
        print(f"{PRODUCT_NAME} {__version__}")
        return 0
    if args.command == "info":
        return cmd_info(args)
    if args.command == "evidence" and args.evidence_command == "verify":
        return cmd_evidence_verify(args)  # an auditor's machine has no arcilogger.toml
    if args.command == "selftest":
        return cmd_selftest(args)  # a configuration that does not load is one of its rows
    handler = HANDLERS.get(args.command or "")
    if handler is None:
        parser.print_help()
        return 2
    try:
        app = App(args.config)
    except ConfigLocationError as exc:
        print(f"Hata: {exc}", file=sys.stderr)
        # Sealing stops: R20-seal-config once a day, into the recorded data root only (without
        # a usable record the configured data_dir is not known to be the installation's).
        if args.command == "seal" and exc.data_root is not None:
            try:
                config_alert(Layout(exc.data_root), "location", exc)
            except OSError as write_error:
                print(f"R20-seal-config yazılamadı: {write_error}", file=sys.stderr)
        return 2
    except (OSError, ValidationError, ValueError) as exc:
        print(f"Yapılandırma okunamadı: {exc}", file=sys.stderr)
        return 2
    _setup_logging(app)
    try:
        return handler(args, app)
    except UsageError as exc:
        print(f"Hata: {exc}", file=sys.stderr)
        return 2
    except TsaError as exc:
        log.error("command %s failed: %s", args.command, exc)
        print(f"Hata: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
