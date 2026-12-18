"""Free text boxes from ``%%metro text:``: wrapped, sized and drawn."""

from __future__ import annotations

import html
from collections.abc import Callable, Iterable
from functools import partial
from typing import Any, NamedTuple

import drawsvg as draw

from nf_metro._inter_metrics import INTER_REGULAR_METRICS, INTER_UNITS_PER_EM
from nf_metro.parser.model import TEXT_MAX_COORD, CanvasText, TextAlign
from nf_metro.render.ns import ns
from nf_metro.render.palette import color_pair, pinned_color_pair
from nf_metro.render.style import Theme, adaptive_value
from nf_metro.text_metrics import (
    DEFAULT_TEXT_METRICS,
    TextRole,
    TextStyle,
    text_style,
)

# Inter's cap height, in em: the baseline sits this far below the glyph tops.
_BASELINE_SHIFT = INTER_REGULAR_METRICS[ord("H")][4] / INTER_UNITS_PER_EM
_ANCHORS: dict[TextAlign, tuple[str, float]] = {
    "left": ("start", 0.0),
    "center": ("middle", 0.5),
    "right": ("end", 1.0),
}


class TextBlock(NamedTuple):
    """One text box as drawn: its box in canvas pixels and its wrapped lines."""

    id: str
    x: float
    y: float
    w: float
    h: float
    lines: tuple[str, ...]
    font_size: float
    bold: bool
    italic: bool
    align: TextAlign
    # ``(light, dark)`` the map pins, or None to follow the title colour.
    color: tuple[str, str] | None


def _advance(style: TextStyle, line: str) -> float:
    return DEFAULT_TEXT_METRICS.advance(line, style, TextRole.FIGURE_CAPTION)


def _wrap(text: str, width: float | None, measure: Callable[[str], float]) -> list[str]:
    lines: list[str] = []
    for paragraph in text.split("\n"):
        if width is None:
            lines.append(paragraph)
            continue
        line = ""
        for word in paragraph.split():
            trial = f"{line} {word}" if line else word
            if line and measure(trial) > width:
                lines.append(line)
                line = word
            else:
                line = trial
        lines.append(line)
    return lines


def layout_texts(texts: Iterable[CanvasText], theme: Theme) -> tuple[TextBlock, ...]:
    """Wrap each text box to its width and measure the box it fills."""
    blocks: list[TextBlock] = []
    for text in texts:
        size = text.font_size or theme.label_font_size
        measure = partial(_advance, text_style(size, "bold" if text.bold else "400"))
        lines = _wrap(text.text, text.width, measure)
        width = text.width or min(
            max((measure(line) for line in lines), default=0.0), TEXT_MAX_COORD
        )
        pitch = DEFAULT_TEXT_METRICS.line_height(
            text_style(size, "bold" if text.bold else "400"), TextRole.FIGURE_CAPTION
        )
        color = (
            pinned_color_pair(theme, text.color, text.dark_color)
            if text.color
            else None
        )
        blocks.append(
            TextBlock(
                id=text.id,
                x=text.x,
                y=text.y,
                w=width,
                h=len(lines) * pitch,
                lines=tuple(lines),
                font_size=size,
                bold=text.bold,
                italic=text.italic,
                align=text.align,
                color=color,
            )
        )
    return tuple(blocks)


def draw_texts(
    d: draw.Drawing, blocks: Iterable[TextBlock], theme: Theme, chrome_css: bool
) -> None:
    """Draw *blocks* over the map."""
    for block in blocks:
        light, dark = block.color or color_pair(theme, "title_color")
        fill = light if theme.mode == "light" else dark
        anchor, share = _ANCHORS[block.align]
        # On each line, not the group: text-to-paths reads only <text> attributes.
        attrs: dict[str, Any] = {
            "fill": html.escape(fill),
            "font_family": theme.label_font_family,
            "text_anchor": anchor,
        }
        if chrome_css:
            value = adaptive_value(light, dark)
            if block.color is None:
                value = f"var(--nfm-map-title-color, {value})"
            if value != fill:
                attrs["style"] = html.escape(f"fill: {value}")
        if block.bold:
            attrs["font_weight"] = "bold"
        if block.italic:
            attrs["font_style"] = "italic"
        group = draw.Group(class_=ns("nf-metro-text"), data_text_id=block.id)
        line_height = block.h / len(block.lines)
        x = block.x + block.w * share
        # Alphabetic baseline that centres the glyphs in each line box.
        drop = (line_height + _BASELINE_SHIFT * block.font_size) / 2
        for i, line in enumerate(block.lines):
            if line:
                y = block.y + i * line_height + drop
                group.append(draw.Text(line, block.font_size, x, y, **attrs))
        d.append(group)
