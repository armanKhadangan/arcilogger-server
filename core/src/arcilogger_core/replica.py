"""Second copy of every sealed day (build specification 8.3).

The day's vault folder is copied to ``replica.target`` (a shared folder on a NAS, ideally with WORM
enabled), then every copied file is hashed again. Files already present with the same hash are
skipped; a file that exists with **different** content is never overwritten — it is reported as a
critical alert, because on a WORM share it means the replica was tampered with or corrupted.

Like ``rsync``, a file is first written under a temporary name and renamed only once its hash
matches: a copy interrupted by a power cut, a network drop or the task's time limit never leaves
a half file under the final name. The temporary files live in ``<target>/.arcilogger-staging/``,
outside the day folders, so a leftover that cannot be deleted (WORM) never looks like an unsealed
file of a day. A destination that is a strict prefix of the source was left by an interrupted copy
of an earlier version: it holds nothing the source lacks, so it is reported (high) and replaced
when the share allows it. Every other file of the day is still copied when one file fails.

The vault's records go to the replica by the same rules (:func:`replicate_records`): the
deletion records of the retention job (``vault/deletions``) and the renewal records
(``vault/renewals``), each with its token, so a vault restored from the replica after the loss of
the server (BACKUP.md section 5) still proves what was deleted and what was re-stamped. A record
never changes once it is under its final name: records are only ever added to the replica. The
chain anchor is the one exception: in the vault it moves with every deletion, so the replica
gets, once, the anchor its own chain needs (:func:`_needed_anchor`). Nothing on the replica is
ever deleted, also not the days that retention deleted in the vault.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Final

from arcilogger_core.alerts import Severity, raise_alert
from arcilogger_core.chain import sealed_days
from arcilogger_core.fsutil import atomic_write_text
from arcilogger_core.layout import Layout
from arcilogger_core.retention import RECORD_SUFFIX, anchor_data, records
from arcilogger_core.seal import sha256_file
from arcilogger_core.timeutil import isoformat_site, utc_now
from arcilogger_core.tsa.client import token_path_for

#: Folder for files being copied, directly under the replica target (outside every day folder).
STAGING: Final = ".arcilogger-staging"
ALERT_RULE: Final = "R20-replica"
CHUNK: Final = 1024 * 1024


@dataclass(frozen=True)
class ReplicaOutcome:
    day: date
    status: str  # "copied" | "up-to-date" | "failed"
    copied: int = 0
    message: str = ""


@dataclass(frozen=True)
class RecordsOutcome:
    status: str  # "copied" | "up-to-date" | "failed"
    copied: int = 0
    message: str = ""


class _CopyError(OSError):
    """A copy whose hash did not match the source (already removed)."""


def _alert(
    layout: Layout, key: str, severity: Severity, message: str, facts: dict[str, str]
) -> None:
    """One alert per problem: the replica task runs every hour and would repeat it."""
    seen_path = layout.state / "replica" / "alerts-raised.txt"
    try:
        seen = set(seen_path.read_text(encoding="utf-8").splitlines())
    except OSError:
        seen = set()
    if key in seen:
        return
    raise_alert(layout.alerts, ALERT_RULE, severity, message, facts)
    seen_path.parent.mkdir(parents=True, exist_ok=True)
    with seen_path.open("a", encoding="utf-8") as handle:
        handle.write(key + "\n")


def _is_prefix(partial: Path, source: Path) -> bool:
    """Whether ``partial`` is shorter than ``source`` and equals its beginning."""
    size = partial.stat().st_size
    if size >= source.stat().st_size:
        return False
    with partial.open("rb") as left, source.open("rb") as right:
        remaining = size
        while remaining:
            chunk = left.read(min(CHUNK, remaining))
            if not chunk or chunk != right.read(len(chunk)):
                return False
            remaining -= len(chunk)
    return True


def _stage(source: Path, staging: Path, digest: str) -> Path:
    """Copy ``source`` into ``staging`` under a temporary name, flushed and hash-checked."""
    part = staging / f"{source.name}.{os.getpid()}.part"
    try:
        with source.open("rb") as raw, part.open("wb") as out:
            shutil.copyfileobj(raw, out, CHUNK)
            out.flush()
            os.fsync(out.fileno())
        if sha256_file(part) != digest:
            raise _CopyError(f"{source.name}: the copy does not match the source")
    except BaseException:
        _remove(part)
        raise
    return part


def _stage_data(data: bytes, name: str, staging: Path) -> Path:
    """Write ``data`` into ``staging`` under a temporary name, flushed and read back."""
    part = staging / f"{name}.{os.getpid()}.part"
    try:
        with part.open("wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if part.read_bytes() != data:
            raise _CopyError(f"{name}: the copy does not match the source")
    except BaseException:
        _remove(part)
        raise
    return part


def _remove(path: Path) -> None:
    """Best effort: a leftover that cannot be removed (WORM) only wastes space."""
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


def _clean_staging(staging: Path) -> None:
    if staging.is_dir():
        for leftover in staging.glob("*.part"):
            _remove(leftover)


def _place(part: Path, destination: Path, *, replace: bool) -> None:
    """Move a checked copy to its final name; never over a file unless ``replace``."""
    if replace:
        part.replace(destination)
        return
    if destination.exists():
        raise FileExistsError(f"{destination.name} appeared while it was being copied")
    part.rename(destination)  # on Windows never overwrites


def _copy_file(
    layout: Layout,
    source: Path,
    destination: Path,
    staging: Path,
    *,
    key: str,
    label: str,
    facts: dict[str, str],
) -> tuple[str, str]:
    """Copy one file (see the module docstring): the source's SHA-256 (empty when it could not
    be read) and ``"copied"``, ``"present"`` (the same file is there) or the problem, alerted
    once under ``key``."""
    digest = ""
    try:
        digest = sha256_file(source)
        replace = False
        if destination.exists():
            if sha256_file(destination) == digest:
                return digest, "present"
            if not _is_prefix(destination, source):
                _alert(
                    layout,
                    f"{key}:differs:{source.name}:{sha256_file(destination)}",
                    "critical",
                    f"Replika farklı ({label}); üzerine yazılmadı.",
                    facts,
                )
                return digest, f"{source.name}: replica differs, not overwritten"
            _alert(
                layout,
                f"{key}:partial:{source.name}",
                "high",
                f"Replikada yarım kalmış kopya ({label}); kaynak dosyanın başıyla aynı, "
                "tamamlanmış kopyayla değiştiriliyor.",
                facts,
            )
            replace = True
        part = _stage(source, staging, digest)
        try:
            _place(part, destination, replace=replace)
        except OSError:
            _remove(part)
            raise
        if sha256_file(destination) != digest:
            return digest, f"{source.name}: copy verification failed"
        return digest, "copied"
    except OSError as exc:
        _alert(
            layout,
            f"{key}:copy:{source.name}:{type(exc).__name__}",
            "high",
            f"Replika kopyalanamadı ({label}): {exc}",
            facts,
        )
        return digest, f"{source.name}: {exc}"


def replicate_day(layout: Layout, day: date, target: Path) -> ReplicaOutcome:
    source_dir = layout.vault_day(day)
    if not layout.token(day).exists():
        return ReplicaOutcome(day, "failed", message="day is not sealed")
    target_dir = target / source_dir.relative_to(layout.vault)
    staging = target / STAGING / day.isoformat()
    shown = day.strftime("%d.%m.%Y")
    copied = 0
    hashes: dict[str, str] = {}
    problems: list[str] = []
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        staging.mkdir(parents=True, exist_ok=True)
        _clean_staging(staging)
        sources = sorted(p for p in source_dir.iterdir() if p.is_file())
    except OSError as exc:
        _alert(
            layout,
            f"{day.isoformat()}:unreachable:{type(exc).__name__}",
            "high",
            f"Replika kopyalanamadı ({shown}): {exc}",
            {"day": day.isoformat()},
        )
        return ReplicaOutcome(day, "failed", 0, str(exc))
    for source in sources:
        digest, result = _copy_file(
            layout,
            source,
            target_dir / source.name,
            staging,
            key=day.isoformat(),
            label=f"{shown} {source.name}",
            facts={"day": day.isoformat(), "file": source.name},
        )
        if digest:
            hashes[source.name] = digest
        if result == "copied":
            copied += 1
        elif result != "present":
            problems.append(result)
    if problems:
        return ReplicaOutcome(day, "failed", copied, "; ".join(problems))
    atomic_write_text(
        layout.replica_state(day),
        json.dumps(
            {
                "day": day.isoformat(),
                "status": "ok",
                "target": str(target_dir),
                "verified_at": isoformat_site(utc_now(), "seconds"),
                "files": hashes,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )
    return ReplicaOutcome(day, "copied" if copied else "up-to-date", copied)


def replicate_due(layout: Layout, target: Path) -> list[ReplicaOutcome]:
    """Copy every sealed day that has no successful replica record yet."""
    outcomes = []
    for day in sealed_days(layout):
        if layout.replica_state(day).exists():
            continue
        outcomes.append(replicate_day(layout, day, target))
    return outcomes


def _record_files(folder: Path, pattern: str) -> list[list[Path]]:
    """The records of ``folder`` under their final name, each with its token first: a record
    never reaches the replica before its token, as in the vault. Files of a run in progress
    (``.part``, temporary files), a token without its record and the ``.sealed`` markers of the
    sealing are not records."""
    if not folder.is_dir():
        return []
    found = []
    for record in sorted(folder.glob(pattern)):
        token = token_path_for(record)
        found.append([token, record] if token.is_file() else [record])
    return found


def _oldest_manifest(target: Path) -> Path | None:
    """The manifest of the oldest day on the replica (its folders are named like the vault's)."""
    for year in sorted(target.glob("[0-9][0-9][0-9][0-9]")):
        for month in sorted(year.glob("[0-9][0-9]")):
            for folder in sorted(month.glob("[0-9][0-9]")):
                manifests = sorted(folder.glob("manifest-*.json"))
                if manifests:
                    return manifests[0]
    return None


def _needed_anchor(layout: Layout, target: Path) -> bytes | None:
    """The chain anchor the replica's own chain needs, or None when it needs none.

    The replica keeps every day it received; retention deletes only in the vault. The oldest
    day on the replica links to the day before it — none (the first day of the chain), a day
    still in the vault (copied later), or, when the replica was switched on after retention had
    deleted that day, a deleted one. Only then is an anchor needed: the one the deletion record
    of that day gives (:func:`arcilogger_core.retention.anchor_data`), whatever day the vault's
    anchor has moved on to since. It never changes: every day before it is deleted too. Raises
    ``ValueError`` when no record lists that day with the hashes the link names.
    """
    oldest = _oldest_manifest(target)
    if oldest is None:
        return None
    link = json.loads(oldest.read_bytes()).get("previous")
    if not isinstance(link, dict):
        return None
    day = date.fromisoformat(str(link.get("day")))
    if layout.manifest(day).exists():
        return None
    for record in reversed(records(layout)):
        if not token_path_for(record).is_file():
            continue  # an unstamped record of an earlier version never deleted anything
        data = json.loads(record.read_bytes())
        entries = data.get("days") if isinstance(data, dict) else None
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict) or entry.get("day") != day.isoformat():
                continue
            hashes = ("manifest_sha256", "token_sha256")
            if any(entry.get(name) != link.get(name) for name in hashes):
                raise ValueError(f"{record.name} lists {day} with other hashes than {oldest.name}")
            return anchor_data(record.name, entry)
    raise ValueError(f"{oldest.name} links to {day}, which no deletion record lists")


