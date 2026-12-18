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
from layout_validator import _segments_cross, check_edge_section_crossing

from nf_metro.api import render_string
from nf_metro.layout.geometry import section_lane_sign
from nf_metro.layout.lane_plan import recorded_lane_plan
from nf_metro.layout.phases.junctions import _resolve_source_xy
from nf_metro.layout.port_order_plan import SideRule, port_travel
from nf_metro.layout.route_topology import divergence_junction_exit_ports
from nf_metro.layout.routing.common import right_normal_axis_sign
from nf_metro.layout.routing.exit_turns import ExitTurnInvariantError
from nf_metro.layout.routing.reversal import tb_positive_fan_sections
from nf_metro.layout.trailing_exits import stack_diverted_junction_branches
from nf_metro.parser.model import PortSide

TOPOLOGIES = Path("examples/topologies")
STACKED_FORKS = (
    "tb_bottom_exit_junction_stacked_fork.mmd",
    "tb_bottom_exit_junction_stacked_fork_two_lines.mmd",
    "bt_top_exit_junction_stacked_fork_two_lines.mmd",
)
FORK_THROUGH_FANNING_SECTION = (
    "tb_bottom_exit_junction_fork_through_fanning_section.mmd"
)
FIXTURES = (
    *STACKED_FORKS,
    FORK_THROUGH_FANNING_SECTION,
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


def test_fork_through_a_fanning_section_renders() -> None:
    """Two lines forked off a TB trailing exit both enter the section below,
    which fans them, and one runs on past it: the straight drop leaves the
    fork's own Y, where its lane offset lies on X, so the route frame stays
    continuous through the junction."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert render_string((TOPOLOGIES / FORK_THROUGH_FANNING_SECTION).read_text())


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


def test_branch_past_a_section_its_sibling_enters_diverts() -> None:
    """The far branch detours round the stacked section even where a sibling
    of the same line enters it, rather than running down that section's own
    trunk, which would hide the fork."""
    graph, _offsets, _routes, polylines = _laid_out(FORK_THROUGH_FANNING_SECTION)
    junction, _port = _fork(graph)
    diverted = _stack_diversions(graph).get(junction.id)
    assert diverted is not None
    assert (diverted.line_id, diverted.target) == ("l1", "t__entry_top")
    (detour,) = [points for route, points in polylines if route.edge == diverted]
    trunk = graph.sections["s"]
    assert any(x < trunk.bbox_x or x > trunk.bbox_x + trunk.bbox_w for x, _y in detour)


DIVERTED_FORKS = (
    *STACKED_FORKS,
    FORK_THROUGH_FANNING_SECTION,
    "tb_bottom_exit_fork_diamond.mmd",
)


@pytest.mark.parametrize("name", DIVERTED_FORKS)
def test_diverted_branch_detours_on_the_side_it_stands_on(name: str) -> None:
    """The branch diverting round the stack runs its channel on the side its
    approach record states, and peels off the bundle on that side, so it
    crosses no other line's branch at the fork."""
    graph, _offsets, _routes, polylines = _laid_out(name)
    junction, port = _fork(graph)
    diverted = _stack_diversions(graph)[junction.id]
    plan = recorded_lane_plan(graph)
    assert plan is not None
    record = plan.port_orders.approaches[(diverted.target, port.id)]
    side = record.side * right_normal_axis_sign(
        port_travel(graph.ports[diverted.target])
    )
    (detour,) = [points for route, points in polylines if route.edge == diverted]
    channel_x = max((x for x, _y in detour), key=lambda x: abs(x - junction.x))
    assert (channel_x - junction.x) * side > 0, (
        f"{diverted.line_id}'s channel at x={channel_x} runs on the other side "
        f"of the fork at x={junction.x} from its record's side {side:+d}"
    )
    siblings = [
        points
        for route, points in polylines
        if route.edge.source == junction.id and route.line_id != diverted.line_id
    ]
    for sibling in siblings:
        assert (detour[0][0] - sibling[0][0]) * side > 0, (
            f"{diverted.line_id} leaves the fork at x={detour[0][0]} inside "
            f"x={sibling[0][0]} from its channel's side {side:+d}"
        )
        assert not any(
            _segments_cross(*a, *b) is not None
            for a in zip(detour, detour[1:])
            for b in zip(sibling, sibling[1:])
        )
    assert record.rule is SideRule.STACK_DETOUR


_PLAIN_RUN_FROM_A_POSITIVE_FAN_SECTION = """\
%%metro line: alpha | Alpha
%%metro line: beta | Beta
%%metro grid: source | 0,0
%%metro grid: feed | 1,0
%%metro grid: mid | 1,1
%%metro grid: sink | 1,2

graph LR
    subgraph source [Source]
        s1[Start]
    end
    subgraph feed [Feed]
        %%metro direction: TB
        %%metro entry: right | alpha
        %%metro exit: bottom | alpha
        f1[Align]
        f2[Sort]
        f1 -->|alpha| f2
    end
    subgraph mid [Mid]
        %%metro direction: TB
        m1[Filter]
        m2[Classify]
        m1 -->|beta| m2
    end
    subgraph sink [Sink]
        %%metro direction: TB
        %%metro entry: top | alpha
        sk1[Merge]
        sk2[Report]
        sk1 -->|alpha| sk2
    end
    s1 -->|alpha| f1
    s1 -->|beta| m1
    f2 -->|alpha| sk1
"""


def test_plain_run_round_the_stack_detours_on_its_record_side() -> None:
    """A trailing exit's straight run past the stack in its column, from a
    section whose lanes fan to +x, runs its channel on the side its approach
    record states."""
    graph, _offsets, _routes, polylines = _laid_out_text(
        _PLAIN_RUN_FROM_A_POSITIVE_FAN_SECTION
    )
    (run,) = [
        (route.edge, points)
        for route, points in polylines
        if route.edge.source == "feed__exit_bottom"
    ]
    edge, points = run
    plan = recorded_lane_plan(graph)
    assert plan is not None
    record = plan.port_orders.approaches[(edge.target, edge.source)]
    side = record.side * right_normal_axis_sign(port_travel(graph.ports[edge.target]))
    sx = points[0][0]
    channel_x = max((x for x, _y in points), key=lambda x: abs(x - sx))
    assert (channel_x - sx) * side > 0, (channel_x, sx, side)
    assert record.rule is SideRule.STACK_DETOUR


@pytest.mark.parametrize(
    "text",
    [_TWO_BRANCHES_PAST_THE_STACK, _SIBLING_LEAVES_THE_COLUMN],
    ids=["two-branches-past-the-stack", "sibling-leaves-the-column"],
)
def test_no_sole_diversion_when_the_gap_is_shared(text: str) -> None:
    """A diversion owns the gap beside the column, so a junction lists none
    when a second branch would divert too or a sibling leaves the column."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = parse_and_layout(text)
    assert not _stack_diversions(graph)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "#2135 step S4: with a sibling leaving the column the fork has no sole "
        "diverting branch, so the branch bound past X runs straight through "
        "it, and the sibling's gap traverse turns at the multi-row midpoint, "
        "inside X"
    ),
)
def test_sibling_leaving_the_column_clears_the_stack() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert render_string(_SIBLING_LEAVES_THE_COLUMN)
        graph, offsets, routes, _polylines = _laid_out_text(_SIBLING_LEAVES_THE_COLUMN)
    violations = check_edge_section_crossing(
        graph, margin=0.0, _precomputed=(offsets, routes)
    )
    assert not violations, [violation.message for violation in violations]


@pytest.mark.xfail(
    strict=True,
    raises=ExitTurnInvariantError,
    reason=(
        "#2135 step S4: several diverting branches of one fork share one "
        "slotted band, as LR siblings do. Until then neither branch diverts, "
        "both straight drops run down the column's one centre X, and the "
        "emitted drop and the exit-turn template disagree on where the second "
        "line steps onto it: ExitTurnInvariantError 'lane transition differs "
        "from its template decision'"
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
