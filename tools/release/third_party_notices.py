"""Release tool: the third-party notices of the packages in the offline bundle.

``deploy/windows/installer/Build-ArciBundle.ps1`` lists its downloaded programs
(``components.json``) in ``THIRD-PARTY-NOTICES.txt`` itself. This script adds the packages the
bundle carries besides them, so that every third-party package shipped is named with its licence
and licence texts:

* every Python wheel of the bundle's ``wheels\\deps`` folder (the dependencies pinned in
  ``uv.lock``; ARCILOGGER's own wheels are in ``wheels\\arcilogger`` and are not given here). The
  name, version and licence come from the wheel's ``.dist-info/METADATA`` (``License-Expression``,
  else ``License`` and the ``License ::`` classifiers); the licence texts are the files of
  ``.dist-info/licenses/`` and the ``LICENSE*``, ``LICENCE*``, ``COPYING*``, ``NOTICE*`` and
  ``License-File`` files at the top of ``.dist-info``, read from the ``.whl`` archive;
* every npm package of ``web/package-lock.json`` that is not a development dependency
  (``"dev": true``) and is installed in ``web/node_modules``: the web interface is compiled from
  them. The licence is the lock file's ``license`` (else the package's ``package.json``); the
  licence texts are the ``LICENSE*``, ``LICENCE*``, ``COPYING*`` and ``NOTICE*`` files of the
  package folder and its subfolders (a package may vendor others with their licences), never of a
  nested ``node_modules`` and never a source file such as ``license.js``.

The texts are copied unchanged to ``<licenses>/python/<name>-<version>/`` and
``<licenses>/npm/<name, "/" as "__">-<version>/``; ``--output`` receives the notices section (UTF-8,
LF, sorted, so two runs over the same input write the same bytes). A package that ships no licence
text is listed with "licence text: none shipped by the package" and reported, never left out.

With ``--uv-lock`` the wheels are compared with the runtime closure of the workspace packages in
``uv.lock`` (their dependencies and the requested extras, never the development groups): a wheel
outside the closure, another version, or a closure package without a wheel stops the build,
except a package that is only needed under an environment marker (reported).

Standard library only: it runs with the Python the bundle ships (``python -I``)::

    python -I tools/release/third_party_notices.py --wheels <bundle>/wheels/deps
        --uv-lock uv.lock --npm-lock web/package-lock.json --node-modules web/node_modules
        --licenses <bundle>/licenses --output <file>

Exit codes: 0 written (packages without a licence text are reported), 1 a package declares no
licence and ships no licence text, or the wheels differ from ``uv.lock`` (nothing is written),
2 usage or read error.
"""

from __future__ import annotations

import argparse
import email.parser
import json
import re
import sys
import tomllib
import zipfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Final, Literal

#: Licence text files at the top of a .dist-info folder or in an npm package folder.
LICENCE_FILE: Final = re.compile(r"^(licen[cs]e|copying|notice)", re.IGNORECASE)
#: Files of an npm package named like a licence file but with one of these suffixes are code
#: (license.js, license.d.ts, license.js.map).
CODE_SUFFIXES: Final = frozenset(
    {".js", ".cjs", ".mjs", ".ts", ".cts", ".mts", ".jsx", ".tsx", ".json", ".css"}
)
NO_TEXT: Final = "none shipped by the package"
NOT_DECLARED: Final = "not declared in the package metadata"
#: A ``License`` metadata field longer than this (or with several lines) is a licence text, not a
#: name: only its first line is quoted.
MAX_LICENCE_FIELD: Final = 120

Ecosystem = Literal["python", "npm"]


class NoticesError(Exception):
    """An input that cannot be read or is not safe to use (exit code 2)."""


@dataclass(frozen=True)
class LicenceText:
    """One licence file of a package: its path inside the package and its bytes."""

    path: str
    data: bytes


