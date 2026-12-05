"""Hand-edit changesets: canonical form, application to a render plan, CLI."""

import json
import math
import re
from pathlib import Path

import jsonschema
import pytest
from click.testing import CliRunner
from layout_validator import _segments_cross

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
    LabelSideEdit,
    MovePortEdit,
    MoveStationEdit,
    RouteShapeEdit,
    SectionBboxEdit,
    apply_edits,
    canonicalize,
    compact_edits,
    edit_from_json,
    edit_to_json,
    edits_schema,
    fold_edit,
    snapshot_geometry,
)
from nf_metro.edits.apply import (
    _merged_lane_order,
    _slid_corner,
    moved_endpoint,
    rebase_and_apply,
)
from nf_metro.edits.check import check_edits, polyline_distance
from nf_metro.edits.geometry import engine_values, label_side, lane_order
from nf_metro.edits.model import points_close
from nf_metro.edits.rules import (
    MIN_TURN_ROOM,
    is_octilinear,
    lateral_offset,
    map_style,
    normalize,
    offset_polyline,
    route_style,
    shifted_segment,
)
from nf_metro.edits.sides import (
    FLOW,
    OUTWARD,
    nearest_side,
    onto_side,
    polyline_hits_boxes,
    right_of,
)
from nf_metro.layout.constants import (
    CURVE_RADIUS,
    DIAGONAL_RUN,
    EDGE_TO_BUNDLE_CLEARANCE,
)
from nf_metro.parser.model import PortSide
from nf_metro.render.plan import bundle_members, route_ids
from nf_metro.render.svg import (
    _icon_obstacles_by_station,
    _station_marker_extent,
    build_render_plan,
    emit_render_plan,
    render_svg,
)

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
        LabelSideEdit("n", "below", "above"),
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


@pytest.mark.parametrize("apply", [apply_edits, rebase_and_apply])
def test_flipping_a_label_mirrors_it_about_the_marker(plan, geo, apply):
    side = geo["stations"]["n2"]["label_side"]
    other = "above" if side == "below" else "below"
    edited, report = apply(plan, [LabelSideEdit("n2", side, other)])
    assert not report.skipped
    assert snapshot_geometry(edited)["stations"]["n2"]["label_side"] == other
    before = next(lb for lb in plan.labels if lb.station_id == "n2")
    after = next(lb for lb in edited.labels if lb.station_id == "n2")
    _, _, top, bottom = _station_marker_extent(
        plan.graph.stations["n2"], plan.graph, plan.theme, plan.station_offsets
    )
    gap = {"above": top - before.y, "below": before.y - bottom}[side]
    assert after.x == pytest.approx(before.x)
    assert {"above": top - after.y, "below": after.y - bottom}[other] == (
        pytest.approx(gap)
    )


def test_label_side_is_refused_for_an_unknown_side():
    with pytest.raises(EditsFormatError):
        edit_from_json(
            {"op": "label_side", "station": "n2", "before": "below", "after": "left"}
        )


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


STRETCHED_BOXES_MAP = """\
%%metro title: nf-core/methylseq
%%metro file: fastq_in | FASTQ
%%metro file: report_out | HTML | MultiQC
%%metro line: bismark | Bismark (bisulfite, EM-seq, 5-Base, TAPS) | #e6007e
%%metro line: bwa | bwa-meth or bwa-mem3 (bisulfite, EM-seq) | #1f3a93
%%metro line: taps | TAPS or 5-Base + rastair or rastair 2 | #29b6f6
%%metro x_spacing: 135
%%metro y_spacing: 70
%%metro font_scale: 1.25
%%metro stroke_scale: 1.5
%%metro section_x_gap: 391
%%metro grid: preprocessing | 0,0
%%metro grid: alignment | 1,0
%%metro grid: postprocessing | 0,1,1,2
%%metro grid: final_qc | 0,2,1,2
graph LR
    subgraph preprocessing [Pre-processing]
        fastq_in[ ]
        cat_fastq[cat fastq]
        umi_extract[fgumi extract\\nUMIs]
        trimgalore[Trim Galore\\nraw and trimmed FastQC]
        fastq_in -->|bismark,bwa,taps| cat_fastq
        cat_fastq -->|bismark,bwa,taps| umi_extract
        umi_extract -->|bismark,bwa,taps| trimgalore
    end
    subgraph alignment [Alignment and deduplication]
        bismark_align[Bismark align\\nBowtie 2, HISAT2\\nor bwa-mem3]
        bwameth_align[bwa-meth align\\nCPU or GPU]
        bwamem3_align[bwa-mem3 align\\nor fgumi runall (UMIs)]
        bwamem_align[bwa-mem align\\nCPU or GPU]
        controls[Spike-in\\ncontrols]
        bismark_dedup[Bismark\\ndeduplicate\\nUMI-aware]
        bismark_align -->|bismark| controls
        controls -->|bismark| bismark_dedup
    end
    subgraph postprocessing [Post-processing and methylation calling]
        samtools[Samtools\\nsort, index]
        _bismark_gap[ ]
        markdup[Picard MarkDuplicates\\nor fgumi dedup]
        bismark_extract[Bismark\\nmethylation extractor]
        methyldackel[MethylDackel\\nextract, M-bias]
        rastair[rastair or rastair 2\\nM-bias, call]
        methylsieve[methylsieve\\nconversion QC]
        c2c[Bismark\\ncoverage2cytosine]
        bismark_report[Bismark\\nreport and summary]
        meth_summary[Methylation\\nsummary]
        targeted[Targeted\\nsequencing\\npanels]
        methurator[methurator]
        _taps_methurator[ ]
        samtools -->|bismark| _bismark_gap
        _bismark_gap -->|bismark| bismark_extract
        samtools -->|bwa,taps| markdup
        markdup -->|bwa| methyldackel
        markdup -->|taps| rastair
        rastair -->|taps| methylsieve
        bismark_extract -->|bismark| c2c
        c2c -->|bismark| bismark_report
        bismark_report -->|bismark| meth_summary
        methyldackel -->|bwa| meth_summary
        methylsieve -->|taps| meth_summary
        meth_summary -->|bismark,bwa,taps| targeted
        targeted -->|bismark,bwa| methurator
        targeted -->|taps| _taps_methurator
    end
    subgraph final_qc [Final QC]
        preseq[Preseq]
        qualimap[Qualimap]
        riker[riker]
        multiqc[MultiQC]
        report_out[ ]
        preseq -->|bismark,bwa,taps| qualimap
        qualimap -->|bismark,bwa,taps| riker
        riker -->|bismark,bwa,taps| multiqc
        multiqc -->|bismark,bwa,taps| report_out
    end
    trimgalore -->|bismark| bismark_align
    trimgalore -->|bwa,taps| bwameth_align
    trimgalore -->|bwa,taps| bwamem3_align
    trimgalore -->|taps| bwamem_align
    bismark_dedup -->|bismark| samtools
    bwameth_align -->|bwa,taps| samtools
    bwamem3_align -->|bwa,taps| samtools
    bwamem_align -->|taps| samtools
    methurator -->|bismark,bwa| preseq
    _taps_methurator -->|taps| preseq
"""


