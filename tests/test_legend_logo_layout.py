"""Legend layouts (logo side, horizontal rows) and the standalone logo."""

from __future__ import annotations

import json
import re
import warnings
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
    EditsDocument,
    LegendSizeEdit,
    LogoScaleEdit,
    MoveLogoEdit,
    apply_edits,
    compact_edits,
    edit_from_json,
    edit_to_json,
    edits_schema,
    fold_edit,
    snapshot_geometry,
)
from nf_metro.edits.apply import rebase_and_apply
from nf_metro.edits.check import check_edits
from nf_metro.edits.embed import embed_edits
from nf_metro.options import Placement, parse_logo_position
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.render.constants import LEGEND_COLUMN_GAP
from nf_metro.render.legend import legend_layout
from nf_metro.render.svg import build_render_plan, emit_render_plan, render_svg

EXAMPLES = Path(__file__).parents[1] / "examples"

MAP = """\
%%metro title: Legend and logo layouts
%%metro logo: nf-core-rnaseq_logo_light.png
%%metro line: dna | DNA alignment | #2196f3
%%metro line: rna | RNA alignment | #e91e63
%%metro line: qc | Quality control | #4caf50
%%metro line: var | Variant calling | #ff9800
graph LR
    subgraph pre [Preprocessing]
        reads[Reads] -->|dna,rna,qc,var| trim[Trim]
        trim -->|qc| fastqc[FastQC]
    end
    subgraph align [Alignment]
        bwa[BWA] -->|dna,var| dedup[Dedup]
        star[STAR] -->|rna| count[Count]
    end
    subgraph report [Reporting]
        call[Call] -->|var| multiqc[MultiQC]
    end
    trim -->|dna,var| bwa
    trim -->|rna| star
    dedup -->|var| call
    count -->|rna| multiqc
    fastqc -->|qc| multiqc
    dedup -->|dna| multiqc
"""


def _graph(*directives: str):
    head = "".join(f"%%metro {d}\n" for d in directives)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return prepare_graph(head + MAP, source_dir=str(EXAMPLES))


def _plan(*directives: str):
    graph = _graph(*directives)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return build_render_plan(graph, resolve_theme(graph, None))


def _engine(*directives: str):
    graph = _graph(*directives)
    return editable_engine_plan(graph, resolve_theme(graph, None))


def _layout(plan):
    return legend_layout(
        plan.graph,
        plan.theme,
        plan.legend_x,
        plan.legend_y,
        plan.legend_logo_size,
        wrap=plan.legend_wrap,
    )


def _entry_boxes(plan, layout, markers=False):
    """``(x, y, w, h)`` of each line entry's swatch and text."""
    lh = plan.theme.legend_line_height
    slots = layout.slots if markers else layout.slots[: len(layout.rows)]
    return [(s.x, s.top + s.index * lh, s.width, lh) for s in slots]


def _overlap(a, b) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


def _inside(inner, outer, slack=0.01) -> bool:
    ix, iy, iw, ih = inner
    ox, oy, ow, oh = outer
    return (
        ix >= ox - slack
        and iy >= oy - slack
        and ix + iw <= ox + ow + slack
        and iy + ih <= oy + oh + slack
    )


def _legend_box(plan):
    return (plan.legend_x, plan.legend_y, plan.legend_w, plan.legend_h)


# --------------------------------------------------------------------------
# directives and flags


def test_default_legend_geometry():
    plain = render_svg(_graph(), resolve_theme(_graph(), None))
    graph = _graph(
        "legend_logo: left", "legend_layout: vertical", "logo_position: legend"
    )
    assert render_svg(graph, resolve_theme(graph, None)) == plain


@pytest.mark.parametrize(
    "directive",
    [
        "legend_logo: middle",
        "legend_layout: grid",
        "logo_position: centre",
        "logo_position: br | sideways",
        "logo_position: 10,20 | canvas",
    ],
)
def test_a_malformed_value_warns_and_keeps_the_default(directive):
    with pytest.warns(UserWarning, match="expected"):
        graph = parse_metro_mermaid(f"%%metro {directive}\ngraph LR\n")
    assert (graph.legend_logo, graph.legend_layout, graph.logo_position) == (
        "left",
        "vertical",
        Placement("legend"),
    )


