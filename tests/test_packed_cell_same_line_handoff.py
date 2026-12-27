"""Routing invariants for the packed-cell handoff topology."""

import copy
from pathlib import Path
from typing import Any

import pytest
from test_drawn_crossings import drawn_crossings

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout import corridor_membership
from nf_metro.layout.constants import SECTION_HEADER_PROTRUSION
from nf_metro.layout.corridor_plan import CorridorLevel, CorridorShape, corridor_path
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.pass_metrics import bypass_clearance
from nf_metro.layout.routing import inter_section_handlers, invariants
from nf_metro.layout.routing.common import apply_route_offsets, column_gap_edges
from nf_metro.layout.routing.core import route_edges
from nf_metro.layout.routing.families import RouteFamilyId
from nf_metro.layout.routing.invariants import (
    PackedCellHandoffDivergence,
    check_packed_cell_same_line_handoff,
)
from nf_metro.layout.routing.offsets import compute_station_offsets
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import MetroGraph
from nf_metro.render.svg import build_render_plan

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


JUNCTION = "__junction_input__exit_right"
CARRIER = (JUNCTION, "qc__entry_left", "reference")
HAND_OVER = (JUNCTION, "annot__entry_left", "reference")
ASSEMBLED = ("assemble__exit_right", "polish__entry_left", "assembled")
SETTINGS = [
    pytest.param({}, 11, id="default"),
    pytest.param({"y_spacing": 90.0}, 11, id="y_spacing-90"),
    pytest.param({"label_angle": -45.0}, 10, id="label_angle--45"),
    pytest.param({"label_angle": 30.0}, 10, id="label_angle-30"),
    pytest.param({"label_angle": 45.0}, 10, id="label_angle-45"),
]
_Points = list[tuple[float, float]]


def _prepared(options: dict[str, Any]) -> MetroGraph:
    return prepare_graph(
        TOPOLOGY.read_text(),
        source_dir=str(TOPOLOGY.parent),
        layout_options=options or None,
    )


def _drawn(options: dict[str, Any]) -> tuple[Any, dict[tuple[str, str, str], _Points]]:
    graph = _prepared(options)
    plan = build_render_plan(graph, resolve_theme(graph))
    return plan, {
        (r.edge.source, r.edge.target, r.line_id): [(x, y) for x, y in points]
        for r, points in zip(plan.routes, plan.route_polylines, strict=True)
    }


def _parting_index(a: _Points, b: _Points) -> int:
    k = 0
    while k < min(len(a), len(b)) and a[k] == pytest.approx(b[k]):
        k += 1
    return k


@pytest.mark.parametrize(("options", "_ceiling"), SETTINGS)
def test_a_hand_over_leaves_its_source_on_its_carriers_level(
    options: dict[str, Any], _ceiling: int
) -> None:
    paths = _prepared(options)._corridor_plan.paths
    assert paths[HAND_OVER].shape is CorridorShape.HANDOFF
    assert paths[HAND_OVER].level is paths[CARRIER].level


@pytest.mark.parametrize(("options", "_ceiling"), SETTINGS)
def test_one_line_into_two_packed_sections_parts_in_the_gap_beside_the_nearer(
    options: dict[str, Any], _ceiling: int
) -> None:
    """The two branches of refs run on one stroke from the junction and part
    in the gap between Assemble and QC, one up into QC and one down under
    it."""
    plan, lines = _drawn(options)
    qc, annot = lines[CARRIER], lines[HAND_OVER]
    k = _parting_index(qc, annot)
    assert k >= 1
    assert qc[k][1] == pytest.approx(qc[k - 1][1])
    assert annot[k][1] == pytest.approx(annot[k - 1][1])
    part_x = min(qc[k][0], annot[k][0])
    sections = plan.graph.sections
    assemble_right = sections["assemble"].bbox_x + sections["assemble"].bbox_w
    assert assemble_right < part_x < sections["qc"].bbox_x
    assert qc[k + 1][1] < qc[k][1]
    assert annot[k + 1][1] > annot[k][1]


@pytest.mark.parametrize(("options", "ceiling"), SETTINGS)
def test_a_line_parting_beside_the_nearer_section_crosses_nothing_twice(
    options: dict[str, Any], ceiling: int
) -> None:
    """The shared stroke crosses each line it passes once; the map draws no
    more crossings than that."""
    plan, _lines = _drawn(options)
    assert drawn_crossings(plan) <= ceiling


