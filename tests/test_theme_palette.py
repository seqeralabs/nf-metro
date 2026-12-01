"""Line colours: the map's pinned colours, and the theme palette for the rest."""

from __future__ import annotations

import math
import textwrap
import xml.etree.ElementTree as ET
from dataclasses import replace

import pytest
from theme_helpers import SVG_NS, write

from nf_metro.api import render_string
from nf_metro.parser import parse_metro_mermaid
from nf_metro.render.style import line_color_pair
from nf_metro.themes import ThemeError, resolve_stack

THREE_LINES = textwrap.dedent("""\
    %%metro line: a | A
    %%metro line: b | B
    %%metro line: c | C
    graph LR
        s -->|a,b,c| t
""")

PINNED_THREE = textwrap.dedent("""\
    %%metro line: a | A | #111111
    %%metro line: b | B | #222222
    %%metro line: c | C | #333333
    graph LR
        s -->|a,b,c| t
""")

UNCOLOURED = textwrap.dedent("""\
    %%metro line: main | Main
    %%metro line: alt | Alt
    graph LR
        a -->|main,alt| b
""")


def _palette_theme(tmp_path, body: str) -> str:
    return str(write(tmp_path, "palette.yaml", "name: p\n" + textwrap.dedent(body)))


def _edge_strokes(svg: str) -> dict[str, str]:
    root = ET.fromstring(svg)
    return {
        el.get("data-line-id"): el.get("stroke")
        for tag in ("path", "line")
        for el in root.iter(f"{SVG_NS}{tag}")
        if el.get("data-line-id") and el.get("fill") in (None, "none")
    }


def test_lines_take_the_palette_in_declaration_order_then_new_colours(tmp_path):
    theme = _palette_theme(tmp_path, 'line_colors: ["#aa0000", "#00aa00"]\n')
    strokes = _edge_strokes(render_string(THREE_LINES, theme=theme, mode="light"))
    assert (strokes["a"], strokes["b"]) == ("#aa0000", "#00aa00")
    assert strokes["c"] not in {"#aa0000", "#00aa00", "#111111", "#222222", "#333333"}


def test_declaration_order_survives_a_layout_reordering_of_the_lines():
    graph = parse_metro_mermaid(THREE_LINES)
    graph.lines = dict(reversed(graph.lines.items()))
    assert [ln.palette_index for ln in graph.lines.values()] == [2, 1, 0]


def test_a_pinned_colour_beats_the_theme_palette(tmp_path):
    theme = _palette_theme(tmp_path, 'line_colors: ["#aa0000", "#00aa00", "#0000aa"]\n')
    strokes = _edge_strokes(render_string(PINNED_THREE, theme=theme, mode="light"))
    assert strokes == {"a": "#111111", "b": "#222222", "c": "#333333"}


def test_pinned_colours_win_under_every_built_in_theme():
    for name in ("default", "seqera", "london-tube", "tokyo-metro"):
        strokes = _edge_strokes(render_string(PINNED_THREE, theme=name, mode="light"))
        assert strokes == {"a": "#111111", "b": "#222222", "c": "#333333"}, name


def test_unpinned_lines_take_the_palette_by_declaration_index_across_pins(tmp_path):
    theme = _palette_theme(tmp_path, 'line_colors: ["#aa0000", "#00aa00", "#0000aa"]\n')
    text = textwrap.dedent("""\
        %%metro line: a | A | #111111
        %%metro line: b | B
        %%metro line: c | C | #333333
        %%metro line: d | D
        graph LR
            s -->|a,b,c,d| t
    """)
    strokes = _edge_strokes(render_string(text, theme=theme, mode="light"))
    assert strokes["a"] == "#111111"
    assert strokes["b"] == "#00aa00"
    assert strokes["c"] == "#333333"
    assert strokes["d"] not in {"#111111", "#333333", "#aa0000", "#00aa00", "#0000aa"}


def test_an_empty_colour_field_keeps_the_style_and_inactive_positions():
    graph = parse_metro_mermaid(
        "%%metro line: a | A |  | dashed | inactive\ngraph LR\n    s -->|a| t\n"
    )
    line = graph.lines["a"]
    assert (line.color, line.style, line.default_inactive) == (None, "dashed", True)


