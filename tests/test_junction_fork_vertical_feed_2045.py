"""A divergence junction fed down a vertical-flow section's own trailing exit.

A TB section leaves through its BOTTOM edge (a BT section through its TOP) and
the line forks at an off-box junction into two sections stacked in the column
beyond.  The feeder carries its lane across the port on X, so the fork's lanes
spread on X too: every branch must leave the junction exactly where its feeder
arrives, on the lane ``junction.x + lane_sign * offset`` that the feeding
section's own lane sign dictates, and a branch bound for the farther section
must reach it without ploughing through the nearer one.
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest
from conftest import parse_and_layout, route_graph
from layout_metrics import drawn_polylines
from layout_validator import check_edge_section_crossing

from nf_metro.api import render_string
from nf_metro.layout.geometry import section_lane_sign
from nf_metro.layout.phases.junctions import _resolve_source_xy
from nf_metro.layout.route_topology import divergence_junction_exit_ports
from nf_metro.layout.routing.context import stack_diverted_junction_branches
from nf_metro.layout.routing.exit_turns import ExitTurnInvariantError
from nf_metro.layout.routing.reversal import tb_positive_fan_sections
from nf_metro.parser.model import PortSide

TOPOLOGIES = Path("examples/topologies")
STACKED_FORKS = (
    "tb_bottom_exit_junction_stacked_fork.mmd",
    "tb_bottom_exit_junction_stacked_fork_two_lines.mmd",
    "bt_top_exit_junction_stacked_fork_two_lines.mmd",
)
FIXTURES = (
    *STACKED_FORKS,
    "bottom_exit_junction_collinear_top_entry.mmd",
    "bottom_exit_junction_offset_target.mmd",
)
TOLERANCE = 0.5


def _laid_out(name: str):
    return _laid_out_text((TOPOLOGIES / name).read_text(), validate=True)


def _laid_out_text(text: str, *, validate: bool = False):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = parse_and_layout(text, validate=validate)
        routes, offsets = route_graph(graph)
    return graph, offsets, routes, drawn_polylines(routes, offsets)


def _fork(graph):
    (junction_id,) = [jid for jid in graph.junctions if len(graph.edges_from(jid)) > 1]
    (feed,) = {edge.source for edge in graph.edges_to(junction_id)}
    return graph.stations[junction_id], graph.ports[feed]


@pytest.mark.parametrize("name", FIXTURES)
def test_branches_leave_the_junction_on_the_feeder_lane(name: str) -> None:
    graph, offsets, _routes, polylines = _laid_out(name)
    junction, port = _fork(graph)
    assert port.side in (PortSide.TOP, PortSide.BOTTOM)
    lane_sign = section_lane_sign(
        graph.sections[port.section_id], tb_positive_fan_sections(graph)
    )
    line_ids = {edge.line_id for edge in graph.edges_from(junction.id)}
    for line_id in line_ids:
        planned = (
            junction.x + lane_sign * offsets.get((junction.id, line_id), 0.0),
            junction.y,
        )
        arrivals = [
            points[-1]
            for route, points in polylines
            if route.edge.target == junction.id and route.line_id == line_id
        ]
        departures = [
            points[0]
            for route, points in polylines
            if route.edge.source == junction.id and route.line_id == line_id
        ]
        assert arrivals and departures
        for point in (*arrivals, *departures):
            assert abs(point[0] - planned[0]) <= TOLERANCE, (
                f"{line_id} meets the junction at x={point[0]}, off its planned "
                f"lane x={planned[0]}"
            )
            assert abs(point[1] - planned[1]) <= TOLERANCE, (
                f"{line_id} meets the junction at y={point[1]}, short of the "
                f"fork at y={planned[1]}"
            )


@pytest.mark.parametrize("name", FIXTURES)
def test_inter_section_legs_clear_other_sections(name: str) -> None:
    graph, offsets, routes, _polylines = _laid_out(name)
    violations = check_edge_section_crossing(
        graph, margin=0.0, _precomputed=(offsets, routes)
    )
    assert not violations, [violation.message for violation in violations]


_TWO_BRANCHES_PAST_THE_STACK = """\
%%metro line: l1 | Line 1 | #3779b1
%%metro line: l4 | Line 4 | #b13737
%%metro line_order: span
%%metro grid: a | 0,0
%%metro grid: b | 1,0
%%metro grid: x | 1,1
%%metro grid: t0 | 1,2
%%metro grid: t1 | 1,3
graph LR
    subgraph a [A]
        a0[A0]
    end
    subgraph b [B]
        %%metro direction: TB
        b0[B0]
        b1[B1]
        b2[B2]
        b0 -->|l1,l4| b1
        b1 -->|l1,l4| b2
    end
    subgraph x [X]
        %%metro direction: TB
        xn0[XN0]
        xn1[XN1]
        xn0 -->|l4| xn1
    end
    subgraph t0 [T0]
        t0n0[T0N0]
        t0n1[T0N1]
        t0n0 -->|l1| t0n1
    end
    subgraph t1 [T1]
        t1n0[T1N0]
    end
    a0 -->|l1,l4| b0
    b2 -->|l1| t0n0
    b2 -->|l4| t1n0
    b0 -->|l4| xn0