def test_fitting_an_engine_box_keeps_inside_it_and_round_its_file_icons():
    plan = _engine(STRETCHED_BOXES_MAP)
    icons = _icon_obstacles_by_station(plan.graph, plan.theme, plan.station_offsets)
    for sid, section in plan.graph.sections.items():
        edits = fold_edit(plan, (), {"op": "fit_section", "section": sid})
        fitted = next(
            (e.after for e in edits if e.op == "section_bbox"),
            Box.of_section(section),
        )
        assert fitted.x >= section.bbox_x - 1
        assert fitted.x + fitted.w <= section.bbox_x + section.bbox_w + 1
        for station_id, (x0, _, x1, _) in icons.items():
            if plan.graph.stations[station_id].section_id == sid:
                assert fitted.x < x0 and x1 < fitted.x + fitted.w


def test_dragging_a_box_edge_carries_the_ports_on_it_even_hand_placed_ones(plan):
    edits = fold_edit(
        plan, (), {"op": "move_port", "port": "s2__entry_left", "after": [300, 130]}
    )
    for gesture in (
        {
            "op": "section_bbox",
            "section": "s2",
            "after": {"x": 280, "y": 70, "w": 180, "h": 100},
        },
        {
            "op": "section_bbox",
            "section": "s1",
            "after": {"x": 30, "y": 70, "w": 235, "h": 100},
        },
    ):
        edits = fold_edit(plan, edits, gesture)
    edited, report = apply_edits(plan, edits)
    assert not report.skipped
    stations = edited.graph.stations
    assert (stations["s2__entry_left"].x, stations["s2__entry_left"].y) == (280, 130)
    assert stations["s1__exit_right"].x == 265
    for i, route in enumerate(edited.routes):
        if route.is_inter_section:
            points = edited.route_polylines[i]
            assert points[0][0] == 265 and points[-1][0] == 280


def test_compacting_drops_only_edits_the_rest_already_draw(plan):
    moved = fold_edit(
        plan, (), {"op": "move_station", "station": "n2", "after": [150, 150]}
    )
    edited, _ = apply_edits(plan, moved)
    ids = route_ids(edited.routes)
    redundant = [
        edit_from_json(
            {
                "op": "route_shape",
                "route": rid,
                "before": [list(p) for p in plan.route_polylines[i]],
                "after": [list(p) for p in edited.route_polylines[i]],
            }
        )
        for i, rid in enumerate(ids)
        if edited.route_polylines[i] != plan.route_polylines[i]
    ]
    assert redundant
    edits = canonicalize([*moved, *redundant])
    kept = compact_edits(plan, edits)
    assert [e.op for e in kept] == ["move_station"]
    assert snapshot_geometry(apply_edits(plan, kept)[0]) == snapshot_geometry(
        apply_edits(plan, edits)[0]
    )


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
    return _engine((TOPOLOGIES / name).read_text())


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


TB_BESIDE_LR_MAP = """\
%%metro line: a | A | #e6007e
%%metro line: b | B | #29b6f6
%%metro section_x_gap: 200
%%metro grid: one | 0,0
%%metro grid: two | 1,0
graph LR
    subgraph one [One]
        %%metro direction: TB
        p[p]
        q[q]
        r[r]
        p -->|a,b| q
        q -->|a,b| r
    end
    subgraph two [Two]
        s[s]
        t[t]
        s -->|a,b| t
    end
    r -->|a,b| s
"""


