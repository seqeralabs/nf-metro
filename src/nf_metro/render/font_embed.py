"""Font portability utilities for SVG output.

Two opt-in strategies for making SVG output font-portable:

``embed_font(svg)``
    Inlines a subset of Inter as a base64 ``@font-face`` declaration in the
    SVG ``<style>`` block.  The SVG is self-contained: it renders identically
    on any host regardless of whether Helvetica Neue or Inter are installed.
    Keeps text selectable and ``data-*`` interactivity on labels intact.

``text_to_paths(svg)``
    Converts every ``<text>`` element to ``<path>`` elements using
    ``fontTools``.  The result has zero font dependency.  Loses selectable
    text and label-level ``data-*`` attributes.  Requires ``fontTools[woff]``
    (``pip install "nf-metro[font]"``).
"""

from __future__ import annotations

import base64
import functools
import html
import re
from collections import namedtuple
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from nf_metro.text_metrics import (
    DEFAULT_TEXT_METRICS,
    MetricsFace,
    TextRole,
    TextStyle,
    is_bold_weight,
)

if TYPE_CHECKING:
    from fontTools.ttLib import TTFont

__all__ = [
    "apply_font_portability",
    "embed_font",
    "text_to_paths",
    "EMBEDDED_FONT_FAMILY",
    "EMBEDDED_FONT_STACK",
]

_FONTS_DIR = Path(__file__).parent.parent / "fonts"

# Face name declared by the injected @font-face rule.
EMBEDDED_FONT_FAMILY = "Inter"

# font-family value written onto text elements: the embedded face first, a
# generic sans-serif fallback last.  Where the @font-face is honoured Inter
# wins; where the <style> is stripped (e.g. GitHub's SVG sanitiser) the value
# degrades to sans-serif instead of the browser's serif default for an
# unknown family.
EMBEDDED_FONT_STACK = (
    f"{EMBEDDED_FONT_FAMILY}, 'Helvetica Neue', Helvetica, Arial, sans-serif"
)

# Attributes to drop from text elements when converting to paths
# (they become meaningless once text is gone).
_DROP_ATTRS = frozenset(
    {
        "font-family",
        "font-weight",
        "font-size",
        "text-anchor",
        "dy",
        "letter-spacing",
        "dominant-baseline",
        "text-decoration",
        "aria-hidden",
        "aria-label",
    }
)

# Match a complete <text …>content</text> element.
_TEXT_ELEM_RE = re.compile(
    r"<text\b([^>]*)>(.*?)</text>",
    re.DOTALL,
)

# Match one line of a multi-line label: drawsvg emits each as a <tspan> with
# its own x and a dy from the previous line.
_TSPAN_RE = re.compile(r"<tspan\b([^>]*)>(.*?)</tspan>", re.DOTALL)

# Match individual attribute name="value" or name='value' pairs.
_ATTR_RE = re.compile(r'([\w:.-]+)=["\']([^"\']*)["\']')

# Match an existing <style> block in the SVG.
_STYLE_BLOCK_RE = re.compile(r"(<style>)(.*?)(</style>)", re.DOTALL)

_LENGTH_RE = re.compile(r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)(em|px)?")

# Sentinel after </defs> for inserting a new <style> block.
_DEFS_END = "</defs>"

# Holds a pair of per-weight values (regular, bold).
_FontPair = namedtuple("_FontPair", ["regular", "bold"])


# Inter has no BASE table, so SVG engines synthesise its hanging baseline at
# this fraction of the hhea ascent (WebKit and resvg exactly; Blink from an
# ascent rounded to whole pixels, within 0.5px at label sizes).
_HANGING_ASCENT_RATIO = 0.8


def _baseline_drops(font: TTFont) -> dict[str, float]:
    """Font-unit drop from the anchor y to the alphabetic baseline, per
    ``dominant-baseline`` value the renderer emits."""
    hhea = font["hhea"]
    return {
        "auto": 0.0,
        "hanging": _HANGING_ASCENT_RATIO * hhea.ascent,
        "central": (hhea.ascent + hhea.descent) / 2.0,
    }


# ── helpers ──────────────────────────────────────────────────────────────────


@functools.lru_cache(maxsize=None)
def _font_data_uri(weight: str) -> str:
    """Return a base64 data URI for the bundled Inter WOFF2 subset."""
    path = _FONTS_DIR / f"Inter-{weight}.woff2"
    data = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:font/woff2;base64,{data}"


def _font_face_css() -> str:
    """Build @font-face rules for Inter Regular (400) and Bold (700)."""

    def _face(weight_name: str, weight_num: int) -> str:
        return (
            f"@font-face {{ font-family: '{EMBEDDED_FONT_FAMILY}';"
            f" font-style: normal; font-weight: {weight_num};"
            f" src: url('{_font_data_uri(weight_name)}') format('woff2'); }}"
        )

    return " ".join(_face(n, w) for n, w in (("Regular", 400), ("Bold", 700)))


def _parse_attrs(attrs_str: str) -> dict[str, str]:
    return dict(_ATTR_RE.findall(attrs_str))


