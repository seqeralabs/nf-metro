"""Tests for the reluctant-unbundling fan-out descent invariant.

A line that fans out from one source to several targets must descend as ONE
trunk over the span its branches share, splitting only where each branch turns
off.  When two same-line descents leaving one source overlap in their Y span
yet open at distinct Xs, the split has begun before either branch diverges and
the farther-reaching branch peels onto the inside of the nearer one, crossing
its descent (issue #702).

Covers:

* Corpus: ``test_strict_render_gate.py`` holds every shipped map to this
  check on the drawn routes.
* Meaningfulness: a branch planted one pitch off its fused descent fires the
  checker on the reported fixture, so the invariant genuinely encodes the bug.
* Two branches: descents whose authored edges share no source station and no
  target section are two branches; sharing either makes them one split.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

from nf_metro.layout.constants import OFFSET_STEP
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.routing import compute_station_offsets, route_edges
from nf_metro.layout.routing.invariants import (
    check_concentric_bundle_corners,
    check_no_split_same_line_fanout_descents,
)
from nf_metro.parser.mermaid import parse_metro_mermaid_file

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = REPO_ROOT / "examples"
EXAMPLE_TOPOLOGIES = EXAMPLES / "topologies"


def _route(path: Path):
    graph = parse_metro_mermaid_file(path)
    compute_layout(graph)
    offsets = compute_station_offsets(graph)
    routes = route_edges(graph, station_offsets=offsets)
    return graph, routes, offsets


def _shift_vertical(route, index: int, dx: float) -> None:
    """Move *route*'s vertical segment *index* sideways by *dx*."""
    points = list(route.points)
    (x0, y0), (x1, y1) = points[index], points[index + 1]
    assert x0 == x1 and y0 != y1, f"segment {index} is not vertical"
    points[index] = (x0 + dx, y0)
    points[index + 1] = (x1 + dx, y1)
    route.points = points


def test_checker_fires_on_a_planted_split_descent() -> None:
    """``main`` fans out from one junction to two rows down one fused descent;
    opening the far branch one pitch aside draws the split the invariant exists
    to catch (issue #702), proving the check is not vacuous."""
    graph, routes, offsets = _route(EXAMPLE_TOPOLOGIES / "divergent_fanout_split.mmd")
    assert not check_no_split_same_line_fanout_descents(graph, routes, offsets)
    (far,) = [
        route
        for route in routes
        if (route.edge.source, route.edge.target, route.line_id)
        == ("__junction_src__exit_right", "farrow__entry_left", "main")
    ]
    _shift_vertical(far, 1, OFFSET_STEP)
    violations = check_no_split_same_line_fanout_descents(graph, routes, offsets)
    assert violations, "a planted split fan-out descent went unreported"


REJOINING_PAIR = (
    REPO_ROOT
    / "tests"
    / "fixtures"
    / "regressions"
    / ("departure_order_rejoining_pair.mmd")
)


def _rejoining_pair_sec2_branch(routes):
    (branch,) = [
        route
        for route in routes
        if route.edge.target == "sec2__entry_left"
        and route.line_id == "l1"
        and route.edge.source.startswith("__junction")
    ]
    return branch


def test_descents_from_distinct_stations_to_distinct_sections_are_two_branches() -> (
    None
):
    """``departure_order_rejoining_pair``'s two ``l1`` descents leave one
    junction at distinct Xs, but their authored edges start at different
    stations and feed different sections: two branches, not a split."""
    graph, routes, offsets = _route(REJOINING_PAIR)
    assert not check_no_split_same_line_fanout_descents(graph, routes, offsets)


def test_descents_feeding_one_section_are_a_split(monkeypatch) -> None:
    """The same drawing, with the sec2 branch's authored edges feeding sec1,
    is one fan-out split early."""
    from nf_metro.parser import route_topology

    graph, routes, offsets = _route(REJOINING_PAIR)
    authored = route_topology.RouteTopologyQuery.connector

    def into_sec1(self, connector_id):
        connector = authored(self, connector_id)
        if connector.target_section != "sec2":
            return connector
        return dataclasses.replace(connector, target_section="sec1")

    monkeypatch.setattr(route_topology.RouteTopologyQuery, "connector", into_sec1)
    assert check_no_split_same_line_fanout_descents(graph, routes, offsets)


