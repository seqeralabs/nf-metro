"""Grid order: where the corridor choice reads a coordinate across a gap.

Every crossing test the corridor choice runs states where its coordinates were
placed from (:class:`~nf_metro.layout.routing.grid_order.Run`).  These tests pin
that a missing statement raises while the choice runs, and that every call site
in the source states one, apart from a named list of sites that only run after
the choice.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from nf_metro.layout.routing.grid_order import MissingProvenance, deciding
from nf_metro.layout.routing.normalize import _h_segment_crosses_other_section
from nf_metro.parser.mermaid import parse_metro_mermaid

SRC = Path(__file__).resolve().parent.parent / "src" / "nf_metro"

CROSSING_TESTS = frozenset(
    {
        "_h_segment_crosses_other_section",
        "_v_segment_crosses_other_section",
        "h_segment_crosses_other_section",
        "v_segment_crosses_other_section",
        "_clear_channel_x_in_band",
        "_descent_rightward_clearable_pierce",
    }
)
"""Every test whose answer the corridor choice reads through a Run."""

AFTER_THE_CHOICE = frozenset(
    {
        ("layout/phases/guards.py", "_guard_no_artefactual_counter_flow"),
        ("layout/routing/common.py", "_section_intrudes"),
        ("layout/routing/invariants.py", "check_exit_row_bypass_no_early_upstep"),
    }
)
"""Call sites, as ``(file, enclosing function)``, that only guards, checks
and route planning after the choice reach, so they read final pixels."""


def _sites_without_a_run() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef):
                continue
            for node in ast.walk(fn):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else None
                if isinstance(func, ast.Name):
                    name = func.id
                if name in CROSSING_TESTS and not any(
                    k.arg == "run" for k in node.keywords
                ):
                    found.add((path.relative_to(SRC).as_posix(), fn.name))
    return found


def test_every_crossing_test_call_states_a_run_or_is_named() -> None:
    assert _sites_without_a_run() == AFTER_THE_CHOICE


def test_a_crossing_test_without_a_run_raises_while_choosing() -> None:
    graph = parse_metro_mermaid("graph LR\n    subgraph a [A]\n        x[X]\n    end\n")
    assert _h_segment_crosses_other_section(graph, 0.0, 10.0, 0.0, set()) is False
    with deciding(graph), pytest.raises(MissingProvenance):
        _h_segment_crosses_other_section(graph, 0.0, 10.0, 0.0, set())


def test_only_the_counter_flow_guard_reads_a_row_gaps_width() -> None:
    """Placement widens a row gap to hold the runs through it, so no routing
    decision asks whether a gap fits a run: the width test is read only by the
    guard that checks a finished render."""
    readers = {
        path.relative_to(SRC).as_posix()
        for path in SRC.rglob("*.py")
        if "_inter_row_band_fits" in path.read_text()
    }
    assert readers == {"layout/routing/common.py", "layout/phases/guards.py"}