"""

_SIBLING_LEAVES_THE_COLUMN = """\
%%metro line: l1 | Line 1 | #3779b1
%%metro grid: a | 1,2
%%metro grid: b | 0,2
%%metro grid: x | 0,1
%%metro grid: t0 | 0,0
%%metro grid: t1 | 1,0
graph LR
    subgraph a [A]
        %%metro direction: RL
        a0[A0]
    end
    subgraph b [B]
        %%metro direction: BT
        b0[B0]
        b1[B1]
        b2[B2]
        b0 -->|l1| b1
        b1 -->|l1| b2
    end
    subgraph x [X]
        %%metro direction: RL
        xn0[XN0]
    end
    subgraph t0 [T0]
        %%metro direction: TB
        t0n0[T0N0]
    end
    subgraph t1 [T1]
        %%metro direction: TB
        t1n0[T1N0]
    end
    a0 -->|l1| b0
    b2 -->|l1| t0n0
    b2 -->|l1| t1n0
    a0 -->|l1| xn0
"""


def _stack_diversions(graph):
    return stack_diverted_junction_branches(
        graph, divergence_junction_exit_ports(graph)
    )


@pytest.mark.parametrize("name", STACKED_FORKS)
def test_one_branch_diverts_round_the_stack(name: str) -> None:
    graph, _offsets, _routes, _polylines = _laid_out(name)
    junction, _port = _fork(graph)
    assert junction.id in _stack_diversions(graph)


def _cross(o, a, b) -> float:
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def _segments_cross(p1, p2, q1, q2) -> bool:
    """Whether two segments cross at a point interior to both."""
    d1, d2 = _cross(q1, q2, p1), _cross(q1, q2, p2)
    d3, d4 = _cross(p1, p2, q1), _cross(p1, p2, q2)
    return d1 * d2 < -TOLERANCE and d3 * d4 < -TOLERANCE


TWO_LINE_STACKED_FORKS = tuple(name for name in STACKED_FORKS if "two_lines" in name)


@pytest.mark.parametrize("name", TWO_LINE_STACKED_FORKS)
def test_diverted_branch_leaves_on_its_detour_side(name: str) -> None:
    """The branch diverting round the stack peels off the bundle on the side
    its detour channel runs, so it never crosses the branch carrying straight
    on down the column."""
    graph, _offsets, _routes, polylines = _laid_out_text(
        (TOPOLOGIES / name).read_text()
    )
    junction, _port = _fork(graph)
    diverted = _stack_diversions(graph)[junction.id]
    (detour,) = [points for route, points in polylines if route.edge == diverted]
    (straight,) = [
        points
        for route, points in polylines
        if route.edge.source == junction.id and route.edge != diverted
    ]
    channel_x = max((x for x, _y in detour), key=lambda x: abs(x - junction.x))
    assert (detour[0][0] - straight[0][0]) * (channel_x - junction.x) > 0, (
        f"{diverted.line_id} leaves the fork at x={detour[0][0]} on the far side "
        f"of {straight[0][0]} from its channel at x={channel_x}"
    )
    assert not any(
        _segments_cross(*a, *b)
        for a in zip(detour, detour[1:])
        for b in zip(straight, straight[1:])
    )


@pytest.mark.parametrize(
    "text",
    [_TWO_BRANCHES_PAST_THE_STACK, _SIBLING_LEAVES_THE_COLUMN],
    ids=["two-branches-past-the-stack", "sibling-leaves-the-column"],
)
def test_shared_stack_gap_keeps_the_straight_drops(text: str) -> None:
    """A diversion owns the gap beside the column, so none is taken when a
    second branch would divert too or a sibling leaves the column through it."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = parse_and_layout(text)
    assert not _stack_diversions(graph)


def test_sibling_leaving_the_column_renders() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert render_string(_SIBLING_LEAVES_THE_COLUMN)


@pytest.mark.xfail(
    strict=True,
    raises=ExitTurnInvariantError,
    reason=(
        "#2045: both branches of a trailing-exit fork pass a stack, so neither "
        "diverts and both straight drops run down the column's one centre X; "
        "the emitted drop and the exit-turn template disagree on where the "
        "second line steps onto it: ExitTurnInvariantError 'lane transition "
        "differs from its template decision'"
    ),
)
def test_two_branches_past_the_stack_render() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            render_string(_TWO_BRANCHES_PAST_THE_STACK)
        except ExitTurnInvariantError as error:
            assert "lane transition differs from its template decision" in str(error)
            raise


