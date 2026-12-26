"""Routing invariants for the packed-cell handoff topology."""

from pathlib import Path

import pytest

from nf_metro.layout.constants import SECTION_HEADER_PROTRUSION
from nf_metro.layout.corridor_plan import corridor_path
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.pass_metrics import bypass_clearance
from nf_metro.layout.routing.common import apply_route_offsets, column_gap_edges
from nf_metro.layout.routing.core import route_edges
from nf_metro.layout.routing.invariants import check_packed_cell_same_line_handoff
from nf_metro.layout.routing.offsets import compute_station_offsets
from nf_metro.parser.mermaid import parse_metro_mermaid

TOPOLOGY = (
    Path(__file__).parents[1]
    / "examples"
    / "topologies"
    / "packed_cell_right_exit_left_entry_wrap.mmd"
)


# Three sections packed in one cell.  ``input`` sends ``ref`` into the first
# and the third; the second takes ``ref`` in from ``prep``.
THREE_PACKED = """\
%%metro line: ref | refs
%%metro grid: input | 0,0
%%metro grid: prep | 1,0
%%metro grid: first,second,third | 2,0

graph LR
    subgraph input [Inputs]
        genome [Genome]
    end
    subgraph prep [Prepare]
        index [Index]
    end
    subgraph first [First]
        check [Check]
    end
    subgraph second [Second]
        align [Align]
    end
    subgraph third [Third]
        annotate [Annotate]
    end

    genome --> |ref| index
    genome --> |ref| check
    genome --> |ref| annotate
    index --> |ref| align
"""


def _routed(text: str | None = None):
    graph = parse_metro_mermaid(TOPOLOGY.read_text() if text is None else text)
    compute_layout(graph, validate=True)
    offsets = compute_station_offsets(graph)
    routed_paths = route_edges(graph, station_offsets=offsets)
    routes = {
        (route.edge.source, route.edge.target, route.line_id): apply_route_offsets(
            route, offsets
        )
        for route in routed_paths
    }
    return graph, routes, routed_paths, offsets


def test_adjacent_continuation_stays_level_while_branch_peels_below() -> None:
    _graph, routes, _routed_paths, _offsets = _routed()
    ont = routes[("__junction_prep__exit_right", "assemble__entry_left", "ont")]
    hifi = routes[("__junction_prep__exit_right", "assemble__entry_left", "hifi")]
    short = routes[("__junction_prep__exit_right", "qc__entry_left", "short")]

    assert ont[0][1] == pytest.approx(ont[-1][1])
    assert hifi[0][1] == pytest.approx(hifi[-1][1])
    assert hifi[0][1] - ont[0][1] == pytest.approx(5.0)
    assert short[0][1] > hifi[0][1]
    assert short[1][1] == pytest.approx(short[0][1])
    assert short[2][1] > short[1][1]


def test_far_packed_cell_branch_reuses_near_sibling_corridor() -> None:
    graph, routes, _routed_paths, _offsets = _routed()
    qc = routes[("__junction_input__exit_right", "qc__entry_left", "reference")]
    annotation = routes[
        ("__junction_input__exit_right", "annot__entry_left", "reference")
    ]
    qc_section = graph.sections["qc"]

    assert [c for p in annotation[:3] for c in p] == pytest.approx(
        [c for p in qc[:3] for c in p]
    )
    assert annotation[3][1] == pytest.approx(qc[3][1])
    gap_left, gap_right = column_gap_edges(graph, 1, 2, row=0)
    assert gap_left <= min(qc[3][0], annotation[3][0])
    assert max(qc[3][0], annotation[3][0]) <= gap_right
    assert annotation[4][1] > annotation[3][1]
    assert min(y for _x, y in annotation) >= (
        graph.stations["annot__entry_left"].y - 0.1
    )

    qc_bottom = qc_section.bbox_y + qc_section.bbox_h
    under_qc = [
        (a, b)
        for a, b in zip(annotation, annotation[1:])
        if a[1] == pytest.approx(b[1])
        and a[1] > qc_bottom
        and min(a[0], b[0]) < qc_section.bbox_x
        and max(a[0], b[0]) > qc_section.bbox_x + qc_section.bbox_w
    ]
    assert under_qc