def test_every_built_in_theme_has_a_palette_and_gives_distinct_colours():
    from nf_metro.themes import THEMES

    for name in sorted(THEMES):
        for mode in ("light", "dark"):
            strokes = _edge_strokes(render_string(THREE_LINES, theme=name, mode=mode))
            assert len(set(strokes.values())) == 3, (name, mode)
        assert any(resolve_stack(name).light.mode_line_colors), name


def test_the_default_dark_palette_reads_against_its_background():
    from nf_metro.render.palette import contrast_ratio

    dark = resolve_stack("default").dark
    for colour in dark.line_colors:
        assert contrast_ratio(colour, dark.background_fill) >= 3.0, colour


def test_a_single_pinned_colour_is_lightened_in_dark_only_below_three_to_one():
    graph = parse_metro_mermaid(
        "%%metro line: low | Low | #0570b0\n"
        "%%metro line: high | High | #f5c542\n"
        "graph LR\n    s -->|low,high| t\n"
    )
    theme = resolve_stack("default").dark
    from nf_metro.render.palette import contrast_ratio

    low, high = graph.lines["low"], graph.lines["high"]
    assert line_color_pair(theme, high) == ("#f5c542", "#f5c542")
    light, dark = line_color_pair(theme, low)
    assert light == "#0570b0"
    assert dark != light
    assert contrast_ratio(dark, theme.background_fill) >= 3.0


@pytest.mark.parametrize(
    "field",
    ["#0570b0, #7ab8e6", "light-dark(#0570b0, #7ab8e6)", "LIGHT-DARK(#0570b0,#7ab8e6)"],
)
def test_an_explicit_pair_is_parsed_and_used_as_written(field):
    graph = parse_metro_mermaid(
        f"%%metro line: a | A | {field}\ngraph LR\n    s -->|a| t\n"
    )
    line = graph.lines["a"]
    assert (line.color, line.dark_color) == ("#0570b0", "#7ab8e6")
    for theme in (resolve_stack("default").light, resolve_stack("default").dark):
        assert line_color_pair(theme, line) == ("#0570b0", "#7ab8e6")


def test_a_pair_inside_a_functional_colour_splits_on_the_top_level_comma():
    graph = parse_metro_mermaid(
        "%%metro line: a | A | rgb(1, 2, 3), rgb(4, 5, 6)\ngraph LR\n    s -->|a| t\n"
    )
    assert (graph.lines["a"].color, graph.lines["a"].dark_color) == (
        "rgb(1, 2, 3)",
        "rgb(4, 5, 6)",
    )


@pytest.mark.parametrize(
    "field",
    ["#111, #222, #333", "light-dark(#111)", "#111, ", "light-dark(#111, #222, #333)"],
)
def test_a_malformed_colour_pair_warns_and_uses_the_theme(field):
    with pytest.warns(UserWarning, match="using the theme colour"):
        graph = parse_metro_mermaid(
            f"%%metro line: a | A | {field}\ngraph LR\n    s -->|a| t\n"
        )
    assert graph.lines["a"].color is None


def test_an_unrecognised_colour_in_a_pair_warns_and_is_kept():
    with pytest.warns(UserWarning, match="not a recognised colour"):
        graph = parse_metro_mermaid(
            "%%metro line: a | A | notacolour, #222222\ngraph LR\n    s -->|a| t\n"
        )
    assert graph.lines["a"].color == "notacolour"


def test_extra_colours_steer_clear_of_pinned_colours():
    wmata = resolve_stack("washington-metro")
    free = parse_metro_mermaid(_many_lines(8, pin=None))
    extra = line_color_pair(wmata.light, free.lines["l7"])[0]
    pinned = parse_metro_mermaid(_many_lines(8, pin=None))
    pinned.lines["l0"].color = extra
    theme = replace(wmata.light, pinned_line_colors=(extra,))
    assert line_color_pair(theme, pinned.lines["l7"])[0] != extra


def test_theme_line_colors_directive_restores_the_palette_for_pinned_lines():
    text = "%%metro line_colors: theme\n" + PINNED_THREE
    strokes = _edge_strokes(render_string(text, theme="seqera", mode="light"))
    assert strokes == {"a": "#31C9AC", "b": "#7b6ea6", "c": "#201637"}


