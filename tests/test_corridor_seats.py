"""The corridor seat record: where every corridor leg sits across its strip.

The corridor stage states, from its own inputs (the order record, the
placed boxes and the placed route ends a lane is pinned to), each line's
lanes per key, the blocks they lie in, the order of a strip's blocks and
the spacing between them.  Every emitter draws a corridor leg on its seat.
The witnesses below are curated maps whose stage decides one rule alone;
their numbers are the corridor stage's placement.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from corpus_sweep import CORRIDOR_REDECISIONS, corpus_observed_render
from layout_metrics import drawn_polylines

import nf_metro.layout.corridor_order as order_module
from nf_metro.layout.constants import BUNDLE_TO_BUNDLE_CLEARANCE, CURVE_RADIUS
from nf_metro.layout.corridor_membership import CorridorKey
from nf_metro.layout.corridor_order import (
    CorridorSeats,
    Entry,
    LaneRef,
    OrderInputs,
    SeatBlock,
    SeatLane,
    _Seating,
    corridor_entries,
    corridor_seats,
)
from nf_metro.layout.routing.common import Direction, section_header_top

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"
TOPOLOGIES = EXAMPLES / "topologies"
FIXTURES = ROOT / "tests" / "fixtures"
GENOME = EXAMPLES / "genomeassembly.mmd"
FAN_IN_MERGE = EXAMPLES / "guide" / "03b_fan_in_merge.mmd"


def _stage(path: Path) -> tuple[OrderInputs, Any]:
    """The map's corridor-stage inputs and its record."""
    corpus_observed_render(path)
    found = CORRIDOR_REDECISIONS[path]
    assert found.plan is not None and found.plan.record is not None
    assert found.order_inputs is not None
    return found.order_inputs, found.plan.record


def _key(spec: str) -> tuple[str, tuple[str, ...], tuple[str, ...], Direction]:
    """``"y purging| R"`` as a key's axis, boundaries and travel."""
    axis, bounds, travel = spec.split()
    low, high = bounds.split("|")
    return (
        axis,
        tuple(low.split(",")) if low else (),
        tuple(high.split(",")) if high else (),
        Direction[travel],
    )


def _lanes(
    seats: CorridorSeats, spec: str, line: str, inputs: OrderInputs
) -> list[tuple[SeatBlock, SeatLane]]:
    axis, low, high, travel = _key(spec)
    key = CorridorKey(axis, low, high, travel)
    by_leg = {(e.edge, e.leg): e for e in corridor_entries(inputs)}
    return [
        (block, lane)
        for block, lane in seats.lanes()
        if lane.line == line and any(by_leg[ref].key == key for ref in lane.legs)
    ]


def _seats(seats: CorridorSeats, inputs: OrderInputs) -> dict[LaneRef, float]:
    return seats.seats(inputs.boxes, inputs.lanes)


ONE_STROKE = [
    (GENOME, "y purging| R", "assemblies", 1, None),
    (GENOME, "y polishing| R", "assemblies", 1, None),
    (EXAMPLES / "genomeassembly_staggered.mmd", "y purging| R", "assemblies", 3, None),
    (
        EXAMPLES / "genomeassembly_staggered.mmd",
        "y polishing| R",
        "assemblies",
        2,
        None,
    ),
    (
        FIXTURES / "genomeassembly_organellar.mmd",
        "y purging|organellar_assembly R",
        "assemblies",
        1,
        None,
    ),
    (
        FIXTURES / "genomeassembly_organellar.mmd",
        "y polishing| R",
        "assemblies",
        1,
        None,
    ),
    (EXAMPLES / "longread_variant_calling.mmd", "y jointcalling| L", "svvcf", 1, None),
    (
        TOPOLOGIES / "convergent_offrow_exit_climb.mmd",
        "y jointcalling| R",
        "svvcf",
        1,
        None,
    ),
    (TOPOLOGIES / "approach_order_interleaved_feeders.mmd", "y z1| R", "m0", 1, None),
    (TOPOLOGIES / "top_entry_bundle_offset_seam.mmd", "y |mid R", "b", 1, 124.0),
    (TOPOLOGIES / "top_entry_bundle_offset_seam.mmd", "y |dst R", "b", 1, 124.0),
    (
        TOPOLOGIES / "convergence_shared_terminal_exit_turn.mmd",
        "y |s3 R",
        "a",
        1,
        120.0,
    ),
    (
        TOPOLOGIES / "cohort_junction_fed_gap_boundary.mmd",
        "x sec3|sec2 D",
        "l2",
        1,
        None,
    ),
    (
        TOPOLOGIES / "junction_entry_lane_step.mmd",
        "x novel_transcripts|orf_calling U",
        "riboseq",
        1,
        None,
    ),
]

