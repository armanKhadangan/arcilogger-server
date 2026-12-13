"""The third-party notices of the offline bundle (tools/release/third_party_notices.py).

Build-ArciBundle.ps1 runs the script for the bundle's wheels\\deps and the web interface's npm
packages: every shipped third-party package is named in THIRD-PARTY-NOTICES.txt with its version,
its licence and the licence texts it ships, which are copied into licenses\\. The fixtures are
small synthetic wheels and package folders; nothing is downloaded.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tomllib
import zipfile
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "release" / "third_party_notices.py"

MIT_TEXT = b"MIT License\n\nCopyright (c) 2026 Ornek Yazilim A.S.\n"
BSD_TEXT = b"BSD 3-Clause License\r\n\r\nCopyright (c) 2026 Example Contributors\r\n"
APACHE_TEXT = b"Apache License\nVersion 2.0, January 2004\n"
ISC_TEXT = b"ISC License\n\nCopyright (c) 2026 Example Authors\n"


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("third_party_notices_under_test", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _wheel(
    folder: Path,
    name: str,
    version: str,
    headers: list[str],
    files: Mapping[str, bytes],
    *,
    metadata_version: str = "2.4",
) -> Path:
    stem = f"{name.replace('-', '_')}-{version}"
    dist_info = f"{stem}.dist-info"
    metadata = [f"Metadata-Version: {metadata_version}", f"Name: {name}", f"Version: {version}"]
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{stem}-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"{name.replace('-', '_')}/__init__.py", "")
        archive.writestr(f"{name.replace('-', '_')}/LICENSE", b"not in .dist-info\n")
        archive.writestr(
            f"{dist_info}/METADATA", "\n".join(metadata + headers) + "\n\nLicense: in the body\n"
        )
        archive.writestr(f"{dist_info}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\n")
        archive.writestr(f"{dist_info}/RECORD", "")
        for relative, data in files.items():
            archive.writestr(f"{dist_info}/{relative}", data)
    return path


def _wheels(folder: Path) -> Path:
    """Four wheels: metadata 2.4 with licenses/, metadata 2.1 with top-level files, nested
    licence files, and a licence declared only by its text."""
    _wheel(
        folder,
        "example-alpha",
        "1.0.0",
        ["License-Expression: MIT", "License-File: LICENSE"],
        {"licenses/LICENSE": MIT_TEXT},
    )
    _wheel(
        folder,
        "Example_Beta",
        "2.1",
        [
            "License: BSD, Public Domain",
            "Classifier: Programming Language :: Python :: 3",
            "Classifier: License :: OSI Approved :: BSD License",
            "Classifier: License :: Public Domain",
            "License-File: LICENSE.rst",
            "License-File: AUTHORS.txt",
        ],
        {"LICENSE.rst": BSD_TEXT, "AUTHORS.txt": b"Example Contributors\n", "top_level.txt": b"x"},
        metadata_version="2.1",
    )
    _wheel(
        folder,
        "example-gamma",
        "0.3",
        ["License: Apache-2.0", "License-File: LICENSE", "License-File: licenses/LICENSE_APACHE"],
        {
            "licenses/LICENSE": b"see LICENSE_APACHE\n",
            "licenses/licenses/LICENSE_APACHE": APACHE_TEXT,
        },
    )
    _wheel(folder, "example-zeta", "7.1.30", [], {"licenses/LICENSE.rst": BSD_TEXT})
    return folder


def _npm_package(
    node_modules: Path, path: str, manifest: Mapping[str, Any], files: Mapping[str, bytes]
) -> None:
    folder = node_modules.joinpath(*path.split("/"))
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
    (folder / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
    for name, data in files.items():
        (folder / name).write_bytes(data)


def _npm(web: Path) -> tuple[Path, Path]:
    """A package-lock.json (v3) with runtime, nested, scoped, dev and optional packages."""
    node_modules = web / "node_modules"
    packages: dict[str, dict[str, Any]] = {
        "": {"name": "example-web", "version": "0.0.0", "dependencies": {"example-lib": "1.2.3"}},
        "node_modules/example-lib": {"version": "1.2.3", "license": "MIT"},
        "node_modules/@example/ui": {"version": "0.4.0", "license": "ISC"},
        "node_modules/example-lib/node_modules/example-dep": {
            "version": "0.1.0", "license": "MIT AND ISC",
        },
        "node_modules/example-dev": {"version": "9.9.9", "license": "MIT", "dev": True},
        "node_modules/example-dev-optional": {
            "version": "3.0.0", "license": "MIT", "dev": True, "optional": True,
        },
        "node_modules/example-native-other-os": {
            "version": "1.0.0", "license": "MIT", "optional": True,
        },
        "node_modules/example-font": {"version": "5.3.0", "license": "OFL-1.1"},
        "node_modules/example-old": {"version": "2.0.0"},
    }  # fmt: skip
    _npm_package(node_modules, "example-lib", {"name": "example-lib"}, {"LICENSE": MIT_TEXT})
    _npm_package(
        node_modules,
        "@example/ui",
        {"name": "@example/ui"},
        {"LICENSE.md": ISC_TEXT, "NOTICE": b"N\n"},
    )
    _npm_package(
        node_modules,
        "example-lib/node_modules/example-dep",
        {"name": "example-dep"},
        {"license": ISC_TEXT},
    )
    # a vendored library with its own licence: shipped; a source file named license.js: not
    vendored = node_modules / "@example" / "ui" / "lib-vendor" / "example-color"
    vendored.mkdir(parents=True)
    (vendored / "LICENSE").write_bytes(BSD_TEXT)
    (vendored / "license.js").write_text("export default 1;\n", encoding="utf-8")
    _npm_package(node_modules, "example-dev", {"name": "example-dev"}, {"LICENSE": MIT_TEXT})
    _npm_package(node_modules, "example-font", {"name": "example-font"}, {})
    _npm_package(
        node_modules,
        "example-old",
        {"name": "example-old", "licenses": [{"type": "MIT"}, {"type": "Apache-2.0"}]},
        {"LICENCE-MIT": MIT_TEXT, "README.md": b"# readme\n"},
    )
    lock = web / "package-lock.json"
    lock.write_text(
        json.dumps({"name": "example-web", "lockfileVersion": 3, "packages": packages}),
        encoding="utf-8",
    )
    return lock, node_modules


def _run(*args: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *map(str, args)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )


def _generate(
    tmp_path: Path, wheels: Path, web: Path | None = None, *extra: str | Path
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    lock, node_modules = _npm(web or tmp_path / "web")
    bundle = tmp_path / "bundle"
    output = tmp_path / "notices.txt"
    result = _run(
        "--wheels", wheels, "--npm-lock", lock, "--node-modules", node_modules,
        "--licenses", bundle / "licenses", "--output", output, *extra,
    )  # fmt: skip
    return result, bundle, output


def _blocks(text: str) -> dict[str, list[str]]:
    blocks: dict[str, list[str]] = {}
    for block in text.split("\n\n"):
        lines = block.strip("\n").splitlines()
        if (
            lines
            and lines[0]
            and not lines[0].startswith(" ")
            and len(lines) > 1
            and lines[1].startswith("  licence: ")
        ):
            blocks[lines[0]] = lines[1:]
    return blocks


def test_every_wheel_is_listed_with_its_licence_and_its_texts_are_copied(tmp_path: Path) -> None:
    result, bundle, output = _generate(tmp_path, _wheels(tmp_path / "wheels"))
    assert result.returncode == 0, result.stdout + result.stderr
    blocks = _blocks(output.read_text(encoding="utf-8"))
    assert blocks["example-alpha 1.0.0 (Python package, example_alpha-1.0.0-py3-none-any.whl)"] == [
        "  licence: MIT",
        "  licence text: licenses/python/example-alpha-1.0.0/LICENSE",
    ]
    # metadata 2.1: the files at the top of .dist-info, License-File names them (AUTHORS too)
    assert blocks["Example_Beta 2.1 (Python package, Example_Beta-2.1-py3-none-any.whl)"] == [
        "  licence: BSD, Public Domain (classifiers: BSD License, Public Domain)",
        "  licence text: licenses/python/example-beta-2.1/AUTHORS.txt",
        "  licence text: licenses/python/example-beta-2.1/LICENSE.rst",
    ]
    assert blocks["example-gamma 0.3 (Python package, example_gamma-0.3-py3-none-any.whl)"] == [
        "  licence: Apache-2.0",
        "  licence text: licenses/python/example-gamma-0.3/LICENSE",
        "  licence text: licenses/python/example-gamma-0.3/licenses/LICENSE_APACHE",
    ]
    # declared by its text only: listed, the text shipped, and reported
    assert blocks["example-zeta 7.1.30 (Python package, example_zeta-7.1.30-py3-none-any.whl)"] == [
        "  licence: not declared in the package metadata",
        "  licence text: licenses/python/example-zeta-7.1.30/LICENSE.rst",
    ]
    assert (
        "no licence declared in the package metadata: python example-zeta 7.1.30" in result.stdout
    )
    python = bundle / "licenses" / "python"
    assert (python / "example-alpha-1.0.0" / "LICENSE").read_bytes() == MIT_TEXT
    assert (python / "example-beta-2.1" / "LICENSE.rst").read_bytes() == BSD_TEXT, "unchanged bytes"
    assert (
        python / "example-gamma-0.3" / "licenses" / "LICENSE_APACHE"
    ).read_bytes() == APACHE_TEXT
    copied = sorted(p.relative_to(python).as_posix() for p in python.rglob("*") if p.is_file())
    assert copied == [
        "example-alpha-1.0.0/LICENSE",
        "example-beta-2.1/AUTHORS.txt",
        "example-beta-2.1/LICENSE.rst",
        "example-gamma-0.3/LICENSE",
        "example-gamma-0.3/licenses/LICENSE_APACHE",
        "example-zeta-7.1.30/LICENSE.rst",
    ], "only .dist-info licence files, never top_level.txt or a file of the package itself"
    assert "Python packages in wheels/deps / Python paketleri: 4" in output.read_text(
        encoding="utf-8"
    )


def test_npm_development_packages_are_left_out(tmp_path: Path) -> None:
    result, bundle, output = _generate(tmp_path, _wheels(tmp_path / "wheels"))
    assert result.returncode == 0, result.stdout + result.stderr
    text = output.read_text(encoding="utf-8")
    blocks = _blocks(text)
    npm = {header: lines for header, lines in blocks.items() if header.endswith("(npm package)")}
    assert sorted(npm) == [
        "@example/ui 0.4.0 (npm package)",
        "example-dep 0.1.0 (npm package)",
        "example-font 5.3.0 (npm package)",
        "example-lib 1.2.3 (npm package)",
        "example-old 2.0.0 (npm package)",
    ]
    assert "example-dev" not in text.replace("example-dep", "")
    assert "example-native-other-os" not in text, "an optional package for another platform"
    assert "optional, not installed on this platform" in result.stdout
    assert npm["@example/ui 0.4.0 (npm package)"] == [
        "  licence: ISC",
        "  licence text: licenses/npm/@example__ui-0.4.0/LICENSE.md",
        "  licence text: licenses/npm/@example__ui-0.4.0/NOTICE",
        "  licence text: licenses/npm/@example__ui-0.4.0/lib-vendor/example-color/LICENSE",
    ]
    assert npm["example-dep 0.1.0 (npm package)"] == [
        "  licence: MIT AND ISC",
        "  licence text: licenses/npm/example-dep-0.1.0/license",
    ]
    # no license in the lock file: the package.json's (old "licenses" list)
    assert npm["example-old 2.0.0 (npm package)"] == [
        "  licence: MIT OR Apache-2.0",
        "  licence text: licenses/npm/example-old-2.0.0/LICENCE-MIT",
    ]
    assert "npm packages of the web interface / web arayüzünün npm paketleri: 5" in text
    npm_dir = bundle / "licenses" / "npm"
    assert (npm_dir / "example-lib-1.2.3" / "LICENSE").read_bytes() == MIT_TEXT
    assert (npm_dir / "@example__ui-0.4.0" / "LICENSE.md").read_bytes() == ISC_TEXT
    vendored = npm_dir / "@example__ui-0.4.0" / "lib-vendor" / "example-color"
    assert (vendored / "LICENSE").read_bytes() == BSD_TEXT
    assert not (vendored / "license.js").exists()
    # example-lib's licence only: its nested node_modules package is listed on its own
    copied = sorted(
        p.relative_to(npm_dir / "example-lib-1.2.3").as_posix()
        for p in (npm_dir / "example-lib-1.2.3").rglob("*")
        if p.is_file()
    )
    assert copied == ["LICENSE"]
    assert not (npm_dir / "example-dev-9.9.9").exists()
    assert not (npm_dir / "example-old-2.0.0" / "README.md").exists()


def test_a_package_without_licence_text_is_listed_and_reported(tmp_path: Path) -> None:
    wheels = _wheels(tmp_path / "wheels")
    _wheel(wheels, "example-delta", "5.0", ["License-Expression: Apache-2.0"], {})
    result, _bundle, output = _generate(tmp_path, wheels)
    assert result.returncode == 0, result.stdout + result.stderr
    blocks = _blocks(output.read_text(encoding="utf-8"))
    assert blocks["example-delta 5.0 (Python package, example_delta-5.0-py3-none-any.whl)"] == [
        "  licence: Apache-2.0",
        "  licence text: none shipped by the package",
    ]
    assert blocks["example-font 5.3.0 (npm package)"] == [
        "  licence: OFL-1.1",
        "  licence text: none shipped by the package",
    ]
    assert "no licence text in the package: python example-delta 5.0" in result.stdout
    assert "no licence text in the package: npm example-font 5.3.0" in result.stdout
    assert "packages without a licence text: 2" in result.stdout


def test_a_package_without_any_licence_stops_the_build(tmp_path: Path) -> None:
    wheels = _wheels(tmp_path / "wheels")
    _wheel(wheels, "example-epsilon", "1.0", ["Classifier: Programming Language :: Python"], {})
    result, bundle, output = _generate(tmp_path, wheels)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "no licence declared and no licence text: python example-epsilon 1.0" in result.stdout
    assert not output.exists(), "nothing is written"
    assert not (bundle / "licenses").exists()


def test_the_output_is_deterministic(tmp_path: Path) -> None:
    first = _wheels(tmp_path / "a" / "wheels")
    second = tmp_path / "b" / "wheels"
    second.mkdir(parents=True)
    for path in sorted(first.iterdir(), reverse=True):  # another creation order
        shutil.copyfile(path, second / path.name)
    one, bundle_one, output_one = _generate(tmp_path / "a", first)
    two, bundle_two, output_two = _generate(tmp_path / "b", second)
    assert one.returncode == two.returncode == 0, one.stdout + two.stdout
    assert output_one.read_bytes() == output_two.read_bytes()
    assert b"\r\n" not in output_one.read_bytes()

    def tree(root: Path) -> dict[str, bytes]:
        return {
            p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()
        }

    assert tree(bundle_one) == tree(bundle_two)
    text = output_one.read_text(encoding="utf-8")
    python = [line for line in text.splitlines() if "(Python package," in line]
    assert python == sorted(python, key=lambda line: line.lower().replace("_", "-"))


def test_unsafe_licence_paths_are_refused(tmp_path: Path) -> None:
    wheels = tmp_path / "wheels"
    _wheel(
        wheels,
        "example-alpha",
        "1.0.0",
        ["License-Expression: MIT"],
        {"licenses/../../../evil": b"x"},
    )
    result, bundle, _output = _generate(tmp_path, wheels)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "unsafe licence file path" in result.stdout
    assert not (tmp_path / "evil").exists()
    assert not (bundle / "licenses").exists()

    # a version that would climb out of licenses\python\ is refused before anything is written
    wheels = tmp_path / "wheels-version"
    wheels.mkdir()
    with zipfile.ZipFile(wheels / "example_alpha-1.0.0-py3-none-any.whl", "w") as archive:
        archive.writestr(
            "example_alpha-1.0.0.dist-info/METADATA",
            "Metadata-Version: 2.4\nName: example-alpha\nVersion: 1/../../../../x\n"
            "License-Expression: MIT\n",
        )
        archive.writestr("example_alpha-1.0.0.dist-info/licenses/LICENSE", MIT_TEXT)
    climbing, bundle, _output = _generate(tmp_path / "climbing", wheels)
    assert climbing.returncode == 2, climbing.stdout + climbing.stderr
    assert "unsafe licence file path" in climbing.stdout
    assert not (bundle / "licenses").exists()


def test_an_npm_runtime_package_must_be_installed(tmp_path: Path) -> None:
    web = tmp_path / "web"
    lock, node_modules = _npm(web)
    shutil.rmtree(node_modules / "example-lib" / "node_modules")
    result = _run(
        "--wheels", _wheels(tmp_path / "wheels"), "--npm-lock", lock,
        "--node-modules", node_modules, "--licenses", tmp_path / "licenses",
        "--output", tmp_path / "notices.txt",
    )  # fmt: skip
    assert result.returncode == 2, result.stdout + result.stderr
    assert "node_modules/example-lib/node_modules/example-dep" in result.stdout
    assert "npm ci" in result.stdout


_LOCK = """
version = 1
revision = 5
requires-python = ">=3.12"