def test_descents_from_one_station_are_a_split(monkeypatch) -> None:
    """The same drawing, with both branches' authored edges leaving one
    station, is one fan-out split early."""
    from nf_metro.parser import route_topology

    graph, routes, offsets = _route(REJOINING_PAIR)
    authored = route_topology.RouteTopologyQuery.connector

    def one_source(self, connector_id):
        return dataclasses.replace(authored(self, connector_id), source="shared")

    monkeypatch.setattr(route_topology.RouteTopologyQuery, "connector", one_source)
    assert check_no_split_same_line_fanout_descents(graph, routes, offsets)


def test_a_repeated_vertex_does_not_hide_a_branch() -> None:
    """A zero-length leg ahead of a descent leaves it the same descent: the
    sec2 branch retargeted at sec1 behind a doubled lead-in point is a split."""
    graph, routes, offsets = _route(REJOINING_PAIR)
    branch = _rejoining_pair_sec2_branch(routes)
    branch.edge = dataclasses.replace(branch.edge, target="sec1__entry_left")
    points = list(branch.points)
    lead = (points[0][0] + 20, points[0][1])
    points[1:1] = [lead, lead]
    branch.points = points
    branch.curve_radii = None
    assert check_no_split_same_line_fanout_descents(graph, routes, offsets)


def _opening_descents(routes) -> list[tuple[str, str, float]]:
    """The opening fan-out descent of each inter-section route: (source, line, x)."""
    from nf_metro.layout.routing.common import initial_fanout_descent_span

    out: list[tuple[str, str, float]] = []
    for rp in routes:
        if not rp.is_inter_section:
            continue
        span = initial_fanout_descent_span(rp)
        if span is not None:
            out.append((rp.edge.source, rp.line_id, span[0]))
    return out


def test_same_line_fan_stays_bundled_beside_distinct_descent() -> None:
    """A source fanning several same-line branches plus a distinct-line branch
    descends as ONE per-line bundle: the same-line branches share a single
    fused track and the distinct line sits exactly one OFFSET_STEP beside it,
    rather than each branch splitting onto its own slot (issue #1409)."""
    from collections import defaultdict

    from nf_metro.layout.constants import OFFSET_STEP

    path = EXAMPLE_TOPOLOGIES / "same_line_fan_distinct_descent.mmd"
    _graph, routes, _offsets = _route(path)

    descents = _opening_descents(routes)
    junctions = {src for src, _line, _x in descents if src.startswith("__junction")}
    assert junctions, "fixture must fan out through a junction"

    for junction in junctions:
        by_line: dict[str, list[float]] = defaultdict(list)
        for src, line_id, x in descents:
            if src == junction:
                by_line[line_id].append(x)
        # Every same-line branch shares one fused descent X.
        for line_id, xs in by_line.items():
            assert max(xs) - min(xs) < OFFSET_STEP / 2, (
                f"line {line_id!r} splits into descents at {sorted(xs)}"
            )
        # Distinct lines sit one step apart -- a tight bundle, not overlaid.
        line_xs = sorted(xs[0] for xs in by_line.values())
        if len(line_xs) >= 2:
            gaps = [b - a for a, b in zip(line_xs, line_xs[1:])]
            assert all(abs(g - OFFSET_STEP) < 1.0 for g in gaps), (
                f"distinct lines not one step apart: {line_xs}"
            )


