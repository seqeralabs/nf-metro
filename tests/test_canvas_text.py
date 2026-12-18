"""Free text boxes: the ``%%metro text:`` directive, layout and drawing."""

import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from nf_metro.api import render_editable
from nf_metro.layout.engine import compute_layout
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import TEXT_ALIGNS, TEXT_MAX_COORD, TEXT_MAX_SIZE
from nf_metro.render.svg import build_render_plan, render_svg
from nf_metro.text_metrics import DEFAULT_TEXT_METRICS, TextRole, text_style
from nf_metro.themes import DEFAULT_DARK_THEME

_MAP = (
    "%%metro title: Test\n"
    "%%metro line: main | Main | #4caf50\n"
    "{texts}"
    "graph LR\n"
    "    a[Input] -->|main| b[Output]\n"
)
_SVG = "{http://www.w3.org/2000/svg}"


def _line_pitch(size: float) -> float:
    return DEFAULT_TEXT_METRICS.line_height(text_style(size), TextRole.FIGURE_CAPTION)


def _graph(*texts: str):
    graph = parse_metro_mermaid(_MAP.format(texts="".join(t + "\n" for t in texts)))
    compute_layout(graph)
    return graph


def _text_groups(svg: str) -> dict[str, ET.Element]:
    root = ET.fromstring(svg)
    return {
        g.get("data-text-id"): g
        for g in root.iter(f"{_SVG}g")
        if g.get("data-text-id") is not None
    }


def _first_line(svg: str, text_id: str) -> ET.Element:
    return next(_text_groups(svg)[text_id].iter(f"{_SVG}text"))


def test_directive_reads_position_width_options_and_text():
    graph = parse_metro_mermaid(
        _MAP.format(
            texts="%%metro text: note | 12.5, -4,200 size=16 bold italic "
            "align=center color=#c00,#f88 | a | b\\nc\n"
        )
    )
    (box,) = graph.texts
    assert (box.id, box.x, box.y, box.width) == ("note", 12.5, 0.0, 200.0)
    assert (box.font_size, box.bold, box.italic, box.align) == (
        16,
        True,
        True,
        "center",
    )
    assert (box.color, box.dark_color) == ("#c00", "#f88")
    assert box.text == "a | b\nc"


@pytest.mark.parametrize(
    "color",
    ["rgb(200, 0, 0)", "#c00, #f88", "light-dark(#c00, #f88)"],
)
def test_colour_values_may_contain_spaces(color, capsys):
    graph = _graph(f"%%metro text: n | 10,20 bold color={color} | note")
    (box,) = graph.texts
    assert box.bold
    assert box.color and box.text == "note"
    assert "ignoring option" not in capsys.readouterr().err


def test_absurd_numbers_are_clamped_or_ignored(capsys):
    graph = _graph(
        "%%metro text: big | 9" + "9" * 400 + ",20," + "9" * 400 + " size=inf | x",
        "%%metro text: huge | 10,10 size=1e6 | y",
    )
    big, huge = graph.texts
    assert (big.x, big.y, big.width) == (TEXT_MAX_COORD, 20.0, TEXT_MAX_COORD)
    assert big.font_size is None and huge.font_size is None
    assert render_svg(graph, DEFAULT_DARK_THEME)


def test_an_unwrapped_line_cannot_size_the_canvas_past_the_limit():
    graph = _graph("%%metro text: wide | 10,10 size=500 | " + "W" * 3000)
    (block,) = build_render_plan(graph, DEFAULT_DARK_THEME).text_blocks
    assert block.w == TEXT_MAX_COORD


def test_redeclared_id_replaces_the_box():
    graph = parse_metro_mermaid(
        _MAP.format(texts="%%metro text: n | 1,2 | one\n%%metro text: n | 3,4 | two\n")
    )
    assert [(t.x, t.text) for t in graph.texts] == [(3.0, "two")]


@pytest.mark.parametrize(
    "value",
    ["n | 1,2", "1bad | 1,2 | x", "n | here | x", "n | 1 | x"],
)
def test_malformed_directive_is_warned_and_ignored(value):
    with pytest.warns(UserWarning, match="%%metro text:"):
        graph = parse_metro_mermaid(_MAP.format(texts=f"%%metro text: {value}\n"))
    assert graph.texts == []


def test_unknown_option_is_warned_and_the_box_kept():
    with pytest.warns(UserWarning, match="ignoring option 'size=big'"):
        graph = parse_metro_mermaid(
            _MAP.format(texts="%%metro text: n | 1,2 size=big | x\n")
        )
    assert graph.texts[0].font_size is None