[manifest]
members = ["example-app", "example-workspace"]

[[package]]
name = "example-workspace"
version = "0.1.0"
source = { virtual = "." }

[package.dev-dependencies]
dev = [{ name = "example-app" }, { name = "example-devtool" }]

[[package]]
name = "example-app"
source = { editable = "app" }
dependencies = [
    { name = "example-alpha" },
    { name = "example-beta", extra = ["fast"] },
    { name = "example-gamma", marker = "sys_platform == 'linux'" },
]

[[package]]
name = "example-alpha"
version = "1.0.0"
source = { registry = "https://pypi.org/simple" }
dependencies = [{ name = "example-zeta", marker = "python_full_version < '3.15'" }]

[[package]]
name = "example-beta"
version = "2.1"
source = { registry = "https://pypi.org/simple" }

[package.optional-dependencies]
fast = [{ name = "example-speedups" }]

[[package]]
name = "example-speedups"
version = "0.9"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "example-gamma"
version = "0.3"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "example-zeta"
version = "7.1.30"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "example-devtool"
version = "1.0"
source = { registry = "https://pypi.org/simple" }
"""


def test_the_runtime_closure_follows_extras_and_markers_never_dev_groups(tool: ModuleType) -> None:
    closure = tool.lock_runtime_closure(tomllib.loads(_LOCK))
    assert {name: package.version for name, package in closure.items()} == {
        "example-alpha": "1.0.0",
        "example-beta": "2.1",
        "example-speedups": "0.9",  # the extra requested by example-app
        "example-gamma": "0.3",
        "example-zeta": "7.1.30",
    }
    assert "example-devtool" not in closure, "development groups never ship"
    assert closure["example-alpha"].unconditional
    assert closure["example-speedups"].unconditional
    assert not closure["example-gamma"].unconditional
    assert closure["example-gamma"].markers == {"(sys_platform == 'linux')"}
    assert not closure["example-zeta"].unconditional


def test_the_wheels_must_match_the_lock(tmp_path: Path) -> None:
    lock = tmp_path / "uv.lock"
    lock.write_text(_LOCK, encoding="utf-8")
    wheels = _wheels(tmp_path / "wheels")  # alpha, beta, gamma, zeta; no speedups
    result, _bundle, output = _generate(tmp_path, wheels, None, "--uv-lock", lock)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "example-speedups 0.9: in uv.lock, but no wheel in the bundle" in result.stdout
    assert not output.exists()

    _wheel(
        wheels,
        "example-speedups",
        "0.9",
        ["License-Expression: MIT"],
        {"licenses/LICENSE": MIT_TEXT},
    )
    (wheels / "example_gamma-0.3-py3-none-any.whl").unlink()  # a marker for another platform
    ok, _bundle, output = _generate(tmp_path / "ok", wheels, None, "--uv-lock", lock)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert (
        "example-gamma 0.3: not shipped, only needed where (sys_platform == 'linux')" in ok.stdout
    )

    _wheel(
        wheels, "example-extra", "1.0", ["License-Expression: MIT"], {"licenses/LICENSE": MIT_TEXT}
    )
    _wheel(
        wheels,
        "example-alpha",
        "1.0.1",
        ["License-Expression: MIT"],
        {"licenses/LICENSE": MIT_TEXT},
    )
    (wheels / "example_alpha-1.0.0-py3-none-any.whl").unlink()
    bad, _bundle, _output = _generate(tmp_path / "bad", wheels, None, "--uv-lock", lock)
    assert bad.returncode == 1, bad.stdout + bad.stderr
    assert "example_extra-1.0-py3-none-any.whl: not a runtime dependency in uv.lock" in bad.stdout
    assert "example_alpha-1.0.1-py3-none-any.whl: uv.lock pins example-alpha 1.0.0" in bad.stdout


def _uv_export() -> dict[str, str]:
    """What Build-ArciBundle.ps1 downloads: uv export of the runtime requirements."""
    uv = os.environ.get("UV") or shutil.which("uv")
    assert uv, "uv runs this suite (uv run pytest) and exports the bundle's requirements"
    result = subprocess.run(
        [
            uv, "export", "--frozen", "--no-dev", "--all-packages", "--no-emit-workspace",
            "--no-header", "--no-hashes", "--quiet", "--format", "requirements-txt",
        ],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120, check=False,
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    pinned: dict[str, str] = {}
    for line in result.stdout.splitlines():
        requirement = line.split(";", 1)[0].strip()
        if not requirement or requirement.startswith(("#", "-")):
            continue
        name, _, version = requirement.partition("==")
        assert version, line
        pinned[name.strip().lower()] = version.strip()
    return pinned


def test_the_lock_closure_is_what_the_bundle_downloads(tool: ModuleType) -> None:
    """The generator's closure of uv.lock is exactly the requirement list the build downloads
    (uv export --no-dev --all-packages --no-emit-workspace), so a new runtime dependency is in
    the notices check, and a development tool never is."""
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    closure = tool.lock_runtime_closure(lock)
    exported = _uv_export()
    assert {name: package.version for name, package in closure.items()} == exported
    for workspace_package in ("arcilogger-core", "arcilogger-api", "arcilogger-workspace"):
        assert workspace_package not in closure
    for development_tool in ("pytest", "ruff", "mypy", "hypothesis"):
        assert development_tool not in closure
    assert closure["psycopg"].unconditional
    assert "psycopg-binary" in closure, "the extra psycopg[binary] of arcilogger-db"
