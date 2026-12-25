"""Inactive planning code stays importable but is never imported by live code."""

from __future__ import annotations

import ast
import importlib.util
import pkgutil
from pathlib import Path

import pytest

import nf_metro
import nf_metro.layout.inactive as inactive

INACTIVE = "nf_metro.layout.inactive"
SRC = Path(nf_metro.__file__).resolve().parent


def _inactive_module_names() -> list[str]:
    return [
        info.name
        for info in pkgutil.walk_packages(inactive.__path__, prefix=f"{INACTIVE}.")
    ]


def _imported_names(path: Path) -> set[str]:
    package = ".".join(("nf_metro", *path.relative_to(SRC).parent.parts))
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = importlib.util.resolve_name(
                "." * node.level + (node.module or ""), package
            )
            names.add(base)
            names.update(f"{base}.{alias.name}" for alias in node.names)
    return names


def test_inactive_modules_exist() -> None:
    assert {
        f"{INACTIVE}.candidate_executor",
        f"{INACTIVE}.corridor_membership",
        f"{INACTIVE}.corridor_order",
    } <= set(_inactive_module_names())


@pytest.mark.parametrize("name", _inactive_module_names())
def test_inactive_module_imports(name: str) -> None:
    importlib.import_module(name)


def test_live_modules_do_not_import_inactive() -> None:
    offenders = sorted(
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if not path.is_relative_to(SRC / "layout" / "inactive")
        and any(
            name == INACTIVE or name.startswith(f"{INACTIVE}.")
            for name in _imported_names(path)
        )
    )
    assert not offenders