_ADJACENT_ROW_TRAILING_EXIT = """\
%%metro line: l1 | Line 1 | #3779b1
%%metro grid: s | 0,1
%%metro grid: b | 1,0
%%metro grid: x | 1,1
%%metro grid: t | 2,0
graph LR
    subgraph s [S]
        s0[S0]
    end
    subgraph b [B]
        %%metro direction: TB
        b0[B0]
        b1[B1]
        b2[B2]
        b0 -->|l1| b1
        b1 -->|l1| b2
    end
    subgraph x [X]
        %%metro direction: BT
        xn0[XN0]
    end
    subgraph t [T]
        %%metro direction: BT
        tn0[TN0]
    end
    s0 -->|l1| xn0
    xn0 -->|l1| tn0
    s0 -->|l1| b0
"""


def test_adjacent_row_trailing_exit_turns_in_the_shared_gap() -> None:
    """A BT TOP exit feeding the next column's BOTTOM entry one row up has no
    row between them to divert round, so it turns in the gap the two rows share
    rather than detouring round the box above its own column."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert render_string(_ADJACENT_ROW_TRAILING_EXIT)
        graph, _offsets, _routes, polylines = _laid_out_text(
            _ADJACENT_ROW_TRAILING_EXIT
        )
    (points,) = [
        points
        for route, points in polylines
        if route.edge.source == "x__exit_top" and route.edge.target.startswith("t__")
    ]
    x, t = graph.sections["x"], graph.sections["t"]
    assert all(
        t.bbox_y + t.bbox_h - TOLERANCE <= y <= x.bbox_y + TOLERANCE for _x, y in points
    )


_COLUMN_RECEIVER_THROUGH_JUNCTION = """\
%%metro line: l1 | Line 0 | #3779b1
%%metro line: l2 | Line 1 | #a66d13
%%metro grid: a | 0,0
%%metro grid: b | 1,0
%%metro grid: x | 1,1
%%metro grid: t0 | 1,2
graph LR
    subgraph a [A]
        a0[A0]
    end
    subgraph b [B]
        %%metro direction: TB
        b0[B0]
        b1[B1]
        b0 -->|l2| b1
    end
    subgraph x [X]
        %%metro direction: TB
        xn0[XN0]
    end
    subgraph t0 [T0]
        %%metro direction: BT
        t0n0[T0N0]
    end
    a0 -->|l2| b0
    b1 -->|l2| t0n0
    b0 -->|l2| xn0
"""


def test_column_receiver_behind_a_junction_renders() -> None:
    """A vertical-flow receiver of a trailing-exit fork, its facing entry
    straight below the junction, renders: the entry stays on the receiver's own
    trunk lane inside the planned fan's boundary frame."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert render_string(_COLUMN_RECEIVER_THROUGH_JUNCTION)


def test_trailing_top_exit_junction_is_predicted_on_its_column() -> None:
    """Entry-port alignment reads a fork junction through
    ``_resolve_source_xy`` before junctions are placed, so a BT section's
    trailing TOP exit must be read on the column its junction stands in."""
    graph, _offsets, _routes, _polylines = _laid_out(
        "bt_top_exit_junction_stacked_fork_two_lines.mmd"
    )
    junction, port = _fork(graph)
    assert port.side is PortSide.TOP
    exit_port = graph.stations[port.id]
    assert abs(junction.x - exit_port.x) <= TOLERANCE
    assert junction.y < exit_port.y - TOLERANCE
    predicted = _resolve_source_xy(graph, junction.id, set(graph.junctions))
    assert predicted is not None
    assert abs(predicted[0] - junction.x) <= TOLERANCE


_FORK_ABOVE_A_WIDE_COLUMN = """\
%%metro line: m0 | L0 | #e6194b
%%metro line: m1 | L1 | #3cb44b
%%metro line: m3 | L3 | #f58231

graph LR
    subgraph z0 [Zone 0]
        q0x3[Q0X3]
    end
    subgraph z1 [Zone 1]
        q1x0[Q1X0]
    end
    subgraph z2 [Zone 2]
        %%metro direction: BT
        q2x0[Q2X0]
        q2x1[Q2X1]
        q2x2[Q2X2]
        q2x3[Q2X3]
        q2x0 -->|m0| q2x1
        q2x1 -->|m1| q2x2
    end
    subgraph z3 [Zone 3]
        q3x0[Q3X0]
        q3x1[Q3X1]
        q3x2[Q3X2]
        q3x1 -->|m0| q3x2
    end
    subgraph z4 [Zone 4]
        q4x0[Q4X0]
        q4x3[Q4X3]
    end
    q2x3 -->|m3| q3x0
    q3x1 -->|m0| q4x0
    q0x3 -->|m1| q1x0
    q2x3 -->|m0| q4x3
"""


def test_fork_above_a_column_wider_than_its_row_gaps_renders() -> None:
    """A BT section's trailing TOP fork stands over its own column, which this
    section widens past the section below it.  The feeder and the branches
    rising off the fork run in that column, not in the gap the lower row's two
    sections part at the same X, so they owe that gap no channel slot."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert render_string(_FORK_ABOVE_A_WIDE_COLUMN)