@pytest.mark.parametrize(
    "value", ["legend", "title", "br", "TL", "bottom | canvas", "right | 10,-5", "5,6"]
)
def test_logo_position_accepts_the_legend_grammar(value):
    graph = parse_metro_mermaid(f"%%metro logo_position: {value}\ngraph LR\n")
    placement = parse_logo_position(value)
    assert placement is not None and graph.logo_position == placement


def test_the_cli_rejects_a_malformed_logo_position(tmp_path):
    mmd = tmp_path / "map.mmd"
    mmd.write_text(MAP)
    result = CliRunner().invoke(
        cli, ["render", str(mmd), "--logo-position", "middle", "-o", "x.svg"]
    )
    assert result.exit_code == 2
    assert "--logo-position" in result.output


def test_the_cli_flags_set_the_layout(tmp_path):
    (tmp_path / "logo.png").write_bytes(
        (EXAMPLES / "nf-core-rnaseq_logo_light.png").read_bytes()
    )
    mmd = tmp_path / "map.mmd"
    mmd.write_text(MAP.replace("nf-core-rnaseq_logo_light.png", "logo.png"))
    out = tmp_path / "out.svg"
    flags = ["--legend-logo", "top", "--legend-layout", "horizontal"]
    flags += ["--logo-position", "br"]
    result = CliRunner().invoke(cli, ["render", str(mmd), *flags, "-o", str(out)])
    assert result.exit_code == 0, result.output
    graph = _graph("legend_logo: top", "legend_layout: horizontal", "logo_position: br")
    assert out.read_text().strip() == render_svg(graph, resolve_theme(graph, None))


# --------------------------------------------------------------------------
# legend layouts


@pytest.mark.parametrize("layout", ["vertical", "horizontal"])
@pytest.mark.parametrize("side", ["left", "top", "right", "bottom"])
def test_the_logo_sits_on_its_side_of_the_entries(side, layout):
    plan = _plan(f"legend_logo: {side}", f"legend_layout: {layout}")
    placed = _layout(plan)
    assert placed is not None and placed.logo is not None
    logo = placed.logo
    entries = _entry_boxes(plan, placed)
    left = min(e[0] for e in entries)
    right = max(e[0] + e[2] for e in entries)
    top = min(e[1] for e in entries)
    bottom = max(e[1] + e[3] for e in entries)
    assert {
        "left": logo[0] + logo[2] <= left,
        "right": logo[0] >= right,
        "top": logo[1] + logo[3] <= top,
        "bottom": logo[1] >= bottom,
    }[side]
    assert not any(_overlap(logo, e) for e in entries)
    for box in (logo, *entries):
        assert _inside(box, _legend_box(plan))


def test_a_horizontal_legend_lays_its_entries_in_rows_within_the_map_width():
    plan = _plan("legend_layout: horizontal")
    placed = _layout(plan)
    assert placed.columns > 1
    assert plan.legend_w <= plan.legend_wrap
    assert plan.legend_h < _plan().legend_h
    for box in _entry_boxes(plan, placed):
        assert _inside(box, _legend_box(plan))