def test_line_colors_map_is_the_default_and_the_option_overrides_the_directive():
    from nf_metro.api import prepare_graph

    graph = prepare_graph("%%metro line_colors: map\n" + PINNED_THREE)
    assert graph.theme_line_colors is False
    graph = prepare_graph(
        "%%metro line_colors: map\n" + PINNED_THREE,
        layout_options={"theme_line_colors": True},
    )
    assert graph.theme_line_colors is True


def test_a_malformed_line_colors_directive_warns():
    with pytest.warns(UserWarning, match="expected 'map' or 'theme'"):
        graph = parse_metro_mermaid("%%metro line_colors: both\n" + PINNED_THREE)
    assert graph.theme_line_colors is False


def _notices(text: str, **kwargs) -> list[str]:
    import warnings

    from nf_metro.parser.model import LegacyLineColorWarning

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        render_string(text, **kwargs)
    return [str(w.message) for w in caught if w.category is LegacyLineColorWarning]


def test_the_legacy_notice_fires_for_a_pinned_colour_under_a_palette_theme():
    (notice,) = _notices(PINNED_THREE, theme="seqera")
    assert "line_colors: theme" in notice
    assert "--theme-line-colors" in notice
    assert "seqera" in notice


def test_the_legacy_notice_stays_quiet_when_nothing_changed():
    assert _notices(PINNED_THREE, theme="default") == []
    assert _notices(THREE_LINES, theme="seqera") == []
    assert _notices("%%metro line_colors: theme\n" + PINNED_THREE, theme="seqera") == []
    assert _notices("%%metro line_colors: map\n" + THREE_LINES, theme="seqera") == []


def test_the_legacy_notice_is_silenced_by_the_option():
    from nf_metro.api import prepare_graph

    graph = prepare_graph(
        PINNED_THREE, theme="seqera", layout_options={"theme_line_colors": True}
    )
    assert graph.theme_line_colors is True
    assert (
        _notices(
            PINNED_THREE, theme="seqera", layout_options={"theme_line_colors": True}
        )
        == []
    )


def test_the_legacy_notice_stays_quiet_when_the_pin_equals_the_palette():
    text = "%%metro line: a | A | #31C9AC\ngraph LR\n    s -->|a| t\n"
    assert _notices(text, theme="seqera") == []


def test_validate_shows_the_legacy_notice_without_failing_strict(tmp_path):
    from click.testing import CliRunner

    from nf_metro.cli import cli

    path = write(tmp_path, "m.mmd", "%%metro style: seqera\n" + PINNED_THREE)
    result = CliRunner().invoke(cli, ["validate", str(path), "--strict"])
    assert result.exit_code == 0, result.output
    assert "line_colors: theme" in result.output


def test_the_theme_line_colors_flag_is_a_render_option(tmp_path):
    from click.testing import CliRunner

    from nf_metro.cli import cli

    path = write(tmp_path, "m.mmd", PINNED_THREE)
    out = tmp_path / "m.svg"
    CliRunner().invoke(
        cli,
        [
            "render",
            str(path),
            "-o",
            str(out),
            "--theme",
            "seqera",
            "--theme-line-colors",
        ],
    )
    strokes = _edge_strokes(out.read_text())
    assert strokes["a"] == "#31C9AC"
    assert "#111111" not in out.read_text()


def test_pair_lines_render_concrete_colours_in_png_and_html():
    from nf_metro.api import RenderConfig

    text = (
        "%%metro line: a | A | #aa0000, #ff8888\n"
        "%%metro line: b | B\n"
        "graph LR\n    s -->|a,b| t\n"
    )
    light = _edge_strokes(render_string(text, mode="light"))
    dark = _edge_strokes(render_string(text, mode="dark"))
    assert (light["a"], dark["a"]) == ("#aa0000", "#ff8888")
    assert light["b"] == "#0570b0"
    html = render_string(text, config=RenderConfig(output_format="html"))
    assert "light-dark(#aa0000, #ff8888)" in html
    assert "None" not in html


def test_the_paint_class_is_keyed_by_the_line_pair():
    text = (
        "%%metro line: a | A | #0570b0, #7ab8e6\n"
        "%%metro line: b | B | #123456\n"
        "graph LR\n    s -->|a,b| t\n"
    )
    svg = render_string(text)
    assert (
        ".nf-metro-line-paint-a-stroke { stroke: light-dark(#0570b0, #7ab8e6); }" in svg
    )
    paths = [
        el
        for tag in ("path", "line")
        for el in ET.fromstring(svg).iter(f"{SVG_NS}{tag}")
        if el.get("data-line-id") == "a"
    ]
    assert any("nf-metro-line-paint-a-stroke" in (p.get("class") or "") for p in paths)


