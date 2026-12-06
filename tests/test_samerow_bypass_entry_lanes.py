"""A same-row bypass joining a flat bundle takes a lane beside it, not inside it.

At a shared LR/RL entry port, a line from a section on the port's own row can
arrive perpendicular: intervening sections force it round below them, so it
runs back up into the port on a riser.  Its feeder shares the port's row, yet
it is not a flat co-traveller.  Slotted among the lines that do run straight in,
it takes a lane one of them holds upstream; that line has to step aside just
outside the port, and the riser crosses it on the way up.

A packed cell can instead send the bypass over the row top, so it comes down
into the port from above; it then belongs above the flat lines, not below.

Each case names a port where a same-row bypass meets at least one flat feeder,
in LR and RL, with one and with several flat lines, arriving from below and
from above, and with the flat lines' upstream section sharing its bundle with
the port's section.
"""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest

import nf_metro.layout.routing.inter_section_handlers as inter_handlers
from nf_metro.api import prepare_graph
from nf_metro.layout.constants import CURVE_RADIUS, DIAGONAL_RUN, SAME_Y_TOLERANCE
from nf_metro.layout.geometry import segment_intersects_bbox
from nf_metro.layout.phases._common import (
    iter_corridor_fed_solo_entries,
    iter_flat_seam_solo_entries,
)
from nf_metro.layout.route_plan import ExitTurnDisposition, RouteFamilyId
from nf_metro.layout.routing import compute_station_offsets
from nf_metro.layout.routing.context import _build_routing_context
from nf_metro.layout.routing.invariants import (
    check_convergence_shallow_feeder_concentric,
)
from nf_metro.layout.routing.offsets import same_row_bypass_entry
from nf_metro.parser.model import MetroGraph
from nf_metro.render.svg import build_render_plan
from nf_metro.themes import resolve_theme

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"
TOPOLOGIES = EXAMPLES / "topologies"

CASES = [
    ("samerow_bypass_joins_flat_bundle", "report__entry_left"),
    ("samerow_bypass_joins_flat_bundle_rl", "report__entry_right"),
    ("samerow_bypass_over_top_flat_bundle", "report__entry_left"),
    ("junction_entry_lane_step", "orf_calling__entry_left"),
    ("disjoint_sameline_trunks", "secC__entry_left"),
    ("disjoint_sameline_trunks", "secE__entry_left"),
    ("folded_corridor_distinct_lanes", "realignment__entry_right"),
]
CASE_IDS = [f"{fixture}:{port}" for fixture, port in CASES]

_TOL = 0.5
Point = tuple[float, float]


def _drawn_routes(fixture: str):  # noqa: ANN202
    path = TOPOLOGIES / f"{fixture}.mmd"
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    plan = build_render_plan(graph, resolve_theme(graph, "light"))
    return graph, list(zip(plan.routes, plan.route_polylines))


def _proper_crossing(a: tuple[Point, Point], b: tuple[Point, Point]) -> Point | None:
    (x1, y1), (x2, y2) = a
    (x3, y3), (x4, y4) = b
    denom = (x2 - x1) * (y4 - y3) - (y2 - y1) * (x4 - x3)
    if abs(denom) < 1e-9:
        return None
    t = ((x3 - x1) * (y4 - y3) - (y3 - y1) * (x4 - x3)) / denom
    u = ((x3 - x1) * (y2 - y1) - (y3 - y1) * (x2 - x1)) / denom
    eps = 1e-6
    if eps < t < 1 - eps and eps < u < 1 - eps:
        return (round(x1 + t * (x2 - x1), 1), round(y1 + t * (y2 - y1), 1))
    return None


def _segments(points: list[Point]) -> list[tuple[Point, Point]]:
    return list(zip(points, points[1:]))


def _lane_steps(points: list[Point]) -> list[tuple[Point, Point]]:
    """Segments that shift sideways by less than a turn: a lane step, not a riser."""
    return [
        (a, b)
        for a, b in _segments(points)
        if abs(b[0] - a[0]) > _TOL and _TOL < abs(b[1] - a[1]) < 10.0
    ]


