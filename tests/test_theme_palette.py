"""Line colours: the map's pinned colours, and the theme palette for the rest."""

from __future__ import annotations

import math
import textwrap
import xml.etree.ElementTree as ET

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


def test_an_unrecognised_colour_in_a_pair_warns_and_follows_the_theme():
    with pytest.warns(UserWarning, match="not a recognised colour"):
        graph = parse_metro_mermaid(
            "%%metro line: a | A | notacolour, #222222\ngraph LR\n    s -->|a| t\n"
        )
    assert graph.lines["a"].color is None


@pytest.mark.parametrize("field", ["#zzz, #ffffff", "#ffffff, #zzz", "#ff8c00, nope"])
def test_a_pair_with_an_unreadable_half_warns_and_follows_the_theme(field):
    with pytest.warns(UserWarning, match="not a recognised colour"):
        graph = parse_metro_mermaid(
            f"%%metro line: o | Orange | {field}\ngraph LR\n    s -->|o| t\n"
        )
    assert graph.lines["o"].color is None
    assert graph.lines["o"].dark_color is None


def test_a_pair_of_functional_colours_stays_pinned():
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        line = parse_metro_mermaid(
            "%%metro line: a | A | var(--a), oklch(60% 0.2 30)\n"
            "graph LR\n    s -->|a| t\n"
        ).lines["a"]
    assert (line.color, line.dark_color) == ("var(--a)", "oklch(60% 0.2 30)")


@pytest.mark.parametrize("color", ["#000000", "#000", "black"])
def test_a_pinned_black_is_lightened_for_dark_mode(color):
    from nf_metro.render.palette import contrast_ratio

    line = parse_metro_mermaid(
        f"%%metro line: a | A | {color}\ngraph LR\n    s -->|a| t\n"
    ).lines["a"]
    theme = resolve_stack("default").dark
    light, dark = line_color_pair(theme, line)
    assert light == color
    assert dark != "#000000"
    assert contrast_ratio(dark, theme.background_fill) >= 3.0


def test_a_white_dark_palette_entry_is_darkened_for_light_mode(tmp_path):
    from nf_metro.render.palette import contrast_ratio

    theme = resolve_stack(
        _palette_theme(tmp_path, 'dark:\n  line_colors: ["#ffffff"]\n')
    )
    line = parse_metro_mermaid(UNCOLOURED).lines["main"]
    light, dark = line_color_pair(theme.light, line)
    assert dark == "#ffffff"
    assert light != "#ffffff"
    assert contrast_ratio(light, theme.light.background_fill) >= 3.0


def _warnings_for(line: str) -> list[str]:
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        line_id = line.split("|")[0].strip()
        parse_metro_mermaid(f"%%metro line: {line}\ngraph LR\n    s -->|{line_id}| t\n")
    return [str(w.message) for w in caught]


@pytest.mark.parametrize(
    "line,hint",
    [
        ("b | Blue | dashd", "did you mean 'dashed'"),
        ("r | Red | ff0000", "did you mean '#ff0000'"),
        ("g | Green | inactve", "did you mean 'inactive'"),
    ],
)
def test_a_colour_like_name_still_gets_the_field_hint(line, hint):
    messages = _warnings_for(line)
    assert len(messages) == 1
    assert hint in messages[0]
    assert "display name comes second" not in messages[0]


@pytest.mark.parametrize(
    "line",
    ["r | Red | #ff0000", "b | Blue", "g | Green | dashed", "o | Gold | inactive"],
)
def test_a_colour_like_name_with_valid_fields_is_silent(line):
    assert _warnings_for(line) == []


def test_a_swap_is_reported_when_the_later_field_is_plainly_a_name():
    messages = _warnings_for("qc | #00a99d | Quality")
    assert len(messages) == 1
    assert "display name comes second" in messages[0]


def test_a_pair_is_judged_independently_of_the_name():
    messages = _warnings_for("o | Orange | #ff8c00, nope")
    assert len(messages) == 1
    assert "'nope'" in messages[0]
    assert "display name comes second" not in messages[0]


def _line(fields: str):
    graph = parse_metro_mermaid(
        f"%%metro line: a | A{fields}\ngraph LR\n    s -->|a| t\n"
    )
    return graph.lines["a"]


