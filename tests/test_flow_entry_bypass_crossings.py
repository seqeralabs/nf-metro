"""A bypass entering a vertical section along its flow axis crosses no line twice.

A line entering a BT section at its BOTTOM edge (a TB section at its TOP) and
skipping the first stations of the chain has to change lanes on the way to its
target.  If it changes lanes at the port, over the lanes of lines that later
leave the chain toward the same side, each of those lines crosses it a second
time on the way out.  A bypass whose own line also reaches the target through
the chain is one line arriving twice, so it runs with the chain into the target
rather than splitting from it and rejoining.  When the port itself feeds that
line into the skipped stations too, the bypass is a second path of the line out
of one port: it loops round the skipped stations off the chain's lane and joins
the chain for the final approach into the target.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import parse_and_layout

from nf_metro.parser.model import MetroGraph, is_bypass_v
from nf_metro.render.svg import build_render_plan
from nf_metro.themes import resolve_theme

Point = tuple[float, float]

_TOPOLOGIES = Path(__file__).resolve().parent.parent / "examples" / "topologies"

_LATER_DEPARTURES = """
%%metro line: l0 | L0 | #e6194b
%%metro line: l1 | L1 | #3cb44b
%%metro line: l2 | L2 | #4363d8

graph LR
    subgraph a [A]
        a0[A0]
    end
    subgraph b [B]
        %%metro direction: BT
        b0[B0]
        b1[B1]
        b2[B2]
        b0 -->|l0,l1| b1
        b1 -->|l1| b2
        b0 -->|l2| b2
    end
    a0 -->|l0| b2
    a0 -->|l0,l1,l2| b0
"""

_SAME_LINE_CHAIN = """
%%metro line: m0 | L0 | #e6194b
%%metro line: m1 | L1 | #4363d8

graph LR
    subgraph a [A]
        a0[A0]
    end
    subgraph b [B]
        %%metro direction: BT
        b0[B0]
        b1[B1]
        b2[B2]
        b0 -->|m0,m1| b1
        b1 -->|m0| b2
    end
    a0 -->|m0| b2
    a0 -->|m1| b0
"""

_SINGLE_BYPASS = """
%%metro line: m1 | L1 | #3cb44b
%%metro line: m2 | L2 | #4363d8
%%metro line: m3 | L3 | #f58231

graph LR
    subgraph z0 [Zone 0]
        q0x1[Q0X1]
    end
    subgraph z1 [Zone 1]
        %%metro direction: BT
        q1x0[Q1X0]
        q1x1[Q1X1]
        q1x0 -->|m1| q1x1
    end
    subgraph z2 [Zone 2]
        q2x0[Q2X0]
    end
    subgraph z3 [Zone 3]
        %%metro direction: TB
        q3x0[Q3X0]
        q3x1[Q3X1]
        q3x0 -->|m2| q3x1
    end
    q0x1 -->|m1| q1x0
    q0x1 -->|m1| q1x1
    q1x0 -->|m3| q2x0
"""

_TWO_COLUMN_CHAIN = """
%%metro line: m1 | L1 | #3cb44b
%%metro line: m2 | L2 | #4363d8

graph LR
    subgraph z0 [Zone 0]
        q0x2[Q0X2]
        q0x3[Q0X3]
    end
    subgraph z1 [Zone 1]
        %%metro direction: BT
        q1x0[Q1X0]
        q1x1[Q1X1]
        q1x2[Q1X2]
        q1x0 -->|m1| q1x1
        q1x1 -->|m1| q1x2
    end
    subgraph z2 [Zone 2]
        %%metro direction: TB
        q2x0[Q2X0]
        q2x1[Q2X1]
        q2x3[Q2X3]
        q2x1 -->|m1| q2x3
    end
    subgraph z3 [Zone 3]
        %%metro direction: RL
        q3x0[Q3X0]
    end
    q0x2 -->|m1| q1x2
    q0x3 -->|m1| q1x0
    q1x0 -->|m2| q3x0
    q1x2 -->|m1| q2x0
"""

# The chain link the bypass follows is a diagonal shared with another line, so
# the diagonal spread moves it after routing.
_SPREAD_CHAIN = """
%%metro line: a | A | #e6194b
%%metro line: b | B | #3cb44b
%%metro line: c | C | #4363d8