def test_a_box_moved_past_the_run_in_its_gap_pulls_the_run_back_into_the_gap():
    plan = _engine(TB_BESIDE_LR_MAP)
    geo = snapshot_geometry(plan)
    one, two = geo["sections"]["one"]["bbox"], geo["sections"]["two"]["bbox"]
    gap = (one["x"] + one["w"], one["x"] + one["w"] + 60)
    result = render_editable(
        plan,
        [],
        [{"op": "move_section", "section": "two", "after": [gap[1], two["y"]]}],
    )
    for line in ("a", "b"):
        points = result["geometry"]["routes"][
            f"one__exit_right->two__entry_left:{line}"
        ]["points"]
        assert gap[0] < points[1][0] == points[2][0] < gap[1], points
        assert points[2][0] < points[3][0], points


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


_TWO_LINES = """%%metro line: a | A | #e6007e
%%metro line: b | B | #29b6f6
"""

_PORT_SIDE_MAP = (
    _TWO_LINES
    + """%%metro grid: one | 0,0
%%metro grid: two | 0,1
graph LR
    subgraph one [One]
        p[p]
        q[q]
        r[r]
        p -->|a,b| q
        q -->|a,b| r
    end
    subgraph two [Two]
        %%metro direction: TB
        u[u]
        v[v]
        u -->|a,b| v
    end
    r -->|a,b| u
"""
)


def test_a_port_dragged_onto_another_side_leaves_perpendicular_to_it():
    plan = _engine(_PORT_SIDE_MAP)
    before = snapshot_geometry(plan)
    pid = "one__exit_bottom"
    box = before["sections"]["one"]["bbox"]
    right = box["x"] + box["w"]
    outer = {rid: r for rid, r in before["routes"].items() if r["source"] == pid}
    old_order = sorted(outer, key=lambda rid: -outer[rid]["points"][0][0])

    res = render_editable(
        plan,
        [],
        [{"op": "move_port", "port": pid, "after": [right, box["y"] + box["h"] / 2]}],
    )
    assert res["rule_warnings"] == []
    routes = res["geometry"]["routes"]
    for r in routes.values():
        if r["target"] == pid:
            (ax, ay), (bx, by) = r["points"][-2:]
            assert ay == pytest.approx(by) and ax < bx == pytest.approx(right)
    for rid in outer:
        pts = routes[rid]["points"]
        assert pts[0][0] == pytest.approx(right)
        assert pts[0][1] == pytest.approx(pts[1][1])
        assert pts[1][0] > right
    new_order = sorted(outer, key=lambda rid: routes[rid]["points"][0][1])
    assert new_order == old_order


_THREE_ROW_EXIT_MAP = """\
%%metro line: a | A | #e6007e
%%metro line: b | B | #1f3a93
%%metro line: c | C | #29b6f6
%%metro permissive: true
%%metro grid: one | 0,0
%%metro grid: two | 0,1
graph LR
    subgraph one [One]
        s[s]
        p1[p1]
        q1[q1]
        q2[q2]
        r1[r1]
        r2[r2]
        s -->|a| p1
        s -->|b| q1
        s -->|c| r1
        q1 -->|b| q2
        r1 -->|c| r2
    end
    subgraph two [Two]
        %%metro direction: TB
        u[u]
        v[v]
        u -->|a,b,c| v
    end
    p1 -->|a| u
    q2 -->|b| u
    r2 -->|c| u
"""


SIDE_BY_SIDE_MAP = """\
%%metro line: a | A | #e6007e
%%metro line: b | B | #29b6f6
%%metro grid: one | 0,0
%%metro grid: two | 1,0
graph LR
    subgraph one [One]
        p[p]
        q[q]
        p -->|a,b| q
    end
    subgraph two [Two]
        s[s]
        t[t]
        s -->|a,b| t
    end
    q -->|a,b| s
"""


def _below_one(extra=()):
    plan = _engine(SIDE_BY_SIDE_MAP)
    one = snapshot_geometry(plan)["sections"]["one"]["bbox"]
    move = {
        "op": "move_section",
        "section": "two",
        "after": [one["x"], one["y"] + one["h"] + 80],
    }
    return render_editable(plan, [], [*extra, move])


def test_a_section_moved_under_its_feeder_turns_the_ports_between_them_to_face():
    result = _below_one()
    geo = result["geometry"]
    assert geo["ports"]["one__exit_right"]["side"] == "bottom"
    assert geo["ports"]["two__entry_left"]["side"] == "top"
    boxes = [geo["sections"][sid]["bbox"] for sid in ("one", "two")]
    for line in ("a", "b"):
        points = geo["routes"][f"one__exit_right->two__entry_left:{line}"]["points"]
        assert len(points) == 2 or len(points) == 4, points
        for (ax, ay), (bx, by) in zip(points, points[1:]):
            for b in boxes:
                inside = (
                    min(ax, bx) < b["x"] + b["w"] - 1
                    and max(ax, bx) > b["x"] + 1
                    and min(ay, by) < b["y"] + b["h"] - 1
                    and max(ay, by) > b["y"] + 1
                )
                assert not inside, (line, points, b)
    assert not result["rule_warnings"]
    edited, _ = apply_edits(
        _engine(SIDE_BY_SIDE_MAP), [edit_from_json(e) for e in result["edits"]]
    )
    titles = [
        Box(a, b, c - a, d - b)
        for a, b, c, d in (h.keepout for h in edited.header_placements.values())
    ]
    assert not any(polyline_hits_boxes(p, titles) for p in edited.route_polylines)