def test_a_horizontal_legend_runs_its_marker_key_on_in_the_same_row():
    source = MAP.replace("%%metro logo: nf-core-rnaseq_logo_light.png\n", "")
    for name in (
        "DNA alignment",
        "RNA alignment",
        "Quality control",
        "Variant calling",
    ):
        source = source.replace(name, name.split()[0])
    head = (
        "%%metro legend_layout: horizontal\n"
        "%%metro marker_legend: circle, open | Optional\n"
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(head + source)
        plan = build_render_plan(graph, resolve_theme(graph, None))
    placed = _layout(plan)
    assert placed.columns == len(placed.rows) + 1
    assert plan.legend_h == pytest.approx(
        2 * plan.theme.legend_padding + plan.theme.legend_line_height
    )
    ys = {
        text: float(y)
        for y, text in re.findall(
            r'<text[^>]* y="([-\d.]+)"[^>]*>([^<]+)</text>', emit_render_plan(plan)
        )
    }
    assert ys["Optional"] == ys["DNA"] == ys["Variant"]


def test_a_narrow_map_wraps_a_horizontal_legend_onto_more_rows():
    plan = _plan("legend_layout: horizontal")
    wide = _layout(plan)
    narrow = legend_layout(
        plan.graph, plan.theme, logo_size=plan.legend_logo_size, wrap=wide.width - 1
    )
    assert narrow.columns < wide.columns
    assert narrow.width <= wide.width - 1


# --------------------------------------------------------------------------
# legend size

# Four lines and a marker key entry, with no logo: five cells to flow.
FLOW_MAP = "%%metro marker_legend: circle, open | Optional step\n" + MAP.replace(
    "%%metro logo: nf-core-rnaseq_logo_light.png\n", ""
)


def _flow_graph(*directives: str):
    head = "".join(f"%%metro {d}\n" for d in directives)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return prepare_graph(head + FLOW_MAP, source_dir=str(EXAMPLES))


def _flow_plan(*directives: str):
    graph = _flow_graph(*directives)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return build_render_plan(graph, resolve_theme(graph, None))


def _cells(layout):
    return [layout.cell(i) for i in range(len(layout.rows) + 1)]


def _natural_widths():
    layout = _layout(_flow_plan("legend_layout: horizontal"))
    return [slot.width for slot in layout.slots]


@pytest.mark.parametrize("per_row", [1, 2, 4, 5])
def test_a_sized_horizontal_legend_fills_each_row_as_far_as_its_width(per_row):
    widths = _natural_widths()
    pad = _flow_plan().theme.legend_padding
    # Room for exactly the widest run of per_row entries.
    runs = [
        sum(widths[i : i + per_row]) + LEGEND_COLUMN_GAP * (per_row - 1)
        for i in range(0, 5, per_row)
    ]
    width = 2 * pad + max(runs) + 0.5
    plan = _flow_plan("legend_layout: horizontal", f"legend_width: {width}")
    layout = _layout(plan)
    assert _cells(layout) == [(i % per_row, i // per_row) for i in range(5)]
    rows = -(-5 // per_row)
    theme = plan.theme
    assert (plan.legend_w, plan.legend_h) == pytest.approx(
        (width, 2 * pad + rows * theme.legend_line_height)
    )


def test_a_box_as_wide_as_the_entries_holds_them_in_one_row():
    widths = _natural_widths()
    pad = _flow_plan().theme.legend_padding
    exact = 2 * pad + sum(widths) + LEGEND_COLUMN_GAP * 4
    plan = _flow_plan("legend_layout: horizontal", f"legend_width: {exact}")
    one_row = _layout(plan)
    assert {row for _, row in _cells(one_row)} == {0}
    first, last = one_row.slots[0], one_row.slots[-1]
    assert first.x - plan.legend_x == pytest.approx(pad)
    assert plan.legend_x + exact - (last.x + last.width) == pytest.approx(pad)
    narrower = _layout(
        _flow_plan("legend_layout: horizontal", f"legend_width: {exact - 1}")
    )
    assert _cells(narrower)[-1] == (0, 1)


def _row_edges(layout, row):
    slots = [s for s, (_, r) in zip(layout.slots, layout.grid) if r == row]
    return slots[0].x, slots[-1].x + slots[-1].width, slots


@pytest.mark.parametrize("align", ["left", "right", "center", "between", "evenly"])
def test_each_alignment_places_a_row_in_its_room(align):
    widths = _natural_widths()
    pad = _flow_plan().theme.legend_padding
    used = sum(widths[:4]) + LEGEND_COLUMN_GAP * 3
    width = 2 * pad + used + 3  # four to the first row, 3 px over
    plan = _flow_plan(
        "legend_layout: horizontal",
        f"legend_width: {width + 120}",
        f"legend_align: {align}",
    )
    layout = _layout(plan)
    lo, hi = plan.legend_x + pad, plan.legend_x + plan.legend_w - pad
    first, last, slots = _row_edges(layout, 0)
    gaps = [b.x - (a.x + a.width) for a, b in zip(slots, slots[1:])]
    slack = (hi - lo) - used
    expected = {
        "left": (lo, lo + used, LEGEND_COLUMN_GAP),
        "right": (hi - used, hi, LEGEND_COLUMN_GAP),
        "center": (lo + slack / 2, hi - slack / 2, LEGEND_COLUMN_GAP),
        "between": (lo, hi, LEGEND_COLUMN_GAP + slack / 3),
        "evenly": (lo + slack / 5, hi - slack / 5, LEGEND_COLUMN_GAP + slack / 5),
    }[align]
    assert (first, last) == pytest.approx(expected[:2])
    assert gaps == pytest.approx([expected[2]] * 3)
    assert layout.end == (align == "right")


def test_a_right_aligned_legend_draws_each_swatch_after_its_label():
    plan = _flow_plan("legend_align: right", "legend_width: 600")
    layout = _layout(plan)
    svg = emit_render_plan(plan)
    right = plan.legend_x + plan.legend_w - plan.theme.legend_padding
    assert all(s.x + s.width == pytest.approx(right) for s in layout.slots)
    texts = re.findall(r'<text[^>]*text-anchor="end"[^>]*>([^<]*)</text>', svg)
    assert {"DNA alignment", "Optional step"} <= set(texts)


def test_an_unset_alignment_centres_entries_under_a_wider_logo():
    plan = _plan("legend_logo: top", "logo_scale: 3")
    layout = _layout(plan)
    lo = plan.legend_x + plan.theme.legend_padding
    hi = plan.legend_x + plan.legend_w - plan.theme.legend_padding
    left = min(s.x for s in layout.slots)
    right = max(s.x + s.width for s in layout.slots)
    assert left - lo == pytest.approx(hi - right) and left > lo + 1


@pytest.mark.parametrize("per_column", [4, 3, 2, 1])
def test_a_sized_vertical_legend_fills_each_column_as_far_as_its_height(per_column):
    theme = _flow_plan().theme
    pad, lh = theme.legend_padding, theme.legend_line_height
    height = 2 * pad + per_column * lh + 1
    plan = _flow_plan(f"legend_height: {height}")
    layout = _layout(plan)
    assert _cells(layout) == [divmod(i, per_column) for i in range(5)]
    assert plan.legend_h == pytest.approx(height)


def test_a_vertical_legend_tall_enough_stays_stacked():
    natural = _flow_plan()
    plan = _flow_plan(f"legend_height: {natural.legend_h + 40}", "legend_width: 900")
    layout = _layout(plan)
    assert layout.columns == 1
    assert layout.slots[-1].top > layout.slots[0].top
    assert (plan.legend_w, plan.legend_h) == pytest.approx((900, natural.legend_h + 40))


def test_a_legend_size_too_small_grows_to_the_least_that_fits():
    horizontal = _flow_plan("legend_layout: horizontal", "legend_width: 10")
    widest = _layout(_flow_plan("legend_layout: horizontal", "legend_width: 1"))
    assert _layout(horizontal).columns == 1
    assert horizontal.legend_w == pytest.approx(widest.width) and widest.width > 10
    vertical = _flow_plan("legend_height: 10")
    theme = vertical.theme
    assert {row for _, row in _cells(_layout(vertical))} == {0}
    assert vertical.legend_h == pytest.approx(
        2 * theme.legend_padding + theme.legend_line_height
    )


@pytest.mark.parametrize("side", ["left", "top", "right", "bottom"])
@pytest.mark.parametrize("size", [(10, 10), (1400, 300)], ids=["small", "large"])
def test_a_sized_legend_keeps_its_logo_inside_and_clear(side, size):
    plan = _plan(
        f"legend_logo: {side}",
        "legend_layout: horizontal",
        f"legend_width: {size[0]}",
        f"legend_height: {size[1]}",
    )
    layout = _layout(plan)
    box = _legend_box(plan)
    assert plan.legend_w >= size[0] and plan.legend_h >= size[1]
    assert _inside(layout.logo, box)
    for entry in _entry_boxes(plan, layout):
        assert _inside(entry, box)
        assert not _overlap(entry, layout.logo)


# --------------------------------------------------------------------------
# standalone logo


def _sections(plan):
    return [
        (s["bbox"]["x"], s["bbox"]["y"], s["bbox"]["w"], s["bbox"]["h"])
        for s in snapshot_geometry(plan)["sections"].values()
    ]


@pytest.mark.parametrize("position", ["tl", "tr", "bl", "br", "bottom", "right"])
def test_a_standalone_logo_clears_the_sections_and_the_legend(position):
    plan = _plan(f"logo_position: {position}")
    assert plan.logo_site == "placed"
    logo = (plan.logo_x, plan.logo_y, plan.logo_w, plan.logo_h)
    assert not any(_overlap(logo, s) for s in _sections(plan))
    assert not _overlap(logo, _legend_box(plan))
    assert _inside(logo, (0, 0, plan.svg_width, plan.svg_height))
    assert plan.legend_w < _plan().legend_w


def test_a_standalone_logo_pinned_at_a_point_lands_there():
    plan = _plan("logo_position: 500,20")
    assert (plan.logo_x, plan.logo_y) == (500.0, 20.0)


def test_logo_scale_sizes_a_standalone_logo():
    one, two = _plan("logo_position: br"), _plan("logo_position: br", "logo_scale: 2")
    assert (two.logo_w, two.logo_h) == pytest.approx((one.logo_w * 2, one.logo_h * 2))


def test_a_title_logo_takes_the_title_band_and_leaves_the_legend():
    plan = _plan("logo_position: title")
    assert plan.logo_site == "title"
    assert plan.title_x > plan.logo_x + plan.logo_w
    assert plan.graph.title_band_bottom >= plan.logo_y + plan.logo_h
    assert all(s[1] >= plan.logo_y + plan.logo_h for s in _sections(plan))


# --------------------------------------------------------------------------
# hand edits


@pytest.mark.parametrize(
    "edit",
    [
        MoveLogoEdit("logo", (1.0, 2.0), (3.0, 4.0)),
        LogoScaleEdit("logo", 1.0, 1.5),
        LegendSizeEdit("legend", (300.0, 72.0), (600.0, None)),
    ],
    ids=lambda e: e.op,
)
def test_each_logo_edit_round_trips_through_json(edit):
    assert edit_from_json(edit_to_json(edit)) == edit


def test_logo_scale_must_be_positive():
    with pytest.raises(Exception, match="positive"):
        edit_from_json({"op": "logo_scale", "logo": "logo", "before": 1, "after": 0})


def test_resizing_a_logo_in_the_legend_grows_the_legend():
    plan = _engine()
    result = render_editable(
        plan, [], [{"op": "logo_scale", "logo": "logo", "after": 1.5}]
    )
    assert result["edits"] == [
        {"op": "logo_scale", "logo": "logo", "before": 1.0, "after": 1.5}
    ]
    legend = result["geometry"]["legends"]["legend"]
    logo = result["geometry"]["logos"]["logo"]
    assert legend["w"] > plan.legend_w and legend["h"] > plan.legend_h
    assert logo["in_legend"] and logo["scale"] == 1.5
    assert _inside(
        (logo["x"], logo["y"], logo["w"], logo["h"]),
        (legend["x"], legend["y"], legend["w"], legend["h"]),
    )


def test_a_logo_in_the_legend_cannot_be_moved_on_its_own():
    plan = _engine()
    edits = (MoveLogoEdit("logo", (0.0, 0.0), (50.0, 50.0)),)
    _, report = apply_edits(plan, edits)
    assert [s.edit for s in report.skipped] == list(edits)


def test_moving_and_resizing_a_standalone_logo():
    plan = _engine("logo_position: br")
    gestures = [
        {"op": "move_logo", "logo": "logo", "after": [40, 30]},
        {"op": "logo_scale", "logo": "logo", "after": 0.5},
    ]
    result = render_editable(plan, [], gestures)
    assert result["gesture_errors"] == []
    logo = result["geometry"]["logos"]["logo"]
    assert (logo["w"], logo["h"]) == pytest.approx((plan.logo_w / 2, plan.logo_h / 2))
    edited, _ = apply_edits(plan, [edit_from_json(e) for e in result["edits"]])
    assert (edited.logo_x, edited.logo_y) == pytest.approx((40, 30))
    assert edited.logo_site == "placed"


@pytest.mark.parametrize("titled", [True, False])
def test_fit_canvas_drops_the_band_a_moved_title_logo_left(titled):
    def fitted_margin(position: str) -> float:
        source = MAP if titled else MAP.split("\n", 1)[1]
        head = f"%%metro logo_position: {position}\n%%metro logo_scale: 2.5\n"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            graph = prepare_graph(head + source, source_dir=str(EXAMPLES))
        plan = editable_engine_plan(graph, resolve_theme(graph, None))
        pre = plan.graph.sections["pre"]
        gestures = [
            {"op": "move_logo", "logo": "logo", "after": [30, pre.bbox_y + 400]},
            {"op": "move_legend", "legend": "legend", "after": [30, 700]},
            {"op": "fit_canvas", "canvas": "canvas"},
        ]
        result = render_editable(plan, [], gestures)
        assert result["gesture_errors"] == []
        geometry = result["geometry"]
        window = next(e for e in result["edits"] if e["op"] == "fit_canvas")["after"]
        tops = [s["bbox"]["y"] for s in geometry["sections"].values()]
        return min(tops) - window["y"]

    assert _graph("logo_position: title").title_band_lift > 0
    assert fitted_margin("title") == pytest.approx(fitted_margin("br"))


def test_resizing_a_title_band_logo_deepens_the_band():
    plan = _engine("legend: none")
    assert plan.logo_site == "title"
    edited, _ = apply_edits(plan, [LogoScaleEdit("logo", 1.0, 3.0)])
    logo_bottom = edited.logo_y + edited.logo_h
    assert edited.logo_h == pytest.approx(plan.logo_h * 3)
    assert all(y >= logo_bottom for _, y, _, _ in _sections(edited))
    assert edited.title_y - edited.canvas_origin[1] > 0


def test_check_edits_skips_moving_a_logo_drawn_in_the_legend():
    plan = _engine()
    doc = EditsDocument(
        source=MAP,
        render_options={},
        baseline={},
        edits=(MoveLogoEdit("logo", (0.0, 0.0), (50.0, 50.0)),),
        result={},
        nf_metro_version=__version__,
    )
    [check] = check_edits(doc, plan)
    assert check.skipped == "this map draws its logo in the legend"
    assert check.distance is None and not check.satisfied


def test_logo_edits_survive_the_maps_edits_line():
    plan = _engine("logo_position: br")
    edits = fold_edit(plan, (), {"op": "move_logo", "logo": "logo", "after": [40, 30]})
    edits = fold_edit(plan, edits, {"op": "logo_scale", "logo": "logo", "after": 2})
    source = embed_edits("%%metro logo_position: br\n" + MAP, edits, __version__)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(source, source_dir=str(EXAMPLES))
    assert graph.hand_edits == edits
    assert compact_edits(plan, edits) == edits


def test_a_rebased_logo_scale_keeps_the_users_ratio():
    plan = _engine("logo_scale: 2")
    edited, report = rebase_and_apply(plan, [LogoScaleEdit("logo", 1.0, 1.5)])
    assert report.drifted and not report.skipped
    assert edited.graph.logo_scale == pytest.approx(3.0)


def test_a_rebased_logo_move_keeps_the_users_offset():
    plan = _engine("logo_position: br")
    engine = (plan.logo_x, plan.logo_y)
    stale = MoveLogoEdit("logo", (engine[0] - 10, engine[1]), (engine[0], engine[1]))
    edited, report = rebase_and_apply(plan, [stale])
    assert report.drifted and not report.skipped
    assert (edited.logo_x, edited.logo_y) == pytest.approx((engine[0] + 10, engine[1]))


def test_widening_the_legend_by_hand_flows_it_into_one_row():
    graph = _flow_graph("legend_layout: horizontal")
    plan = editable_engine_plan(graph, resolve_theme(graph, None))
    narrow = render_editable(
        plan, [], [{"op": "legend_size", "legend": "legend", "after": [1, None]}]
    )
    wide = render_editable(
        plan,
        narrow["edits"],
        [{"op": "legend_size", "legend": "legend", "after": [2000, None]}],
    )
    assert wide["gesture_errors"] == []
    assert wide["edits"] == [
        {
            "op": "legend_size",
            "legend": "legend",
            "before": [round(plan.legend_w, 2), round(plan.legend_h, 2)],
            "after": [2000.0, None],
        }
    ]
    theme = plan.theme
    one_row = 2 * theme.legend_padding + theme.legend_line_height
    assert narrow["geometry"]["legends"]["legend"]["h"] > one_row
    assert wide["geometry"]["legends"]["legend"] == {
        "x": round(plan.legend_x, 2),
        "y": round(plan.legend_y, 2),
        "w": 2000.0,
        "h": one_row,
        "size": [2000.0, None],
    }


def test_a_legend_size_survives_the_maps_edits_line_and_compaction():
    plan = _engine()
    edits = fold_edit(
        plan, (), {"op": "legend_size", "legend": "legend", "after": [700, None]}
    )
    source = embed_edits(MAP, edits, __version__)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(source, source_dir=str(EXAMPLES))
    assert graph.hand_edits == edits
    assert compact_edits(plan, edits) == edits


def test_a_rebased_legend_size_keeps_the_users_size():
    plan = _engine("legend_logo: top")
    stale = LegendSizeEdit("legend", (100.0, 50.0), (900.0, None))
    edited, report = rebase_and_apply(plan, [stale])
    assert report.drifted and not report.skipped
    assert (edited.legend_w, edited.graph.legend_width) == pytest.approx((900, 900))


def test_check_edits_measures_a_legend_size():
    plan = _engine()
    result = render_editable(
        plan, [], [{"op": "legend_size", "legend": "legend", "after": [900, None]}]
    )
    doc = EditsDocument.from_json(
        {
            "format": "nf-metro-edits",
            "version": 1,
            "nf_metro_version": __version__,
            "source": MAP,
            "render_options": {},
            "baseline": result["baseline"],
            "edits": result["edits"],
            "result": result["geometry"],
        }
    )
    jsonschema.validate(json.loads(doc.dumps()), edits_schema())
    [unmet] = check_edits(doc, plan)
    [met] = check_edits(doc, _engine("legend_width: 900"))
    assert unmet.distance == pytest.approx(900 - plan.legend_w) and not unmet.satisfied
    assert met.distance == pytest.approx(0) and met.satisfied


def test_a_document_with_logo_edits_validates_against_the_schema():
    plan = _engine("logo_position: br")
    result = render_editable(
        plan,
        [],
        [
            {"op": "move_logo", "logo": "logo", "after": [40, 30]},
            {"op": "logo_scale", "logo": "logo", "after": 0.5},
        ],
    )
    doc = EditsDocument.from_json(
        {
            "format": "nf-metro-edits",
            "version": 1,
            "nf_metro_version": __version__,
            "source": MAP,
            "render_options": {},
            "baseline": result["baseline"],
            "edits": result["edits"],
            "result": result["geometry"],
        }
    )
    data = json.loads(doc.dumps())
    jsonschema.validate(data, edits_schema())
    assert {e["op"] for e in data["edits"]} == {"move_logo", "logo_scale"}
