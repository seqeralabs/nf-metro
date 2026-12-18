"""A vertical-flow beside-pill label has its room from Stage 1.1 sizing.

Stage 1.1 fixes the side of every beside-pill label, away from a request
helper that skirts its station, and reserves the label's room there; a skirted
station's room is also clear of every column whose lines run through the
label's height.  The label pass then draws the label on that side and grows no
box.
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest
from conftest import lane_reach_param

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout import labels
from nf_metro.layout.bypass_requests import beside_label_side, skirted_stations
from nf_metro.layout.labels import LabelPlacement, _LabelCtx, label_text_width
from nf_metro.layout.phases import ports, single_section
from nf_metro.layout.phases.guards import PhaseInvariantError
from nf_metro.layout.phases.single_section import _reserve_beside_label_room
from nf_metro.parser.model import MetroGraph, Section, Station
from nf_metro.render import emit_render_plan, validate_render
from nf_metro.render.svg import build_render_plan
from nf_metro.render.validate import LABEL_STRIKE

ROOT = Path(__file__).parents[1]

# Each map has a label a request helper sends to the high-x side, away from
# the low-x side a label takes by default.
RIGHT_SENT = (
    "tests/data/corridor_cohort_witnesses/unpatched_mates_resized.mmd",
    "tests/fixtures/regressions/approach_order_shared_line_feeders.mmd",
)


@pytest.mark.parametrize(
    "path",
    [lane_reach_param(Path(p)) for p in RIGHT_SENT],
    ids=lambda p: Path(p).stem,
)
def test_a_recorded_side_label_grows_no_box_and_is_struck_by_nothing(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = ROOT / path
    graph = prepare_graph(source.read_text(), source_dir=str(source.parent))
    skirted = {
        sid
        for section_id in graph.sections
        for sid in skirted_stations(graph, section_id, graph.stations)
    }
    assert any(beside_label_side(graph, sid) == 1.0 for sid in skirted)
    grown: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    place = labels._place_tb_label

    def spy(ctx: _LabelCtx, station: Station) -> LabelPlacement:
        section = ctx.graph.sections[station.section_id or ""]
        before = (section.bbox_x, section.bbox_w)
        placed = place(ctx, station)
        after = (section.bbox_x, section.bbox_w)
        if after != before:
            grown.append((station.id, before, after))
        return placed

    monkeypatch.setattr(labels, "_place_tb_label", spy)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        plan = build_render_plan(graph, resolve_theme(graph))
    assert not grown
    strikes = [
        f.message
        for f in validate_render(emit_render_plan(plan))
        if f.kind == LABEL_STRIKE
    ]
    assert not strikes


_LABEL = "a_label_wider_than_the_column_pitch"


def _label_beside_a_column(
    column_y: float, out: float, monkeypatch: pytest.MonkeyPatch
) -> tuple[MetroGraph, Section]:
    """Station ``a`` at the origin, skirted by a request helper that sends its
    label to the *out* side of X, and an unlabelled column ``b`` 60 px out on
    that side at *column_y*."""
    graph = MetroGraph()
    section = Section(id="sec", name="Sec", direction="TB")
    section.bbox_x, section.bbox_y = -110.0, -50.0
    section.bbox_w, section.bbox_h = 220.0, 300.0
    graph.sections["sec"] = section
    for sid, label, x, y in (("a", _LABEL, 0.0, 0.0), ("b", "", 60.0 * out, column_y)):
        station = Station(id=sid, label=label, section_id="sec")
        station.x, station.y = x, y
        graph.add_station(station)
        section.station_ids.append(sid)
    graph._bypass_request_state.beside_label_sides["a"] = out
    monkeypatch.setattr(single_section, "skirted_stations", lambda *_: {"a"})
    return graph, section


@pytest.mark.parametrize("out", [1.0, -1.0], ids=["right", "left"])
def test_a_column_clear_of_the_label_height_keeps_its_place(
    out: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph, section = _label_beside_a_column(200.0, out, monkeypatch)
    _reserve_beside_label_room(graph, section, graph)
    a, b = graph.stations["a"], graph.stations["b"]
    assert out * (b.x - a.x) == pytest.approx(60.0)


@pytest.mark.parametrize("out", [1.0, -1.0], ids=["right", "left"])
def test_a_column_through_the_label_height_moves_clear_of_the_label(
    out: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph, section = _label_beside_a_column(0.0, out, monkeypatch)
    _reserve_beside_label_room(graph, section, graph)
    a, b = graph.stations["a"], graph.stations["b"]
    assert out * (b.x - a.x) > label_text_width(_LABEL)
    assert section.bbox_x <= min(a.x, b.x)
    assert max(a.x, b.x) <= section.bbox_x + section.bbox_w


def test_a_trunk_shifted_under_its_drop_keeps_its_stations_and_label_room() -> None:
    """Stage 3.4 moves ``sec2``'s trunk 142px right to sit under the exit X it
    drops from; the box the stations land in covers each of them with the
    label room on its recorded side."""
    source = ROOT / "tests/data/canvas_placement/f8401369.mmd"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(source.read_text(), source_dir=str(source.parent))
    section = graph.sections["sec2"]
    low, high = section.bbox_x, section.bbox_x + section.bbox_w
    for sid in section.station_ids:
        station = graph.stations[sid]
        if station.is_port or station.is_hidden:
            continue
        side = beside_label_side(graph, sid)
        assert side is not None, sid
        _reach, room = labels.beside_label_room(graph, section, station)
        reach_lo, reach_hi = sorted((station.x, station.x + side * room))
        assert low - 0.01 <= reach_lo and reach_hi <= high + 0.01, sid


@pytest.mark.parametrize(("neighbour_x", "raises"), [(150.0, False), (120.0, True)])
def test_a_trunk_shift_may_not_grow_into_a_neighbouring_column(
    neighbour_x: float, raises: bool
) -> None:
    graph = MetroGraph()
    for sid, col, x in (("grown", 0, 0.0), ("beside", 1, neighbour_x)):
        section = Section(id=sid, name=sid, grid_col=col)
        section.bbox_x, section.bbox_w, section.bbox_h = x, 100.0, 100.0
        graph.sections[sid] = section
    check = ports._require_clear_of_neighbour_columns
    if raises:
        with pytest.raises(PhaseInvariantError, match="neighbouring column"):
            check(graph, graph.sections["grown"])
    else:
        check(graph, graph.sections["grown"])


# Each map has a MARGIN loop whose lane lies beyond its vertical section's
# stations.
MARGIN_LOOP_LANES = (
    "examples/topologies/bt_entry_same_line_bypass_on_chain.mmd",
    "tests/data/canvas_placement/f8400937.mmd",
    "tests/data/gate_witnesses/f8500449.mmd",
    "tests/data/lane_plan_c9/later_part_crossing_bundle.mmd",
)


@pytest.mark.parametrize("path", MARGIN_LOOP_LANES, ids=lambda p: Path(p).stem)
def test_a_vertical_box_holds_its_margin_loop_lanes(path: str) -> None:
    source = ROOT / path
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(source.read_text(), source_dir=str(source.parent))
    outside = [
        (section.id, sid)
        for section in graph.sections.values()
        for sid in section.station_ids
        if graph.stations[sid].is_hidden
        and not (
            section.bbox_x - 0.5
            <= graph.stations[sid].x
            <= section.bbox_x + section.bbox_w + 0.5
        )
    ]
    assert outside == []
