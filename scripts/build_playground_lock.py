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
import time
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


def fetch(url: str, timeout: float = 60, attempts: int = 3) -> bytes:
    """GET *url*, retrying a failed attempt after a short pause."""
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:
                return response.read()
        except OSError:
            if attempt == attempts:
                raise
            time.sleep(2 * attempt)
    raise AssertionError("unreachable")


def pyodide_lock(version: str) -> dict:
    url = f"https://cdn.jsdelivr.net/pyodide/{version}/full/pyodide-lock.json"
    return json.loads(fetch(url))


def pyodide_markers(lock: dict) -> dict[str, str]:
    full = lock["info"]["python"]
    return {
        **PYODIDE_MARKERS,
        "python_full_version": full,
        "python_version": ".".join(full.split(".")[:2]),
    }


def wheel_requirements(wheel: Path) -> list[str]:
    with zipfile.ZipFile(wheel) as archive:
        name = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        headers = Parser().parsestr(archive.read(name).decode())
    return headers.get_all("Requires-Dist") or []


def applies(req: Requirement, markers: dict[str, str], extras: frozenset[str]) -> bool:
    """Whether *req*, listed by a package installed with *extras*, is needed."""
    if req.marker is None:
        return True
    return any(
        req.marker.evaluate({**markers, "extra": extra}) for extra in {"", *extras}
    )


def runtime_pins(requirements: list[str], lock: dict) -> list[tuple[str, str]]:
    """Each needed distribution Pyodide does not ship, at its installed version.

    A requirement Pyodide does ship must accept Pyodide's version, since
    micropip would otherwise fetch another one from PyPI at page load.
    """
    bundled = {
        canonicalize_name(name): entry["version"]
        for name, entry in lock["packages"].items()
    }
    markers = pyodide_markers(lock)
    pins: dict[str, str] = {}
    expanded: set[tuple[str, frozenset[str]]] = set()
    pending = [(Requirement(r), frozenset[str]()) for r in requirements]
    while pending:
        req, parent_extras = pending.pop()
        if not applies(req, markers, parent_extras):
            continue
        name = canonicalize_name(req.name)
        if name in MOCKED:
            continue
        extras = frozenset(req.extras)
        if name in bundled:
            if not req.specifier.contains(bundled[name], prereleases=True):
                raise SystemExit(
                    f"{req} is not met by Pyodide's {name} {bundled[name]}"
                )
            # Pyodide installs its own dependencies, but not those an extra
            # adds, which are walked like any other requirement.
            if extras and (name, extras) not in expanded:
                expanded.add((name, extras))
                pending.extend(
                    (extra_req, extras)
                    for extra_req in map(Requirement, metadata.requires(req.name) or [])
                    if applies(extra_req, markers, extras)
                    and not applies(extra_req, markers, frozenset())
                )
            continue
        if (name, extras) in expanded:
            continue
        expanded.add((name, extras))
        try:
            pins[name] = metadata.version(req.name)
        except metadata.PackageNotFoundError:
            raise SystemExit(
                f"{req.name} is needed by the playground but not installed here"
            ) from None
        pending.extend(
            (Requirement(r), extras) for r in metadata.requires(req.name) or []
        )
    return [(name, pins[name]) for name in sorted(pins)]


def download_wheel(name: str, version: str, folder: Path) -> str:
    """Fetch *name* *version*'s pure-Python wheel into *folder*; its file name."""
    files = json.loads(fetch(f"https://pypi.org/pypi/{name}/{version}/json"))["urls"]
    wheel = next((f for f in files if f["filename"].endswith("-none-any.whl")), None)
    if wheel is None:
        raise SystemExit(f"{name} {version} has no pure-Python wheel on PyPI")
    data = fetch(wheel["url"], timeout=120)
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