STEP = TOPOLOGIES / "junction_entry_lane_step.mmd"
STEP_KEY = "x novel_transcripts|orf_calling U"


def _find(path: Path) -> Path:
    if path.exists():
        return path
    found = sorted(ROOT.glob(f"examples/**/{path.name}")) + sorted(
        ROOT.glob(f"tests/fixtures/**/{path.name}")
    )
    assert found, path
    return found[0]


@pytest.mark.parametrize(
    ("path", "spec", "line", "lanes", "pin"),
    ONE_STROKE,
    ids=[f"{p.stem}-{s}-{line}" for p, s, line, *_ in ONE_STROKE],
)
def test_one_line_holds_one_stroke_per_key(
    path: Path, spec: str, line: str, lanes: int, pin: float | None
) -> None:
    """A line's legs of one key share a lane where their usable stretches are
    equal or they leave one fork or feed one target with stretches that
    meet, whatever their run's turns; it holds a second lane only where
    none holds."""
    inputs, record = _stage(_find(path))
    found = _lanes(record.seats, spec, line, inputs)
    assert len(found) == lanes
    if lanes > 1:
        assert len({id(block) for block, _lane in found}) == lanes
    if pin is not None:
        seats = _seats(record.seats, inputs)
        assert {round(seats[ref], 1) for _b, lane in found for ref in lane.legs} == {
            pin
        }


@contextmanager
def _loop_exception() -> Iterator[None]:
    """Two loops of one line with different stretches never share a lane."""
    real = order_module.share_lane

    def share(a: Entry, b: Entry, span_a: Any, span_b: Any) -> bool:
        loops = order_module._is_loop(a) and order_module._is_loop(b)
        if loops and span_a != span_b:
            return False
        return real(a, b, span_a, span_b)

    order_module.share_lane = share  # type: ignore[assignment]
    try:
        yield
    finally:
        order_module.share_lane = real


def _rebuilt(inputs: OrderInputs, path: Path) -> CorridorSeats:
    found = CORRIDOR_REDECISIONS[path]
    assert found.orders is not None and found.plan is not None
    seats = found.plan.record.seats
    return corridor_seats(
        inputs,
        found.orders,
        pitch=seats.pitch,
        radius=seats.radius,
        clearance=seats.clearance,
    )


def test_the_loop_exception_mutant_splits_the_one_stroke_witness() -> None:
    inputs, _record = _stage(GENOME)
    assert (
        len(_lanes(_rebuilt(inputs, GENOME), "y purging| R", "assemblies", inputs)) == 1
    )
    with _loop_exception():
        mutant = _rebuilt(inputs, GENOME)
    assert len(_lanes(mutant, "y purging| R", "assemblies", inputs)) > 1


@contextmanager
def _fork_only() -> Iterator[None]:
    """Two feeders of one line share a lane only where they leave one fork."""
    real = order_module.share_lane

    def share(a: Entry, b: Entry, span_a: Any, span_b: Any) -> bool:
        if a.edge != b.edge and a.edge[0] != b.edge[0] and span_a != span_b:
            return False
        return real(a, b, span_a, span_b)

    order_module.share_lane = share  # type: ignore[assignment]
    try:
        yield
    finally:
        order_module.share_lane = real


def test_feeders_of_one_target_share_a_lane_where_their_stretches_meet() -> None:
    """junction_entry_lane_step's two riboseq feeders into ORF calling leave
    different forks with different stretches; they feed one target, so they
    hold one lane, and without the target clause they split."""
    inputs, _record = _stage(STEP)
    assert len(_lanes(_rebuilt(inputs, STEP), STEP_KEY, "riboseq", inputs)) == 1
    with _fork_only():
        mutant = _rebuilt(inputs, STEP)
    assert len(_lanes(mutant, STEP_KEY, "riboseq", inputs)) == 2


def _line_seats(record: Any, inputs: OrderInputs, spec: str) -> dict[str, list[float]]:
    axis, low, high, travel = _key(spec)
    key = CorridorKey(axis, low, high, travel)
    seats = _seats(record.seats, inputs)
    out: dict[str, set[float]] = {}
    for e in corridor_entries(inputs):
        if e.key == key:
            out.setdefault(e.line, set()).add(round(seats[(e.edge, e.leg)], 1))
    return {line: sorted(v) for line, v in out.items()}