def test_packed_cell_handoff_guard_rejects_opposite_opening_directions() -> None:
    graph, _routes, routed_paths, offsets = _routed()

    assert check_packed_cell_same_line_handoff(graph, routed_paths, offsets) == []

    annotation = next(
        route
        for route in routed_paths
        if (
            route.edge.source,
            route.edge.target,
            route.line_id,
        )
        == ("__junction_input__exit_right", "annot__entry_left", "reference")
    )
    turn_x, turn_y = annotation.points[1]
    annotation.points[2] = (turn_x, turn_y - 40.0)

    violations = check_packed_cell_same_line_handoff(graph, routed_paths, offsets)
    assert len(violations) == 1
    assert violations[0].near_target == "qc__entry_left"
    assert violations[0].far_target == "annot__entry_left"


def test_straight_polish_diamond_uses_a_branch_as_its_trunk() -> None:
    graph, _routes, _routed_paths, _offsets = _routed()

    source_y = graph.stations["assembly_file_in"].y
    join_y = graph.stations["polished_file"].y
    upper_branch_y = graph.stations["polish_short"].y
    trunk_branch_y = graph.stations["polish_ont"].y

    assert source_y == pytest.approx(trunk_branch_y)
    assert join_y == pytest.approx(trunk_branch_y)
    assert upper_branch_y < trunk_branch_y


def test_top_row_boxes_share_one_header_line() -> None:
    graph, _routes, _routed_paths, _offsets = _routed()

    top_row = [
        section
        for section in graph.sections.values()
        if section.grid_row == 0 and section.bbox_h > 0
    ]

    assert len({round(section.bbox_y, 6) for section in top_row}) == 1


def test_lower_row_closes_only_to_its_overlapping_upper_sections() -> None:
    """The gap under Input QC holds the runs passing through it and no more:
    the first a clearance below the box, the last a header and a clearance
    above the next row's."""
    graph, routes, _routed_paths, _offsets = _routed()
    qc = graph.sections["qc"]
    scaffold = graph.sections["scaffold"]
    bottom, top = qc.bbox_y + qc.bbox_h, scaffold.bbox_y

    levels = [
        a[1]
        for (_source, target, _line), points in routes.items()
        if target in graph.ports
        for a, b in zip(points, points[1:])
        if a[1] == pytest.approx(b[1])
        and bottom < a[1] < top
        and min(a[0], b[0]) < qc.bbox_x + qc.bbox_w
        and max(a[0], b[0]) > qc.bbox_x
    ]

    assert min(levels) - bottom == pytest.approx(bypass_clearance())
    assert top - max(levels) == pytest.approx(
        SECTION_HEADER_PROTRUSION + bypass_clearance()
    )


def test_hand_over_leaves_its_line_beside_the_mate_its_own_source_feeds() -> None:
    """The hand-over into the third of three packed sections rides the branch
    its own source sends into the first.  The second takes the same line in
    from another section and carries nothing of it: the route steps down in
    the gap before the first and passes under both."""
    graph, routes, routed_paths, _offsets = _routed(THREE_PACKED)
    key = ("__junction_input__exit_right", "third__entry_left", "ref")
    (edge,) = (
        route.edge
        for route in routed_paths
        if (route.edge.source, route.edge.target, route.line_id) == key
    )
    assert corridor_path(graph, edge).carrier == "first"

    third = routes[key]
    branch = routes[("__junction_input__exit_right", "first__entry_left", "ref")]
    assert [c for p in third[:3] for c in p] == pytest.approx(
        [c for p in branch[:3] for c in p]
    )
    step_top, step_bottom = third[3], third[4]
    assert step_top[0] == pytest.approx(step_bottom[0])
    assert step_bottom[1] > step_top[1]
    assert step_top[0] < graph.sections["first"].bbox_x