def _replicate_anchor(layout: Layout, target: Path) -> str:
    """Write the anchor of :func:`_needed_anchor` once; ``"copied"``, ``"present"`` (also when
    none is needed) or the problem, alerted once."""
    label = f"{layout.deletions.name}/{layout.chain_anchor.name}"
    destination = target / layout.chain_anchor.relative_to(layout.vault)
    try:
        data = _needed_anchor(layout, target)
        if data is None:
            return "present"
        if destination.exists():
            if destination.read_bytes() == data:
                return "present"
            _alert(
                layout,
                f"{layout.deletions.name}:differs:{destination.name}:{sha256_file(destination)}",
                "critical",
                f"Replika farklı ({label}); üzerine yazılmadı.",
                {"file": label},
            )
            return f"{destination.name}: replica differs, not overwritten"
        part = _stage_data(data, destination.name, target / STAGING / layout.deletions.name)
        try:
            _place(part, destination, replace=False)
        except OSError:
            _remove(part)
            raise
        if destination.read_bytes() != data:
            return f"{destination.name}: copy verification failed"
        return "copied"
    except (OSError, ValueError) as exc:
        _alert(
            layout,
            f"{layout.deletions.name}:anchor:{type(exc).__name__}:{exc}",
            "high",
            f"Replikaya zincir çapası yazılamadı ({label}): {exc}",
            {"file": label},
        )
        return f"{destination.name}: {exc}"