@pytest.mark.parametrize(("fixture", "port_id"), CASES, ids=CASE_IDS)
def test_routes_into_the_port_do_not_cross(fixture: str, port_id: str) -> None:
    _graph, routes = _drawn_routes(fixture)
    arriving = [
        (route.line_id, points)
        for route, points in routes
        if route.edge.target == port_id
    ]
    crossings = [
        (la, lb, hit)
        for (la, pa), (lb, pb) in itertools.combinations(arriving, 2)
        if la != lb
        for sa in _segments(pa)
        for sb in _segments(pb)
        if (hit := _proper_crossing(sa, sb)) is not None
    ]
    assert not crossings, crossings


@pytest.mark.parametrize(("fixture", "port_id"), CASES, ids=CASE_IDS)
def test_flat_feeders_run_level_into_the_port(fixture: str, port_id: str) -> None:
    """Every row-level connector a flat feeder rides up to the port stays level.

    Covers the whole flat approach back along the row, so a lane step cannot
    simply move to a boundary further upstream.
    """
    graph, routes = _drawn_routes(fixture)
    row_y = graph.stations[port_id].y
    by_target: dict[str, list] = {}
    for route, points in routes:
        by_target.setdefault(route.edge.target, []).append((route, points))

    def on_row(station_id: str) -> bool:
        return abs(graph.stations[station_id].y - row_y) <= _TOL

    def level(points: list[Point]) -> bool:
        return not any(
            abs(b[0] - a[0]) <= _TOL and abs(b[1] - a[1]) > _TOL
            for a, b in _segments(points)
        )

    flat_lines = {
        route.line_id
        for route, points in by_target.get(port_id, [])
        if on_row(route.edge.source) and level(points)
    }
    assert flat_lines, f"{port_id} has no flat feeder"

    steps = []
    for line_id in sorted(flat_lines):
        frontier, seen = [port_id], {port_id}
        while frontier:
            target = frontier.pop()
            for route, points in by_target.get(target, []):
                if route.line_id != line_id or not on_row(route.edge.source):
                    continue
                if not level(points):
                    continue
                steps.extend(
                    (line_id, route.edge.source, route.edge.target, seg)
                    for seg in _lane_steps(points)
                )
                if route.edge.source not in seen:
                    seen.add(route.edge.source)
                    frontier.append(route.edge.source)
    assert not steps, steps


SOLO_RISER_ENTRIES = [
    ("topologies/disjoint_sameline_trunks", "secD", "secD__entry_left"),
    ("topologies/junction_entry_align", "dst_b", "dst_b__entry_left"),
    ("topologies/junction_entry_reversed_fold", "dst_b", "dst_b__entry_left"),
    (
        "topologies/seed72_cross_family_fan",
        "normal_target",
        "normal_target__entry_left",
    ),
]


def _laid_out(fixture: str) -> MetroGraph:
    path = EXAMPLES / f"{fixture}.mmd"
    return prepare_graph(path.read_text(), source_dir=str(path.parent))


def _solo_scopes(
    graph: MetroGraph,
) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    corridor = {
        (sec, port)
        for sec, port, _ in iter_corridor_fed_solo_entries(graph, SAME_Y_TOLERANCE)
    }
    flat = {
        (sec, port)
        for sec, port, _ in iter_flat_seam_solo_entries(graph, SAME_Y_TOLERANCE)
    }
    return corridor, flat


@pytest.mark.parametrize(
    ("fixture", "section", "port_id"),
    SOLO_RISER_ENTRIES,
    ids=[f"{fixture}:{port}" for fixture, _, port in SOLO_RISER_ENTRIES],
)
def test_solo_entry_fed_by_a_same_row_bypass_rides_the_trunk(
    fixture: str, section: str, port_id: str
) -> None:
    """A single-line section reached only on a same-row bypass riser is corridor-fed.

    The riser absorbs the lane step in its climb, so the entry and its lone
    consumers anchor on the trunk exactly as for an off-row corridor.
    """
    graph = _laid_out(fixture)
    corridor, flat = _solo_scopes(graph)
    assert (section, port_id) in corridor
    assert (section, port_id) not in flat

    offsets = compute_station_offsets(graph)
    (line_id,) = graph.station_lines(port_id)
    carriers = [
        sid
        for sid in graph.sections[section].station_ids
        if line_id in graph.station_lines(sid)
    ]
    assert {sid: offsets.get((sid, line_id), 0.0) for sid in carriers} == dict.fromkeys(
        carriers, 0.0
    )


