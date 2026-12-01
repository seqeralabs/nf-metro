"""Hand-edit changesets: canonical form, application to a render plan, CLI."""

import json
import re
from pathlib import Path

import jsonschema
import pytest
from click.testing import CliRunner

from nf_metro import __version__
from nf_metro.api import (
    editable_engine_plan,
    prepare_graph,
    render_editable,
    resolve_theme,
)
from nf_metro.cli import cli
from nf_metro.edits import (
    Box,
    BundleOrderEdit,
    EditsDocument,
    EditsFormatError,
    MovePortEdit,
    MoveStationEdit,
    RouteShapeEdit,
    SectionBboxEdit,
    apply_edits,
    canonicalize,
    edit_from_json,
    edit_to_json,
    edits_schema,
    fold_edit,
    snapshot_geometry,
)
from nf_metro.edits.apply import _merged_lane_order, moved_endpoint, rebase_and_apply
from nf_metro.edits.check import check_edits, polyline_distance
from nf_metro.edits.geometry import engine_values, lane_order
from nf_metro.edits.model import points_close
from nf_metro.edits.rules import (
    lateral_offset,
    map_style,
    normalize,
    offset_polyline,
    route_style,
    shifted_segment,
)
from nf_metro.layout.constants import DIAGONAL_RUN
from nf_metro.render.plan import bundle_members, route_ids
from nf_metro.render.svg import build_render_plan, emit_render_plan, render_svg

MAP = """\
%%metro title: Edits
%%metro line: a | A | #ff0000
%%metro line: b | B | #0000ff
graph LR
    subgraph s1 [One]
        n1[N1]
        n2[N2]
        n3[N3]
        n1 -->|a,b| n2
        n2 -->|a,b| n3
    end
    subgraph s2 [Two]
        n4[N4]
        n5[N5]
        n4 -->|a,b| n5
    end
    n3 -->|a,b| n4
"""


@pytest.fixture(scope="module")
def graph_and_theme():
    graph = prepare_graph(MAP)
    return graph, resolve_theme(graph, None)


@pytest.fixture(scope="module")
def plan(graph_and_theme):
    graph, theme = graph_and_theme
    return build_render_plan(graph, theme)


@pytest.fixture(scope="module")
def geo(plan):
    return snapshot_geometry(plan)


def _box(geo, section):
    return Box(**geo["sections"][section]["bbox"])


def _xy(node):
    return (node["x"], node["y"])


# --------------------------------------------------------------------------
# canonical changeset


def test_later_edits_of_a_target_keep_the_first_before():
    first = MoveStationEdit("n1", (0.0, 0.0), (5.0, 0.0))
    second = MoveStationEdit("n1", (5.0, 0.0), (9.0, 2.0))
    assert canonicalize([first, second]) == (
        MoveStationEdit("n1", (0.0, 0.0), (9.0, 2.0)),
    )


def test_an_edit_that_ends_where_it_began_is_dropped():
    there = MoveStationEdit("n1", (0.0, 0.0), (5.0, 0.0))
    back = MoveStationEdit("n1", (5.0, 0.0), (0.0, 0.0))
    assert canonicalize([there, back]) == ()


def test_canonical_order_is_by_op_then_target():
    edits = [
        RouteShapeEdit("r", ((0.0, 0.0), (1.0, 0.0)), ((0.0, 0.0), (2.0, 0.0))),
        MoveStationEdit("z", (0.0, 0.0), (1.0, 0.0)),
        MoveStationEdit("a", (0.0, 0.0), (1.0, 0.0)),
        SectionBboxEdit("s", Box(0, 0, 1, 1), Box(0, 0, 2, 1)),
        BundleOrderEdit("x->y", ("a", "b"), ("b", "a")),
    ]
    assert [(e.op, e.target) for e in canonicalize(edits)] == [
        ("section_bbox", "s"),
        ("move_station", "a"),
        ("move_station", "z"),
        ("bundle_order", "x->y"),
        ("route_shape", "r"),
    ]


@pytest.mark.parametrize(
    "edit",
    [
        SectionBboxEdit("s", Box(1, 2, 3, 4), Box(1, 2, 30, 40)),
        MoveStationEdit("n", (1.0, 2.0), (3.0, 4.0)),
        MovePortEdit("p", (1.0, 2.0), (3.0, 4.0)),
        BundleOrderEdit("x->y", ("a", "b"), ("b", "a")),
        RouteShapeEdit("r", ((0.0, 0.0), (1.0, 0.0)), ((0.0, 0.0), (1.0, 5.0))),
    ],
    ids=lambda e: e.op,
)
def test_each_edit_round_trips_through_json(edit):
    assert edit_from_json(edit_to_json(edit)) == edit


def test_bundle_order_must_reorder_the_same_lines():
    with pytest.raises(EditsFormatError, match="same lines"):
        edit_from_json(
            {"op": "bundle_order", "bundle": "x", "before": ["a", "b"], "after": ["a"]}
        )


def test_unknown_format_and_version_are_rejected():
    with pytest.raises(EditsFormatError, match="not an nf-metro edits file"):
        EditsDocument.from_json({"format": "other", "version": 1})
    with pytest.raises(EditsFormatError, match="unsupported edits version"):
        EditsDocument.from_json({"format": "nf-metro-edits", "version": 99})


# --------------------------------------------------------------------------
# identities and geometry


def test_route_ids_are_stable_across_renders(graph_and_theme, plan):
    graph, theme = graph_and_theme
    again = build_render_plan(graph, theme)
    assert route_ids(plan.routes) == route_ids(again.routes)
    assert len(set(route_ids(plan.routes))) == len(plan.routes)