@dataclass(frozen=True)
class Package:
    ecosystem: Ecosystem
    name: str
    version: str
    licence: str | None
    texts: tuple[LicenceText, ...]
    origin: str

    @property
    def folder(self) -> str:
        """Folder of the licence texts below the licenses folder (POSIX separators)."""
        name = normalize(self.name) if self.ecosystem == "python" else self.name.replace("/", "__")
        return f"{self.ecosystem}/{name}-{self.version}"


@dataclass
class LockedPackage:
    """A package of the runtime closure of uv.lock."""

    name: str
    version: str
    unconditional: bool = False
    markers: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class Report:
    text: str
    copied: int
    without_text: tuple[str, ...]
    without_declaration: tuple[str, ...]
    without_licence: tuple[str, ...]


def normalize(name: str) -> str:
    """The normalised name of a Python distribution (PEP 503)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _safe_relative(path: str, where: str) -> PurePosixPath:
    relative = PurePosixPath(path.replace("\\", "/"))
    if (
        relative.is_absolute()
        or not relative.parts
        or any(part in ("", ".", "..") or ":" in part for part in relative.parts)
    ):
        raise NoticesError(f"{where}: unsafe licence file path {path!r}")
    return relative


# --- Python wheels ---------------------------------------------------------------------------


def python_licence(metadata: Mapping[str, Any]) -> str | None:
    """The declared licence of a wheel's METADATA headers, or None when it declares none."""
    expression = str(metadata.get("License-Expression") or "").strip()
    if expression:
        return expression
    declared = str(metadata.get("License") or "").strip()
    if declared:
        lines = [line.strip() for line in declared.splitlines() if line.strip()]
        if len(lines) > 1 or len(declared) > MAX_LICENCE_FIELD:
            declared = lines[0][:MAX_LICENCE_FIELD] + " [...] (License field, abridged)"
    classifiers = [
        value.removeprefix("License ::").strip().removeprefix("OSI Approved ::").strip()
        for value in metadata.get("Classifier", [])
        if value.startswith("License ::")
    ]
    classifiers = [value for value in classifiers if value and value != "OSI Approved"]
    if declared and classifiers:
        return f"{declared} (classifiers: {', '.join(classifiers)})"
    if classifiers:
        return f"{', '.join(classifiers)} (classifiers)"
    return declared or None


def read_wheel(path: Path) -> Package:
    """Name, version, licence and licence texts of one wheel, read from the archive."""
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise NoticesError(f"{path.name}: not a wheel ({exc})") from exc
    with archive:
        names = archive.namelist()
        metadata_files = [
            name for name in names if name.count("/") == 1 and name.endswith(".dist-info/METADATA")
        ]
        if len(metadata_files) != 1:
            raise NoticesError(
                f"{path.name}: expected one .dist-info/METADATA, found {len(metadata_files)}"
            )
        dist_info = metadata_files[0].split("/", 1)[0]
        raw = archive.read(metadata_files[0]).decode("utf-8", errors="replace")
        message = email.parser.Parser().parsestr(raw, headersonly=True)
        headers: dict[str, Any] = {
            "License-Expression": message.get("License-Expression"),
            "License": message.get("License"),
            "Classifier": [str(value) for value in message.get_all("Classifier") or []],
        }
        name = str(message.get("Name") or "").strip()
        version = str(message.get("Version") or "").strip()
        if not name or not version:
            raise NoticesError(f"{path.name}: METADATA has no Name or Version")
        listed = {
            str(value).strip().replace("\\", "/") for value in message.get_all("License-File") or []
        }
        texts: dict[str, LicenceText] = {}
        prefix = dist_info + "/"
        for member in sorted(names):
            if not member.startswith(prefix) or member.endswith("/"):
                continue
            inner = member[len(prefix) :]
            if inner.startswith("licenses/"):
                relative = inner[len("licenses/") :]
            elif "/" not in inner and (LICENCE_FILE.match(inner) or inner in listed):
                relative = inner
            else:
                continue
            safe = str(_safe_relative(relative, path.name))
            if safe in texts:  # the same name at the top and in licenses/: keep both
                safe = "dist-info/" + safe
            texts[safe] = LicenceText(safe, archive.read(member))
    return Package(
        "python", name, version, python_licence(headers), tuple(texts.values()), path.name
    )