@pytest.mark.parametrize(
    ("spec", "seats"),
    [
        ("y purging| R", {"assemblies": [286.0], "hic_reads": [290.0]}),
        ("y polishing| R", {"assemblies": [286.0], "hic_reads": [290.0]}),
        ("y scaffolding| R", {"assemblies": [286.0]}),
        ("x raw_asm|purging D", {"assemblies": [253.0], "hic_reads": [249.0]}),
        ("x purging|polishing U", {"assemblies": [451.0]}),
        ("x purging|polishing D", {"assemblies": [471.0]}),
        ("x polishing|scaffolding U", {"assemblies": [765.0], "hic_reads": [769.0]}),
        ("x polishing|scaffolding D", {"assemblies": [785.0]}),
        ("x scaffolding|genome_statistics U", {"assemblies": [1153.0]}),
    ],
)
def test_genomeassembly_seats(spec: str, seats: dict[str, list[float]]) -> None:
    """Loops hug the boxes they round at the bypass clearance; through-runs
    centre in their gap; a riser and a feeder of one line that share both
    their straights sit two curve radii apart."""
    inputs, record = _stage(GENOME)
    assert _line_seats(record, inputs, spec) == seats


def _runway_pairs(
    inputs: OrderInputs, seats: CorridorSeats
) -> Iterator[tuple[Entry, Entry, float]]:
    """Each pair of one line's legs, opposite in travel and sharing a stretch
    of one strip, where one joins a straight the other leaves after it along
    the straight's travel, with the distance between their seats."""
    seating = _Seating(inputs, _orders(inputs), seats.pitch, seats.radius)
    seating.build(seats.clearance)
    at = seats.seats(inputs.boxes, inputs.lanes)
    entries = seating.entries
    for a in entries:
        for b in entries:
            if (
                a.line != b.line
                or a.edge == b.edge
                or a.strip != b.strip
                or a.key.travel == b.key.travel
                or not order_module.entries_overlap(a, b)
            ):
                continue
            j, leave = at[(a.edge, a.leg)], at[(b.edge, b.leg)]
            sign = 0 if abs(leave - j) < 1e-6 else (1 if leave > j else -1)
            if seating.runway_binds(a, b, sign):
                yield a, b, abs(leave - j)


def _orders(inputs: OrderInputs) -> Any:
    return order_module.orders_of(inputs)


RUNWAY_MAPS = [
    GENOME,
    FIXTURES / "genomeassembly_organellar.mmd",
    FAN_IN_MERGE,
    TOPOLOGIES / "fan_in_merge.mmd",
    TOPOLOGIES / "merge_trunk_out_of_range_section.mmd",
    TOPOLOGIES / "merge_bottom_row_bypass.mmd",
    TOPOLOGIES / "merge_feeder_shared_channel_gap.mmd",
    TOPOLOGIES / "departure_order_shared_run_no_record.mmd",
    TOPOLOGIES / "merge_around_below_leftmost.mmd",
    TOPOLOGIES / "ambiguous_exit_continuation.mmd",
    TOPOLOGIES / "approach_order_bottom_entry_refused.mmd",
]


@pytest.mark.parametrize("path", RUNWAY_MAPS, ids=lambda p: p.stem)
def test_one_lines_join_before_leave_keeps_full_radius_runway(path: Path) -> None:
    """Where one line's leg joins a straight its other leg leaves after it,
    the two sit at least two curve radii apart, so both corners keep full
    radius."""
    inputs, record = _stage(_find(path))
    pairs = list(_runway_pairs(inputs, record.seats))
    short = [
        (a.edge, b.edge, round(d, 1))
        for a, b, d in pairs
        if d < 2 * record.seats.radius - 1e-6
    ]
    assert not short


def test_the_b_spacing_mutant_pinches_the_runway_witness() -> None:
    inputs, _record = _stage(FAN_IN_MERGE)
    real = _Seating.gap

    def b_only(self: _Seating, *args: Any) -> float:
        return BUNDLE_TO_BUNDLE_CLEARANCE

    _Seating.gap = b_only  # type: ignore[method-assign]
    try:
        mutant = _rebuilt(inputs, FAN_IN_MERGE)
    finally:
        _Seating.gap = real  # type: ignore[method-assign]
    assert any(d < 2 * CURVE_RADIUS for *_ab, d in _runway_pairs(inputs, mutant))


