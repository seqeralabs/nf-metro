"""Tests for font-portability SVG render modes (--embed-font, --text-to-paths).

Invariants:
- font_portability="embed" injects an @font-face block with base64-encoded
  Inter data and replaces font-family references with "Inter".
- font_portability="paths" replaces every <text> element with <path> elements
  and leaves no <text> elements in the output.
- paths mode draws glyph ink on the rows resvg draws the plain <text> on, for
  every dominant-baseline the renderer emits.
"""

import re
from pathlib import Path

import pytest

from nf_metro.layout import compute_layout
from nf_metro.parser import parse_metro_mermaid_file
from nf_metro.render.svg import render_svg
from nf_metro.text_metrics import (
    DEFAULT_TEXT_METRICS,
    MetricsFace,
    TextRole,
    TextStyle,
)
from nf_metro.themes import THEMES

EXAMPLES = sorted((Path(__file__).parent.parent / "examples").glob("*.mmd"))
assert EXAMPLES, "the examples corpus these render modes are exercised on is missing"
FIXTURE_FILE = EXAMPLES[0]


def _render(fixture: Path, font_portability: str | None = None) -> str:
    graph = parse_metro_mermaid_file(fixture)
    compute_layout(graph)
    return render_svg(graph, THEMES["default"], font_portability=font_portability)  # type: ignore[arg-type]


# ── embed ────────────────────────────────────────────────────────────────────


def test_embed_font_injects_font_face_block() -> None:
    """SVG produced with font_portability='embed' contains an @font-face declaration."""
    svg = _render(FIXTURE_FILE, "embed")
    assert "@font-face" in svg, "Expected @font-face in embedded-font SVG"


def test_embed_font_contains_base64_data_uri() -> None:
    """The @font-face src must use a data URI (base64-encoded WOFF2), not a URL."""
    svg = _render(FIXTURE_FILE, "embed")
    assert "data:font/woff2;base64," in svg, (
        "Expected base64 WOFF2 data URI in @font-face"
    )


@pytest.mark.parametrize("fixture", EXAMPLES, ids=lambda p: p.name)
def test_embed_font_family_has_generic_fallback(fixture: Path) -> None:
    """Every embedded font-family must end in a generic family so a stripped
    @font-face degrades to sans-serif (not the browser serif default)."""
    svg = _render(fixture, "embed")
    families = re.findall(r'font-family="([^"]*)"', svg)
    assert families, "expected font-family attributes in embedded SVG"
    for family in set(families):
        assert family.startswith("Inter"), f"Inter must lead the stack: {family!r}"
        assert family.rstrip().endswith("sans-serif"), (
            f"embedded font-family lacks a generic fallback: {family!r}"
        )


def test_plain_render_uses_helvetica() -> None:
    """Default render (font_portability=None) uses the Helvetica font stack."""
    svg = _render(FIXTURE_FILE)
    assert "Helvetica" in svg, "Default render must keep Helvetica font stack"


# ── paths ────────────────────────────────────────────────────────────────────


def test_text_to_paths_removes_all_text_elements() -> None:
    """SVG produced with font_portability='paths' must contain no <text> elements."""
    svg = _render(FIXTURE_FILE, "paths")
    assert "<text" not in svg, "paths mode must not leave any <text> elements"


def test_text_to_paths_produces_path_elements() -> None:
    """paths output must have <path> elements where text was."""
    svg = _render(FIXTURE_FILE, "paths")
    assert svg.count("<path ") > 0, "Expected <path> elements in paths output"


def test_text_to_paths_no_font_family_attributes() -> None:
    """paths output must not reference any font family."""
    svg = _render(FIXTURE_FILE, "paths")
    assert "font-family" not in svg, "font-family must be absent in paths output"


def test_text_to_paths_is_valid_svg() -> None:
    """paths output must be well-formed XML."""
    import xml.etree.ElementTree as ET

    svg = _render(FIXTURE_FILE, "paths")
    try:
        ET.fromstring(svg)
    except ET.ParseError as exc:
        pytest.fail(f"paths output is not valid XML: {exc}")


def test_text_to_paths_anchor_uses_centralized_inter_advance() -> None:
    from nf_metro.render.font_embed import text_to_paths

    source = (
        '<svg xmlns="http://www.w3.org/2000/svg">'
        '<text x="100" y="20" font-size="13" font-weight="600" '
        'text-anchor="middle">WWW</text></svg>'
    )
    converted = text_to_paths(source)
    match = re.search(r"translate\(([-0-9.]+),20\.000\)", converted)
    assert match, converted
    style = TextStyle(13.0, "600", MetricsFace.INTER)
    expected_x = 100.0 - DEFAULT_TEXT_METRICS.advance("WWW", style, TextRole.DEBUG) / 2
    assert float(match.group(1)) == pytest.approx(expected_x, abs=0.001)


def test_text_to_paths_draws_visible_replacement_for_missing_glyph() -> None:
    from nf_metro.render.font_embed import text_to_paths

    template = (
        '<svg xmlns="http://www.w3.org/2000/svg">'
        '<text x="0" y="20" font-size="13" font-weight="bold">{}</text></svg>'
    )
    missing = text_to_paths(template.format("Ω"))
    replacement = text_to_paths(template.format("?"))
    assert missing.count("<path ") == 1
    assert re.findall(r'<path d="([^"]+)"', missing) == re.findall(
        r'<path d="([^"]+)"', replacement
    )


