#!/usr/bin/env python3
"""Pin the playground's runtime dependencies to the versions this build used.

The browser playground installs the nf-metro wheel with micropip, which would
otherwise resolve every dependency from PyPI at page load, so a release made
upstream could change (or break) a deployed playground overnight. This records
the exact version of each runtime dependency installed in the build
environment, walking the dependency tree from the built wheel's requirements, and
writes them as ``pinned`` into ``website/public/playground/wheels/index.json``
(written by the deploy workflow alongside the wheel). The worker passes them to
``micropip.install``.

Packages Pyodide ships (read from its lockfile) are left out: the pinned
Pyodide release fixes their versions, and micropip keeps using its builds. So
are the packages the worker mocks because they have no WebAssembly wheel.
"""

from __future__ import annotations

import argparse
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

# Pyodide is CPython 3.12 compiled to WebAssembly.
PYODIDE_MARKERS = {
    **default_environment(),
    "python_version": "3.12",
    "python_full_version": "3.12.7",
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


def pyodide_packages(version: str) -> set[str]:
    url = f"https://cdn.jsdelivr.net/pyodide/{version}/full/pyodide-lock.json"
    with urllib.request.urlopen(url, timeout=60) as response:
        lock = json.load(response)
    return {canonicalize_name(name) for name in lock["packages"]}


def wheel_requirements(wheel: Path) -> list[str]:
    with zipfile.ZipFile(wheel) as archive:
        name = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        headers = Parser().parsestr(archive.read(name).decode())
    return headers.get_all("Requires-Dist") or []


def runtime_pins(requirements: list[str], bundled: set[str]) -> list[str]:
    pins: dict[str, str] = {}
    pending = [Requirement(r) for r in requirements]
    while pending:
        req = pending.pop()
        if req.marker and not req.marker.evaluate({**PYODIDE_MARKERS, "extra": ""}):
            continue
        name = canonicalize_name(req.name)
        if name in pins or name in MOCKED or name in bundled:
            continue
        version = metadata.version(req.name)
        pins[name] = version
        pending.extend(Requirement(r) for r in metadata.requires(req.name) or [])
    return [f"{name}=={pins[name]}" for name in sorted(pins)]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--index", type=Path, default=INDEX)
    args = parser.parse_args()

    index = json.loads(args.index.read_text())
    wheel = args.index.parent / index["wheel"]
    index["pinned"] = runtime_pins(
        wheel_requirements(wheel), pyodide_packages(pyodide_version())
    )
    args.index.write_text(json.dumps(index, indent=2) + "\n")
    print(f"pinned {len(index['pinned'])} packages -> {args.index}")
    for pin in index["pinned"]:
        print(f"  {pin}")


if __name__ == "__main__":
    main()