def _parse_length(value: str, font_size: float) -> float:
    """Convert a length such as '0.3em', '5' or '5px' to pixels; anything
    else, 'normal' included, is 0."""
    match = _LENGTH_RE.fullmatch(value.strip())
    if match is None:
        return 0.0
    number, unit = float(match.group(1)), match.group(2)
    return number * font_size if unit == "em" else number


# ── public API ───────────────────────────────────────────────────────────────


def apply_font_portability(svg: str, mode: Literal["embed", "paths"] | None) -> str:
    """Apply the requested font-portability mode to an SVG string."""
    if mode == "paths":
        return text_to_paths(svg)
    if mode == "embed":
        return embed_font(svg)
    return svg


def embed_font(svg: str) -> str:
    """Inject an Inter @font-face block and update font-family to the embedded stack.

    The bundled WOFF2 files cover Latin Basic and Latin-1 Supplement
    (U+0020-U+00FF), which is sufficient for typical nf-metro pipeline names.

    Parameters
    ----------
    svg:
        The raw SVG string produced by ``render_svg``.

    Returns
    -------
    str
        Modified SVG with the font embedded.
    """
    css = _font_face_css()

    if _STYLE_BLOCK_RE.search(svg):
        # Prepend to the existing <style> block.
        svg = _STYLE_BLOCK_RE.sub(
            lambda m: m.group(1) + css + "\n" + m.group(2) + m.group(3),
            svg,
            count=1,
        )
    else:
        # Insert a new <style> block immediately after </defs>.
        style_block = f"<style>{css}</style>"
        if _DEFS_END in svg:
            svg = svg.replace(_DEFS_END, _DEFS_END + style_block, 1)
        else:
            # Fallback: insert right after the opening <svg …> tag.
            svg = re.sub(r"(<svg\b[^>]*>)", r"\1" + style_block, svg, count=1)

    # Replace all font-family attributes on text elements with the embedded
    # stack (Inter first, generic sans-serif fallback last).
    svg = re.sub(
        r'(font-family=")[^"]*(")',
        rf"\g<1>{EMBEDDED_FONT_STACK}\g<2>",
        svg,
    )
    return svg


def text_to_paths(svg: str) -> str:
    """Convert all <text> elements to <path> elements.

    Uses the bundled Inter WOFF2 font for glyph outlines. Characters outside
    the bundled subset render as a visible question-mark replacement using the
    same advance and bounds as the centralized metrics layer.

    Parameters
    ----------
    svg:
        The raw SVG string produced by ``render_svg`` (with or without prior
        ``embed_font`` processing).

    Returns
    -------
    str
        Modified SVG with text converted to paths.

    Raises
    ------
    ImportError
        If ``fontTools`` is not installed.
    """
    try:
        from fontTools.ttLib import TTFont  # type: ignore[import]
    except ImportError as exc:
        raise ImportError(
            "fontTools is required for --text-to-paths. "
            'Install it with: pip install "nf-metro[font]"'
        ) from exc

    regular, bold = _load_path_fonts(TTFont)

    glyphsets = _FontPair(regular.getGlyphSet(), bold.getGlyphSet())
    cmaps = _FontPair(regular.getBestCmap(), bold.getBestCmap())
    upems = _FontPair(regular["head"].unitsPerEm, bold["head"].unitsPerEm)
    drops = _FontPair(_baseline_drops(regular), _baseline_drops(bold))

    def _replace(match: re.Match[str]) -> str:
        return _text_elem_to_paths(match, glyphsets, cmaps, upems, drops)

    return _TEXT_ELEM_RE.sub(_replace, svg)


@functools.lru_cache(maxsize=1)
def _load_path_fonts(ttfont_type: type) -> _FontPair:
    """Load each bundled path-conversion face once per process."""
    return _FontPair(
        ttfont_type(str(_FONTS_DIR / "Inter-Regular.woff2")),
        ttfont_type(str(_FONTS_DIR / "Inter-Bold.woff2")),
    )


# ── text-to-paths internals ──────────────────────────────────────────────────