def test_solo_entry_with_a_flat_and_a_riser_feeder_is_neither_scope() -> None:
    """A solo entry fed both level and on a same-row bypass riser has no single seam.

    ``reporting`` takes ``qc`` level from ``variant_calling`` beside it and on a
    riser from ``preprocess`` three columns back.  It is not a corridor: the
    level feeder would slope into a trunk-anchored port.  Nor is it a flat seam
    to re-base, since one feeder climbs in.
    """
    corridor, flat = _solo_scopes(_laid_out("variant_calling_tuned"))
    entry = ("reporting", "reporting__entry_left")
    assert entry not in corridor
    assert entry not in flat


OVER_TOP_FIXTURE = "samerow_bypass_over_top_flat_bundle"
OVER_TOP_PORT = "report__entry_left"


@pytest.mark.parametrize(("fixture", "port_id"), CASES, ids=CASE_IDS)
def test_bypass_approach_side_matches_the_drawn_route(
    fixture: str, port_id: str
) -> None:
    """A bypass line counts as coming down exactly when its route descends in."""
    graph, routes = _drawn_routes(fixture)
    entry = same_row_bypass_entry(graph, port_id)
    assert entry is not None
    port_y = graph.stations[port_id].y
    drawn_from_above = {
        route.line_id
        for route, points in routes
        if route.edge.target == port_id
        and route.line_id in entry.bypass_depth
        and min(y for _x, y in points) < port_y - _TOL
    }
    assert entry.descending == drawn_from_above


def test_over_top_bypass_takes_the_lane_above_the_flat_lines() -> None:
    graph, _routes = _drawn_routes(OVER_TOP_FIXTURE)
    offsets = compute_station_offsets(graph)
    lanes = {lid: offsets[(OVER_TOP_PORT, lid)] for lid in ("skip", "main", "qc")}
    assert lanes["skip"] < lanes["main"] < lanes["qc"], lanes


def test_concentric_guard_reads_the_side_a_bypass_arrives_from() -> None:
    """The guard accepts the over-top line above the flat band and rejects it below."""
    graph, _routes = _drawn_routes(OVER_TOP_FIXTURE)
    offsets = compute_station_offsets(graph)
    assert check_convergence_shallow_feeder_concentric(graph, offsets) == []

    main, qc = offsets[(OVER_TOP_PORT, "main")], offsets[(OVER_TOP_PORT, "qc")]
    step = qc - main
    above = {**offsets, (OVER_TOP_PORT, "skip"): main - step}
    below = {**offsets, (OVER_TOP_PORT, "skip"): qc + step}
    assert check_convergence_shallow_feeder_concentric(graph, above) == []
    (message,) = check_convergence_shallow_feeder_concentric(graph, below)
    assert OVER_TOP_PORT in message


LEVEL_RETURN_MMD = """\
%%metro line: l0 | Summarise | #e6194b
%%metro line: l1 | Sort | #3cb44b
%%metro grid: sec0 | 2,0
%%metro grid: sec1 | 0,1

graph LR
    subgraph sec0 [Report 0]
        %%metro direction: RL
        s0n0 -->|l0,l1| s0n1
        s0n1 -->|l0| s0n3
        s0n0 -->|l0| s0n2
    end
    subgraph sec1 [Qc_Annotate_Classify 1]
        s1n2 -->|l1| s1n3
    end
    subgraph sec2 [Count 2]
        s2n0[fastqc]
    end
    s0n3 -->|l0| s2n0
    s0n2 -->|l1| s1n2
    s1n4 -->|l1| s2n0
"""

