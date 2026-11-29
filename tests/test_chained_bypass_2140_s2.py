"""One chained bypass path per skipping edge, shared round a column.

A line that skips stations on one edge is one planned route round them: one
helper per skipped column, chained, displaced a whole column slot, and shared
by every edge of that line that skips the same column.  Each reproduction below
is the minimal map of one way that fails.
"""

from __future__ import annotations

import math
from collections import defaultdict
from pathlib import Path

import pytest

from nf_metro.layout.bypass_requests import (
    HelperSeat,
    HelperSeatsUndecided,
    SeatKind,
    seat_position,
    section_seats,
)
from nf_metro.layout.constants import graph_offset_step
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.routing import compute_station_offsets, route_edges_centred
from nf_metro.layout.routing.common import apply_route_offsets
from nf_metro.layout.routing.invariants import (
    BypassClause,
    _routes_first_crossing,
    check_bypass_is_one_whole_lane_detour,
)
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import MetroGraph, is_bypass_v
from nf_metro.render.svg import station_marker_box
from nf_metro.themes import resolve_theme

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = REPO_ROOT / "examples"
FIXTURES = REPO_ROOT / "tests" / "fixtures"

# Red runs from stats both through BAM_ALIGN and straight to the exit.
CO_ROW_FEEDERS = """
%%metro line: l0 | Red | #e6194b
%%metro line: l1 | Green | #3cb44b
%%metro line: l2 | Blue | #4363d8

graph LR
    subgraph sec0 [Quant]
        s0n0[stats]
        s0n1[BAM_ALIGN]
        s0n0 -->|l0| s0n1
    end
    subgraph sec1 [Export]
        s1n0[sort_filter]
        s1n1[report]
        s1n0 -->|l0,l2| s1n1
    end
    s0n1 -->|l0,l1| s1n0
    s0n0 -->|l0,l2| s1n0
"""

# C leaves Q for pca_report and for section Two, both past vcf_fastqc.
TWO_EDGES_ONE_SKIP = """
%%metro line: a | A | #e6194b
%%metro line: b | B | #3cb44b
%%metro line: c | C | #4363d8
%%metro line: d | D | #f58231

graph LR
    subgraph one [One]
        p[P]
        q[Q]
        r[vcf_fastqc]
        s[pca_report]
        p -->|a,b,c,d| q
        q -->|a,b,d| r
        r -->|a,b,d| s
        q -->|c| s
    end
    subgraph two [Two]
        t[T]
        u[U]
        t -->|b,c,d| u
    end
    q -->|c| t
"""

# B leaves P through a LEFT exit, upstream of every other station.
LEFT_EXIT_UPSTREAM = """
%%metro line: a | A | #e6194b
%%metro line: b | B | #3cb44b
%%metro grid: s0 | 0,0
%%metro grid: s1 | 0,1

graph LR
    subgraph s0 [One]
        %%metro exit: left | b
        p[P]
        q[Q]
        r[R]
        p -->|a| q
        q -->|a| r
    end
    subgraph s1 [Two]
        t[T]
        u[U]
        t -->|b| u
    end
    p -->|b| t
"""

# L1 leaves Q1X1 for the exit past Q1X2 and Q1X3, in two columns.
CHAINED_SKIP = """
%%metro line: m1 | L1 | #3cb44b
%%metro line: m2 | L2 | #4363d8
graph LR
    subgraph z0 [Zone 0]
        q0x1[Q0X1]
    end
    subgraph z1 [Zone 1]
        %%metro direction: LR
        q1x0[Q1X0]
        q1x1[Q1X1]
        q1x2[Q1X2]
        q1x3[Q1X3]
        q1x0 -->|m1| q1x1
        q1x1 -->|m2| q1x2
        q1x2 -->|m2| q1x3
    end
    subgraph z2 [Zone 2]
        q2x0[Q2X0]
    end
    q0x1 -->|m1| q1x1
    q1x1 -->|m1| q2x0
    q1x3 -->|m2| q2x0
"""


def _laid_out(text: str) -> MetroGraph:
    graph = parse_metro_mermaid(text)
    compute_layout(graph, validate=True)
    return graph


def _clauses(graph: MetroGraph) -> set[str]:
    offsets = compute_station_offsets(graph)
    routes = route_edges_centred(graph, station_offsets=offsets)
    return {
        v.clause for v in check_bypass_is_one_whole_lane_detour(graph, routes, offsets)
    }


def _helpers_round(graph: MetroGraph, station_id: str, line_id: str) -> set[str]:
    return {
        sid
        for sid, station in graph.stations.items()
        if is_bypass_v(sid)
        and station.bypasses_station_id == station_id
        and line_id in graph.station_lines(sid)
    }