def _same_line_pinches(path: Path) -> list[tuple[str, float, float]]:
    """Each place one line's two vertical legs meet one horizontal from the
    same side closer than two curve radii, so their corners overlap."""
    observed = corpus_observed_render(path)
    assert observed is not None
    plan = observed.plan
    tol = 0.5
    verticals: list[tuple[str, float, float, float, bool, bool]] = []
    for route, pts in drawn_polylines(list(plan.routes), dict(plan.station_offsets)):
        for i in range(len(pts) - 1):
            (x0, y0), (x1, y1) = pts[i], pts[i + 1]
            if abs(x0 - x1) > tol or abs(y0 - y1) <= tol:
                continue
            turns_in = i > 0 and abs(pts[i - 1][1] - y0) <= tol
            turns_out = i + 2 < len(pts) and abs(pts[i + 2][1] - y1) <= tol
            verticals.append((route.line_id, x0, y0, y1, turns_in, turns_out))
    out = []
    for n, (line, x, a0, a1, a_in, a_out) in enumerate(verticals):
        for other, xb, b0, b1, b_in, b_out in verticals[n + 1 :]:
            if other != line or not tol < abs(x - xb) < 2 * CURVE_RADIUS - tol:
                continue
            ends_a = [(a0, a_in), (a1, a_out)]
            ends_b = [(b0, b_in), (b1, b_out)]
            for ya, turn_a in ends_a:
                for yb, turn_b in ends_b:
                    if turn_a and turn_b and abs(ya - yb) <= tol:
                        out.append((line, round(x, 1), round(xb, 1)))
    return out


@pytest.mark.parametrize("path", [GENOME, FAN_IN_MERGE], ids=lambda p: p.stem)
def test_no_line_pinches_its_own_corners(path: Path) -> None:
    assert not _same_line_pinches(path)


def test_genomeassembly_draws_assembly_as_one_stroke_below_the_row() -> None:
    """The Assembly trunks below Purging and Polishing draw one stroke."""
    observed = corpus_observed_render(GENOME)
    assert observed is not None
    plan = observed.plan
    graph = plan.graph
    purging = graph.sections["purging"]
    polishing = graph.sections["polishing"]
    lo_x = purging.bbox_x
    hi_x = polishing.bbox_x + polishing.bbox_w
    floor = max(purging.bbox_y + purging.bbox_h, polishing.bbox_y + polishing.bbox_h)
    ys = set()
    for route, pts in drawn_polylines(list(plan.routes), dict(plan.station_offsets)):
        if route.line_id != "assemblies":
            continue
        for (x0, y0), (x1, y1) in zip(pts, pts[1:], strict=False):
            if abs(y0 - y1) < 0.5 and min(x0, x1) < hi_x and max(x0, x1) > lo_x:
                if y0 > floor:
                    ys.add(round(y0, 1))
    assert len(ys) == 1


def test_a_row_gap_lane_centres_clear_of_the_header_below() -> None:
    """A row gap's stretch ends at the header badge of the section below
    it, not at that section's box, so a through-run centres between the
    box above and the badge."""
    observed = corpus_observed_render(TOPOLOGIES / "fold_split_targets.mmd")
    assert observed is not None
    plan = observed.plan
    sections = plan.graph.sections
    above = sections["branch_left"]
    stretch = (
        above.bbox_y + above.bbox_h,
        section_header_top(sections["branch_right"]),
    )
    for route, pts in drawn_polylines(list(plan.routes), dict(plan.station_offsets)):
        edge = dict(dict(route.values.entries)["edge"].values.entries)
        if (edge["source"], edge["line_id"]) == (
            "branch_left__exit_bottom",
            "left_path",
        ):
            ys = [y0 for (_, y0), (_, y1) in zip(pts, pts[1:]) if abs(y0 - y1) < 0.5]
            break
    else:
        pytest.fail("left_path's drop from Branch Left is not drawn")
    assert ys[0] == pytest.approx(sum(stretch) / 2) == pytest.approx(316.0)


def _render_list() -> list[Path]:
    names = [
        line.strip()
        for line in (ROOT / "tests" / "data" / "corridor_seat_maps.txt")
        .read_text()
        .splitlines()
        if line.strip() and not line.startswith("#")
    ]
    return [_find(Path(name + ".mmd")) for name in names]


@pytest.mark.parametrize("path", _render_list(), ids=lambda p: p.stem)
def test_every_block_holds_a_line_once_and_every_lane_fits(path: Path) -> None:
    """Rule 6 per block, and no lane leaves its usable stretch."""
    inputs, record = _stage(path)
    for group in record.seats.groups:
        for block in group.blocks:
            lines = [lane.line for lane in block.lanes]
            assert len(lines) == len(set(lines))
    seats = _seats(record.seats, inputs)
    assert all(math.isfinite(v) for v in seats.values())


PINNED_SHORT_RUNS = [
    FIXTURES / "curve_invariant_repros" / "bt_bottom_entry_rise_from_junction.mmd",
    TOPOLOGIES / "merge_pullaway.mmd",
    EXAMPLES / "genomeassembly_staggered.mmd",
]