def test_rendered_routes_carry_their_route_ids(graph_and_theme, plan):
    graph, theme = graph_and_theme
    svg = render_svg(graph, theme)
    for rid in route_ids(plan.routes):
        assert f'data-route-id="{rid}"' in svg


def test_routes_name_the_real_stations_they_connect(geo):
    inter = [r for r in geo["routes"].values() if r["inter_section"]]
    assert inter
    stations = set(geo["stations"])
    assert all(r["from"] in stations and r["to"] in stations for r in inter)


def test_bundles_list_lanes_left_to_right(plan, geo):
    assert geo["bundles"]["n1->n2"]["lines"] in (["a", "b"], ["b", "a"])
    members = bundle_members(plan.routes)["n1->n2"]
    order = lane_order(plan.route_polylines, members)
    # LR travel: the traveller's left is up the page (smaller y).
    ys = [plan.route_polylines[members[line]][0][1] for line in order]
    assert ys == sorted(ys)


# --------------------------------------------------------------------------
# applying edits


def test_no_edits_leaves_the_plan_untouched(plan):
    edited, report = apply_edits(plan, [])
    assert edited is plan
    assert report.applied == report.skipped == ()


def test_section_box_edit_resizes_the_box_and_grows_the_canvas(plan, geo):
    box = _box(geo, "s2")
    wider = Box(box.x, box.y, box.w + 400, box.h + 300)
    edited, report = apply_edits(plan, [SectionBboxEdit("s2", box, wider)])
    assert report.applied and not report.drifted
    after = snapshot_geometry(edited)["sections"]["s2"]["bbox"]
    assert after["w"] == pytest.approx(wider.w)
    assert edited.svg_width >= wider.x + wider.w
    assert edited.svg_height >= wider.y + wider.h


def test_moving_a_station_carries_its_label_and_route_ends(plan, geo):
    n2 = geo["stations"]["n2"]
    edit = MoveStationEdit("n2", _xy(n2), (n2["x"], n2["y"] + 40))
    edited, _ = apply_edits(plan, [edit])
    after = snapshot_geometry(edited)
    assert after["stations"]["n2"]["y"] == pytest.approx(n2["y"] + 40)
    label_before = next(lb for lb in plan.labels if lb.station_id == "n2")
    label_after = next(lb for lb in edited.labels if lb.station_id == "n2")
    assert label_after.y == pytest.approx(label_before.y + 40)
    for rid, route in after["routes"].items():
        engine = geo["routes"][rid]["points"]
        if route["target"] == "n2":
            assert route["points"][-1][1] == pytest.approx(engine[-1][1] + 40)
        if route["source"] == "n2":
            assert route["points"][0][1] == pytest.approx(engine[0][1] + 40)


def test_moving_a_port_carries_the_route_ends_on_it(plan, geo):
    port_id, port = next(iter(geo["ports"].items()))
    edit = MovePortEdit(port_id, _xy(port), (port["x"], port["y"] + 25))
    edited, report = apply_edits(plan, [edit])
    assert report.applied == (edit,)
    after = snapshot_geometry(edited)
    assert after["ports"][port_id]["y"] == pytest.approx(port["y"] + 25)
    touching = [
        r for r in after["routes"].values() if port_id in (r["source"], r["target"])
    ]
    assert touching


def test_a_moved_end_keeps_its_end_segment_straight():
    points = [(0.0, 0.0), (50.0, 0.0), (50.0, 40.0)]
    moved = moved_endpoint(points, True, 0.0, 10.0)
    assert moved[0] == (0.0, 10.0)
    assert moved[1] == (50.0, 10.0)
    assert moved[2] == (50.0, 40.0)


def test_a_straight_run_whose_end_moves_off_axis_gets_an_s_transition():
    moved = moved_endpoint([(0.0, 0.0), (100.0, 0.0)], False, 0.0, 20.0)
    assert len(moved) == 4
    (_, y0), (x1, y1), (x2, y2), end = moved
    assert end == (100.0, 20.0)
    assert y0 == y1 == 0.0 and y2 == 20.0
    assert abs(x2 - x1) == pytest.approx(DIAGONAL_RUN)


# Each orientation as a map from the left-to-right frame, so a rule is checked
# on top-to-bottom, right-to-left and bottom-to-top routes too.
ORIENTATIONS = {
    "LR": lambda p: (p[0], p[1]),
    "TB": lambda p: (p[1], p[0]),
    "RL": lambda p: (-p[0], p[1]),
    "BT": lambda p: (p[1], -p[0]),
}
CORRIDOR = [(0.0, 0.0), (30.0, 0.0), (30.0, 250.0), (800.0, 250.0), (800.0, 0.0)]


def _flat(points):
    return [c for p in points for c in p]


def _oriented_move(name, points, dy):
    turn = ORIENTATIONS[name]
    pts = [turn(p) for p in points]
    dx, dy = turn((0.0, dy))
    return pts, moved_endpoint(pts, True, dx, dy)


@pytest.mark.parametrize("name", ORIENTATIONS)
def test_an_end_moved_close_to_the_run_beyond_its_climb_joins_that_run(name):
    turn = ORIENTATIONS[name]
    _, moved = _oriented_move(name, CORRIDOR, 245.0)
    expected = [turn(p) for p in [(0.0, 245.0), (800.0, 245.0), (800.0, 0.0)]]
    assert _flat(moved) == pytest.approx(_flat(expected))