@pytest.mark.parametrize(("options", "_ceiling"), SETTINGS)
def test_a_hand_over_turns_off_past_the_descent_its_carrier_crosses(
    options: dict[str, Any], _ceiling: int
) -> None:
    """Purple's shared stroke crosses the assembly line's descent on its way
    to QC whichever side the hand-over leaves it on; leaving it before that
    descent would cross the assembly line a second time.  The hand-over
    leaves before its carrier turns up."""
    _plan, lines = _drawn(options)
    descent_x = lines[ASSEMBLED][1][0]
    qc, annot = lines[CARRIER], lines[HAND_OVER]
    k = _parting_index(qc, annot)
    assert descent_x < annot[k][0] < qc[k][0]


def _checked(options: dict[str, Any]) -> tuple[MetroGraph, list[Any], Any]:
    graph = _prepared(options)
    offsets = compute_station_offsets(graph)
    return graph, route_edges(graph, station_offsets=offsets), offsets


def _route_of(routed: list[Any], key: tuple[str, str, str]) -> Any:
    return next(r for r in routed if (r.edge.source, r.edge.target, r.line_id) == key)


def _drop_beside_the_junction(routed: list[Any], start_dy: float = 0.0) -> None:
    """Edit the hand-over to leave the shared stroke 30px past the junction
    and drop under the row there, its start *start_dy* off the junction."""
    annot = _route_of(routed, HAND_OVER)
    (x0, y0), (_x1, y1), (_x2, y2) = annot.points[:3]
    annot.points[0] = (x0, y0 + start_dy)
    annot.points[1] = (x0 + 30.0, y1 + start_dy)
    annot.points[2] = (x0 + 30.0, max(y2, y1 + 200.0))


def test_branches_parting_in_the_gap_beside_the_nearer_section_pass() -> None:
    graph, routed, offsets = _checked({"y_spacing": 90.0})
    assert check_packed_cell_same_line_handoff(graph, routed, offsets) == []


@pytest.mark.parametrize("start_dy", [0.0, 1.5, 3.0])
def test_branches_parting_short_of_that_gap_are_refused(start_dy: float) -> None:
    """The hand-over drops beside the junction, so it opens down under the
    whole row while QC's branch rises: a whole-row wrap, whether or not the
    two start at one point."""
    graph, routed, offsets = _checked({"y_spacing": 90.0})
    _drop_beside_the_junction(routed, start_dy)
    violations = check_packed_cell_same_line_handoff(graph, routed, offsets)
    assert len(violations) == 1
    assert isinstance(violations[0], PackedCellHandoffDivergence)
    assert (violations[0].near_target, violations[0].far_target) == (
        "qc__entry_left",
        "annot__entry_left",
    )


def test_a_box_of_the_nearer_sections_row_stands_between_whatever_its_height() -> None:
    """Prepare and Assemble stand in QC's grid row between the junction and
    QC.  Placed clear of QC's own height, they still stand between the
    branches' parting and the gap beside QC."""
    graph, routed, offsets = _checked({"y_spacing": 90.0})
    graph = copy.deepcopy(graph)
    qc = graph.sections["qc"]
    for sid in ("prep", "assemble"):
        graph.sections[sid].bbox_y = qc.bbox_y + qc.bbox_h + 5.0
    _drop_beside_the_junction(routed)
    assert len(check_packed_cell_same_line_handoff(graph, routed, offsets)) == 1


def test_a_shared_jog_that_parts_short_of_the_gap_is_refused() -> None:
    """Both branches first step down beside the junction, and QC's then
    rises over the row while the hand-over carries on below it."""
    graph, routed, offsets = _checked({})
    qc = _route_of(routed, CARRIER)
    yb = qc.points[-2][1]
    jog_x = qc.points[1][0]
    qc.points[3:-2] = [(jog_x + 60.0, qc.points[2][1]), (jog_x + 60.0, yb)]
    assert len(check_packed_cell_same_line_handoff(graph, routed, offsets)) == 1


def _carrier_turning_at(routed: list[Any], x: float) -> None:
    carrier = _route_of(routed, CARRIER)
    carrier.points[1] = (x, carrier.points[1][1])
    carrier.points[2] = (x, carrier.points[2][1])