def replicate_records(layout: Layout, target: Path) -> RecordsOutcome:
    """Copy the deletion and renewal records with their tokens like the files of a day, then
    the chain anchor the replica needs (:func:`_replicate_anchor`, once the records are there).

    A record that is already on the replica with the same hash is skipped and one that differs
    is never overwritten, so a replica of an earlier version, which held only the day folders,
    gets the records it lacks on the next run and nothing it holds is changed.
    """
    copied = 0
    problems: list[str] = []
    for folder, pattern in (
        (layout.deletions, f"*{RECORD_SUFFIX}"),
        (layout.renewals_dir, "*.json"),
    ):
        name = folder.name
        try:
            pairs = _record_files(folder, pattern)
            if not pairs:
                continue
            target_dir = target / name
            staging = target / STAGING / name
            target_dir.mkdir(parents=True, exist_ok=True)
            staging.mkdir(parents=True, exist_ok=True)
            _clean_staging(staging)
        except OSError as exc:
            _alert(
                layout,
                f"{name}:unreachable:{type(exc).__name__}",
                "high",
                f"Replika kopyalanamadı ({name}): {exc}",
                {"folder": name},
            )
            problems.append(f"{name}: {exc}")
            continue
        for pair in pairs:
            for source in pair:
                _, result = _copy_file(
                    layout,
                    source,
                    target_dir / source.name,
                    staging,
                    key=name,
                    label=f"{name}/{source.name}",
                    facts={"file": f"{name}/{source.name}"},
                )
                if result == "copied":
                    copied += 1
                elif result != "present":
                    problems.append(f"{name}/{result}")
                    break  # the record waits for its token
    if not problems and records(layout):
        result = _replicate_anchor(layout, target)
        if result == "copied":
            copied += 1
        elif result != "present":
            problems.append(f"{layout.deletions.name}/{result}")
    if problems:
        return RecordsOutcome("failed", copied, "; ".join(problems))
    return RecordsOutcome("copied" if copied else "up-to-date", copied)


def probe(target: Path) -> str:
    """Write, read back and remove a small file in the target's staging folder (the replica
    connection test); returns a short description of what was checked."""
    folder = target / STAGING
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"probe-{os.getpid()}.tmp"
    data = os.urandom(64)
    path.write_bytes(data)
    try:
        if path.read_bytes() != data:
            raise OSError("the probe file read back differs")
    finally:
        _remove(path)
    return f"{folder}: yazma, okuma ve silme çalışıyor"
