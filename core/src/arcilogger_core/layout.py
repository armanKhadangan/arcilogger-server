"""Where ARCILOGGER keeps its files under the data directory (``D:\\ARCILOGGER`` on the server).

::

    spool/<source>/<YYYY-MM-DD>.log            today's raw files (collector, append-only)
    vault/<YYYY>/<MM>/<DD>/<source>.log.gz     sealed raw files
    vault/<YYYY>/<MM>/<DD>/audit.jsonl.gz      ARCILOGGER audit log of the day
    vault/<YYYY>/<MM>/<DD>/manifest-<day>.json and manifest-<day>.json.zd
    vault/deletions/                           sealed deletion records and the chain anchor
    vault/renewals/                            renewal records and their tokens (re-stamping)
    exports/                                   evidence packages
    state/                                     job state, service status files, clock samples,
                                               the installer's record of the collector's stops
                                               (collector-maintenance.jsonl)
    state/requests/                            signed task requests of the browser
                                               administration and their results (ADR-0014)
    state/crl/                                 verified revocation lists (SİL/CRL) and their
                                               index.json, never deleted
    state/renewal/                             renewal.json and renewal.lock of the Renew task
    logs/                                      service logs
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal

SPOOL_SUFFIX = ".log"
AUDIT_SOURCE = "_audit"

#: Queues of signed task requests (``state/requests/<queue>/<id>.json``): ``seal`` for the Seal
#: task, ``tasks`` for the Requests task (credit query, TSA test, replica test).
RequestQueue = Literal["seal", "tasks"]


@dataclass(frozen=True)
class Layout:
    root: Path

    @property
    def spool(self) -> Path:
        return self.root / "spool"

    @property
    def vault(self) -> Path:
        return self.root / "vault"

    @property
    def exports(self) -> Path:
        return self.root / "exports"

    @property
    def state(self) -> Path:
        return self.root / "state"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def deletions(self) -> Path:
        return self.vault / "deletions"

    def spool_file(self, source: str, day: date) -> Path:
        return self.spool / source / f"{day.isoformat()}{SPOOL_SUFFIX}"

    def audit_spool(self, day: date) -> Path:
        """Audit entries of a day, written by the API (milestone M6) before sealing."""
        return self.spool / AUDIT_SOURCE / f"{day.isoformat()}.jsonl"

    def vault_day(self, day: date) -> Path:
        return self.vault / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"

    def manifest(self, day: date) -> Path:
        return self.vault_day(day) / f"manifest-{day.isoformat()}.json"

    def token(self, day: date) -> Path:
        return self.vault_day(day) / f"manifest-{day.isoformat()}.json.zd"

    def seal_state(self, day: date) -> Path:
        return self.state / "seal" / f"{day.isoformat()}.json"

    def replica_state(self, day: date) -> Path:
        return self.state / "replica" / f"{day.isoformat()}.json"

    def clock_samples(self, day: date) -> Path:
        return self.state / "clock" / f"{day.isoformat()}.jsonl"

    @property
    def collector_status(self) -> Path:
        return self.state / "collector-status.json"

    @property
    def collector_maintenance(self) -> Path:
        """The collector's stops of each upgrade, repair and rollback, appended by the installer
        only (one JSON line per stop and per start, UTC): Uyum Durumu card 1 shows the newest.
        A crash, a power cut or a restart by hand never writes here."""
        return self.state / "collector-maintenance.jsonl"

    @property
    def ingest_status(self) -> Path:
        return self.state / "ingest-status.json"

    @property
    def worker_status(self) -> Path:
        return self.state / "worker-status.json"

    @property
    def system_history(self) -> Path:
        """Daily disk samples of the Sistem page's forecast (the worker job ``system.sample``,
        Wave 4): drive labels and byte counts only."""
        return self.state / "system-history.json"

    @property
    def activity(self) -> Path:
        """Canlı Durum's rolling snapshot of the last 60 minutes (the worker job
        ``activity.tick``, W5-M): subject keys and per-minute bytes, never a name."""
        return self.state / "activity.json"

    @property
    def wan_rates(self) -> Path:
        """The internet line's rates over SNMP (Wave 5 §6 N4, the worker job ``snmp.poll``):
        interface names, counters and bit rates only, no secret."""
        return self.state / "wan-rates.json"

    @property
    def requests(self) -> Path:
        """Signed task requests (``arcilogger_core.admin.contract.TaskRequest``): the
        administration agent writes them, the LOCAL SERVICE tasks run and delete them."""
        return self.state / "requests"

    def request_dir(self, queue: RequestQueue) -> Path:
        """``state/requests/seal`` (Seal task) or ``state/requests/tasks`` (Requests task)."""
        return self.requests / queue

    @property
    def request_results(self) -> Path:
        """``<task request id>.json`` results written by the tasks (kept 7 days)."""
        return self.requests / "results"

    @property
    def request_seen(self) -> Path:
        """The tasks' ledger: an empty file ``<task request id>`` per request taken (7 days)."""
        return self.requests / "seen"

    @property
    def alerts(self) -> Path:
        return self.state / "alerts.jsonl"

    @property
    def credit_log(self) -> Path:
        return self.state / "credit.jsonl"

    @property
    def secret_changes(self) -> Path:
        """Who changed which stored credential, when (``arcilogger-core secret set|delete``;
        never a value). In ``state\\seal``, which only administrators and the evidence tasks may
        write (ADR-0007); the worker reads it into the audit log (``settings.secret_change``)."""
        return self.state / "seal" / "secret-changes.jsonl"

    @property
    def renewals_dir(self) -> Path:
        """Renewal records ``<YYYY-MM-DD>-<seq>.json`` and their tokens (re-stamping, Wave 5
        D1): new files only, a day folder is never touched."""
        return self.vault / "renewals"

    @property
    def crl_dir(self) -> Path:
        """Verified revocation lists stored byte for byte and their ``index.json``
        (:mod:`arcilogger_core.crl`, Wave 5 D8). Nothing here is ever deleted."""
        return self.state / "crl"

    @property
    def chain_anchor(self) -> Path:
        return self.deletions / "chain-anchor.json"

    def spool_days(self) -> list[date]:
        """All days that have at least one spool file, oldest first."""
        days: set[date] = set()
        if self.spool.is_dir():
            for source_dir in self.spool.iterdir():
                # The name first: spool\_audit is protected, a process that may only list the
                # spool (the worker, ADR-0007) need not even look at it.
                if source_dir.name == AUDIT_SOURCE or not source_dir.is_dir():
                    continue
                for file in source_dir.glob(f"*{SPOOL_SUFFIX}"):
                    try:
                        days.add(date.fromisoformat(file.stem))
                    except ValueError:
                        continue
        return sorted(days)

    def spool_files_for(self, day: date) -> list[tuple[str, Path]]:
        """``(source, path)`` for every spool file of ``day``, sorted by source name."""
        if not self.spool.is_dir():
            return []
        found = []
        for source_dir in sorted(self.spool.iterdir()):
            if not source_dir.is_dir() or source_dir.name == AUDIT_SOURCE:
                continue
            candidate = source_dir / f"{day.isoformat()}{SPOOL_SUFFIX}"
            if candidate.is_file():
                found.append((source_dir.name, candidate))
        return found