@pytest.mark.parametrize(
    "fields,color,style,inactive",
    [
        (" | #f00 | dashed | inactive", "#f00", "dashed", True),
        (" | dashed", None, "dashed", False),
        (" | dashed | inactive", None, "dashed", True),
        (" | inactive | dotted", None, "dotted", True),
        (" | inactive | #f00", "#f00", "solid", True),
        (" | dotted | #f00", "#f00", "dotted", False),
        (" |  | dashed | inactive", None, "dashed", True),
        (" | #f00 |  | inactive", "#f00", "solid", True),
        (" | DASHED | Inactive", None, "dashed", True),
        (" | #f00, #0f0 | dashed", "#f00", "dashed", False),
        (" | light-dark(#f00, #0f0) | inactive", "#f00", "solid", True),
    ],
)
def test_line_fields_after_the_name_are_read_by_content(fields, color, style, inactive):
    line = _line(fields)
    assert (line.color, line.style, line.default_inactive) == (color, style, inactive)


@pytest.mark.parametrize(
    "field,message",
    [
        ("dashd", "looks like a misspelt keyword; did you mean 'dashed'"),
        ("dotedd", "looks like a misspelt keyword; did you mean 'dotted'"),
        ("inactiv", "looks like a misspelt keyword; did you mean 'inactive'"),
        ("00a99d", "not a recognised colour; did you mean '#00a99d'"),
        ("abc", "not a recognised colour; did you mean '#abc'"),
        ("teal-ish", "not a recognised colour; expected a colour, solid/dashed"),
        ("#12345", "not a recognised colour; expected a colour, solid/dashed"),
        ("rgb(1,2", "not a recognised colour; expected a colour, solid/dashed"),
        ("notacolour", "not a recognised colour; expected a colour, solid/dashed"),
    ],
)
def test_an_unreadable_single_colour_warns_and_follows_the_theme(field, message):
    with pytest.warns(UserWarning, match=message):
        line = _line(f" | {field}")
    assert line.color is None


def test_a_name_and_colour_in_the_wrong_order_is_explained():
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        graph = parse_metro_mermaid(
            "%%metro line: qc | #00a99d | QC\ngraph LR\n    s -->|qc| t\n"
        )
    messages = [str(w.message) for w in caught]
    assert len(messages) == 1
    assert "display name comes second" in messages[0]
    assert graph.lines["qc"].color is None


def test_a_colour_like_name_followed_by_valid_fields_is_left_alone():
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        line = _line("")
        graph = parse_metro_mermaid(
            "%%metro line: r | Red | #f00\n%%metro line: g | Green | dashed\n"
            "graph LR\n    s -->|r,g| t\n"
        )
    assert graph.lines["r"].color == "#f00"
    assert line.display_name == "A"


@pytest.mark.parametrize("field", ["var(--line)", "oklch(60% 0.2 30)"])
def test_functional_colour_notation_stays_pinned(field):
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        line = _line(f" | {field}")
    assert line.color == field


def test_a_repeated_style_warns_and_the_last_one_wins():
    with pytest.warns(UserWarning, match="more than one style; using 'dotted'"):
        line = _line(" | dashed | dotted")
    assert line.style == "dotted"


def test_a_second_colour_like_field_is_ignored_with_a_warning():
    with pytest.warns(UserWarning, match="expected a colour, solid/dashed/dotted"):
        line = _line(" | #f00 | wiggly")
    assert line.color == "#f00"


def test_a_nested_light_dark_in_a_pair_is_malformed():
    with pytest.warns(UserWarning, match="using the theme colour"):
        line = _line(" | light-dark(#111, #222), #333")
    assert line.color is None


def test_extra_colours_steer_clear_of_pinned_colours():
    wmata = resolve_stack("washington-metro").light
    text = _many_lines(8)
    extra = line_color_pair(wmata, parse_metro_mermaid(text).lines["l7"])[0]
    pinned_text = text.replace(
        "%%metro line: l0 | L0", f"%%metro line: l0 | L0 | {extra}"
    )
    graph = parse_metro_mermaid(pinned_text)
    assert graph.lines["l0"].color == extra
    assert line_color_pair(wmata, graph.lines["l7"])[0] != extra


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


def test_a_palette_set_for_one_mode_derives_the_other(tmp_path):
    from nf_metro.render.palette import contrast_ratio

    theme = resolve_stack(
        _palette_theme(tmp_path, 'light:\n  line_colors: ["#abcdef", "#223344"]\n')
    )
    lines = list(parse_metro_mermaid(UNCOLOURED).lines.values())
    first, second = (line_color_pair(theme.light, ln) for ln in lines)
    assert first[0] == "#abcdef"
    assert first[1] == "#abcdef"
    assert second[0] == "#223344"
    assert second[1] != "#223344"
    assert contrast_ratio(second[1], theme.dark.background_fill) >= 3.0


