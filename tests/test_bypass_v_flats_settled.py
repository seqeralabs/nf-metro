"""Bypass-V flats and label clearance hold on the graph prepare_graph ships.

``prepare_graph`` lays a map out more than once (the geometric-bypass pass
re-lays with helper stations, then settles once more), and every pass runs the
label-strike clearance loop.  The loop's verdicts must hold for the geometry
that is finally drawn.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nf_metro.api import RenderConfig, prepare_graph, render_graph_result
from nf_metro.layout.engine import _bypass_label_rakes
from nf_metro.layout.labels import LabelPlacement, _label_bbox
from nf_metro.layout.pass_metrics import graph_layout_context
from nf_metro.layout.phases.spacing import (
    _bypass_label_obstacles,
    _bypass_v_collapsed_flat_gaps,
    _label_clearance_issues,
)
from nf_metro.layout.routing.corners import curve_tangents, resolve_curve_radii
from nf_metro.parser.model import MetroGraph, is_bypass_v
from nf_metro.themes import resolve_theme

ROOT = Path(__file__).resolve().parents[1]
DATA = "tests/data/bypass_label_obstacles"
SEAM = ROOT / "tests/fixtures/regressions/departure_order_perpendicular_seam.mmd"

FIXTURES = (
    f"{DATA}/relayout_bypass_v_flats.mmd",
    f"{DATA}/obstacle_box_label_side.mmd",
    f"{DATA}/bypass_v_runout_into_exit_port.mmd",
    f"{DATA}/seated_rake_lever_kept.mmd",
    "examples/topologies/bypass_label_rake.mmd",
    "examples/topologies/bypass_label_rake_left.mmd",
    "examples/topologies/bypass_label_rake_wide.mmd",
    "examples/topologies/bypass_v_tight.mmd",
    "examples/topologies/fold_bypass_creep.mmd",
)

# The flat levers these maps ask for raise a collinear overlay alongside the
# strike levers, so their flats stay short and the strike levers alone have to
# clear every label.
FLAT_LEVER_CONFLICTS = (
    f"{DATA}/flat_lever_collinear_retry.mmd",
    f"{DATA}/flat_lever_collinear_retry_single.mmd",
)


def _settled(relative_path: str) -> MetroGraph:
    path = ROOT / relative_path
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    assert any(st.bypasses_station_id for st in graph.stations.values())
    return graph


@pytest.mark.parametrize("relative_path", FIXTURES)
def test_settled_bypass_v_flats_and_labels_are_clear(relative_path: str) -> None:
    graph = _settled(relative_path)

    with graph_layout_context(graph):
        assert graph.bypass_label_obstacles == _bypass_label_obstacles(graph)
        assert _bypass_v_collapsed_flat_gaps(graph) == set()
        struck, collinear, flat_gaps = _label_clearance_issues(graph)
        assert (struck, collinear, flat_gaps) == (set(), False, set())
        assert _bypass_label_rakes(graph) == set()


@pytest.mark.parametrize("relative_path", FLAT_LEVER_CONFLICTS)
def test_settled_labels_are_clear_when_flat_levers_conflict(
    relative_path: str,
) -> None:
    graph = _settled(relative_path)

    with graph_layout_context(graph):
        struck, collinear, _flat_gaps = _label_clearance_issues(graph)
        assert (struck, collinear) == (set(), False)
        assert _bypass_label_rakes(graph) == set()


def test_a_loop_climbs_onto_its_row_a_straight_short_of_the_next_marker() -> None:
    """m4's loop round q0x1 and q0x2 rejoins its row just before q0x3, which m4
    serves: the climb's last curve finishes on a straight lead-in short of
    q0x3's marker, and q0x2's label stays outside the loop."""
    graph = prepare_graph(SEAM.read_text(), source_dir=str(SEAM.parent))
    plan = render_graph_result(
        graph, resolve_theme(graph, "light"), RenderConfig()
    ).plan
    stations = plan.graph.stations
    legs = sorted(
        (list(line), radii)
        for route, line, radii in zip(
            plan.routes, plan.route_polylines, plan.route_curve_radii, strict=True
        )
        if route.line_id == "m4"
        and stations[route.edge.source].section_id == "z0"
        and is_bypass_v(route.edge.source) != is_bypass_v(route.edge.target)
    )
    assert len(legs) == 2, legs
    (departure, _), (climb, climb_radii) = legs
    tangents = curve_tangents(climb, resolve_curve_radii(climb, list(climb_radii)))
    row_y = climb[-1][1]
    assert tangents[-1].after[1] == pytest.approx(row_y)
    marker_left = stations["q0x3"].x - plan.theme.station_radius
    assert marker_left - tangents[-1].after[0] >= 5.0 - 0.5

    flat_y = max(y for _x, y in climb)
    loop_interior = (departure[1][0], row_y, climb[-2][0], flat_y)
    label = next(lab for lab in plan.labels if lab.station_id == "q0x2")
    x0, y0, x1, y1 = _label_bbox(LabelPlacement(**dict(label.values.entries)))
    lx0, ly0, lx1, ly1 = loop_interior
    assert not (x0 < lx1 and x1 > lx0 and y0 < ly1 and y1 > ly0), (
        (x0, y0, x1, y1),
        loop_interior,
    )


def test_render_settlement_probes_label_obstacles_on_reanchored_junctions() -> None:
    """Render settlement moves ``sec2``, and the label obstacle probe routes
    through the junction past ``sec2__exit_right``: the render completes with
    that junction re-anchored level with the moved port."""
    graph = _settled(f"{DATA}/obstacle_box_label_side.mmd")
    plan = render_graph_result(
        graph, resolve_theme(graph, "light"), RenderConfig()
    ).plan
    junction = plan.graph.stations["__junction_sec2__exit_right"]
    port = plan.graph.stations["sec2__exit_right"]
    assert junction.y == pytest.approx(port.y)
