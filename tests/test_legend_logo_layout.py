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
from nf_metro.edits.embed import embed_edits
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


def _entry_boxes(plan, layout):
    """``(x, y, w, h)`` of each line entry's swatch and text."""
    w = layout.column_pitch - LEGEND_COLUMN_GAP
    lh = plan.theme.legend_line_height
    return [
        (
            layout.entries_left + (i % layout.columns) * layout.column_pitch,
            layout.text_top + (i // layout.columns) * lh,
            w,
            lh,
        )
        for i in range(len(layout.rows))
    ]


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


def test_the_defaults_render_as_before():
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
        "legend",
    )


@pytest.mark.parametrize(
    "value", ["legend", "title", "br", "TL", "bottom | canvas", "right | 10,-5", "5,6"]
)
def test_logo_position_accepts_the_legend_grammar(value):
    graph = parse_metro_mermaid(f"%%metro logo_position: {value}\ngraph LR\n")
    assert graph.logo_position == value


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
    result = CliRunner().invoke(cli, ["render", str(mmd), *flags, "-o", str(out)])
    assert result.exit_code == 0, result.output
    graph = _graph("legend_logo: top", "legend_layout: horizontal")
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
# standalone logo


def _sections(plan):
    return [
        (s["bbox"]["x"], s["bbox"]["y"], s["bbox"]["w"], s["bbox"]["h"])
        for s in snapshot_geometry(plan)["sections"].values()
    ]


@pytest.mark.parametrize("position", ["tl", "tr", "bl", "br", "bottom", "right"])
def test_a_standalone_logo_clears_the_sections_and_the_legend(position):
    plan = _plan(f"logo_position: {position}")
    assert plan.logo_free and not plan.logo_in_legend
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
    assert not plan.logo_free and not plan.logo_in_legend
    assert plan.title_x > plan.logo_x + plan.logo_w
    assert plan.graph.title_band_bottom >= plan.logo_y + plan.logo_h
    assert all(s[1] >= plan.logo_y + plan.logo_h for s in _sections(plan))


# --------------------------------------------------------------------------
# hand edits


@pytest.mark.parametrize(
    "edit",
    [MoveLogoEdit("logo", (1.0, 2.0), (3.0, 4.0)), LogoScaleEdit("logo", 1.0, 1.5)],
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
    assert edited.logo_free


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