def test_same_line_fan_traverses_read_as_one_stroke() -> None:
    """The same-line branches wrapping to one column also share their horizontal
    traverse band: two branches that ride the same descent and riser column must
    not run their leftward traverse on parallel same-colour tracks a few px apart
    (issue #1409)."""
    from collections import defaultdict

    from nf_metro.layout.routing.common import iter_horizontal_trunks

    path = EXAMPLE_TOPOLOGIES / "same_line_fan_distinct_descent.mmd"
    _graph, routes, _offsets = _route(path)

    # Group each source's same-line interior traverses by their riser column.
    by_riser: dict[tuple[str, str, int], list[float]] = defaultdict(list)
    for rp in routes:
        if not rp.is_inter_section:
            continue
        for _k, seg in iter_horizontal_trunks(rp):
            by_riser[(rp.edge.source, rp.line_id, round(seg.xb))].append(seg.y)

    shared = {k: ys for k, ys in by_riser.items() if len(ys) >= 2}
    assert shared, "fixture must have two same-line branches sharing a riser column"
    for (src, line_id, riser_x), ys in shared.items():
        assert max(ys) - min(ys) < 1.0, (
            f"line {line_id!r} from {src} runs parallel traverses to riser "
            f"x={riser_x} at {sorted(ys)} instead of one fused band"
        )


def test_distinct_line_fan_traverses_nest_as_one_bundle() -> None:
    """Distinct lines fanning from one source and sharing the corridor they turn
    onto nest their traverses one OFFSET_STEP apart -- a tight bundle -- rather
    than running on independently-sized bands several px apart (issue #1409).

    Legs are grouped from every opening fan-out descent, including those a route
    system plans, so the nesting is read off the drawn corridor rather than off
    whichever owner settled it.
    """
    from collections import defaultdict

    from nf_metro.layout.constants import OFFSET_STEP
    from nf_metro.layout.routing.common import iter_horizontal_trunks
    from nf_metro.layout.routing.normalize import _opening_fanout_descent

    path = EXAMPLE_TOPOLOGIES / "same_line_fan_distinct_descent.mmd"
    _graph, routes, _offsets = _route(path)

    traverses: defaultdict[tuple[str, bool], defaultdict[str, list[float]]] = (
        defaultdict(lambda: defaultdict(list))
    )
    for route in routes:
        descent = _opening_fanout_descent(route)
        if descent is None:
            continue
        for index, segment in iter_horizontal_trunks(route):
            if index == descent.idx + 1:
                traverses[(route.edge.source, descent.down)][route.line_id].append(
                    segment.y
                )
                break

    nested = False
    for per_line in traverses.values():
        if len(per_line) < 2:
            continue
        band_ys = sorted(min(ys) for ys in per_line.values())
        gaps = [b - a for a, b in zip(band_ys, band_ys[1:])]
        assert all(abs(g - OFFSET_STEP) < 1.0 for g in gaps), (
            f"distinct-line traverses from one source not one step apart: {band_ys}"
        )
        nested = True
    assert nested, "fixture must fan distinct lines onto a shared corridor"


def _same_line_fan_sources(routes) -> set[str]:
    """Sources that fan ONE line to >= 2 distinct targets (a peel-off fan).

    These are exactly the branches whose turn vertices diverge as each peels
    off to its own port, so grouping them together would splay their shared
    corners apart.
    """
    from collections import defaultdict

    by_source_line: dict[tuple[str, str], set[str]] = defaultdict(set)
    for rp in routes:
        by_source_line[(rp.edge.source, rp.line_id)].add(rp.edge.target)
    return {src for (src, _line), tgts in by_source_line.items() if len(tgts) >= 2}


def test_concentric_guard_isolates_a_peeloff_fan() -> None:
    """A same-line fan peeling to two different-depth targets stays silent on the
    always-on guard: its divergent branches share a source but land in separate
    exact-edge bundles, so they are never nested against each other (#1417)."""
    graph, routes, offsets = _route(EXAMPLE_TOPOLOGIES / "divergent_fanout_split.mmd")
    assert _same_line_fan_sources(routes), "fixture lost its peel-off fan"
    assert not check_concentric_bundle_corners(graph, routes, offsets)
