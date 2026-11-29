"""One chained bypass path per skipping edge, shared round a column.

A line that skips stations on one edge is one planned route round them: one
helper per skipped column, chained, displaced a whole column slot, and shared
by every edge of that line that skips the same column.  Each reproduction below
is the minimal map of one way that fails.
"""

from __future__ import annotations

import pytest

from nf_metro.layout.engine import compute_layout
from nf_metro.layout.routing import compute_station_offsets, route_edges_centred
from nf_metro.layout.routing.invariants import (
    BypassClause,
    check_bypass_is_one_whole_lane_detour,
)
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import MetroGraph, is_bypass_v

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
    assert _clauses(graph) == set()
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


def test_2115_left_exit_upstream_of_the_section_gets_no_helper() -> None:
    graph = _laid_out(LEFT_EXIT_UPSTREAM)
    assert not any(is_bypass_v(sid) for sid in graph.stations)
    assert _clauses(graph) == set()


def test_2080_one_edge_skipping_two_columns_is_one_chain() -> None:
    graph = parse_metro_mermaid(CHAINED_SKIP)
    compute_layout(graph)
    clauses = _clauses(graph)
    assert BypassClause.DRAWN_TWICE not in clauses
    assert BypassClause.MARKER_STRIKE not in clauses
    (record,) = [
        r
        for r in graph.route_resolution.authored_edges
        if any(is_bypass_v(e.target) for path in r.edge_paths for e in path)
    ]
    (path,) = record.edge_paths
    skipped = [graph.stations[e.target].bypasses_station_id for e in path[:-1]]
    assert skipped == ["q1x2", "q1x3"]