def test_a_port_the_user_placed_keeps_its_side_when_its_section_moves():
    plan = _engine(SIDE_BY_SIDE_MAP)
    port = snapshot_geometry(plan)["ports"]["one__exit_right"]
    nudge = {
        "op": "move_port",
        "port": "one__exit_right",
        "after": [port["x"], port["y"] + 6],
    }
    result = _below_one([nudge])
    assert result["geometry"]["ports"]["one__exit_right"]["side"] == "right"


def test_feeders_from_three_rows_reach_a_resided_port_square_or_at_45_degrees():
    plan = _engine(_THREE_ROW_EXIT_MAP)
    box = snapshot_geometry(plan)["sections"]["one"]["bbox"]
    wide = {**box, "w": box["w"] + 120}
    right = wide["x"] + wide["w"]
    res = render_editable(
        plan,
        [
            {
                "op": "section_bbox",
                "section": "one",
                "before": box,
                "after": wide,
            }
        ],
        [
            {
                "op": "move_port",
                "port": "one__exit_bottom",
                "after": [right, box["y"] + box["h"] / 2],
            }
        ],
    )
    assert res["rule_warnings"] == []
    feeders = {
        r["line"]: r["points"]
        for r in res["geometry"]["routes"].values()
        if r["target"] == "one__exit_bottom"
    }
    assert set(feeders) == {"a", "b", "c"}
    for line, pts in feeders.items():
        assert all(is_octilinear(a, b) for a, b in zip(pts, pts[1:])), (line, pts)
        (ax, ay), (bx, by) = pts[-2:]
        assert ay == pytest.approx(by) and bx == pytest.approx(right)
        if len(pts) > 2:
            assert bx - ax >= 2 * CURVE_RADIUS, (line, pts)
    assert any(
        abs(abs(b[0] - a[0]) - abs(b[1] - a[1])) < 0.01 and abs(b[0] - a[0]) > 1
        for a, b in zip(feeders["a"], feeders["a"][1:])
    ), feeders["a"]
    assert [feeders[k][-1][1] for k in "abc"] == sorted(
        feeders[k][-1][1] for k in "abc"
    )


_TURN_MAP = (
    _TWO_LINES
    + """graph LR
    subgraph zero [Zero]
        z1[z1]
        z2[z2]
        z1 -->|a,b| z2
    end
    subgraph one [One]
        p[p]
        q[q]
        r[r]
        s[s]
        t[t]
        p -->|a,b| q
        q -->|a| r
        q -->|b| s
        r -->|a| t
        s -->|b| t
    end
    z2 -->|a,b| p
"""
)


def _section_layout(geo, section):
    nodes = {
        k
        for kind in ("stations", "junctions", "ports")
        for k, v in geo[kind].items()
        if v["section"] == section
    }
    return {
        "direction": geo["sections"][section]["direction"],
        **{
            kind: {k: v for k, v in geo[kind].items() if k in nodes}
            for kind in ("stations", "junctions", "ports")
        },
        "routes": {
            k: v
            for k, v in geo["routes"].items()
            if v["source"] in nodes and v["target"] in nodes
        },
    }


def test_a_section_turned_lr_to_tb_keeps_its_drawn_layout_turned():
    old = snapshot_geometry(_engine(_TURN_MAP))
    layout = _section_layout(old, "one")
    turned_src = _with_direction(_TURN_MAP, "one", "TB")
    res = render_editable(
        _engine(turned_src),
        [],
        [{"op": "reorient_section", "section": "one", "layout": layout}],
    )
    assert res["rule_warnings"] == [] and res["skipped"] == []
    geo = res["geometry"]
    stations = {k: v for k, v in geo["stations"].items() if v["section"] == "one"}

    rows: dict[float, set[str]] = {}
    for k in stations:
        rows.setdefault(round(old["stations"][k]["y"]), set()).add(k)
    for row in rows.values():
        tracks: dict[str, set[int]] = {}
        for r in geo["routes"].values():
            for node, (x, _) in (
                (r["source"], r["points"][0]),
                (r["target"], r["points"][-1]),
            ):
                if node in row:
                    tracks.setdefault(r["line"], set()).add(round(x))
        assert tracks and all(len(xs) == 1 for xs in tracks.values()), tracks
    order = sorted(stations, key=lambda k: old["stations"][k]["x"])
    ys = [
        stations[k]["y"] for k in order if k in rows[round(old["stations"]["p"]["y"])]
    ]
    assert ys == sorted(ys)

    for r in geo["routes"].values():
        for x, y in r["points"][1:-1]:
            for s in stations.values():
                assert abs(x - s["x"]) > 6 or abs(y - s["y"]) > 6

    entry = next(k for k, v in geo["ports"].items() if v["section"] == "one")
    ends = {}
    for r in geo["routes"].values():
        if r["target"] == entry:
            ends.setdefault(r["line"], []).append(r["points"][-1])
        if r["source"] == entry:
            ends.setdefault(r["line"], []).append(r["points"][0])
    assert set(ends) == {"a", "b"}
    for line, (a, b) in ends.items():
        assert points_close(a, b), line