def read_wheels(directory: Path) -> list[Package]:
    if not directory.is_dir():
        raise NoticesError(f"wheel folder not found: {directory}")
    packages = [read_wheel(path) for path in sorted(directory.glob("*.whl"))]
    seen: dict[str, str] = {}
    for package in packages:
        key = normalize(package.name)
        if key in seen:
            raise NoticesError(f"two wheels of {package.name}: {seen[key]}, {package.origin}")
        seen[key] = package.origin
    return packages


# --- uv.lock ---------------------------------------------------------------------------------


def lock_runtime_closure(lock: Mapping[str, Any]) -> dict[str, LockedPackage]:
    """Every third-party package the workspace members of a parsed uv.lock need at run time.

    Follows ``dependencies`` and the extras they request (``optional-dependencies``) from each
    member of ``[manifest] members``, never ``dev-dependencies``. A package reached only through
    a dependency with an environment marker is not ``unconditional``; its markers are kept.
    """
    entries: dict[str, list[Mapping[str, Any]]] = {}
    for entry in lock.get("package", []):
        entries.setdefault(normalize(str(entry["name"])), []).append(entry)
    members = {normalize(str(name)) for name in lock.get("manifest", {}).get("members", [])}
    if not members:
        raise NoticesError("uv.lock: no workspace members ([manifest] members)")

    def find(name: str, version: str | None) -> Mapping[str, Any]:
        candidates = entries.get(name, [])
        if version is not None:
            candidates = [entry for entry in candidates if entry.get("version") == version]
        if len(candidates) != 1:
            raise NoticesError(f"uv.lock: {len(candidates)} entries for {name} {version or ''}")
        return candidates[0]

    closure: dict[str, LockedPackage] = {}
    work: list[tuple[str, str | None, str | None, tuple[str, ...]]] = [
        (member, None, None, ()) for member in sorted(members)
    ]
    seen: set[tuple[str, str | None, str | None, tuple[str, ...]]] = set()
    while work:
        item = work.pop()
        if item in seen:
            continue
        seen.add(item)
        name, version, extra, markers = item
        entry = find(name, version)
        if name not in members:
            locked = closure.setdefault(name, LockedPackage(name, str(entry.get("version", ""))))
            if locked.version != str(entry.get("version", "")):
                raise NoticesError(f"uv.lock: {name} is needed in two versions")
            if markers:
                locked.markers.add(" and ".join(markers))
            else:
                locked.unconditional = True
        if extra is None:
            edges = entry.get("dependencies", [])
        else:
            edges = entry.get("optional-dependencies", {}).get(extra, [])
        for dependency in edges:
            target = normalize(str(dependency["name"]))
            target_version = dependency.get("version")
            marker = dependency.get("marker")
            chain = (*markers, f"({marker})") if marker else markers
            work.append((target, target_version, None, chain))
            for requested in dependency.get("extra", []):
                work.append((target, target_version, str(requested), chain))
    return closure


def compare_with_lock(
    wheels: Sequence[Package], closure: Mapping[str, LockedPackage]
) -> tuple[list[str], list[str]]:
    """Errors (the build stops) and notes of the wheels against the runtime closure."""
    errors: list[str] = []
    notes: list[str] = []
    shipped = {normalize(package.name): package for package in wheels}
    for key, package in sorted(shipped.items()):
        locked = closure.get(key)
        if locked is None:
            errors.append(f"{package.origin}: not a runtime dependency in uv.lock")
        elif locked.version != package.version:
            errors.append(f"{package.origin}: uv.lock pins {key} {locked.version}")
    for key, locked in sorted(closure.items()):
        if key in shipped:
            continue
        if locked.unconditional:
            errors.append(f"{key} {locked.version}: in uv.lock, but no wheel in the bundle")
        else:
            markers = "; ".join(sorted(locked.markers))
            notes.append(f"{key} {locked.version}: not shipped, only needed where {markers}")
    return errors, notes


