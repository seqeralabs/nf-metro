"""What the corridor stage owes a gap before the record's seats are placed."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from nf_metro.api import prepare_graph
from nf_metro.layout.constants import (
    BUNDLE_TO_BUNDLE_CLEARANCE,
    EDGE_TO_BUNDLE_CLEARANCE,
)
from nf_metro.layout.corridor_membership import MARGIN
from nf_metro.layout.corridor_order import _Seating
from nf_metro.render.svg import build_render_plan
from nf_metro.themes import resolve_theme

ROOT = Path(__file__).resolve().parent.parent


def _drawn(relative: str, **layout_options: object) -> int:
    path = ROOT / relative
    graph = prepare_graph(
        path.read_text(),
        source_dir=str(path.parent),
        layout_options=layout_options or None,
    )
    return len(build_render_plan(graph, resolve_theme(graph)).routes)


def test_a_run_pinned_at_its_port_is_owed_its_margin_off_a_box_it_passes() -> None:
    """A run held at its port's level passes under a section spanning two
    rows; the row gap is widened until the run stands clear of that box."""
    assert _drawn("tests/fixtures/tb_exit_terminal_on_carrier.mmd", fold_threshold=8)


def _seating(starts: dict[str, tuple[int, int]]) -> SimpleNamespace:
    """A stand-in for the seating that states only what a spacing reads: the
    sections' first grid column and row, and a corner gap of B."""
    seating = SimpleNamespace(inputs=SimpleNamespace(starts=starts))
    seating.parted = lambda strip: _Seating.parted(seating, strip)  # type: ignore[arg-type]
    seating.walled = lambda members: _Seating.walled(seating, members)  # type: ignore[arg-type]
    seating.corner_gap = lambda a, b: BUNDLE_TO_BUNDLE_CLEARANCE
    return seating


def test_only_a_gap_no_grid_boundary_parts_owes_the_least_spacing() -> None:
    """Two sections packed in one cell start in the same column, so no column
    boundary parts the strip between them and no widening can move them
    apart: two blocks standing in such strips owe the least spacing, in one
    strip or in two of different rows.  A strip a row boundary parts, or one
    open on a side, owes the full spacing."""
    starts = {
        "left": (0, 0),
        "right": (0, 0),
        "below": (0, 1),
        "below_right": (0, 1),
        "beyond": (1, 0),
    }
    seating = _seating(starts)
    packed = ("x", ("left",), ("right",))
    packed_below = ("x", ("below",), ("below_right",))
    across_rows = ("y", ("left",), ("below",))
    across_columns = ("x", ("left",), ("beyond",))
    open_side = ("y", MARGIN, ("left",))

    assert not seating.parted(packed)
    assert not seating.parted(packed_below)
    assert seating.parted(across_rows)
    assert seating.parted(across_columns)
    assert seating.parted(open_side)

    def block(*strips: tuple[str, tuple[str, ...], tuple[str, ...]]) -> list:
        return [SimpleNamespace(strip=strip) for strip in strips]

    least = 4.0

    def owed(a: list, b: list, fork: bool = False) -> float:
        return _Seating.spacing(seating, a, b, least, fork)  # type: ignore[arg-type]

    assert owed(block(packed), block(packed)) == least
    assert owed(block(packed), block(packed_below)) == least
    assert owed(block(packed), block(packed), fork=True) == 0.0
    assert owed(block(packed, across_rows), block(packed)) == least
    full = max(least, BUNDLE_TO_BUNDLE_CLEARANCE)
    assert owed(block(packed), block(across_rows)) == full
    assert owed(block(across_columns), block(across_rows)) == full
    assert owed(block(open_side), block(packed)) == full


def test_one_lines_two_strokes_travelling_one_way_stand_clear_of_a_split() -> None:
    """Two neighbouring blocks travelling the same way that carry one line
    owe more than the clearance within which that line's two strokes read as
    a split, however small the curve radius; a larger radius owes its two
    corners."""
    low = high = SimpleNamespace(right=1)
    line = [SimpleNamespace(line="a")]
    other = [SimpleNamespace(line="b")]
    for radius in (3.0, 7.0, 8.0):
        seating = SimpleNamespace(radius=radius)
        owed = _Seating.gap(seating, low, line, high, line)  # type: ignore[arg-type]
        assert owed > EDGE_TO_BUNDLE_CLEARANCE
        unshared = _Seating.gap(seating, low, line, high, other)  # type: ignore[arg-type]
        assert unshared == BUNDLE_TO_BUNDLE_CLEARANCE
    seating = SimpleNamespace(radius=15.0)
    assert _Seating.gap(seating, low, line, high, line) == 30.0  # type: ignore[arg-type]