def test_info_reports_a_resolved_colour_for_every_line():
    from nf_metro.introspect import build_info

    info = build_info(parse_metro_mermaid("%%metro style: seqera\n" + UNCOLOURED))
    colours = [(ln["color"], ln["dark_color"], ln["pinned"]) for ln in info["lines"]]
    assert all(c[0] and c[1] and c[2] is False for c in colours)


def test_the_manifest_never_carries_a_missing_colour():
    from nf_metro.render.manifest import build_manifest

    graph = parse_metro_mermaid(UNCOLOURED)
    manifest = build_manifest(graph, width=1, height=1, station_radius=1.0)
    assert all(isinstance(g["color"], str) and g["color"] for g in manifest["groups"])


def test_each_mode_bakes_its_own_palette(tmp_path):
    theme = _palette_theme(
        tmp_path,
        """\
        light:
          line_colors: ["#000000", "#550000"]
        dark:
          line_colors: ["#ffffff", "#ffaaaa"]
        """,
    )
    for mode, colours in (
        ("light", {"main": "#000000", "alt": "#550000"}),
        ("dark", {"main": "#ffffff", "alt": "#ffaaaa"}),
    ):
        strokes = _edge_strokes(render_string(UNCOLOURED, theme=theme, mode=mode))
        assert strokes == colours


def test_a_palette_set_for_one_mode_leaves_the_other_with_the_base_palette(tmp_path):
    theme = resolve_stack(
        _palette_theme(tmp_path, 'light:\n  line_colors: ["#abcdef"]\n')
    )
    line = parse_metro_mermaid(UNCOLOURED).lines["main"]
    assert line_color_pair(theme.light, line) == ("#abcdef", "#2db572")


def test_lines_whose_palettes_differ_follow_the_viewer_mode(tmp_path):
    theme = _palette_theme(
        tmp_path,
        """\
        line_colors: ["#0019a8", "#00aa00"]
        dark:
          line_colors: ["#2948ff", "#00aa00"]
        """,
    )
    svg = render_string(UNCOLOURED, theme=theme)
    assert (
        ".nf-metro-line-paint-main-stroke { stroke: light-dark(#0019a8, #2948ff); }"
        in svg
    )
    assert "nf-metro-line-paint-alt" not in svg
    main = ET.fromstring(svg).find(f".//{SVG_NS}path[@data-line-id='main']")
    if main is None:
        main = ET.fromstring(svg).find(f".//{SVG_NS}line[@data-line-id='main']")
    assert "nf-metro-line-paint-main-stroke" in main.get("class").split()


def test_an_inactive_line_greys_instead_of_taking_its_palette_colour(tmp_path):
    theme = _palette_theme(
        tmp_path,
        """\
        line_colors: ["#0019a8", "#00aa00"]
        dark:
          line_colors: ["#2948ff", "#00aa00"]
        """,
    )
    from nf_metro.api import RenderConfig

    svg = render_string(
        UNCOLOURED,
        theme=theme,
        mode="light",
        config=RenderConfig(inactive_line_ids=frozenset({"main"})),
    )
    assert "nf-metro-line-paint-main" not in svg
    grey = resolve_stack(theme).light.muted_line_color
    assert _edge_strokes(svg)["main"] == grey


def test_london_tube_draws_the_tfl_colours_and_keeps_northern_visible_in_dark():
    tube = resolve_stack("london-tube")
    assert tube.light.line_colors[:3] == ("#DC241F", "#0019A8", "#007D32")
    assert tube.light.line_colors[-1] == "#000000"
    assert tube.dark.line_colors[-1] == "#F0F0F0"
    assert len(tube.light.line_colors) == len(tube.dark.line_colors)


def test_a_palette_entry_must_be_a_colour(tmp_path):
    with pytest.raises(ThemeError, match="is not a colour"):
        resolve_stack(_palette_theme(tmp_path, 'line_colors: ["#zz0000"]\n'))


