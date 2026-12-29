"""What the corridor stage owes a gap before the record's seats are placed,
and its one widening of each grid boundary."""

from __future__ import annotations

import warnings
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import nf_metro.layout.corridor_order as corridor_order
import nf_metro.layout.envelope_settlement as envelope_settlement
from nf_metro.api import prepare_graph
from nf_metro.layout.constants import (
    BUNDLE_TO_BUNDLE_CLEARANCE,
    CURVE_RADIUS,
    EDGE_TO_BUNDLE_CLEARANCE,
)
from nf_metro.layout.corridor_membership import MARGIN
from nf_metro.layout.corridor_order import _Seating
from nf_metro.layout.corridor_rules import CorridorRule, CorridorWhy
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
        gap = (least, CorridorWhy(CorridorRule.BUNDLE))
        return _Seating.spacing_why(seating, a, b, gap, fork)[0]  # type: ignore[arg-type]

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
        owed = _Seating.gap_why(seating, low, line, high, line)[0]  # type: ignore[arg-type]
        assert owed > EDGE_TO_BUNDLE_CLEARANCE
        unshared = _Seating.gap_why(seating, low, line, high, other)[0]  # type: ignore[arg-type]
        assert unshared == BUNDLE_TO_BUNDLE_CLEARANCE
    seating = SimpleNamespace(radius=15.0)
    assert _Seating.gap_why(seating, low, line, high, line)[0] == 30.0  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("path", "ender", "starter", "corner"),
    [
        (
            "examples/topologies/member_channel_runway_candidate_outside_band.mmd",
            ("__junction_sec1__exit_right", "__merge_sec3__entry_left__l1", "l1"),
            ("__junction_sec2__exit_right", "sec4__entry_left", "l0"),
            0.0,
        ),
        (
            "examples/topologies/disjoint_sameline_trunks.mmd",
            ("__junction_secA__exit_right", "secD__entry_left", "c"),
            ("secC__exit_right", "secE__entry_left", "b"),
            CURVE_RADIUS,
        ),
    ],
)
def test_two_lines_turning_at_one_gap_point_owe_a_radius_where_their_corners_face(
    path: str,
    ender: tuple[str, str, str],
    starter: tuple[str, str, str],
    corner: float,
) -> None:
    """One line's run under a row ends climbing through a column gap where
    another line's run starts off a descent through that gap.  Where the climb
    stands on the side its run came from, the two corners face away and the
    runs stand B apart; where it stands past the descent, the corners face
    each other and the runs keep a corner radius more."""
    file = ROOT / path
    graph = prepare_graph(file.read_text(), source_dir=str(file.parent))
    plan = build_render_plan(graph, resolve_theme(graph))
    drawn = {
        (r.edge.source, r.edge.target, r.line_id): points
        for r, points in zip(plan.routes, plan.route_polylines, strict=True)
    }
    end, start = drawn[ender], drawn[starter]
    climb, descent = end[3][0], start[1][0]
    travel = 1 if end[3][0] > end[2][0] else -1
    assert ((descent - climb) * travel > 0) == (corner == 0.0)
    assert abs(end[2][1] - start[2][1]) == pytest.approx(
        BUNDLE_TO_BUNDLE_CLEARANCE + corner
    )