@pytest.mark.parametrize("name", ORIENTATIONS)
def test_an_end_moved_part_way_down_a_long_climb_keeps_the_climb(name):
    turn = ORIENTATIONS[name]
    _, moved = _oriented_move(name, CORRIDOR, 100.0)
    expected = [turn(p) for p in [(0.0, 100.0), (30.0, 100.0), (30.0, 250.0)]]
    assert _flat(moved[:3]) == pytest.approx(_flat(expected))


def test_levelling_the_floor_of_a_u_straightens_the_line():
    u = [
        (0.0, 0.0),
        (30.0, 0.0),
        (70.0, 40.0),
        (130.0, 40.0),
        (170.0, 0.0),
        (200.0, 0.0),
    ]
    levelled = shifted_segment(u, 2, (0.0, -40.0), (False, False))
    assert levelled is not None
    assert normalize(levelled) == [(0.0, 0.0), (200.0, 0.0)]


def test_route_shape_replaces_the_polyline(plan, geo):
    rid = "n1->n2:a"
    pts = [tuple(p) for p in geo["routes"][rid]["points"]]
    (x0, y0), (x1, _) = pts[0], pts[-1]
    bent = (
        pts[0],
        (x0 + 12, y0),
        (x0 + 12, y0 - 30),
        (x1 - 12, y0 - 30),
        (x1 - 12, y0),
        pts[-1],
    )
    edited, _ = apply_edits(plan, [RouteShapeEdit(rid, tuple(pts), bent)])
    index = route_ids(edited.routes).index(rid)
    assert edited.route_polylines[index] == bent
    assert len(edited.route_curve_radii[index]) == len(bent) - 2


def test_bundle_order_swaps_the_lanes(plan, geo):
    lines = tuple(geo["bundles"]["n1->n2"]["lines"])
    flipped = tuple(reversed(lines))
    edited, _ = apply_edits(plan, [BundleOrderEdit("n1->n2", lines, flipped)])
    assert snapshot_geometry(edited)["bundles"]["n1->n2"]["lines"] == list(flipped)


def test_missing_targets_are_skipped_not_raised(plan):
    edits = [
        MoveStationEdit("ghost", (0.0, 0.0), (1.0, 1.0)),
        RouteShapeEdit("x->y:a", ((0.0, 0.0), (1.0, 0.0)), ((0.0, 0.0), (2.0, 0.0))),
    ]
    edited, report = apply_edits(plan, edits)
    assert len(report.skipped) == 2
    assert edited.route_polylines == plan.route_polylines


def test_an_edit_whose_before_no_longer_matches_is_reported_drifted(plan, geo):
    n2 = geo["stations"]["n2"]
    stale = MoveStationEdit("n2", (n2["x"] - 30, n2["y"]), (n2["x"], n2["y"] + 10))
    _, report = apply_edits(plan, [stale])
    assert report.drifted == (stale,)


def test_an_edited_plan_still_emits(plan, geo):
    n2 = geo["stations"]["n2"]
    box = _box(geo, "s1")
    edited, _ = apply_edits(
        plan,
        [
            SectionBboxEdit("s1", box, Box(box.x, box.y, box.w + 50, box.h)),
            MoveStationEdit("n2", _xy(n2), (n2["x"] + 5, n2["y"] + 30)),
        ],
    )
    svg = emit_render_plan(edited)
    assert svg.startswith("<?xml") or svg.startswith("<svg")


# --------------------------------------------------------------------------
# folding editor gestures


def test_fold_fills_before_from_the_engine(plan, geo):
    n2 = geo["stations"]["n2"]
    edits = fold_edit(
        plan, (), {"op": "move_station", "station": "n2", "after": [1, 2]}
    )
    assert edits == (MoveStationEdit("n2", _xy(n2), (1.0, 2.0)),)


def test_fold_rejects_a_missing_target(plan):
    with pytest.raises(EditsFormatError, match="not in this map"):
        fold_edit(plan, (), {"op": "move_station", "station": "ghost", "after": [1, 2]})


def test_moving_a_station_carries_an_explicit_route_shape_with_it(plan, geo):
    rid = "n1->n2:a"
    pts = geo["routes"][rid]["points"]
    shape = [pts[0], [pts[0][0] + 10, pts[0][1] - 30], pts[-1]]
    edits = fold_edit(plan, (), {"op": "route_shape", "route": rid, "after": shape})
    n2 = geo["stations"]["n2"]
    edits = fold_edit(
        plan,
        edits,
        {"op": "move_station", "station": "n2", "after": [n2["x"], n2["y"] + 20]},
    )
    shaped = next(e for e in edits if isinstance(e, RouteShapeEdit))
    assert shaped.after[-1][1] == pytest.approx(pts[-1][1] + 20)


def test_a_run_flip_folds_one_entry_per_bundle_on_the_run(plan, geo):
    lines = geo["bundles"]["n1->n2"]["lines"]
    edits = fold_edit(
        plan,
        (),
        {"op": "bundle_order", "bundle": "n1->n2", "after": lines[::-1], "run": True},
    )
    flipped = {e.bundle for e in edits}
    assert {"n1->n2", "n2->n3"} <= flipped
    assert all(e.after == tuple(lines[::-1]) for e in edits)


# --------------------------------------------------------------------------
# render_editable (the playground's entry point)


@pytest.fixture(scope="module")
def engine_plan(graph_and_theme):
    graph, theme = graph_and_theme
    return editable_engine_plan(graph, theme)