def test_a_turned_section_keeps_a_turns_room_between_its_bends_and_stations():
    wide = _TURN_MAP.replace(
        "graph LR", "%%metro x_spacing: 140\n%%metro y_spacing: 40\ngraph LR"
    )
    old = snapshot_geometry(_engine(wide))
    turned = _engine(_with_direction(wide, "one", "TB"))
    res = render_editable(
        turned,
        [],
        [
            {
                "op": "reorient_section",
                "section": "one",
                "layout": _section_layout(old, "one"),
            }
        ],
    )
    assert res["rule_warnings"] == []
    floor = 2 * CURVE_RADIUS + turned.theme.station_radius
    stations = {k for k, v in old["stations"].items() if v["section"] == "one"}

    def gaps(routes):
        out = {}
        for rid, r in routes.items():
            pts = r["points"]
            if len(pts) < 3:
                continue
            for node, end, bend in (
                (r["source"], pts[0], pts[1]),
                (r["target"], pts[-1], pts[-2]),
            ):
                if node in stations:
                    out[rid, node] = math.dist(end, bend)
        return out

    before, after = gaps(old["routes"]), gaps(res["geometry"]["routes"])
    assert before
    for key, was in before.items():
        assert after[key] >= min(was, floor) - 0.01, (key, was, after[key])


def test_a_turned_station_meets_its_lines_on_its_own_lanes_in_the_turned_order():
    wide = _TURN_MAP.replace(
        "graph LR", "%%metro x_spacing: 140\n%%metro y_spacing: 40\ngraph LR"
    )
    old = snapshot_geometry(_engine(wide))
    turned = _engine(_with_direction(wide, "one", "TB"))
    res = render_editable(
        turned,
        [],
        [
            {
                "op": "reorient_section",
                "section": "one",
                "layout": _section_layout(old, "one"),
            }
        ],
    )
    out, _ = rebase_and_apply(turned, [edit_from_json(e) for e in res["edits"]])
    old_right, new_right = right_of(FLOW["LR"]), right_of(FLOW["TB"])

    def places(routes, at, right):
        found = {}
        for line, source, target, pts in routes:
            for node, end in ((source, pts[0]), (target, pts[-1])):
                if node in at:
                    off = (end[0] - at[node][0], end[1] - at[node][1])
                    found.setdefault(node, {}).setdefault(line, set()).add(
                        round(off[0] * right[0] + off[1] * right[1], 2)
                    )
        return found

    stations = {
        k: (v["x"], v["y"]) for k, v in old["stations"].items() if v["section"] == "one"
    }
    was = places(
        [
            (r["line"], r["source"], r["target"], r["points"])
            for r in old["routes"].values()
        ],
        stations,
        old_right,
    )

    def drawn(plan):
        return places(
            [
                (r.line_id, r.edge.source, r.edge.target, pts)
                for r, pts in zip(plan.routes, plan.route_polylines, strict=True)
            ],
            {k: (plan.graph.stations[k].x, plan.graph.stations[k].y) for k in stations},
            new_right,
        )

    lanes, now = drawn(turned), drawn(out)
    for sid in stations:
        at = {line: v.pop() for line, v in now[sid].items() if len(v) == 1}
        assert set(at) == set(lanes[sid]), (sid, now[sid])
        marker = sorted(v for vs in lanes[sid].values() for v in vs)
        assert sorted(at.values()) == pytest.approx(marker), (sid, at, lanes[sid])
        old_order = sorted(was[sid], key=lambda line: min(was[sid][line]))
        assert sorted(at, key=at.__getitem__) == old_order, (sid, at)


_FANNED_ENTRY_MAP = (
    _TWO_LINES
    + """%%metro grid: one | 0,0
%%metro grid: two | 1,0
graph LR
    subgraph one [One]
        p[p]
        q[q]
        p -->|a,b| q
    end
    subgraph two [Two]
        s[s]
        t[t]
        u[u]
        s -->|a| u
        t -->|b| u
    end
    q -->|a| s
    q -->|b| t
"""
)


def _line_crossings(routes):
    found = []
    items = list(routes.items())
    for n, (rid, r) in enumerate(items):
        for oid, o in items[n + 1 :]:
            if r["line"] == o["line"]:
                continue
            for p, q in zip(r["points"], r["points"][1:]):
                for u, v in zip(o["points"], o["points"][1:]):
                    if _segments_cross(p, q, u, v) is not None:
                        found.append((rid, oid, p, q, u, v))
    return found


def test_a_pinned_entry_reached_round_a_turned_exit_keeps_its_lane_order():
    plan = _engine(_FANNED_ENTRY_MAP)
    geo = snapshot_geometry(plan)
    one, two = geo["sections"]["one"]["bbox"], geo["sections"]["two"]["bbox"]
    dx, dy = one["x"] - two["x"], one["y"] + one["h"] + 80 - two["y"]
    entry = geo["ports"]["two__entry_left"]
    res = render_editable(
        plan,
        [
            {
                "op": "move_section",
                "section": "two",
                "before": [two["x"], two["y"]],
                "after": [two["x"] + dx, two["y"] + dy],
            },
            {
                "op": "move_port",
                "port": "two__entry_left",
                "before": [entry["x"], entry["y"]],
                "after": [entry["x"] + dx, entry["y"] + dy + 10],
            },
        ],
        [],
    )
    routes = res["geometry"]["routes"]
    assert res["geometry"]["ports"]["one__exit_right"]["side"] == "bottom"
    assert not _line_crossings(routes)
    for line in ("a", "b"):
        (ax, ay), (bx, by) = routes[f"one__exit_right->two__entry_left:{line}"][
            "points"
        ][-2:]
        assert bx > ax and ay == pytest.approx(by)