def test_2219_direct_leg_loops_one_slot_round_the_station_it_stops_at() -> None:
    graph = _laid_out(CO_ROW_FEEDERS)
    assert not _clauses(graph) & {
        BypassClause.MARKER_STRIKE,
        BypassClause.PART_LANE_DETOUR,
        BypassClause.NEEDLESS_DETOUR,
    }
    skipped = graph.stations["s0n1"]
    (red,) = _helpers_round(graph, "s0n1", "l0")
    (blue,) = _helpers_round(graph, "s0n1", "l2")
    pitch = graph._resolved_y_spacing
    assert graph.stations[red].y == pytest.approx(skipped.y - pitch)
    assert graph.stations[blue].y == pytest.approx(skipped.y + pitch)


def test_2117_two_edges_of_one_line_share_one_loop() -> None:
    graph = _laid_out(TWO_EDGES_ONE_SKIP)
    assert len(_helpers_round(graph, "r", "c")) == 1
    assert BypassClause.UNSHARED_LOOP not in _clauses(graph)


def _drawn_runs(
    graph: MetroGraph, source: str, line_id: str
) -> dict[str, list[tuple[float, float]]]:
    """Each run of *line_id* from *source* through helpers, keyed by its end."""
    offsets = compute_station_offsets(graph)
    legs = {
        (route.edge.source, route.edge.target): apply_route_offsets(route, offsets)
        for route in route_edges_centred(graph, station_offsets=offsets)
        if route.line_id == line_id
    }
    runs: dict[str, list[tuple[float, float]]] = {}
    stack = [(source, [graph.stations[source].x, graph.stations[source].y], [])]
    while stack:
        at, _, points = stack.pop()
        for (a, b), leg in legs.items():
            if a != at:
                continue
            path = [*points, *leg]
            if is_bypass_v(b):
                stack.append((b, [], path))
            elif points:
                runs[b] = path
    return runs


def _pill_clearance(
    graph: MetroGraph, station_id: str, run: list[tuple[float, float]]
) -> float:
    """The gap between *run*'s stroke and *station_id*'s drawn pill edge."""
    theme = resolve_theme(graph)
    offsets = compute_station_offsets(graph)
    cx, cy, w, h, rx = station_marker_box(
        graph, theme, graph.stations[station_id], offsets
    )
    rx = min(rx, w / 2, h / 2)
    half_w, half_h = w / 2 - rx, h / 2 - rx
    nearest = min(
        math.hypot(
            max(abs(a[0] + (b[0] - a[0]) * t / 50 - cx) - half_w, 0.0),
            max(abs(a[1] + (b[1] - a[1]) * t / 50 - cy) - half_h, 0.0),
        )
        for a, b in zip(run, run[1:])
        for t in range(51)
    )
    return nearest - rx - theme.station_stroke_width / 2 - theme.line_width / 2


def test_2117_a_branch_on_the_loop_stays_on_it_past_its_lines_dead_end() -> None:
    """C stops at pca_report, so its exit branch passes it on the loop.

    Both of C's edges from Q leave on the loop round vcf_fastqc; the leg to
    pca_report rises into it, and the exit leg runs on past it, a whole bundle
    lane clear of its pill and never on its slot.
    """
    graph = _laid_out(TWO_EDGES_ONE_SKIP)
    offsets = compute_station_offsets(graph)
    runs = _drawn_runs(graph, "q", "c")
    station_run = runs.pop("s")
    ((_, exit_run),) = runs.items()
    s = graph.stations["s"]
    slot_y = s.y + offsets[("s", "c")]
    assert station_run[-1] == pytest.approx((s.x, slot_y))
    assert _pill_clearance(graph, "s", exit_run) >= graph_offset_step(graph)
    _cx, _cy, pill_w, _h, _rx = station_marker_box(
        graph, resolve_theme(graph), s, offsets
    )
    assert not any(
        abs(a[1] - slot_y) < 0.5
        and abs(b[1] - slot_y) < 0.5
        and min(a[0], b[0]) < s.x + pill_w / 2
        and max(a[0], b[0]) > s.x - pill_w / 2
        for a, b in zip(exit_run, exit_run[1:])
    )