PARTIAL_UTURN_MMD = """\
%%metro line: l0 | Count_Pca | #e6194b
%%metro line: l1 | Call_Normalize | #3cb44b
%%metro grid: sec0 | 2,0
%%metro grid: sec1 | 1,0

graph LR
    subgraph sec0 [Export_Bam 0]
        %%metro direction: RL
        s0n1 -->|l0| s0n2
        s0n2 -->|l0| s0n3
        s0n1 -->|l1| s0n3
    end
    subgraph sec1 [Bam 1]
        %%metro direction: RL
        s1n1 -->|l0| s1n2
        s1n2 -->|l0| s1n4
    end
    subgraph sec2 [Summarise 2]
        s2n0[gather_pca]
        s2n2[normalize]
    end
    s0n3 -->|l0| s1n1
    s1n4 -->|l0| s2n2
    s0n3 -->|l1| s2n0
"""


def _inline_routes(text: str):  # noqa: ANN202
    graph = prepare_graph(text)
    plan = build_render_plan(graph, resolve_theme(graph, "light"))
    return graph, {
        (route.edge.source, route.edge.target, route.line_id): list(points)
        for route, points in zip(plan.routes, plan.route_polylines)
    }


LEVEL_RETURN_HOP_MMD = LEVEL_RETURN_MMD.replace(
    "%%metro grid: sec0 | 2,0", "%%metro grid: sec0 | 3,0\n%%metro grid: sec3 | 2,0"
).replace(
    "    subgraph sec2",
    "    subgraph sec3 [Mid 3]\n        s3n0[mid]\n    end\n    subgraph sec2",
)


LEVEL_RETURN_BELOW_MMD = LEVEL_RETURN_MMD.replace(
    "%%metro grid: sec1 | 0,1", "%%metro grid: sec1 | 1,1"
)


@pytest.mark.parametrize(
    "text",
    (LEVEL_RETURN_MMD, LEVEL_RETURN_HOP_MMD, LEVEL_RETURN_BELOW_MMD),
    ids=("adjacent", "hop", "below"),
)
def test_a_feeder_past_the_far_side_port_loops_round_its_section(text: str) -> None:
    """A junction east of ``sec2``, fed by ``sec0``'s LEFT exit, feeds
    ``sec2``'s far-side LEFT entry, with or without a section between them,
    and ``sec1``'s LEFT entry a row down, west of ``sec2`` or under it.

    The junction's branches leave westward like the exit feeding them, so
    ``l0`` loops round below ``sec2``, rises outside its left edge and turns
    east into the port, and the lane plan records it as a loop.  No branch out
    of the junction crosses any section.
    """
    graph = prepare_graph(text)
    plan = build_render_plan(graph, resolve_theme(graph, "light"))
    (port_id,) = graph.sections["sec2"].entry_ports
    entry = same_row_bypass_entry(graph, port_id)
    assert entry is not None and entry.u_turn == {"l0"}
    branches = {
        (route.edge.target, route.line_id): points
        for route, points in zip(plan.routes, plan.route_polylines)
        if route.edge.source.startswith("__junction")
    }
    interiors = [
        (
            box.bbox_x + _TOL,
            box.bbox_y + _TOL,
            box.bbox_x + box.bbox_w - _TOL,
            box.bbox_y + box.bbox_h - _TOL,
        )
        for box in plan.graph.sections.values()
    ]
    crossing = [
        key
        for key, points in branches.items()
        for a, b in _segments(points)
        for interior in interiors
        if segment_intersects_bbox(*a, *b, interior)
    ]
    assert not crossing, crossing
    (*_, (rise_x, _rise_y), (port_x, _port_y)) = branches[(port_id, "l0")]
    assert rise_x < port_x - _TOL


SINK_BELOW_MMD = (TOPOLOGIES / "left_exit_sink_below.mmd").read_text()
SINK_BELOW_HOP_MMD = SINK_BELOW_MMD.replace(
    "%%metro grid: sink | 1,1", "%%metro grid: sink | 0,1"
)