def _stations_off_their_lanes(out, section):
    """Stations of *section* whose marker centre misses their lanes' centre."""
    graph = out.graph
    off = {}
    for sid, st in graph.stations.items():
        if st.section_id != section or st.is_port or not graph.station_lines(sid):
            continue
        across = 0 if graph.sections[section].direction in ("TB", "BT") else 1
        ends = [
            (pts[0] if r.edge.source == sid else pts[-1])[across]
            for r, pts in zip(out.routes, out.route_polylines, strict=True)
            if sid in (r.edge.source, r.edge.target)
        ]
        offsets = [
            out.station_offsets.get((sid, k), 0.0) for k in graph.station_lines(sid)
        ]
        marker = (st.x, st.y)[across] + (min(offsets) + max(offsets)) / 2
        lanes = (min(ends) + max(ends)) / 2
        if abs(marker - lanes) > 0.5:
            off[sid] = lanes - marker
    return off


def test_a_section_turned_lr_to_rl_keeps_its_stations_on_their_lanes():
    old = snapshot_geometry(_engine(STRETCHED_BOXES_MAP))
    layout = {
        **_section_layout(old, "final_qc"),
        "routes": {
            k: v
            for k, v in old["routes"].items()
            if old["stations"]
            .get(v["source"], old["ports"].get(v["source"], {}))
            .get("section")
            == "final_qc"
            and old["stations"]
            .get(v["target"], old["ports"].get(v["target"], {}))
            .get("section")
            == "final_qc"
        },
    }
    turned = _engine(_with_direction(STRETCHED_BOXES_MAP, "final_qc", "RL"))
    assert not _stations_off_their_lanes(turned, "final_qc")
    res = render_editable(
        turned,
        [],
        [{"op": "reorient_section", "section": "final_qc", "layout": layout}],
    )
    assert res["skipped"] == [] and res["rule_warnings"] == []
    out, _ = rebase_and_apply(turned, [edit_from_json(e) for e in res["edits"]])
    assert not _stations_off_their_lanes(out, "final_qc")
    seats = {
        e["station"]: e["after"] for e in res["edits"] if e["op"] == "move_station"
    }
    for sid, (x, y) in seats.items():
        st = out.graph.stations[sid]
        assert (st.x, st.y) == pytest.approx((x, y)), sid


def test_stations_saved_off_their_lanes_sit_back_on_them():
    plan = _engine(_TURN_MAP)
    geo = snapshot_geometry(plan)
    lowered = ("one__entry_left->p:a", "one__entry_left->p:b", "p->q:a", "p->q:b")
    edits = [
        {
            "op": "move_station",
            "station": sid,
            "before": [geo["stations"][sid]["x"], geo["stations"][sid]["y"]],
            "after": [geo["stations"][sid]["x"], geo["stations"][sid]["y"] + 32],
        }
        for sid in ("p", "q")
    ] + [
        {
            "op": "route_shape",
            "route": rid,
            "before": geo["routes"][rid]["points"],
            "after": [[x, y + 20] for x, y in geo["routes"][rid]["points"]],
        }
        for rid in lowered
    ]
    out, _ = rebase_and_apply(plan, [edit_from_json(e) for e in edits])
    assert not _stations_off_their_lanes(out, "one")
    for sid in ("p", "q"):
        assert out.graph.stations[sid].y == pytest.approx(
            geo["stations"][sid]["y"] + 20
        )


def test_lanes_saved_along_a_ports_flow_leave_it_side_by_side():
    plan = _engine(SIDE_BY_SIDE_MAP)
    geo = snapshot_geometry(plan)
    port = geo["ports"]["one__exit_right"]
    rid = "one__exit_right->two__entry_left:b"
    engine = geo["routes"][rid]["points"]
    out, _ = rebase_and_apply(
        plan,
        [
            edit_from_json(
                {
                    "op": "route_shape",
                    "route": rid,
                    "before": engine,
                    "after": [
                        [port["x"] + 6, port["y"]],
                        [port["x"] + 6, engine[-1][1]],
                        engine[-1],
                    ],
                }
            )
        ],
    )
    ends = {}
    for r, pts in zip(out.routes, out.route_polylines, strict=True):
        if r.edge.source == "one__exit_right":
            ends.setdefault(r.line_id, []).append(pts[0])
            assert pts[1][0] > pts[0][0], (r.line_id, pts)
        if r.edge.target == "one__exit_right":
            ends.setdefault(r.line_id, []).append(pts[-1])
    for line, at in ends.items():
        assert len(at) == 2 and points_close(at[0], at[1]), (line, at)
        assert at[0][0] == pytest.approx(port["x"]), (line, at)
    assert abs(ends["a"][0][1] - ends["b"][0][1]) > 1


def _unformed_turns(points, radius=CURVE_RADIUS):
    """The legs of *points* too short for the turns at their ends to round."""

    def tangent(k):
        if k in (0, len(points) - 1):
            return 0.0
        a, b, c = points[k - 1], points[k], points[k + 1]
        u, v = (b[0] - a[0], b[1] - a[1]), (c[0] - b[0], c[1] - b[1])
        cos = (u[0] * v[0] + u[1] * v[1]) / (math.hypot(*u) * math.hypot(*v))
        return radius * math.tan(math.acos(max(-1.0, min(1.0, cos))) / 2)

    return [
        (points[k], points[k + 1])
        for k in range(len(points) - 1)
        if math.dist(points[k], points[k + 1]) < tangent(k) + tangent(k + 1) - 0.01
    ]