def test_render_editable_folds_gestures_and_reports(engine_plan):
    n2 = snapshot_geometry(engine_plan)["stations"]["n2"]
    result = render_editable(
        engine_plan,
        [],
        [
            {"op": "move_station", "station": "n2", "after": [n2["x"], n2["y"] + 10]},
            {"op": "move_station", "station": "ghost", "after": [0, 0]},
        ],
    )
    assert result["edits"] == [
        {
            "op": "move_station",
            "station": "n2",
            "before": [n2["x"], n2["y"]],
            "after": [n2["x"], n2["y"] + 10],
        }
    ]
    assert result["gesture_errors"] and "ghost" in result["gesture_errors"][0]
    assert result["geometry"]["stations"]["n2"]["y"] == pytest.approx(n2["y"] + 10)
    assert result["baseline"]["stations"]["n2"]["y"] == pytest.approx(n2["y"])
    assert 'data-route-id="n1->n2:a"' in result["svg"]


def test_render_editable_returns_the_engine_drawing_when_asked(engine_plan):
    n2 = snapshot_geometry(engine_plan)["stations"]["n2"]
    gesture = {"op": "move_station", "station": "n2", "after": [n2["x"], n2["y"] + 10]}
    result = render_editable(engine_plan, [], [gesture], engine_svg=True)
    plain = render_editable(engine_plan, engine_svg=True)
    assert result["edits"]
    assert result["engine_svg"] != result["svg"]
    assert result["engine_svg"] == plain["svg"] == plain["engine_svg"]
    assert "engine_svg" not in render_editable(engine_plan)


def test_render_editable_omits_the_baseline_when_not_asked(engine_plan):
    result = render_editable(engine_plan, include_baseline=False)
    assert "baseline" not in result
    assert result["edits"] == []


# --------------------------------------------------------------------------
# document, schema and CLI


def _document(engine_plan, gestures):
    result = render_editable(engine_plan, [], gestures)
    return EditsDocument.from_json(
        {
            "format": "nf-metro-edits",
            "version": 1,
            "nf_metro_version": __version__,
            "source": MAP,
            "render_options": {},
            "comment": "n2 sits too high",
            "baseline": result["baseline"],
            "edits": result["edits"],
            "result": result["geometry"],
        }
    )


def test_a_document_validates_against_the_schema(engine_plan):
    n2 = snapshot_geometry(engine_plan)["stations"]["n2"]
    doc = _document(
        engine_plan,
        [{"op": "move_station", "station": "n2", "after": [n2["x"], n2["y"] + 10]}],
    )
    data = json.loads(doc.dumps())
    jsonschema.validate(data, edits_schema())
    assert EditsDocument.from_json(data) == doc


def test_check_reports_edits_the_engine_does_and_does_not_reproduce(
    graph_and_theme, plan, geo
):
    n1 = geo["stations"]["n1"]
    n2 = geo["stations"]["n2"]
    doc = EditsDocument(
        source=MAP,
        nf_metro_version=__version__,
        edits=(
            MoveStationEdit("n1", (n1["x"] - 50, n1["y"]), _xy(n1)),
            MoveStationEdit("n2", _xy(n2), (n2["x"], n2["y"] + 40)),
        ),
    )
    checks = {c.edit.target: c for c in check_edits(doc, plan)}
    assert checks["n1"].satisfied and checks["n1"].distance == pytest.approx(0)
    assert not checks["n2"].satisfied
    assert checks["n2"].distance == pytest.approx(40)


def test_polyline_distance_is_symmetric_and_zero_for_equal_paths():
    a = [(0.0, 0.0), (10.0, 0.0)]
    b = [(0.0, 3.0), (10.0, 3.0)]
    assert polyline_distance(a, a) == pytest.approx(0)
    assert polyline_distance(a, b) == pytest.approx(3)
    assert polyline_distance(b, a) == pytest.approx(3)


def _write(tmp_path: Path, doc: EditsDocument) -> tuple[Path, Path]:
    mmd = tmp_path / "map.mmd"
    mmd.write_text(MAP)
    edits = tmp_path / "map.edits.json"
    edits.write_text(doc.dumps())
    return mmd, edits


def test_cli_render_applies_an_edits_file(tmp_path, engine_plan):
    n2 = snapshot_geometry(engine_plan)["stations"]["n2"]
    doc = _document(
        engine_plan,
        [{"op": "move_station", "station": "n2", "after": [n2["x"], n2["y"] + 30]}],
    )
    mmd, edits = _write(tmp_path, doc)
    plain, edited = tmp_path / "plain.svg", tmp_path / "edited.svg"
    runner = CliRunner()
    assert runner.invoke(cli, ["render", str(mmd), "-o", str(plain)]).exit_code == 0
    result = runner.invoke(
        cli, ["render", str(mmd), "--edits", str(edits), "-o", str(edited)]
    )
    assert result.exit_code == 0, result.output
    assert plain.read_text() != edited.read_text()


def test_cli_render_warns_on_another_source_and_lists_skipped_edits(
    tmp_path, graph_and_theme, geo
):
    doc = EditsDocument(
        source=MAP + "%% changed\n",
        nf_metro_version=__version__,
        edits=(MoveStationEdit("ghost", (0.0, 0.0), (1.0, 1.0)),),
    )
    mmd, edits = _write(tmp_path, doc)
    result = CliRunner().invoke(
        cli, ["render", str(mmd), "--edits", str(edits), "-o", str(tmp_path / "o.svg")]
    )
    assert result.exit_code == 0, result.output
    assert "different version" in result.output
    assert "edit skipped" in result.output