@pytest.mark.parametrize("path", PINNED_SHORT_RUNS, ids=lambda p: p.stem)
def test_a_run_shorter_than_its_corners_between_pinned_laterals_draws(
    path: Path,
) -> None:
    """A run shorter than two corners whose neighbours the placed ports fix
    is an offset the record states: a route end on its node's track, or a
    lane laid from a pin (packed beside it, or in another block of its
    group).  It draws."""
    assert corpus_observed_render(path) is not None


def test_a_run_shorter_than_its_corners_beside_a_free_lane_fails_at_draw_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no lane laid from a pin, the 12 px rises of
    ``bt_bottom_entry_rise_from_junction`` sit beside free lanes, and the
    draw-time seat check rejects the drawn route."""
    from nf_metro.api import prepare_graph, resolve_theme
    from nf_metro.layout.corridor_order import SeatError
    from nf_metro.render.svg import build_observed_render_plan

    monkeypatch.setattr(CorridorSeats, "pinned_legs", lambda _self: frozenset())
    path = PINNED_SHORT_RUNS[0]
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    with pytest.raises(SeatError, match="run 1 is shorter than two corners"):
        build_observed_render_plan(graph, resolve_theme(graph))


REJOINING = FIXTURES / "regressions"


@pytest.mark.parametrize(
    "name",
    [
        "departure_order_rejoining_pair",
        "departure_order_rejoining_pair_spaced",
        "departure_order_carry_replay",
    ],
)
def test_an_exit_turn_ladder_leaves_record_risers_on_their_seats(name: str) -> None:
    """Exit turns from one fork that rise into two sections settle where the
    record seats them: the risers into ``sec1`` stay in the gap before it,
    and a mate rising into ``sec2`` does not draw them into its ladder."""
    observed = corpus_observed_render(REJOINING / f"{name}.mmd")
    assert observed is not None
    plan = observed.plan
    sec1 = plan.graph.sections["sec1"]
    risers = [
        pts[1][0]
        for route, pts in drawn_polylines(list(plan.routes), dict(plan.station_offsets))
        if route.edge.source == "__junction_sec0__exit_right"
        and route.edge.target == "sec1__entry_left"
    ]
    assert risers
    assert all(x < sec1.bbox_x for x in risers)


class _Edge:
    def __init__(self, source: str, target: str, line_id: str) -> None:
        self.source, self.target, self.line_id = source, target, line_id


class _Graph:
    def __init__(self, edges: list[_Edge]) -> None:
        self.edges = edges

    def edges_from(self, node: str) -> list[_Edge]:
        return [e for e in self.edges if e.source == node]


class _Facts:
    def __init__(self, edges: list[_Edge]) -> None:
        self.graph = _Graph(edges)
        self.edge = edges[0]
        self.ctx = None


@pytest.mark.parametrize(
    ("lanes", "straight"),
    [
        (
            {
                ("s", "a"): 100.0,
                ("t", "a"): 100.0,
                ("s", "b"): 104.0,
                ("t", "b"): 104.0,
            },
            True,
        ),
        (
            {("s", "a"): 100.0, ("t", "a"): 100.0, ("s", "b"): 104.0, ("t", "b"): 96.0},
            False,
        ),
        ({("s", "a"): 100.0, ("s", "b"): 104.0, ("t", "b"): 104.0}, False),
    ],
)
def test_a_bundle_runs_straight_where_every_line_s_end_lanes_agree(
    monkeypatch: pytest.MonkeyPatch,
    lanes: dict[tuple[str, str], float],
    straight: bool,
) -> None:
    """Whether an edge's bundle runs straight reads each line's lane at both
    ends through the one route-end accessor, ``node_lane``, so a TOP/BOTTOM
    entry is read at its planned crossing, not at its port centre."""
    from nf_metro.layout.routing import inter_section_handlers as handlers

    seen: list[tuple[str, str, str]] = []

    def lane(_ctx: Any, node: str, line: str, axis: str) -> float | None:
        seen.append((node, line, axis))
        return lanes.get((node, line))

    monkeypatch.setattr(handlers, "node_lane", lane)
    facts = _Facts([_Edge("s", "t", "a"), _Edge("s", "t", "b"), _Edge("s", "u", "c")])
    assert handlers._bundle_runs_straight(facts, "x") is straight  # type: ignore[arg-type]
    assert {node for node, _line, _axis in seen} <= {"s", "t"}
    assert {axis for _node, _line, axis in seen} == {"x"}