def _resided_port_faults(edited, pid):
    """What breaks the rules for the lines at port *pid* after a side change.

    Every line meets the side square at the port, at map angles, clear of the
    legend and every section title.  Outer lines leave outward and never
    cross their own box; inner lines arrive from inside with a turn's room
    and never double back.  A port across the flow keeps off its stations'
    rows.
    """
    graph = edited.graph
    port, station = graph.ports[pid], graph.stations[pid]
    box = Box.of_section(graph.sections[station.section_id])
    out = OUTWARD[port.side]
    axis = 0 if out[0] else 1
    keepouts = [
        Box(a, b, c - a, d - b)
        for a, b, c, d in (h.keepout for h in edited.header_placements.values())
    ]
    if edited.show_legend:
        keepouts.append(
            Box(edited.legend_x, edited.legend_y, edited.legend_w, edited.legend_h)
        )
    faults = []
    ends: dict[str, dict[bool, tuple]] = {}
    for route, pts in zip(edited.routes, edited.route_polylines, strict=True):
        if pid not in (route.edge.source, route.edge.target) or len(pts) < 2:
            continue
        rid = f"{route.edge.source}->{route.edge.target}:{route.line_id}"
        seq = list(pts) if route.edge.source == pid else list(reversed(pts))
        outer = route.is_inter_section
        ends.setdefault(route.line_id, {})[outer] = seq[0]
        leg = (seq[1][0] - seq[0][0], seq[1][1] - seq[0][1])
        if (
            abs(leg[1 - axis]) > 0.5
            or not all(is_octilinear(a, b) for a, b in zip(seq, seq[1:]))
            or polyline_hits_boxes(seq, keepouts)
            or (leg[0] * out[0] + leg[1] * out[1] > 0) != outer
        ):
            faults.append(("end leg, angles or keepouts", rid, seq))
        elif outer and polyline_hits_boxes(seq, [box]):
            faults.append(("outer line crosses its own box", rid, seq))
        elif not outer and (
            _unformed_turns(seq)
            or any(
                (b[0] - a[0]) * (c[0] - b[0]) + (b[1] - a[1]) * (c[1] - b[1]) < 0
                for a, b, c in zip(seq, seq[1:], seq[2:])
            )
        ):
            faults.append(("inner line turns short or doubles back", rid, seq))
    across = graph.sections[station.section_id].direction in ("LR", "RL")
    if across == (axis == 1):
        faults += [
            ("port level with a station", sid)
            for sid, st in graph.stations.items()
            if st.section_id == station.section_id
            and not (st.is_port or st.is_hidden)
            and abs((st.x, st.y)[1 - axis] - (station.x, station.y)[1 - axis]) < 10
        ]
    faults += [
        ("inner and outer lanes part at the port", line, at)
        for line, at in ends.items()
        if len(at) == 2 and not points_close(at[True], at[False])
    ]
    return faults


@pytest.mark.parametrize(
    ("name", "pid", "after"),
    [
        ("merge_trunk_out_of_range_section.mmd", "mid__exit_right", "left"),
        ("merge_trunk_out_of_range_section.mmd", "src_near__entry_left", "right"),
        ("merge_trunk_out_of_range_section.mmd", "mid__exit_right", (290, 70)),
        ("merge_trunk_out_of_range_section.mmd", "mid__exit_right", (290, 170)),
        ("stacked_multiline_left_exit_drop.mmd", "source__exit_left", "right"),
        ("tb_right_entry_stack.mmd", "upper__exit_bottom", "top"),
        ("lr_to_tb_top_drop_two_lines.mmd", "tgt_sec__entry_top", "bottom"),
        ("bt_exit_top_above_2line.mmd", "work__exit_top", "bottom"),
        ("bt_perp_left_entry_right_exit.mmd", "align__entry_left", "right"),
        ("bypass_gap2_rightward_overflow.mmd", "src_sec__exit_right", "bottom"),
        ("bypass_gap2_rightward_overflow.mmd", "src_sec__exit_right", (110, 177)),
        ("mixed_bundle_column.mmd", "sink__entry_left", "bottom"),
        ("mixed_bundle_column.mmd", "src__exit_right", "bottom"),
        ("top_entry_two_corridors_split_targets.mmd", "qc__exit_right", "top"),
    ],
)
def test_a_port_dragged_to_another_side_leads_its_lines_square_through_it(
    name, pid, after
):
    plan = _fixture_plan(name)
    box = Box.of_section(plan.graph.sections[plan.graph.stations[pid].section_id])
    if isinstance(after, str):
        middle = (box.x + box.w / 2, box.y + box.h / 2)
        after = onto_side(box, PortSide(after), middle)
    point = list(after)
    edits = fold_edit(plan, (), {"op": "move_port", "port": pid, "after": point})
    edited, report = apply_edits(plan, edits)
    assert edited.graph.ports[pid].side is nearest_side(box, point)
    assert _resided_port_faults(edited, pid) == []
    assert not report.warnings