def test_no_text_directive_draws_no_text_box():
    svg = render_svg(_graph(), DEFAULT_DARK_THEME)
    assert "nf-metro-text" not in svg
    assert "data-text-id" not in svg


def test_text_wraps_to_its_width_and_sizes_its_box():
    graph = _graph(
        "%%metro text: n | 10,300,90 size=10 | one two three four five six seven"
    )
    (block,) = build_render_plan(graph, DEFAULT_DARK_THEME).text_blocks
    assert len(block.lines) > 1
    assert " ".join(block.lines) == "one two three four five six seven"
    assert block.w == 90
    assert block.h == pytest.approx(len(block.lines) * _line_pitch(10))


def test_canvas_grows_to_hold_a_text_box():
    plain = build_render_plan(_graph(), DEFAULT_DARK_THEME)
    far = build_render_plan(
        _graph("%%metro text: n | 900,700,100 | far away"), DEFAULT_DARK_THEME
    )
    assert far.svg_width >= 1000 > plain.svg_width
    assert far.svg_height >= 700 > plain.svg_height


def test_text_is_escaped_and_drawn_one_element_per_line():
    svg = render_svg(
        _graph('%%metro text: n | 10,10 | <script>x</script> & "q"\\n\\nlast'),
        DEFAULT_DARK_THEME,
    )
    group = _text_groups(svg)["n"]
    lines = [t.text for t in group.iter(f"{_SVG}text")]
    assert lines == ['<script>x</script> & "q"', "last"]
    assert "<script>" not in svg


def test_colour_breakout_cannot_inject_an_attribute():
    svg = render_svg(
        _graph('%%metro text: n | 10,10 color=var(--x"onload="alert(1)) | hi'),
        DEFAULT_DARK_THEME,
    )
    for el in ET.fromstring(svg).iter():
        assert "onload" not in el.attrib


def test_default_colour_follows_the_title_and_a_pair_adapts():
    svg = render_svg(
        _graph(
            "%%metro text: plain | 10,10 | a",
            "%%metro text: pinned | 10,40 color=#111111,#eeeeee | b",
        ),
        DEFAULT_DARK_THEME,
    )
    assert "--nfm-map-title-color" in _first_line(svg, "plain").get("style")
    pinned = _first_line(svg, "pinned")
    assert pinned.get("style") == "fill: light-dark(#111111, #eeeeee)"
    assert pinned.get("fill") == "#eeeeee"


def test_baked_render_carries_no_css():
    svg = render_svg(
        _graph("%%metro text: n | 10,10 color=#111111,#eeeeee | a"),
        DEFAULT_DARK_THEME,
        chrome_css=False,
    )
    line = _first_line(svg, "n")
    assert line.get("style") is None
    assert line.get("fill") == "#eeeeee"


def test_styles_and_alignment_reach_the_svg():
    svg = render_svg(
        _graph("%%metro text: n | 10,10,100 bold italic align=right | a"),
        DEFAULT_DARK_THEME,
    )
    line = _first_line(svg, "n")
    assert line.get("font-weight") == "bold"
    assert line.get("font-style") == "italic"
    assert line.get("text-anchor") == "end"
    assert float(line.get("x")) == 110


def test_hand_edits_keep_text_boxes_in_the_window_and_geometry():
    plan = build_render_plan(
        _graph("%%metro text: n | 600,500,80 | far"), DEFAULT_DARK_THEME
    )
    result = render_editable(plan, [], [{"op": "fit_canvas", "canvas": "canvas"}])
    canvas = result["geometry"]["canvas"]
    assert [e["op"] for e in result["edits"]] == ["fit_canvas"]
    assert canvas["x"] + canvas["width"] >= 680
    assert canvas["y"] + canvas["height"] >= 500
    size = DEFAULT_DARK_THEME.label_font_size
    assert result["geometry"]["texts"]["n"] == pytest.approx(
        {"x": 600, "y": 500, "w": 80, "h": _line_pitch(size), "size": size}
    )


def test_playground_text_limits_match_the_parser():
    app = (
        Path(__file__).parent.parent / "website/public/playground/app.js"
    ).read_text()

    def js_constant(name: str) -> str:
        match = re.search(rf"const {name} = (.+?);", app)
        assert match, name
        return match.group(1)

    assert float(js_constant("TEXT_MAX_COORD")) == TEXT_MAX_COORD
    assert float(js_constant("TEXT_MAX_SIZE")) == TEXT_MAX_SIZE
    assert re.findall(r'"(\w+)"', js_constant("TEXT_ALIGNS")) == list(TEXT_ALIGNS)