def test_portable_render_uses_inter_metrics_during_layout() -> None:
    from nf_metro.api import RenderConfig, render_string

    source = (
        "%%metro line: x | X | #0570b0\n"
        "graph LR\nsubgraph s [S]\n%%metro direction: TB\na[WWW] -->|x| b[Ill]\nend\n"
    )
    fallback = render_string(source)
    embedded = render_string(source, config=RenderConfig(embed_font=True))

    def section_width(svg: str) -> float:
        import xml.etree.ElementTree as ET

        root = ET.fromstring(svg)
        section = next(
            element
            for element in root.iter()
            if element.attrib.get("class") == "nf-metro-section-box"
        )
        return float(section.attrib["width"])

    fallback_width = section_width(fallback)
    embedded_width = section_width(embedded)
    assert fallback_width == pytest.approx(100.0)
    assert embedded_width == pytest.approx(107.46630859375)


# ── paths: dominant-baseline ─────────────────────────────────────────────────
#
# The oracle is resvg drawing the plain <text> with the same bundled Inter
# faces: paths mode must put the glyph ink on the rows the rasteriser puts it.

_INK_ZOOM = 8.0
_INK_TOLERANCE = 2 / _INK_ZOOM
BASELINES_FIXTURE = (
    Path(__file__).parent / "fixtures" / "text_to_paths" / "text_to_paths_baselines.mmd"
)


def _ink_rows(
    element: str, width: float = 400, height: float = 400
) -> tuple[float, float]:
    """``(top, bottom)`` of *element*'s rasterised ink, in SVG px."""
    from io import BytesIO

    from PIL import Image

    from nf_metro.render.raster import svg_to_png

    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" '
        f'height="{height}" viewBox="0 0 {width} {height}">{element}</svg>'
    )
    alpha = Image.open(BytesIO(svg_to_png(svg, scale=_INK_ZOOM))).getchannel("A")
    bbox = alpha.point(lambda a: 255 if a >= 128 else 0).getbbox()
    assert bbox, f"no ink drawn for {element[:120]}"
    return bbox[1] / _INK_ZOOM, bbox[3] / _INK_ZOOM


def _assert_same_ink_rows(text_elem: str, paths_elem: str, **canvas) -> None:
    text_top, text_bottom = _ink_rows(text_elem, **canvas)
    paths_top, paths_bottom = _ink_rows(paths_elem, **canvas)
    assert paths_top == pytest.approx(text_top, abs=_INK_TOLERANCE)
    assert paths_bottom == pytest.approx(text_bottom, abs=_INK_TOLERANCE)


@pytest.mark.parametrize("baseline", ["auto", "hanging", "central"])
@pytest.mark.parametrize("weight", ["normal", "bold"])
def test_text_to_paths_places_ink_where_text_draws(weight: str, baseline: str) -> None:
    from nf_metro.render.font_embed import text_to_paths

    text = (
        f'<text x="80" y="131" font-family="Inter" font-size="13" '
        f'font-weight="{weight}" text-anchor="middle" '
        f'dominant-baseline="{baseline}">Trim reads</text>'
    )
    _assert_same_ink_rows(text, text_to_paths(text))


@pytest.mark.parametrize(
    "selector",
    [
        'data-station-id="trim"',
        'data-station-id="qc"',
        'data-station-id="align"',
        'class="nf-metro-group-label"',
    ],
)
def test_text_to_paths_map_labels_match_text_render(selector: str) -> None:
    from nf_metro.api import RenderConfig, render_string

    source = BASELINES_FIXTURE.read_text()
    text_svg = render_string(source, config=RenderConfig(embed_font=True))
    paths_svg = render_string(source, config=RenderConfig(text_to_paths=True))

    text_elem = re.search(rf"<text\b[^>]*\b{selector}[^>]*>[^<]*</text>", text_svg)
    paths_elem = re.search(
        rf"<g\b[^>]*\b{selector}[^>]*>(?:<path\b[^>]*/>)+</g>", paths_svg
    )
    assert text_elem, f"no <text {selector}> in the embedded-font render"
    assert paths_elem, f"no <g {selector}> of glyph paths in the paths render"
    dims = re.search(r'<svg\b[^>]*\bwidth="([\d.]+)"[^>]*\bheight="([\d.]+)"', text_svg)
    assert dims
    _assert_same_ink_rows(
        text_elem.group(0),
        paths_elem.group(0),
        width=float(dims.group(1)),
        height=float(dims.group(2)),
    )


def test_text_to_paths_rejects_an_unplaced_dominant_baseline() -> None:
    from nf_metro.render.font_embed import text_to_paths

    with pytest.raises(ValueError, match="middle"):
        text_to_paths(
            '<svg xmlns="http://www.w3.org/2000/svg"><text x="0" y="20" '
            'font-size="13" dominant-baseline="middle">A</text></svg>'
        )