def _with_direction(source, section, direction):
    """*source* with *section* laid out in *direction*."""
    head = f"subgraph {section} ["
    start = source.index(head)
    line_end = source.index("\n", start) + 1
    return (
        source[:line_end]
        + f"        %%metro direction: {direction}\n"
        + source[line_end:]
    )


def _turned(source, section, direction, gestures=()):
    """*source*'s drawing (after *gestures*) with *section* turned to *direction*."""
    old_plan = _engine(source)
    old_edits = ()
    for gesture in gestures:
        old_edits = fold_edit(old_plan, old_edits, gesture)
    old = snapshot_geometry(apply_edits(old_plan, old_edits)[0])
    plan = _engine(_with_direction(source, section, direction))
    edits = fold_edit(
        plan,
        old_edits,
        {
            "op": "reorient_section",
            "section": section,
            "layout": _section_layout(old, section),
        },
    )
    edited, report = apply_edits(plan, edits)
    return plan, edits, edited, report


def test_a_turned_section_keeps_its_box_off_the_corridor_beside_it():
    source = (TOPOLOGIES / "deep_linear.mmd").read_text()
    plan, _, edited, report = _turned(source, "sec1", "TB")
    assert not report.warnings
    engine = plan.route_polylines[
        plan.route_index["sec1__exit_right->sec2__entry_left:main"]
    ]
    corridor = engine[1][0]
    box = Box.of_section(edited.graph.sections["sec1"])
    assert box.x + box.w <= corridor - EDGE_TO_BUNDLE_CLEARANCE + 0.01
    for i, route in enumerate(edited.routes):
        if route.edge.source != "sec1__exit_right":
            continue
        pts = edited.route_polylines[i]
        assert all(math.dist(a, b) >= MIN_TURN_ROOM for a, b in zip(pts, pts[1:])), (
            route.line_id,
            pts,
        )
        assert pts[1][0] > pts[0][0], pts


def test_a_moved_section_stays_where_it_was_moved_when_turned():
    source = (TOPOLOGIES / "deep_linear.mmd").read_text()
    engine = _engine(source)
    box = Box.of_section(engine.graph.sections["sec1"])
    move = {"op": "move_section", "section": "sec1", "after": [box.x, box.y + 80]}
    _, _, still, _ = _turned(source, "sec1", "TB")
    _, _, moved, _ = _turned(source, "sec1", "TB", [move])
    a = Box.of_section(still.graph.sections["sec1"])
    b = Box.of_section(moved.graph.sections["sec1"])
    assert (b.x, b.y, b.w, b.h) == pytest.approx((a.x, a.y + 80, a.w, a.h), abs=1)
    for sid in ("s1a", "s1b"):
        s, m = still.graph.stations[sid], moved.graph.stations[sid]
        assert (m.x, m.y) == pytest.approx((s.x, s.y + 80), abs=1)


def test_a_skipped_edit_keeps_the_engine_canvas_and_survives_compaction(plan):
    skipped = MoveStationEdit("gone", (0.0, 0.0), (10.0, 10.0))
    edited, report = apply_edits(plan, [skipped])
    assert report.skipped
    assert compact_edits(plan, [skipped]) == (skipped,)
    assert (edited.svg_width, edited.svg_height) == (plan.svg_width, plan.svg_height)
    assert edited.canvas_origin == plan.canvas_origin
    rid = route_ids(plan.routes)[0]
    (ax, ay), (bx, by) = plan.route_polylines[0][:2]
    split = RouteShapeEdit(
        rid,
        tuple(plan.route_polylines[0]),
        ((ax, ay), ((ax + bx) / 2, (ay + by) / 2), *plan.route_polylines[0][1:]),
    )
    assert compact_edits(plan, [split]) == ()


def test_shrinking_a_box_past_its_ports_keeps_them_on_its_edges():
    plan = _fixture_plan("deep_linear.mmd")
    box = Box.of_section(plan.graph.sections["sec2"])
    shrunk = {"x": box.x, "y": box.y + 60, "w": box.w, "h": box.h - 60}
    edits = fold_edit(
        plan, (), {"op": "section_bbox", "section": "sec2", "after": shrunk}
    )
    edited, _ = apply_edits(plan, edits)
    for pid in ("sec2__entry_left", "sec2__exit_right"):
        st = edited.graph.stations[pid]
        assert shrunk["y"] < st.y < shrunk["y"] + shrunk["h"], (pid, st.y)
        assert st.x in (shrunk["x"], shrunk["x"] + shrunk["w"]), (pid, st.x)


@pytest.mark.parametrize(
    "source",
    [
        _with_direction(MAP, "s1", "TB"),
        _with_direction(MAP, "s1", "BT"),
        MAP.replace("graph LR", "%%metro label_angle: 45\ngraph LR"),
    ],
    ids=["TB", "BT", "angled"],
)
def test_a_label_not_hung_level_above_or_below_cannot_flip(source):
    plan = _engine(source)
    assert label_side(next(lb for lb in plan.labels if lb.station_id == "n2")) is None
    edit = LabelSideEdit("n2", "above", "below")
    edited, report = apply_edits(plan, [edit])
    assert [s.edit for s in report.skipped] == [edit]
    assert edited.labels == plan.labels


def test_a_corner_on_a_zero_length_leg_does_not_slide():
    assert _slid_corner((10.0, 5.0), (10.0, 5.0), 0, 4.0) is None
    assert _slid_corner((10.0, 5.0), (10.0, 5.0), 0, 4.0, 1.0) is None