def test_a_dark_only_palette_is_darkened_for_light_mode(tmp_path):
    from nf_metro.render.palette import contrast_ratio

    theme = resolve_stack(
        _palette_theme(tmp_path, 'dark:\n  line_colors: ["#ff5555", "#55ff55"]\n')
    )
    lines = list(parse_metro_mermaid(UNCOLOURED).lines.values())
    for line, source in zip(lines, ("#ff5555", "#55ff55")):
        light, dark = line_color_pair(theme.light, line)
        assert dark == source
        assert light != source
        assert contrast_ratio(light, theme.light.background_fill) >= 3.0


def test_a_top_level_palette_serves_both_modes(tmp_path):
    theme = resolve_stack(_palette_theme(tmp_path, 'line_colors: ["#abcdef"]\n'))
    line = parse_metro_mermaid(UNCOLOURED).lines["main"]
    assert line_color_pair(theme.light, line) == ("#abcdef", "#abcdef")


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_an_empty_palette_still_gives_distinct_readable_colours(tmp_path, mode):
    from nf_metro.render.palette import contrast_ratio

    theme = resolve_stack(_palette_theme(tmp_path, "line_colors: []\n"))
    chosen = getattr(theme, mode)
    graph = parse_metro_mermaid(_many_lines(5))
    pairs = [line_color_pair(chosen, ln) for ln in graph.lines.values()]
    picks = [pair[0 if mode == "light" else 1] for pair in pairs]
    assert len(set(picks)) == 5
    for colour in picks:
        assert contrast_ratio(colour, chosen.background_fill) >= 3.0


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


def _validate(tmp_path, body: str, *args: str):
    from click.testing import CliRunner

    from nf_metro.cli import cli

    path = write(tmp_path, "m.mmd", body)
    return CliRunner().invoke(cli, ["validate", str(path), *args])


def test_validate_notes_pinned_colours_that_differ_from_the_palette(tmp_path):
    for theme in ("seqera", "london-tube"):
        result = _validate(tmp_path, f"%%metro theme: {theme}\n" + PINNED_THREE)
        assert result.exit_code == 0, result.output
        output = " ".join(result.output.replace("│", " ").split())
        assert (
            "a, b, c keep their own colors, so the theme's colors do not apply"
            in output
        )
        assert "Remove the colors from the lines to follow the theme" in output
        assert "#using-a-theme-with-an-older-map" in output


def test_validate_note_uses_the_singular_for_one_line(tmp_path):
    text = (
        "%%metro theme: seqera\n%%metro line: qc | QC | #111111\n"
        "%%metro line: b | B\ngraph LR\n    s -->|qc,b| t\n"
    )
    output = " ".join(_validate(tmp_path, text).output.replace("│", " ").split())
    assert "qc keeps its own color, so the theme's color does not apply to it" in output
    assert "Remove the color from the line to follow the theme" in output


def test_validate_note_lists_only_the_lines_that_differ(tmp_path):
    text = (
        "%%metro theme: seqera\n%%metro line: a | A | #31C9AC\n"
        "%%metro line: b | B | #111111\ngraph LR\n    s -->|a,b| t\n"
    )
    output = _validate(tmp_path, text).output
    assert "b keeps its own color" in output
    assert "a, b" not in output


def test_validate_note_is_silent_when_the_pin_equals_the_palette(tmp_path):
    text = (
        "%%metro theme: seqera\n"
        "%%metro line: a | A | #31C9AC\n"
        "%%metro line: b | B | #7b6ea6\n"
        "graph LR\n    s -->|a,b| t\n"
    )
    assert "own color" not in _validate(tmp_path, text).output


def test_validate_note_is_silent_for_uncoloured_lines(tmp_path):
    result = _validate(tmp_path, "%%metro theme: seqera\n" + THREE_LINES)
    assert "own color" not in result.output


def test_validate_note_is_silent_under_the_default_palette(tmp_path):
    assert "own color" not in _validate(tmp_path, PINNED_THREE).output
    for theme in ("default", "transparent"):
        text = f"%%metro theme: {theme}\n" + PINNED_THREE
        assert "own color" not in _validate(tmp_path, text).output


def test_validate_note_does_not_count_under_strict(tmp_path):
    result = _validate(tmp_path, "%%metro theme: seqera\n" + PINNED_THREE, "--strict")
    assert result.exit_code == 0, result.output
    assert "own colors" in result.output


def test_render_does_not_print_the_pinned_colour_note(tmp_path):
    from click.testing import CliRunner

    from nf_metro.cli import cli

    path = write(tmp_path, "m.mmd", "%%metro theme: seqera\n" + PINNED_THREE)
    result = CliRunner().invoke(
        cli, ["render", str(path), "-o", str(tmp_path / "o.svg")]
    )
    assert result.exit_code == 0, result.output
    assert "own colors" not in result.output