# --- npm -------------------------------------------------------------------------------------


def npm_licence(value: Any) -> str | None:
    """The ``license`` (or old ``licenses``) value of a package.json or lock entry."""
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, Mapping):
        return npm_licence(value.get("type"))
    if isinstance(value, list):
        names = [name for name in (npm_licence(item) for item in value) if name]
        return " OR ".join(names) or None
    return None


def npm_texts(folder: Path) -> tuple[LicenceText, ...]:
    """The licence files of an installed npm package, its subfolders included (sorted)."""
    found: list[LicenceText] = []
    pending = [folder]
    while pending:
        current = pending.pop()
        for path in current.iterdir():
            if path.is_symlink():
                continue
            if path.is_dir():
                if path.name != "node_modules":  # nested packages are listed on their own
                    pending.append(path)
            elif LICENCE_FILE.match(path.name) and not CODE_SUFFIXES.intersection(
                suffix.lower() for suffix in path.suffixes
            ):
                found.append(LicenceText(path.relative_to(folder).as_posix(), path.read_bytes()))
    return tuple(sorted(found, key=lambda text: text.path))


def read_npm(lock_path: Path, node_modules: Path) -> tuple[list[Package], list[str]]:
    """The installed packages of a package-lock.json (v2/v3) that are not dev dependencies."""
    try:
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise NoticesError(f"{lock_path}: cannot be read ({exc})") from exc
    entries = lock.get("packages")
    if not isinstance(entries, dict):
        raise NoticesError(f"{lock_path}: no 'packages' (lockfileVersion 2 or 3 needed)")
    packages: dict[tuple[str, str], Package] = {}
    notes: list[str] = []
    missing: list[str] = []
    for key in sorted(entries):
        entry = entries[key]
        if not key.startswith("node_modules/") or entry.get("dev") or entry.get("link"):
            continue
        name = str(entry.get("name") or key.rsplit("node_modules/", 1)[1])
        version = str(entry.get("version") or "")
        relative = _safe_relative(key[len("node_modules/") :], str(lock_path))
        folder = node_modules.joinpath(*relative.parts)
        manifest_path = folder / "package.json"
        if not manifest_path.is_file():
            if entry.get("optional") or entry.get("devOptional"):
                notes.append(f"{name} {version}: optional, not installed on this platform")
                continue
            missing.append(key)
            continue
        if (name, version) in packages:
            continue  # the same version installed twice: listed once
        licence = npm_licence(entry.get("license"))
        if licence is None:
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise NoticesError(f"{manifest_path}: cannot be read ({exc})") from exc
            licence = npm_licence(manifest.get("license")) or npm_licence(manifest.get("licenses"))
        packages[(name, version)] = Package("npm", name, version, licence, npm_texts(folder), key)
    if missing:
        raise NoticesError(f"not installed in {node_modules} (run npm ci): " + ", ".join(missing))
    return sorted(packages.values(), key=lambda package: (package.name, package.version)), notes


# --- notices ---------------------------------------------------------------------------------


def _block(package: Package, kind: str) -> list[str]:
    lines = [f"{package.name} {package.version} ({kind})"]
    lines.append(f"  licence: {package.licence or NOT_DECLARED}")
    if package.texts:
        lines += [
            f"  licence text: licenses/{package.folder}/{text.path}" for text in package.texts
        ]
    else:
        lines.append(f"  licence text: {NO_TEXT}")
    lines.append("")
    return lines