def test_the_html_legend_and_manifest_carry_the_theme_colours():
    from nf_metro.api import RenderConfig
    from nf_metro.render.manifest import build_manifest

    tube = resolve_stack("london-tube")
    graph = parse_metro_mermaid(THREE_LINES)
    html = render_string(
        THREE_LINES,
        theme="london-tube",
        config=RenderConfig(output_format="html"),
    )
    light, dark = tube.light.mode_line_colors
    assert f"light-dark({light[1]}, {dark[1]})" in html
    assert light[0] in html
    manifest = build_manifest(
        graph,
        width=10,
        height=10,
        station_radius=1.0,
        line_colors={lid: dark[ln.palette_index] for lid, ln in graph.lines.items()},
    )
    assert [g["color"] for g in manifest["groups"]] == list(dark[:3])


@pytest.mark.parametrize(
    "name",
    ["london-tube", "nyc-subway", "paris-metro", "tokyo-metro", "washington-metro"],
)
def test_every_dark_line_colour_reads_against_its_background(name):
    from nf_metro.render.palette import contrast_ratio

    dark = resolve_stack(name).dark
    for colour in dark.line_colors:
        assert contrast_ratio(colour, dark.background_fill) >= 3.0, colour


def _many_lines(count: int, pin: str | None = None) -> str:
    ids = [f"l{i}" for i in range(count)]
    suffix = f" | {pin}" if pin else ""
    decl = "".join(f"%%metro line: {i} | {i.upper()}{suffix}\n" for i in ids)
    return decl + "graph LR\n    s -->|" + ",".join(ids) + "| t\n"


def _wcag(a: str, b: str) -> float:
    from nf_metro.render.palette import contrast_ratio

    return contrast_ratio(a, b)


def test_lines_past_the_palette_get_distinct_readable_colours():
    from nf_metro.render.palette import _oklab, _rgb, line_color_pair

    wmata = resolve_stack("washington-metro")
    graph = parse_metro_mermaid(_many_lines(10))
    pairs = [line_color_pair(wmata.light, ln) for ln in graph.lines.values()]
    light = [p[0] for p in pairs]
    dark = [p[1] for p in pairs]
    assert light[:6] == list(wmata.light.line_colors)
    assert len(set(light)) == 10
    labs = [_oklab(_rgb(c)) for c in light]
    nearest = min(math.dist(a, b) for i, a in enumerate(labs) for b in labs[i + 1 :])
    assert nearest > 0.05
    for colour in light[6:]:
        assert _wcag(colour, wmata.light.background_fill) >= 3.0
    for colour in dark[6:]:
        assert _wcag(colour, wmata.dark.background_fill) >= 3.0


def test_a_generated_colour_keeps_its_hue_in_dark_mode():
    import colorsys

    from nf_metro.render.palette import _rgb, line_color_pair

    wmata = resolve_stack("washington-metro")
    line = list(parse_metro_mermaid(_many_lines(8)).lines.values())[7]
    light, dark = line_color_pair(wmata.light, line)
    hue_light = colorsys.rgb_to_hls(*_rgb(light))[0]
    hue_dark = colorsys.rgb_to_hls(*_rgb(dark))[0]
    assert hue_light == pytest.approx(hue_dark, abs=0.02)


def test_generated_colours_are_the_same_on_every_render():
    text = _many_lines(9)
    first = render_string(text, theme="washington-metro", mode="light")
    assert render_string(text, theme="washington-metro", mode="light") == first


def test_a_shorter_mode_palette_fills_from_the_longer_rather_than_repeating(
    tmp_path,
):
    from nf_metro.render.palette import contrast_ratio, line_color_pair

    theme = resolve_stack(
        _palette_theme(
            tmp_path,
            """\
            light:
              line_colors: ["#aa0000", "#00aa00", "#0000aa", "#aa00aa"]
            dark:
              line_colors: ["#ff8888", "#88ff88"]
            """,
        )
    )
    lines = list(parse_metro_mermaid(_many_lines(6)).lines.values())
    pairs = [line_color_pair(theme.light, ln) for ln in lines]
    dark = [p[1] for p in pairs]
    assert dark[:2] == ["#ff8888", "#88ff88"]
    assert len(set(dark)) == 6
    for colour in dark[2:]:
        assert contrast_ratio(colour, theme.dark.background_fill) >= 3.0