def test_cli_check_edits_counts_reproduced_edits(tmp_path, engine_plan):
    n2 = snapshot_geometry(engine_plan)["stations"]["n2"]
    doc = _document(
        engine_plan,
        [{"op": "move_station", "station": "n2", "after": [n2["x"], n2["y"] + 30]}],
    )
    _, edits = _write(tmp_path, doc)
    result = CliRunner().invoke(cli, ["check-edits", str(edits), "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.output[result.output.index("{") :])
    assert report["total"] == 1
    assert report["satisfied"] == 0
    assert report["checks"][0]["distance"] == pytest.approx(30, abs=1)


EXAMPLES = Path(__file__).parents[1] / "examples"


def _engine(source, **options):
    graph = prepare_graph(source, **options)
    return editable_engine_plan(graph, resolve_theme(graph, None))


def _example_plan(name, theme=None):
    return _engine((EXAMPLES / name).read_text(), theme=theme, source_dir=str(EXAMPLES))


def test_an_edit_on_a_directional_map_keeps_its_chevrons():
    plan = _example_plan("directional_flow.mmd")
    gesture = {
        "op": "move_legend",
        "legend": "legend",
        "after": [plan.legend_x + 20, plan.legend_y],
    }
    out = render_editable(plan, [], [gesture])
    assert out["gesture_errors"] == []
    edited, _ = apply_edits(plan, [edit_from_json(e) for e in out["edits"]])
    assert edited.directional_chevrons == plan.directional_chevrons


def test_a_gesture_that_moves_nothing_changes_nothing():
    plan = _example_plan("line_spread.mmd")
    for station in plan.graph.stations.values():
        op = "move_station" if not station.is_port else "move_port"
        if station.id.startswith("__"):
            continue
        key = "port" if op == "move_port" else "station"
        gesture = {"op": op, key: station.id, "after": [station.x, station.y]}
        assert fold_edit(plan, (), gesture) == ()


def test_moving_one_station_leaves_other_stations_in_place():
    plan = _example_plan("line_spread.mmd")
    stations = plan.graph.stations
    target = next(s for s in stations.values() if s.id == "b_in")
    edits = fold_edit(
        plan,
        (),
        {
            "op": "move_station",
            "station": target.id,
            "after": [target.x, target.y + 40],
        },
    )
    edited, _ = apply_edits(plan, edits)
    places = [
        (round(s.x), round(s.y))
        for s in edited.graph.stations.values()
        if not s.is_port and not s.id.startswith("__")
    ]
    assert len(places) == len(set(places))


def test_a_node_dropped_onto_a_neighbour_stays_there(engine_plan):
    n2 = engine_plan.graph.stations["n2"]
    result = render_editable(
        engine_plan,
        [],
        [{"op": "move_station", "station": "n1", "after": [n2.x, n2.y]}],
    )
    assert not result["gesture_errors"]
    n1 = result["geometry"]["stations"]["n1"]
    assert (n1["x"], n1["y"]) == pytest.approx((n2.x, n2.y))


def _dropped_and_fitted(engine_plan, drop):
    """Both sections moved down by *drop*, then the canvas fitted."""
    geo = snapshot_geometry(engine_plan)
    moves = [
        {
            "op": "move_section",
            "section": sid,
            "after": [sec["bbox"]["x"], sec["bbox"]["y"] + drop],
        }
        for sid, sec in geo["sections"].items()
    ]
    return render_editable(
        engine_plan, [], [*moves, {"op": "fit_canvas", "canvas": "canvas"}]
    )


def _canvas(result):
    return next(e for e in result["edits"] if e["op"] == "fit_canvas")


def test_fitting_the_canvas_trims_the_window_once(engine_plan):
    fitted = _dropped_and_fitted(engine_plan, 100)
    window = _canvas(fitted)["after"]
    assert window["y"] == pytest.approx(100)
    for sec in fitted["geometry"]["sections"].values():
        assert window["y"] <= sec["bbox"]["y"]
        assert sec["bbox"]["y"] + sec["bbox"]["h"] <= window["y"] + window["h"]
    canvas = fitted["geometry"]["canvas"]
    assert (canvas["x"], canvas["y"]) == pytest.approx((window["x"], window["y"]))
    view = re.search(r'viewBox="([-\d.]+) ([-\d.]+) ', fitted["svg"])
    assert view is not None
    assert (float(view[1]), float(view[2])) == pytest.approx((window["x"], window["y"]))
    again = render_editable(
        engine_plan, fitted["edits"], [{"op": "fit_canvas", "canvas": "canvas"}]
    )
    assert again["edits"] == fitted["edits"]


def test_a_drag_on_a_fitted_canvas_lands_where_it_is_dropped(engine_plan):
    fitted = _dropped_and_fitted(engine_plan, 100)
    n1 = fitted["geometry"]["stations"]["n1"]
    moved = render_editable(
        engine_plan,
        fitted["edits"],
        [{"op": "move_station", "station": "n1", "after": [n1["x"], n1["y"] + 20]}],
    )
    drawn = moved["geometry"]["stations"]["n1"]
    assert (drawn["x"], drawn["y"]) == pytest.approx((n1["x"], n1["y"] + 20))
    assert _canvas(moved) == _canvas(fitted)


def test_a_fitted_canvas_changes_no_stored_edit(engine_plan):
    fitted = _dropped_and_fitted(engine_plan, 100)
    unfitted = [e for e in fitted["edits"] if e["op"] != "fit_canvas"]
    engine = snapshot_geometry(engine_plan)["stations"]["n1"]
    gestures = [
        {"op": "move_station", "station": "n1", "after": [engine["x"], 300]},
        {"op": "move_station", "station": "n1", "after": [engine["x"], engine["y"]]},
    ]
    with_fit = render_editable(engine_plan, fitted["edits"], gestures)["edits"]
    without = render_editable(engine_plan, unfitted, gestures)["edits"]
    assert [e for e in with_fit if e["op"] != "fit_canvas"] == without


def test_a_section_sent_to_its_drawn_corner_on_a_fitted_canvas_stays(engine_plan):
    fitted = _dropped_and_fitted(engine_plan, 100)
    box = fitted["geometry"]["sections"]["s1"]["bbox"]
    same = render_editable(
        engine_plan,
        fitted["edits"],
        [{"op": "move_section", "section": "s1", "after": [box["x"], box["y"]]}],
    )
    assert same["geometry"]["sections"]["s1"]["bbox"] == box


def test_a_fitted_canvas_grows_to_keep_content_moved_back_in_view(engine_plan):
    fitted = _dropped_and_fitted(engine_plan, 100)
    engine = snapshot_geometry(engine_plan)
    back = render_editable(
        engine_plan,
        fitted["edits"],
        [
            {"op": "move_section", "section": sid, "after": [b["x"], b["y"]]}
            for sid, sec in engine["sections"].items()
            for b in [sec["bbox"]]
        ],
    )
    canvas = back["geometry"]["canvas"]
    for sec in back["geometry"]["sections"].values():
        assert sec["bbox"]["y"] >= canvas["y"]
        assert sec["bbox"]["y"] + sec["bbox"]["h"] <= canvas["y"] + canvas["height"]


def test_a_refitting_canvas_draws_as_a_kept_fit(engine_plan):
    fitted = _dropped_and_fitted(engine_plan, 100)
    refitting = [
        {**e, "before": False, "after": True} if e["op"] == "fit_canvas" else e
        for e in fitted["edits"]
    ]
    opened = render_editable(engine_plan, refitting)
    assert opened["geometry"] == fitted["geometry"]


def test_a_fitted_manifest_overlay_shares_the_window(engine_plan):
    from nf_metro.manifest import overlay_svg

    graph = prepare_graph(MAP)
    plan = build_render_plan(graph, resolve_theme(graph, None))
    if plan.manifest is None:
        pytest.skip("this map carries no manifest")
    fitted = _dropped_and_fitted(engine_plan, 100)
    edited, _ = apply_edits(plan, [edit_from_json(e) for e in fitted["edits"]])
    manifest = dict(edited.manifest)
    x, y = edited.canvas_origin
    assert (manifest.get("x", 0), manifest.get("y", 0)) == (x, y)
    view = re.search(r'viewBox="([-\d.]+) ([-\d.]+) ', overlay_svg(manifest))
    assert view is not None
    assert (float(view[1]), float(view[2])) == pytest.approx((x, y))


def test_trying_another_theme_and_back_restores_the_edits():
    source = (EXAMPLES / "rnaseq_sections.mmd").read_text()
    plans = {
        theme: editable_engine_plan(g, resolve_theme(g, None))
        for theme in ("default", "tokyo-metro")
        for g in [prepare_graph(source, theme=theme, source_dir=str(EXAMPLES))]
    }
    home = plans["default"]
    station = next(
        s
        for s in home.graph.stations.values()
        if not s.is_port and not s.id.startswith("__")
    )
    out = render_editable(
        home,
        [],
        [
            {
                "op": "move_station",
                "station": station.id,
                "after": [station.x, station.y + 40],
            }
        ],
    )
    anchor = out["edits"]
    away = render_editable(plans["tokyo-metro"], anchor, [], anchor=anchor)["edits"]
    back = render_editable(home, away, [], anchor=anchor)["edits"]
    assert back == anchor


@pytest.mark.parametrize(
    "body",
    [
        '{"format":"nf-metro-edits","version":1,"source":"x","edits":["x"]}',
        '{"format":"nf-metro-edits","version":1,"source":"x","edits":[],"files":[1]}',
        '{"format":"nf-metro-edits","version":1,"source":"x","edits":'
        '[{"op":"move_station","station":"a","before":[1,2],"after":[NaN,2]}]}',
        '{"format":"nf-metro-edits","version":1,"source":"x","edits":'
        '[{"op":"move_station","station":"a","before":[1,2],"after":[true,2]}]}',
        '{"format":"nf-metro-edits","version":1,"source":"x","edits":'
        '[{"op":"bundle_order","bundle":"a->b","before":["a","b","a"],'
        '"after":["b","a","a"]}]}',
    ],
)
def test_malformed_edits_files_raise_a_format_error(body):
    with pytest.raises(EditsFormatError):
        EditsDocument.loads(body)


def test_cli_default_output_keeps_dotted_names(tmp_path):
    mmd = tmp_path / "my.map.mmd"
    mmd.write_text(MAP)
    result = CliRunner().invoke(cli, ["render", str(mmd)])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "my.map.svg").exists()


def test_cli_renders_an_edits_file_on_its_own(tmp_path, engine_plan):
    n2 = snapshot_geometry(engine_plan)["stations"]["n2"]
    out = render_editable(
        engine_plan,
        [],
        [{"op": "move_station", "station": "n2", "after": [n2["x"], n2["y"] + 20]}],
    )
    doc = EditsDocument(
        source=MAP,
        nf_metro_version=__version__,
        edits=tuple(edit_from_json(e) for e in out["edits"]),
    )
    path = tmp_path / "map.edits.json"
    path.write_text(doc.dumps())
    runner = CliRunner()
    result = runner.invoke(cli, ["render", str(path)])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "map.svg").exists()
    refused = runner.invoke(cli, ["render", str(path), "--edits", str(path)])
    assert refused.exit_code != 0
    (tmp_path / "other.json").write_text('{"format":"other"}')
    bad = runner.invoke(cli, ["render", str(tmp_path / "other.json")])
    assert bad.exit_code != 0
    assert "not an nf-metro edits file" in bad.output


def test_a_hand_drawn_lane_keeps_its_shape_inside_a_bundle(engine_plan):
    rid = "n1->n2:a"
    points = snapshot_geometry(engine_plan)["routes"][rid]["points"]
    (x0, y0), (x1, y1) = points[0], points[-1]
    top = min(y0, y1) - 30
    drawn = [
        [x0, y0],
        [x0 + 12, y0],
        [x0 + 12, top],
        [x1 - 12, top],
        [x1 - 12, y1],
        [x1, y1],
    ]
    out = render_editable(
        engine_plan, [], [{"op": "route_shape", "route": rid, "after": drawn}]
    )
    assert out["geometry"]["routes"][rid]["points"] == drawn


# --------------------------------------------------------------------------
# replaying edits after the source changes

FORK_MAP = """\
%%metro title: Fork
%%metro line: a | A | #ff0000
%%metro line: b | B | #0000ff
graph LR
    subgraph s1 [One]
        n1[N1]
        n2[N2]
        n1 -->|a,b| n2
    end
    subgraph s2 [Two]
        n3[N3]
        n4[N4]
        n3 -->|a| n4
    end
    subgraph s3 [Three]
        n5[N5]
        n6[N6]
        n5 -->|b| n6
    end
    n2 -->|a| n3
    n2 -->|b| n5
"""

UPSTREAM = """\
    subgraph s0 [Zero]
        n0[N0]
    end
    n0 -->|a,b| n1
"""


def _with_upstream_section(source):
    return source.replace("graph LR\n", "graph LR\n" + UPSTREAM, 1)


def _synthetic(plan):
    return {
        sid: station.section_id
        for sid, station in plan.graph.stations.items()
        if station.is_port or station.is_hidden
    }


def test_synthetic_ids_name_the_node_not_its_creation_order():
    before = _synthetic(_engine(FORK_MAP))
    after = _synthetic(_engine(_with_upstream_section(FORK_MAP)))
    assert {"s1__exit_right", "s2__entry_left", "__junction_s1__exit_right"} <= set(
        before
    )
    assert before.items() <= after.items()


def test_edits_survive_a_section_added_upstream():
    plan = _engine(FORK_MAP)
    values = engine_values(plan)
    port_moves = [
        MovePortEdit(target, value, (value[0], value[1] + 10))
        for (op, target), value in values.items()
        if op == "move_port"
    ]
    lanes = values[("bundle_order", "n2->s1__exit_right")]
    edits = [
        *port_moves,
        BundleOrderEdit("n2->s1__exit_right", lanes, tuple(reversed(lanes))),
    ]
    assert any(e.target == "__junction_s1__exit_right" for e in port_moves)

    moved = _engine(_with_upstream_section(FORK_MAP))
    edited, report = rebase_and_apply(moved, edits)

    assert report.skipped == ()
    new_values = engine_values(moved)
    for edit in port_moves:
        x, y = new_values[("move_port", edit.target)]
        assert points_close(
            (
                edited.graph.stations[edit.target].x,
                edited.graph.stations[edit.target].y,
            ),
            (x, y + 10),
        )
    members = edited.bundles["n2->s1__exit_right"]
    assert lane_order(edited.route_polylines, members) == tuple(reversed(lanes))


def test_a_lane_order_keeps_its_lines_order_when_a_line_joins_the_bundle(
    engine_plan,
):
    lanes = engine_values(engine_plan)[("bundle_order", "n1->n2")]
    flipped = tuple(reversed(lanes))
    joined = MAP.replace(
        "%%metro line: b | B | #0000ff\n",
        "%%metro line: b | B | #0000ff\n%%metro line: c | C | #00ff00\n",
    ).replace("n1 -->|a,b| n2", "n1 -->|a,b,c| n2")
    moved = _engine(joined)
    engine_lanes = engine_values(moved)[("bundle_order", "n1->n2")]

    edited, report = rebase_and_apply(
        moved, [BundleOrderEdit("n1->n2", lanes, flipped)]
    )

    assert report.skipped == ()
    result = lane_order(edited.route_polylines, edited.bundles["n1->n2"])
    assert [line for line in result if line != "c"] == list(flipped)
    assert result.index("c") == engine_lanes.index("c")


@pytest.mark.parametrize(
    ("engine", "wanted", "merged"),
    [
        (("a", "b"), ("b", "a"), ("b", "a")),
        (("a", "c", "b"), ("b", "a"), ("b", "c", "a")),
        (("a", "b"), ("c", "b", "a"), ("b", "a")),
        (("a", "b"), ("c", "a"), ("a", "b")),
    ],
)
def test_merged_lane_order_reorders_only_the_lines_both_orders_share(
    engine, wanted, merged
):
    assert _merged_lane_order(engine, wanted) == merged


TOPOLOGIES = EXAMPLES / "topologies"


def _fixture_plan(name):
    graph = prepare_graph((TOPOLOGIES / name).read_text())
    return editable_engine_plan(graph, resolve_theme(graph, None))


@pytest.mark.parametrize(
    "name",
    [
        "convergent_offrow_exit_climb.mmd",
        "junction_entry_lane_step.mmd",
        "complex_multipath.mmd",
        "same_destination_vertical_convergence.mmd",
        "target_lane_transition.mmd",
    ],
)
def test_an_edit_elsewhere_leaves_every_route_where_the_engine_drew_it(name):
    plan = _fixture_plan(name)
    legend = snapshot_geometry(plan)["legends"].get("legend")
    gesture = (
        {"op": "move_legend", "legend": "legend", "after": [5, 5]}
        if legend
        else {"op": "fit_canvas", "canvas": "canvas"}
    )
    result = render_editable(plan, [], [gesture])
    engine = snapshot_geometry(plan)["routes"]
    for rid, route in result["geometry"]["routes"].items():
        assert _flat(route["points"]) == pytest.approx(_flat(engine[rid]["points"])), (
            rid
        )


def _boxes_crossed(geometry, rid):
    """The section boxes route *rid*'s interior runs pass through."""
    points = geometry["routes"][rid]["points"]
    crossed = set()
    for (ax, ay), (bx, by) in zip(points[1:-2], points[2:-1]):
        for sid, sec in geometry["sections"].items():
            b = sec["bbox"]
            if (
                min(ax, bx) < b["x"] + b["w"]
                and max(ax, bx) > b["x"]
                and min(ay, by) < b["y"] + b["h"]
                and max(ay, by) > b["y"]
            ):
                crossed.add(sid)
    return crossed


@pytest.mark.parametrize("name", ORIENTATIONS)
def test_a_box_grown_over_a_corridor_pushes_the_corridor_out(name):
    plan = _fixture_plan("around_section_below.mmd")
    geo = snapshot_geometry(plan)
    rid = "__junction_source__exit_right->target__entry_left:a"
    corridor_y = geo["routes"][rid]["points"][2][1]
    target = geo["sections"]["target"]["bbox"]
    grown = {**target, "h": corridor_y - target["y"] + 4}
    result = render_editable(
        plan, [], [{"op": "section_bbox", "section": "target", "after": grown}]
    )
    assert not _boxes_crossed(result["geometry"], rid)
    assert not result["rule_warnings"]


def test_dragging_the_run_off_a_fork_junction_leaves_the_junction_in_place():
    plan = _fixture_plan("around_section_below.mmd")
    junction = "__junction_source__exit_right"
    before = snapshot_geometry(plan)
    result = render_editable(
        plan,
        [],
        [
            {
                "op": "shift_segment",
                "route": f"{junction}->target__entry_left:a",
                "index": 0,
                "offset": [0, 60],
            }
        ],
    )
    nodes = {**before["ports"], **before["junctions"]}
    drawn = {**result["geometry"]["ports"], **result["geometry"]["junctions"]}
    assert (drawn[junction]["x"], drawn[junction]["y"]) == (
        nodes[junction]["x"],
        nodes[junction]["y"],
    )
    for rid, route in result["geometry"]["routes"].items():
        if rid.endswith(f"->{junction}:a") or rid.endswith(f"->{junction}:b"):
            assert route["points"] == before["routes"][rid]["points"]


def test_a_dragged_bundle_keeps_its_lane_order_through_every_turn():
    plan = _fixture_plan("around_section_below.mmd")
    lanes = [
        rid
        for rid in snapshot_geometry(plan)["routes"]
        if rid.startswith("__junction_source__exit_right->target__entry_left:")
    ]
    grabbed = lanes[0]
    result = render_editable(
        plan,
        [],
        [{"op": "shift_segment", "route": grabbed, "index": 2, "offset": [0, -500]}],
    )
    assert not result["gesture_errors"]
    routes = result["geometry"]["routes"]
    base = routes[grabbed]["points"]
    for other in lanes[1:]:
        lane = routes[other]["points"]
        offset = lateral_offset(base, lane)
        inner = offset_polyline(base, offset)[1:-1]
        assert _flat(lane[1:-1]) == pytest.approx(_flat(inner))


def test_a_step_off_a_fixed_end_between_sections_is_a_riser():
    pts = [(0.0, 0.0), (300.0, 0.0)]
    with map_style(30.0, (60.0, 60.0)), route_style(True):
        shifted = shifted_segment(pts, 0, (0.0, -200.0), (False, True))
    assert shifted is not None
    assert all(
        abs(a[0] - b[0]) < 0.01 or abs(a[1] - b[1]) < 0.01
        for a, b in zip(shifted, shifted[1:])
    )


@pytest.mark.parametrize("name", ORIENTATIONS)
def test_a_run_dragged_past_its_corners_turns_its_risers_round(name):
    turn = ORIENTATIONS[name]
    u = [turn(p) for p in [(0.0, 0.0), (20.0, 0.0), (20.0, -100.0), (200.0, -100.0)]]
    u.append(turn((200.0, 0.0)))
    u.append(turn((220.0, 0.0)))
    off = turn((0.0, 150.0))
    shifted = shifted_segment(u, 2, off, (False, False))
    expected = [(0.0, 0.0), (20.0, 0.0), (20.0, 50.0), (200.0, 50.0), (200.0, 0.0)]
    assert shifted is not None
    assert _flat(shifted) == pytest.approx(
        _flat([turn(p) for p in [*expected, (220.0, 0.0)]])
    )
