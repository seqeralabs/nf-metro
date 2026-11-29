#!/usr/bin/env python3
"""Ship the playground's runtime dependencies beside its wheel, pinned.

The browser playground installs the nf-metro wheel with micropip, which would
otherwise resolve every dependency from PyPI at page load, so a release made
upstream could change (or break) a deployed playground overnight, and a slow
PyPI stalls its start. This takes the exact version of each runtime dependency
installed in the build environment, walking the dependency tree from the built
wheel's requirements, downloads that version's pure-Python wheel from PyPI
(checking its published SHA-256) into the wheels folder, and lists the files
as ``pinned`` in ``website/public/playground/wheels/index.json`` (written by the
deploy workflow alongside the wheel). The worker installs them with the wheel,
from the same origin, where the service worker caches them.

Packages Pyodide ships (read from its lockfile) are left out: the pinned
Pyodide release fixes their versions, and micropip keeps using its builds. So
are the packages the worker mocks because they have no WebAssembly wheel.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import urllib.request
import zipfile
from email.parser import Parser
from importlib import metadata
from pathlib import Path

from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "website" / "public" / "playground" / "wheels" / "index.json"
WORKER = ROOT / "website" / "public" / "playground" / "worker.js"

# Mocked in worker.js: native code with no WebAssembly build.
MOCKED = {"av", "resvg-py"}

# Pyodide is CPython compiled to WebAssembly; its Python version comes from
# its lockfile (see pyodide_markers).
PYODIDE_MARKERS = {
    **default_environment(),
    "sys_platform": "emscripten",
    "platform_system": "Emscripten",
    "platform_machine": "wasm32",
    "os_name": "posix",
    "implementation_name": "cpython",
    "platform_python_implementation": "CPython",
}


def pyodide_version() -> str:
    match = re.search(r'PYODIDE_VERSION = "([^"]+)"', WORKER.read_text())
    if match is None:
        raise SystemExit(f"no PYODIDE_VERSION in {WORKER}")
    return match.group(1)


def pyodide_lock(version: str) -> dict:
    url = f"https://cdn.jsdelivr.net/pyodide/{version}/full/pyodide-lock.json"
    with urllib.request.urlopen(url, timeout=60) as response:
        return json.load(response)


def pyodide_markers(lock: dict) -> dict[str, str]:
    full = lock["info"]["python"]
    return {
        **PYODIDE_MARKERS,
        "python_full_version": full,
        "python_version": ".".join(full.split(".")[:2]),
        "extra": "",
    }


def wheel_requirements(wheel: Path) -> list[str]:
    with zipfile.ZipFile(wheel) as archive:
        name = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        headers = Parser().parsestr(archive.read(name).decode())
    return headers.get_all("Requires-Dist") or []


def runtime_pins(requirements: list[str], lock: dict) -> list[tuple[str, str]]:
    bundled = {canonicalize_name(name) for name in lock["packages"]}
    markers = pyodide_markers(lock)
    pins: dict[str, str] = {}
    pending = [Requirement(r) for r in requirements]
    while pending:
        req = pending.pop()
        if req.marker and not req.marker.evaluate(markers):
            continue
        name = canonicalize_name(req.name)
        if name in pins or name in MOCKED or name in bundled:
            continue
        version = metadata.version(req.name)
        pins[name] = version
        pending.extend(Requirement(r) for r in metadata.requires(req.name) or [])
    return [(name, pins[name]) for name in sorted(pins)]


def download_wheel(name: str, version: str, folder: Path) -> str:
    """Fetch *name* *version*'s pure-Python wheel into *folder*; its file name."""
    url = f"https://pypi.org/pypi/{name}/{version}/json"
    with urllib.request.urlopen(url, timeout=60) as response:
        files = json.load(response)["urls"]
    wheel = next((f for f in files if f["filename"].endswith("-none-any.whl")), None)
    if wheel is None:
        raise SystemExit(f"{name} {version} has no pure-Python wheel on PyPI")
    with urllib.request.urlopen(wheel["url"], timeout=120) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != wheel["digests"]["sha256"]:
        raise SystemExit(f"{wheel['filename']} does not match its PyPI digest")
    (folder / wheel["filename"]).write_bytes(data)
    return wheel["filename"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--index", type=Path, default=INDEX)
    args = parser.parse_args()

    index = json.loads(args.index.read_text())
    wheel = args.index.parent / index["wheel"]
    pins = runtime_pins(wheel_requirements(wheel), pyodide_lock(pyodide_version()))
    index["pinned"] = [
        download_wheel(name, version, args.index.parent) for name, version in pins
    ]
    args.index.write_text(json.dumps(index, indent=2) + "\n")
    print(f"pinned {len(index['pinned'])} packages -> {args.index}")
    for pin in index["pinned"]:
        print(f"  {pin}")


if __name__ == "__main__":
    main()