@pytest.mark.parametrize(
    "text",
    [
        TWO_EDGES_ONE_SKIP,
        (
            FIXTURES / "curve_invariant_repros" / "ascent_fan_blocked_turn_order.mmd"
        ).read_text(),
        (EXAMPLES / "genomic_pipeline.mmd").read_text(),
        (EXAMPLES / "showcase" / "seqinspector.mmd").read_text(),
    ],
    ids=["two_edges_one_skip", "ascent_fan", "genomic_pipeline", "seqinspector"],
)
def test_a_loop_carries_each_line_on_its_sources_slot(text: str) -> None:
    """A helper has no slot of its own: each line rides its loop source's."""
    graph = parse_metro_mermaid(text)
    compute_layout(graph)
    offsets = compute_station_offsets(graph)
    checked = 0
    for helper_id in graph.stations:
        if not is_bypass_v(helper_id):
            continue
        for line_id in graph.station_lines(helper_id):
            source = helper_id
            while is_bypass_v(source):
                source = next(
                    e.source for e in graph.edges_to(source) if e.line_id == line_id
                )
            checked += 1
            assert offsets[(helper_id, line_id)] == offsets[(source, line_id)], (
                helper_id,
                line_id,
            )
    assert checked


def test_2115_left_exit_upstream_of_the_section_gets_no_helper() -> None:
    graph = _laid_out(LEFT_EXIT_UPSTREAM)
    assert not any(is_bypass_v(sid) for sid in graph.stations)
    assert _clauses(graph) == set()


def test_2080_one_edge_skipping_two_columns_is_one_chain() -> None:
    graph = parse_metro_mermaid(CHAINED_SKIP)
    compute_layout(graph, validate=True)
    clauses = _clauses(graph)
    assert BypassClause.DRAWN_TWICE not in clauses
    assert BypassClause.MARKER_STRIKE not in clauses
    (record,) = [
        r
        for r in graph.route_resolution.authored_edges
        if any(is_bypass_v(e.target) for path in r.edge_paths for e in path)
    ]
    (path,) = record.edge_paths
    skipped = [
        graph.stations[e.target].bypasses_station_id
        for e in path
        if is_bypass_v(e.target)
    ]
    assert skipped == ["q1x2", "q1x3"]
    # The chain feeds the exit from Q1X1's row while Q1X3 sits a row lower, so
    # the exit keeps the label-clearance runway of a converging bundle.
    exit_x = graph.stations["z1__exit_right_1"].x
    assert exit_x - graph.stations["q1x3"].x == pytest.approx(86)