def _text_elem_to_paths(
    match: re.Match[str],
    glyphsets: _FontPair,
    cmaps: _FontPair,
    upems: _FontPair,
    baseline_drops: _FontPair,
) -> str:
    """Convert one matched <text …>content</text> to a <g> of <path> elements."""
    attrs = _parse_attrs(match.group(1))

    y = float(attrs.get("y", "0"))
    font_size_str = attrs.get("font-size", "14")
    font_size = float(font_size_str.rstrip("px"))
    font_weight = attrs.get("font-weight", "400")
    fill = attrs.get("fill", "#000000")
    text_anchor = attrs.get("text-anchor", "start")
    dominant_baseline = attrs.get("dominant-baseline", "auto")
    transform = attrs.get("transform", "")

    is_bold = is_bold_weight(font_weight)
    glyphset = glyphsets.bold if is_bold else glyphsets.regular
    cmap = cmaps.bold if is_bold else cmaps.regular
    upem = upems.bold if is_bold else upems.regular
    drops = baseline_drops.bold if is_bold else baseline_drops.regular
    scale = font_size / upem

    if dominant_baseline not in drops:
        raise ValueError(
            f"text_to_paths has no placement for dominant-baseline="
            f"{dominant_baseline!r}; supported: {', '.join(drops)}"
        )
    metrics_style = TextStyle(font_size, font_weight, MetricsFace.INTER)
    letter_spacing = _parse_length(attrs.get("letter-spacing", "0"), font_size)

    # Each line's dy moves the pen from the previous line's position, and the
    # dominant-baseline drop applies to every line alike.
    pen_y = y
    path_parts: list[str] = []
    for line_x, line_dy, text in _text_lines(attrs, match.group(2), font_size):
        pen_y += line_dy
        path_parts += _line_paths(
            text,
            _anchored_start_x(text, line_x, text_anchor, metrics_style, letter_spacing),
            pen_y + drops[dominant_baseline] * scale,
            scale,
            glyphset,
            cmap,
            metrics_style,
            letter_spacing,
        )

    if not path_parts:
        return ""

    group_attrs = f'fill="{fill}"'
    if transform:
        group_attrs += f' transform="{transform}"'

    # Preserve non-font, non-text-layout data-* and class attributes for
    # JavaScript interactivity that keys on them.
    passthrough_attrs = _passthrough_attrs(attrs)
    if passthrough_attrs:
        group_attrs += " " + passthrough_attrs

    return f"<g {group_attrs}>{''.join(path_parts)}</g>"


def _text_lines(
    attrs: dict[str, str], content: str, font_size: float
) -> list[tuple[float, float, str]]:
    """``(x, dy, text)`` for each drawn line: one per ``<tspan>`` child, or the
    element's own text when it has none.  Entities are decoded.

    A dy applies to the first character it reaches, and the innermost one set
    wins: the ``<text>``'s own dy moves the first line only when that line's
    ``<tspan>`` sets none."""
    outer_dy = _parse_length(attrs.get("dy", "0"), font_size)
    if "<" not in content:
        return [(float(attrs.get("x", "0")), outer_dy, html.unescape(content))]
    if _TSPAN_RE.sub("", content).strip():
        raise ValueError(f"text_to_paths cannot place mixed <text> content {content!r}")
    lines = []
    for i, span in enumerate(_TSPAN_RE.finditer(content)):
        span_attrs = _parse_attrs(span.group(1))
        if "x" not in span_attrs:
            raise ValueError(
                f"text_to_paths needs an x on every <tspan>: {span.group(0)!r}"
            )
        lines.append(
            (
                float(span_attrs["x"]),
                _parse_length(span_attrs["dy"], font_size)
                if "dy" in span_attrs
                else (outer_dy if i == 0 else 0.0),
                html.unescape(span.group(2)),
            )
        )
    return lines


def _anchored_start_x(
    text: str,
    x: float,
    text_anchor: str,
    metrics_style: TextStyle,
    letter_spacing: float,
) -> float:
    """Left edge of *text* anchored at *x*, measured with the layout's advances.

    Letter spacing counts after every character, the last included: that is the
    width browsers anchor on."""
    width = sum(
        DEFAULT_TEXT_METRICS.advance(ch, metrics_style, TextRole.DEBUG) + letter_spacing
        for ch in text
    )
    if text_anchor == "middle":
        return x - width / 2.0
    if text_anchor == "end":
        return x - width
    return x


def _line_paths(
    text: str,
    start_x: float,
    baseline_y: float,
    scale: float,
    glyphset: Mapping[str, Any],
    cmap: dict[int, str] | None,
    metrics_style: TextStyle,
    letter_spacing: float,
) -> list[str]:
    """One ``<path>`` per drawn glyph of *text*, in user-space coordinates.

    The glyph transform is baked into the outline rather than set as a
    ``transform`` attribute: a stroke inherited from the group (the label halo)
    would otherwise be scaled down with the font units to a hairline."""
    from fontTools.pens.svgPathPen import SVGPathPen  # type: ignore[import]
    from fontTools.pens.transformPen import TransformPen  # type: ignore[import]

    parts: list[str] = []
    cx = start_x
    for ch in text:
        codepoint = DEFAULT_TEXT_METRICS.inter_glyph_codepoint(ch, metrics_style)
        glyph_name = cmap.get(codepoint) if cmap else None
        if glyph_name is not None and glyph_name in glyphset:
            pen = SVGPathPen(glyphset, ntos=_coord)
            glyphset[glyph_name].draw(
                TransformPen(pen, (scale, 0, 0, -scale, cx, baseline_y))
            )
            d = pen.getCommands()
            if d:
                parts.append(f'<path d="{d}"/>')
        cx += (
            DEFAULT_TEXT_METRICS.advance(ch, metrics_style, TextRole.DEBUG)
            + letter_spacing
        )
    return parts


def _coord(value: float) -> str:
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _passthrough_attrs(attrs: dict[str, str]) -> str:
    """Return a string of attributes to preserve on the replacement <g>."""
    keep: list[str] = []
    for name, value in attrs.items():
        if name in _DROP_ATTRS or name in ("x", "y", "fill", "transform"):
            continue
        keep.append(f'{name}="{value}"')
    return " ".join(keep)
