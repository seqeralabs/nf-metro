"""A vertical-flow beside-pill label has its room from Stage 1.1 sizing.

Where a request helper skirts a station, Stage 1.1 records the side the
helper sits on and reserves room for the station's label on the other side,
clear of every column whose lines run through the label's height.  The label
pass then draws the label on that side and grows no box.
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout import labels
from nf_metro.layout.bypass_requests import beside_label_side
from nf_metro.layout.labels import LabelPlacement, _LabelCtx, label_text_width
from nf_metro.layout.phases.single_section import _reserve_beside_label_room
from nf_metro.parser.model import MetroGraph, Section, Station
from nf_metro.render import emit_render_plan, validate_render
from nf_metro.render.svg import build_render_plan
from nf_metro.render.validate import LABEL_STRIKE

ROOT = Path(__file__).parents[1]

# Each map has a label a request helper sends to the high-x side, where Stage
# 1.1's left-side rule alone leaves no room for it.
RIGHT_SENT = (
    "tests/data/corridor_cohort_witnesses/unpatched_mates_resized.mmd",
    "tests/fixtures/regressions/approach_order_shared_line_feeders.mmd",
)


@pytest.mark.parametrize("path", RIGHT_SENT, ids=lambda p: Path(p).stem)
def test_a_recorded_side_label_grows_no_box_and_is_struck_by_nothing(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = ROOT / path
    graph = prepare_graph(source.read_text(), source_dir=str(source.parent))
    recorded = {sid for sid in graph.stations if beside_label_side(graph, sid)}
    assert any(beside_label_side(graph, sid) == -1.0 for sid in recorded)
    grown: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    place = labels._place_tb_label

    def spy(
        ctx: _LabelCtx, station: Station, placements: list[LabelPlacement]
    ) -> LabelPlacement:
        section = ctx.graph.sections[station.section_id or ""]
        before = (section.bbox_x, section.bbox_w)
        placed = place(ctx, station, placements)
        after = (section.bbox_x, section.bbox_w)
        if station.id in recorded and after != before:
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


def _label_beside_a_column(column_y: float, out: float) -> tuple[MetroGraph, Section]:
    """Station ``a`` at the origin, its label sent to the *out* side of X, and
    an unlabelled column ``b`` 60 px out on that side at *column_y*."""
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
    graph._bypass_request_state.beside_label_sides["a"] = -out
    return graph, section


@pytest.mark.parametrize("out", [1.0, -1.0], ids=["right", "left"])
def test_a_column_clear_of_the_label_height_keeps_its_place(out: float) -> None:
    graph, section = _label_beside_a_column(200.0, out)
    _reserve_beside_label_room(graph, section, graph)
    a, b = graph.stations["a"], graph.stations["b"]
    assert out * (b.x - a.x) == pytest.approx(60.0)


@pytest.mark.parametrize("out", [1.0, -1.0], ids=["right", "left"])
def test_a_column_through_the_label_height_moves_clear_of_the_label(
    out: float,
) -> None:
    graph, section = _label_beside_a_column(0.0, out)
    _reserve_beside_label_room(graph, section, graph)
    a, b = graph.stations["a"], graph.stations["b"]
    assert out * (b.x - a.x) > label_text_width(_LABEL)
    assert section.bbox_x <= min(a.x, b.x)
    assert max(a.x, b.x) <= section.bbox_x + section.bbox_w