graph LR
    subgraph feed [Feed]
        f0[F0]
    end
    subgraph report [Report]
        %%metro direction: BT
        r0[R0]
        r1[R1]
        r2[R2]
        r0 -->|a| r2
        r0 -->|b| r1
        r0 -->|c| r1
    end
    f0 -->|b| r1
"""

_SAME_LINE_MAPS = {
    "chain_from_first_station_bt": _SAME_LINE_CHAIN,
    "chain_on_spread_diagonal_bt": _SPREAD_CHAIN,
}

_SAME_LINE_LOOP_MAPS = {
    "chain_from_port_bt": _SINGLE_BYPASS,
    "chain_across_columns_bt": _TWO_COLUMN_CHAIN,
}

_CROSSING_MAPS = {
    "later_departures_bt": (_LATER_DEPARTURES, "b"),
    "bt_entry_bundle_bypass": (
        (_TOPOLOGIES / "bt_entry_bundle_bypass.mmd").read_text(),
        "work",
    ),
    "bt_entry_bypass_steps_off_at_port": (
        (_TOPOLOGIES / "bt_entry_bypass_steps_off_at_port.mmd").read_text(),
        "align",
    ),
}


def _drawn(graph: MetroGraph) -> dict[tuple[str, str, str], list[Point]]:
    plan = build_render_plan(graph, resolve_theme(graph))
    return {
        (r.edge.source, r.edge.target, r.line_id): [tuple(p) for p in points]
        for r, points in zip(plan.routes, plan.route_polylines)
    }


def _proper_crossing(a: tuple[Point, Point], b: tuple[Point, Point]) -> bool:
    def side(p: Point, q: Point, r: Point) -> int:
        v = (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
        return 0 if abs(v) < 1e-6 else (1 if v > 0 else -1)

    (p1, p2), (q1, q2) = a, b
    return (
        side(p1, p2, q1) * side(p1, p2, q2) < 0
        and side(q1, q2, p1) * side(q1, q2, p2) < 0
    )


@pytest.mark.parametrize("name", sorted(_CROSSING_MAPS))
def test_flow_entry_bypass_crosses_no_line_twice(name: str) -> None:
    source, section_id = _CROSSING_MAPS[name]
    graph = parse_and_layout(source)
    segments: dict[str, list[tuple[Point, Point]]] = {}
    for (src, tgt, line_id), points in _drawn(graph).items():
        if not (
            graph.stations[src].section_id
            == graph.stations[tgt].section_id
            == section_id
        ):
            continue
        segments.setdefault(line_id, []).extend(zip(points, points[1:]))
    lines = sorted(segments)
    for i, first in enumerate(lines):
        for second in lines[i + 1 :]:
            crossings = sum(
                _proper_crossing(a, b)
                for a in segments[first]
                for b in segments[second]
            )
            assert crossings <= 1, (
                f"{first} and {second} cross {crossings} times inside {section_id}"
            )


def _on_segment(p: Point, a: Point, b: Point) -> bool:
    cross = (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])
    length = max(abs(b[0] - a[0]), abs(b[1] - a[1]), 1e-9)
    return (
        abs(cross) / length < 0.5
        and min(a[0], b[0]) - 0.5 <= p[0] <= max(a[0], b[0]) + 0.5
        and min(a[1], b[1]) - 0.5 <= p[1] <= max(a[1], b[1]) + 0.5
    )


@pytest.mark.parametrize("name", sorted(_SAME_LINE_MAPS))
def test_same_line_bypass_runs_with_its_chain_into_the_target(name: str) -> None:
    graph = parse_and_layout(_SAME_LINE_MAPS[name])
    drawn = _drawn(graph)
    checked = 0
    for key, bypass in drawn.items():
        port_id, target_id, line_id = key
        port = graph.ports.get(port_id)
        if port is None or not port.is_entry or graph.stations[target_id].is_port:
            continue
        if not any(
            e.line_id == line_id and e.source != port_id
            for e in graph.edges_to(target_id)
        ):
            continue
        own_line = [
            seg
            for other, pts in drawn.items()
            if other != key and other[2] == line_id
            for seg in zip(pts, pts[1:])
        ]
        assert abs(bypass[0][0] - bypass[1][0]) < 0.5, (
            f"{line_id} leaves the port's lane at once: {bypass}"
        )
        for a, b in list(zip(bypass, bypass[1:]))[1:]:
            mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
            assert any(_on_segment(mid, *seg) for seg in own_line), (
                f"{line_id} {port_id}->{target_id} splits from its own line "
                f"on {a}->{b}: {bypass}"
            )
        checked += 1
    assert checked, "fixture lost its same-line bypass"


def _own_chain(graph: MetroGraph, port_id: str, target_id: str, line_id: str):
    """Stations *line_id* stops at between *port_id* and *target_id*."""
    chain = [port_id]
    for _ in graph.stations:
        if chain[-1] == target_id:
            return chain[1:-1]
        step = next(
            (
                edge.target
                for edge in graph.edges
                if edge.source == chain[-1]
                and edge.line_id == line_id
                and not is_bypass_v(edge.target)
            ),
            None,
        )
        assert step is not None, f"{line_id} stops at {chain[-1]} short of {target_id}"
        chain.append(step)
    raise AssertionError(f"{line_id} never reaches {target_id} from {port_id}: {chain}")


def _cross_offsets_at(points: list[Point], y: float) -> list[float]:
    return [
        a[0] + (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1])
        for a, b in zip(points, points[1:])
        if a[1] != b[1] and min(a[1], b[1]) <= y <= max(a[1], b[1])
    ]


_HALF_TRACK_FORK = pytest.mark.xfail(
    strict=True,
    reason=(
        "#2140: BT half-track fork. A vertical section's no-trunk bypass fan "
        "seats its real member half a lane off the feeder, and the request "
        "whose leg starts at the entry port, aligned later, is drawn through "
        "the skipped station with no loop"
    ),
)


@pytest.mark.parametrize(
    "name",
    [
        pytest.param(
            name, marks=_HALF_TRACK_FORK if name == "chain_from_port_bt" else ()
        )
        for name in sorted(_SAME_LINE_LOOP_MAPS)
    ],
)
def test_same_line_bypass_loops_round_the_skipped_stations_into_its_chain(
    name: str,
) -> None:
    graph = parse_and_layout(_SAME_LINE_LOOP_MAPS[name])
    theme = resolve_theme(graph)
    clearance = theme.station_radius + theme.line_width
    drawn = _drawn(graph)
    checked = 0
    for key in drawn:
        port_id, helper_id, line_id = key
        port = graph.ports.get(port_id)
        if port is None or not port.is_entry or not is_bypass_v(helper_id):
            continue
        legs = [key]
        while is_bypass_v(legs[-1][1]):
            leg = next(
                (
                    other
                    for other in drawn
                    if other[0] == legs[-1][1] and other[2] == line_id
                ),
                None,
            )
            assert leg is not None and leg not in legs, (
                f"{line_id} loop from {port_id} breaks off at {legs[-1][1]}: {legs}"
            )
            legs.append(leg)
        target_id = legs[-1][1]
        loop = [point for leg in legs for point in drawn[leg]]
        skipped = _own_chain(graph, port_id, target_id, line_id)
        assert skipped, f"{port_id}->{target_id} skips no station of {line_id}"

        assert abs(loop[0][0] - loop[1][0]) < 0.5, (
            f"{line_id} leaves the port's lane at once: {loop}"
        )
        for station_id in skipped:
            station = graph.stations[station_id]
            offsets = _cross_offsets_at(loop, station.y)
            assert offsets, f"{line_id} loop never passes {station_id}: {loop}"
            assert all(abs(x - station.x) > clearance for x in offsets), (
                f"{line_id} {port_id}->{target_id} runs through {station_id} "
                f"at x={offsets}, station x={station.x}: {loop}"
            )
        approach = drawn[(skipped[-1], target_id, line_id)]
        a, b = loop[-2], loop[-1]
        mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
        assert any(_on_segment(mid, *seg) for seg in zip(approach, approach[1:])), (
            f"{line_id} {port_id}->{target_id} does not join its chain into "
            f"{target_id} on {a}->{b}: {loop}"
        )
        checked += 1
    assert checked, "fixture lost its same-line bypass loop"