def test_a_hand_over_running_on_across_a_line_past_its_carriers_turn_is_refused() -> (
    None
):
    """QC's branch turns up off the shared stroke short of the assembly
    line's descent, and the hand-over runs on across it alone: a crossing
    the corridor order booked against the carrier's lane does not see."""
    graph, routed, offsets = _checked({"y_spacing": 90.0})
    descent_x = _route_of(routed, ASSEMBLED).points[1][0]
    _carrier_turning_at(routed, descent_x - 10.0)
    violations = check_packed_cell_same_line_handoff(graph, routed, offsets)
    assert [type(v) for v in violations] == [invariants.PackedCellHandoffLeavesLate]


def test_a_hand_over_running_on_past_its_carriers_turn_across_nothing_passes() -> None:
    graph, routed, offsets = _checked({"y_spacing": 90.0})
    descent_x = _route_of(routed, ASSEMBLED).points[1][0]
    hand_over_x = _route_of(routed, HAND_OVER).points[1][0]
    _carrier_turning_at(routed, (descent_x + hand_over_x) / 2)
    assert check_packed_cell_same_line_handoff(graph, routed, offsets) == []


def test_a_carrier_climbing_from_its_source_offers_no_hand_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hand-over runs level with its carrier to the gap where they part;
    a carrier that climbs from the source runs level with nothing."""
    handoff_level = inter_section_handlers._handoff_level

    def climbing(carrier: Any) -> CorridorLevel | None:
        f = carrier[0]
        if (f.edge.source, f.edge.target, f.edge.line_id) == CARRIER:
            return CorridorLevel.RISE
        return handoff_level(carrier)

    monkeypatch.setattr(inter_section_handlers, "_handoff_level", climbing)
    paths = _prepared({})._corridor_plan.paths
    assert paths[HAND_OVER].shape is not CorridorShape.HANDOFF


def test_no_hand_over_template_climbs_from_its_source() -> None:
    assert not [
        key
        for key in corridor_membership._TEMPLATES
        if key[:3]
        == (
            RouteFamilyId.BYPASS_PACKED_CELL_SAME_ROW,
            CorridorShape.HANDOFF,
            CorridorLevel.RISE,
        )
    ]


# ``genome``, alone in Inputs, sends ``ref`` into QC and Annotation, packed in
# one cell; the assembly line descends from Assemble through the gap before
# QC, and the reads line rises from Prepare through it into QC.
TURNS_BEFORE_CARRIER = """\
%%metro line: ref | refs | #984ea3
%%metro line: asm | assembly | #00bcd4
%%metro line: rd | reads | #e41a1c
%%metro grid: input | 0,0
%%metro grid: prep,assemble | 1,0
%%metro grid: qc,annot | 2,0
%%metro grid: polish | 1,1

graph LR
    subgraph input [Inputs]
        genome [Genome]
    end
    subgraph prep [Prepare]
        reads [Reads]
        trim [Trim]
    end
    subgraph assemble [Assemble]
        asmb [Assemble]
    end
    subgraph polish [Polish]
        pol [Polish]
    end
    subgraph qc [QC]
        quast [QUAST]
    end
    subgraph annot [Annotation]
        lift [Liftoff]
    end
    reads --> |rd| trim
    trim --> |rd| asmb
    asmb --> |asm| pol
    trim --> |rd| quast
    genome --> |ref| quast
    genome --> |ref| lift
"""


def test_a_hand_over_turns_off_the_shared_stroke_before_its_carrier() -> None:
    """The shared stroke runs on to QC's branch: the hand-over turns down
    off it first, so the assembly line's descent stands short of both turns
    and the stroke crosses it once."""
    graph = parse_metro_mermaid(TURNS_BEFORE_CARRIER)
    compute_layout(graph, validate=True)
    offsets = compute_station_offsets(graph)
    routes = {
        (r.edge.source, r.edge.target, r.line_id): apply_route_offsets(r, offsets)
        for r in route_edges(graph, station_offsets=offsets)
    }
    junction = "__junction_input__exit_right"
    carrier = routes[(junction, "qc__entry_left", "ref")]
    hand_over = routes[(junction, "annot__entry_left", "ref")]
    descent_x = routes[("assemble__exit_right", "polish__entry_left", "asm")][1][0]
    k = _parting_index(carrier, hand_over)
    assert descent_x < hand_over[k][0] < carrier[k][0]