def _turning(below: tuple[int, int] | None, off_travel: int = 1) -> SimpleNamespace:
    """A stand-in seating in which run ``x`` ends climbing at the gap point
    where run ``y`` comes off a run travelling *off_travel* (1: a descent,
    -1: a climb), the two in one strip of the gap, and the strip's travel
    side puts the climb low.  The stage's order statements put block
    *below[0]* below block *below[1]*, where 0 holds the climb and 1 the run
    ``y`` comes off, or state nothing."""
    strip = ("x", ("left",), ("right",))
    up, down = SimpleNamespace(), SimpleNamespace()
    climb = SimpleNamespace(
        edge=("a", "b", "l1"), strip=strip, travel=-1, key=SimpleNamespace(travel=up)
    )
    descent = SimpleNamespace(
        edge=("c", "d", "l0"),
        strip=strip,
        travel=off_travel,
        key=SimpleNamespace(travel=down if off_travel > 0 else up),
    )
    point = (1, 500.0, None)
    x = SimpleNamespace(
        edge=("a", "b", "l1"),
        run=0,
        travel=1,
        strip=("y", ("left",), ()),
        end=SimpleNamespace(pos=point),
        run_end=SimpleNamespace(pos=point, side=-1),
    )
    y = SimpleNamespace(
        edge=("c", "d", "l0"),
        run=1,
        strip=("y", ("right",), ()),
        start=SimpleNamespace(pos=point),
        run_start=SimpleNamespace(pos=point, side=1),
        run_end=SimpleNamespace(side=0),
    )
    seating = SimpleNamespace(
        run_entries={(x.edge, 1): [climb], (y.edge, 0): [descent]},
        orders=SimpleNamespace(low_travel={strip: up}),
        stated=([[climb], [descent]], lambda i, j: (i, j) == below),
        radius=CURVE_RADIUS,
        crosses_corner=lambda a, b: False,
        passes_corner=lambda a, b: False,
        beside=lambda a, b: False,
        x=x,
        y=y,
    )
    seating.meetings = lambda a, b: _Seating.meetings(seating, a, b)  # type: ignore[arg-type]
    seating.turn_at_meeting = lambda a, b: _Seating.turn_at_meeting(seating, a, b)  # type: ignore[arg-type]
    seating.stated_low = lambda a, b: _Seating.stated_low(seating, a, b)  # type: ignore[arg-type]
    seating.turns_face_away = lambda a, b: _Seating.turns_face_away(seating, a, b)  # type: ignore[arg-type]
    return seating


@pytest.mark.parametrize(
    ("below", "off_travel", "owed"),
    [
        ((0, 1), 1, BUNDLE_TO_BUNDLE_CLEARANCE),
        ((1, 0), 1, BUNDLE_TO_BUNDLE_CLEARANCE + CURVE_RADIUS),
        (None, 1, BUNDLE_TO_BUNDLE_CLEARANCE + CURVE_RADIUS),
        ((0, 1), -1, BUNDLE_TO_BUNDLE_CLEARANCE + CURVE_RADIUS),
    ],
)
def test_turns_at_one_gap_point_face_away_only_where_the_stage_orders_them_so(
    below: tuple[int, int] | None, off_travel: int, owed: float
) -> None:
    """The run that ends climbing travels toward high, so its corner faces
    away from the descent's only where the climb lies below the descent.
    That holds where the stage's order statements put it there, not where
    the strip's travel side alone would: with no statement between the two
    the radius is owed.  Where the other run climbs too, the two travel one
    way through the strip and the radius is owed whatever their order."""
    seating = _turning(below, off_travel)
    gap = _Seating.corner_gap(seating, [seating.x], [seating.y])  # type: ignore[arg-type]
    assert gap == owed


@pytest.mark.parametrize(
    "path",
    (
        ROOT / "examples" / "topologies" / "convergence_fold_diamond.mmd",
        ROOT / "examples" / "genomeassembly.mmd",
    ),
    ids=lambda path: path.stem,
)
def test_one_widening_per_boundary_leaves_no_gap_short(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The corridor stage widens each boundary once, in grid order, by what its
    seat groups are short of: a widening moves no limit another boundary of
    its axis was measured on, so afterwards no boundary is short at all.
    Half the widening leaves a gap short, or a group with no layout."""

    def residuals() -> tuple[list[float], list[float]]:
        calls: list[tuple[Any, ...]] = []
        widenings: list[float] = []
        need = corridor_order.gap_need

        def recording(
            seats: Any, boxes: Any, lanes: Any, axis: str, after: Any
        ) -> float:
            calls.append((seats, boxes, lanes, axis, after))
            amount = need(seats, boxes, lanes, axis, after)
            widenings.append(amount)
            return amount

        with monkeypatch.context() as spying:
            spying.setattr(corridor_order, "gap_need", recording)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                prepare_graph(path.read_text(), source_dir=str(path.parent))
        return widenings, [need(*call) for call in calls]

    widenings, left = residuals()
    assert any(amount > 0 for amount in widenings), path.stem
    assert all(amount <= 0.01 for amount in left), left

    quantised = envelope_settlement.quantised_allocation
    with monkeypatch.context() as planted:
        planted.setattr(
            envelope_settlement,
            "quantised_allocation",
            lambda amount: quantised(amount / 2),
        )
        try:
            _widenings, short = residuals()
        except corridor_order.SeatError:
            return
    assert any(amount > 0.01 for amount in short)