@pytest.mark.parametrize(
    "text",
    [
        CO_ROW_FEEDERS,
        (
            FIXTURES / "regressions" / "perp_entry_column_feeder_conflict.mmd"
        ).read_text(),
        (EXAMPLES / "guide" / "05_file_icons.mmd").read_text(),
    ],
    ids=["co_row_feeders", "feeder_conflict", "05_file_icons"],
)
def test_every_layout_pass_seats_the_same_request_helpers(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Helpers are derived per pass, so every pass derives the same ones."""
    import nf_metro.layout.phases.single_section as single_section

    resolve = single_section.resolve_section_bypass_requests
    seats: dict[str, list[dict[str, HelperSeat]]] = defaultdict(list)

    def recording(graph, section, *args):  # type: ignore[no-untyped-def]
        found = resolve(graph, section, *args)
        seats[section.id].append(dict(section_seats(graph, section.id)))
        return found

    monkeypatch.setattr(single_section, "resolve_section_bypass_requests", recording)
    compute_layout(parse_metro_mermaid(text))
    assert any(any(per_pass) for per_pass in seats.values())
    for per_pass in seats.values():
        assert all(found == per_pass[0] for found in per_pass)


@pytest.mark.parametrize(
    "name", ["variant_calling.mmd", "variant_calling_tuned.mmd"], ids=str
)
def test_a_loop_into_a_flow_exit_rejoins_on_its_stations_row(name: str) -> None:
    """The exit a loop and its station both feed sits on that station's row."""
    graph = _laid_out((EXAMPLES / name).read_text())
    checked = 0
    for helper_id in graph._bypass_request_state.helper_ids:
        section_id = graph.stations[helper_id].section_id
        assert section_id is not None
        lane_anchor = section_seats(graph, section_id)[helper_id].lane_anchor
        for edge in graph.edges_from(helper_id):
            if edge.target not in graph.ports or not any(
                e.source == lane_anchor for e in graph.edges_to(edge.target)
            ):
                continue
            checked += 1
            assert graph.stations[edge.target].y == pytest.approx(
                graph.stations[lane_anchor].y
            )
    assert checked
    assert BypassClause.MARKER_STRIKE not in _clauses(graph)


def test_overlapping_loops_of_one_line_take_opposite_sides() -> None:
    """Loops of one line round different stations never share a row.

    In Feeder L1 the entry's leg loops round FL1 and FL2 into FL3 while FL2's
    leg loops round FL3 to the exit: on one side the climb into FL3 would
    cross the dip out of FL2.
    """
    graph = parse_metro_mermaid(
        (FIXTURES / "target_entry_runway_bypass.mmd").read_text()
    )
    compute_layout(graph, validate=True)

    def side(station_id: str) -> set[int]:
        anchor = graph.stations[station_id].y
        return {
            1 if graph.stations[h].y > anchor else -1
            for h in _helpers_round(graph, station_id, "l1")
        }

    assert side("fl1") == side("fl2")
    assert len(side("fl2")) == len(side("fl3")) == 1
    assert side("fl2") != side("fl3")
    offsets = compute_station_offsets(graph)
    routes = route_edges_centred(graph, station_offsets=offsets)
    assert not [
        v
        for v in check_bypass_is_one_whole_lane_detour(graph, routes, offsets)
        if v.clause is BypassClause.MARKER_STRIKE
        and graph.stations[v.station_id].section_id == "feeder_l1"
    ]


@pytest.mark.parametrize(
    "path",
    [
        EXAMPLES / "topologies" / "bt_entry_same_line_bypass_on_chain.mmd",
        FIXTURES / "tb_exit_terminal_on_carrier.mmd",
    ],
    ids=lambda path: path.stem,
)
def test_a_vertical_request_loop_is_centred_on_the_stations_it_passes(
    path: Path,
) -> None:
    """Both legs of a loop keep one clearance from the stations it passes.

    In Work, DNA's leg from the bottom entry leaves its lane before Call and
    rejoins after Align: the port's runway is longer than Sort's straight, so
    a leg placed only by its own end's minimum leaves the flat off centre.
    """
    graph = _laid_out(path.read_text())
    assert graph._bypass_request_state.helper_ids
    assert BypassClause.LOOP_OFF_CENTRE not in _clauses(graph)


def test_a_chain_lane_between_the_rows_is_a_peer_of_every_column_it_crosses() -> None:
    """A helper between a section's rows fans with its column-mates.

    In P-site identification the entry's leg to Quantify ORF runs on the trunk
    row between riboWaltz and plastid P-site, then beside plastid wiggle: as
    wiggle's peer it sets wiggle's row level with Gene in-frame P-sites, so
    wiggle's two riboseq branches leave without crossing.
    """
    graph = _laid_out(
        (
            FIXTURES / "curve_invariant_repros" / "riboseq_inter_row_corridor.mmd"
        ).read_text()
    )
    offsets = compute_station_offsets(graph)
    routes = [
        route.points
        for route in route_edges_centred(graph, station_offsets=offsets)
        if route.edge.source == "plastid_wiggle"
    ]
    assert len(routes) == 2
    assert _routes_first_crossing(*routes) is None


def test_helper_seats_are_undecided_before_stage_1_1() -> None:
    graph = parse_metro_mermaid((EXAMPLES / "variant_calling.mmd").read_text())
    with pytest.raises(HelperSeatsUndecided):
        section_seats(graph, "alignment")


@pytest.mark.parametrize(
    "path",
    [
        EXAMPLES / "variant_calling.mmd",
        EXAMPLES / "genomic_pipeline.mmd",
        FIXTURES / "curve_invariant_repros" / "riboseq_inter_row_corridor.mmd",
        FIXTURES / "target_entry_runway_bypass.mmd",
        EXAMPLES / "topologies" / "bt_entry_same_line_bypass_on_chain.mmd",
    ],
    ids=lambda path: path.stem,
)
def test_a_margin_helper_is_no_station_until_its_seat_is_taken(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ROW helper is a station from Stage 1.1; a MARGIN one from Stage 6.18a.

    Until then a MARGIN helper is in no station list, section or edge, and
    it sits at its column anchor's flow coordinate and its lane anchor's
    cross coordinate plus its decided offset.
    """
    import nf_metro.layout.engine as engine

    seen: list[tuple[str, SeatKind, bool, bool]] = []
    snap = engine._snap

    def recording(graph: MetroGraph, phase_id: str) -> None:
        state = graph._bypass_request_state
        for record in state.seats.values():
            for helper_id, seat in record.seats.items():
                section = graph.sections[seat.section_id]
                placed = {
                    helper_id in graph.stations,
                    helper_id in section.station_ids,
                    any(helper_id in (e.source, e.target) for e in graph.edges),
                }
                assert len(placed) == 1, (phase_id, helper_id, placed)
                seen.append((phase_id, seat.kind, placed.pop(), state.margin_seated))
        snap(graph, phase_id)

    monkeypatch.setattr(engine, "_snap", recording)
    graph = _laid_out(path.read_text())
    assert seen
    for phase_id, kind, placed, seated in seen:
        assert placed == (kind is SeatKind.ROW or seated), (phase_id, kind)
        if phase_id == "6.18a":
            assert seated
    for record in graph._bypass_request_state.seats.values():
        for helper_id, seat in record.seats.items():
            if seat.kind is SeatKind.ROW:
                continue
            station = graph.stations[helper_id]
            assert (station.x, station.y) == pytest.approx(seat_position(graph, seat))