def render(python: Sequence[Package], npm: Sequence[Package]) -> str:
    """The notices section for the packages (sorted; the caller's order does not matter)."""
    python = sorted(python, key=lambda package: (normalize(package.name), package.version))
    npm = sorted(npm, key=lambda package: (package.name, package.version))
    lines = [
        f"Python packages in wheels/deps / Python paketleri: {len(python)}",
        "Licence texts as shipped in each wheel's .dist-info, copied to licenses/python/.",
        "",
    ]
    for package in python:
        lines += _block(package, f"Python package, {package.origin}")
    lines += [
        f"npm packages of the web interface / web arayüzünün npm paketleri: {len(npm)}",
        "Every package of web/package-lock.json that is not a development dependency; licence",
        "texts as shipped in each package, copied to licenses/npm/.",
        "",
    ]
    for package in npm:
        lines += _block(package, "npm package")
    return "\n".join(lines)


def write_texts(packages: Iterable[Package], licenses: Path) -> int:
    """Copy every licence text below ``licenses``; returns the number of files written."""
    count = 0
    for package in packages:
        target = licenses.joinpath(*PurePosixPath(package.folder).parts)
        for text in package.texts:
            destination = target.joinpath(*PurePosixPath(text.path).parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(text.data)
            count += 1
    return count


def build(
    wheels: Sequence[Package], npm: Sequence[Package], licenses: Path, output: Path
) -> Report:
    for ecosystem in ("python", "npm"):
        existing = licenses / ecosystem
        if existing.exists() and any(existing.iterdir()):
            raise NoticesError(f"{existing} is not empty: build into a fresh bundle folder")
    packages = [*wheels, *npm]
    for package in packages:  # names and versions come from the packages: checked before writing
        _safe_relative(package.folder, package.origin)
        for licence_text in package.texts:
            _safe_relative(licence_text.path, package.origin)
    without_licence = tuple(
        f"{p.ecosystem} {p.name} {p.version}" for p in packages if not p.licence and not p.texts
    )
    without_text = tuple(f"{p.ecosystem} {p.name} {p.version}" for p in packages if not p.texts)
    undeclared = tuple(f"{p.ecosystem} {p.name} {p.version}" for p in packages if not p.licence)
    text = render(wheels, npm)
    if without_licence:
        return Report(text, 0, without_text, undeclared, without_licence)
    copied = write_texts(packages, licenses)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(text.encode("utf-8"))
    return Report(text, copied, without_text, undeclared, without_licence)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--wheels", type=Path, required=True, help="third-party wheel folder")
    parser.add_argument("--uv-lock", type=Path, help="uv.lock the wheels must match")
    parser.add_argument("--npm-lock", type=Path, required=True, help="web/package-lock.json")
    parser.add_argument("--node-modules", type=Path, required=True, help="web/node_modules")
    parser.add_argument("--licenses", type=Path, required=True, help="the bundle's licenses")
    parser.add_argument("--output", type=Path, required=True, help="notices section to write")
    args = parser.parse_args(argv)
    try:
        wheels = read_wheels(args.wheels)
        npm, npm_notes = read_npm(args.npm_lock, args.node_modules)
        notes = list(npm_notes)
        if args.uv_lock is not None:
            try:
                lock = tomllib.loads(args.uv_lock.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise NoticesError(f"{args.uv_lock}: cannot be read ({exc})") from exc
            errors, lock_notes = compare_with_lock(wheels, lock_runtime_closure(lock))
            notes += lock_notes
            if errors:
                for error in errors:
                    print(f"ERROR: {error}")
                print("third-party notices: the wheels do not match uv.lock; nothing written")
                return 1
        report = build(wheels, npm, args.licenses, args.output)
    except (NoticesError, OSError) as exc:
        print(f"ERROR: {exc}")
        return 2
    for note in notes:
        print(f"note: {note}")
    for package in report.without_text:
        print(f"WARNING: no licence text in the package: {package}")
    for package in report.without_declaration:
        print(f"WARNING: no licence declared in the package metadata: {package}")
    if report.without_licence:
        for package in report.without_licence:
            print(f"ERROR: no licence declared and no licence text: {package}")
        print("third-party notices: a package without any licence; nothing written")
        return 1
    print(
        f"third-party notices: {len(wheels)} Python packages, {len(npm)} npm packages, "
        f"{report.copied} licence files copied, packages without a licence text: "
        f"{len(report.without_text)}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