@pytest.mark.parametrize(
    ("text", "target", "family"),
    (
        (
            LEVEL_RETURN_MMD,
            "sec1__entry_left",
            RouteFamilyId.BYPASS_LEFT_EXIT_AROUND_BELOW,
        ),
        (
            LEVEL_RETURN_HOP_MMD,
            "sec1__entry_left",
            RouteFamilyId.BYPASS_LEFT_EXIT_AROUND_BELOW,
        ),
        (
            LEVEL_RETURN_BELOW_MMD,
            "sec1__entry_left",
            RouteFamilyId.LEFT_EXIT_FAR_SIDE_WRAP,
        ),
        (SINK_BELOW_MMD, "sink__entry_left", RouteFamilyId.LEFT_ENTRY_WRAP),
        (SINK_BELOW_HOP_MMD, "sink__entry_left", RouteFamilyId.BYPASS_LEFT_ENTRY),
    ),
    ids=("junction", "junction-hop", "junction-below", "exit", "exit-hop"),
)
def test_a_left_fed_feed_to_a_lower_left_entry_leads_out_westward(
    text: str, target: str, family: RouteFamilyId
) -> None:
    """A feed leaving westward into a LEFT entry a row down and to the west
    opens westward.

    A fan-out junction's branch leaves on the side of the LEFT exit feeding it,
    so it takes the loop round below the target: the LEFT-entry family's other
    leaves lead out eastward, back through the section that exit leaves.  A
    LEFT exit keeps the family, whose drop leads out westward.
    """
    graph = prepare_graph(text)
    ctx = _build_routing_context(
        graph, DIAGONAL_RUN, CURVE_RADIUS, compute_station_offsets(graph)
    )
    (edge,) = [edge for edge in graph.edges if edge.target == target]
    assert (
        inter_handlers.classify_inter_section_family(
            edge, *graph.edge_endpoints(edge), ctx
        )
        is family
    )


@pytest.mark.parametrize(
    "text",
    (
        LEVEL_RETURN_MMD,
        LEVEL_RETURN_HOP_MMD,
        LEVEL_RETURN_BELOW_MMD,
        (TOPOLOGIES / "bypass_leftward_far_side_entry.mmd").read_text(),
        (TOPOLOGIES / "bypass_left_entry_from_right.mmd").read_text(),
        (TOPOLOGIES / "samerow_left_exit_far_left_entry.mmd").read_text(),
    ),
    ids=("adjacent", "hop", "below", "leftward-far-side", "from-right", "same-row"),
)
def test_a_planned_loop_round_below_opens_where_its_plan_launches_it(
    text: str,
) -> None:
    """Every planned loop round below a far-side LEFT entry leaves its source
    at the launch its plan states, with room for the corner it turns.

    Seating the descent in its reserved band stretches the lead-in so the first
    corner keeps its concentric radius, which moves where the run starts.
    """
    seated: list[tuple[tuple[str, str, str], float, float, float, float]] = []
    original = inter_handlers._seat_left_exit_under_target_descent

    def record(route, edge, geometry, ctx):  # noqa: ANN001, ANN202
        original(route, edge, geometry, ctx)
        membership = ctx.exit_turns and ctx.exit_turns.membership_for_edge(edge)
        if (
            membership
            and membership.plan.disposition is ExitTurnDisposition.PLANNED
            and membership.assignment is not None
            and route.curve_radii
        ):
            seated.append(
                (
                    (edge.source, edge.target, edge.line_id),
                    route.points[0][0],
                    membership.assignment.launch_coordinate,
                    membership.assignment.minimum_runway,
                    route.curve_radii[0],
                )
            )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(inter_handlers, "_seat_left_exit_under_target_descent", record)
        graph = prepare_graph(text)
        build_render_plan(graph, resolve_theme(graph, "light"))

    mismatched = [
        entry
        for entry in seated
        if entry[2] is None
        or abs(entry[1] - entry[2]) > _TOL
        or entry[3] is None
        or entry[3] < entry[4] - _TOL
    ]
    assert not mismatched, mismatched


def test_partial_section_is_not_levelled_against_a_u_turn_hand_over() -> None:
    """A section handing its line round a loop into the next port keeps its row.

    The loop turns the line through two corners, so the lane it lands on says
    nothing about where the section has to sit for a level connector; seating
    the section on it instead steps the junction leg feeding the section.
    """
    graph, routes = _inline_routes(PARTIAL_UTURN_MMD)
    assert graph.stations["s1n1"].y == graph.stations["s0n3"].y
    (leg,) = [
        points
        for (source, target, line_id), points in routes.items()
        if source.startswith("__junction")
        and target.startswith("sec1__entry")
        and line_id == "l0"
    ]
    assert {round(y, 3) for _x, y in leg} == {round(leg[0][1], 3)}, leg
