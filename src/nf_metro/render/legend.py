"""Legend generation for metro map SVGs."""

from __future__ import annotations

__all__ = [
    "LegendLayout",
    "compute_legend_dimensions",
    "legend_layout",
    "logo_image_kwargs",
    "logo_is_resolvable",
    "marker_corner_radius",
    "marker_fill_color",
    "open_logo_image",
    "render_legend",
    "resolve_logo_file",
]

import base64
import binascii
import html
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

import drawsvg as draw

if TYPE_CHECKING:
    from PIL.Image import Image as PILImageType

from nf_metro.layout.constants import LOGO_HEIGHT
from nf_metro.parser.model import (
    MARKER_FILL_OPEN,
    MARKER_FILL_SOLID,
    MARKER_SHAPE_CIRCLE,
    MARKER_SHAPE_PILL,
    MARKER_SHAPE_SQUARE,
    MetroGraph,
    MetroLine,
)
from nf_metro.render.constants import (
    LEGEND_COLUMN_GAP,
    LEGEND_MARKER_GAP,
    LEGEND_MARKER_PILL_RATIO,
    LEGEND_MARKER_RADIUS,
    LEGEND_TEXT_GAP,
    LOGO_GAP,
    LOGO_SCALE_FACTOR,
    TEXT_VCENTER_DY,
    effective_line_color,
    line_style_kwargs,
    readable_text_color,
)
from nf_metro.render.ns import adaptive_logo_mask_ids as _adaptive_logo_mask_ids
from nf_metro.render.ns import ns as _ns
from nf_metro.render.style import (
    SWATCH_BULLET,
    Theme,
    color_pair,
    line_color_pair,
    line_paint_class,
    ordinal_code,
)
from nf_metro.text_metrics import DEFAULT_TEXT_METRICS, TextRole, text_style


def logo_is_resolvable(path: str) -> bool:
    """True when *path* can be opened as a logo image.

    A logo is either a base64 data URI (self-contained, needs no filesystem -
    this is what lets a logo travel into sandboxed contexts such as the
    browser-based playground) or a path to an existing file.
    """
    return path.startswith("data:") or Path(path).is_file()


def resolve_logo_file(raw: str, source_dir: str) -> str:
    """Return a resolvable path/data-URI for *raw*, or empty string if not found.

    Tries *raw* as-is first, then relative to *source_dir* (the directory the
    map's ``.mmd`` came from), so a logo path can be written relative to the
    source file rather than the caller's working directory.
    """
    if logo_is_resolvable(raw):
        return raw
    if source_dir:
        candidate = Path(source_dir) / raw
        if candidate.is_file():
            return str(candidate)
    return ""


def open_logo_image(path: str) -> "PILImageType":
    """Open a logo image from a data URI or a file path.

    Raises ``ValueError`` for a data URI whose payload cannot be decoded and
    opened as an image, rather than letting a malformed or truncated payload
    surface a raw ``binascii``/PIL exception to the caller. Decoding is
    strict (``validate=True``): a payload byte outside the base64 alphabet
    is rejected outright rather than silently discarded, since Python's
    lenient (default) decoder would otherwise skip such bytes and decode
    whatever remains - an outcome that depends on incidental byte-length
    arithmetic rather than on whether the payload is well-formed.
    """
    from PIL import Image as PILImage
    from PIL import UnidentifiedImageError

    if path.startswith("data:"):
        header, _, payload = path.partition(",")
        if ";base64" not in header:
            raise ValueError("logo data URI must be base64-encoded")
        try:
            decoded = base64.b64decode(payload, validate=True)
            return PILImage.open(BytesIO(decoded))
        except (binascii.Error, UnidentifiedImageError, OSError) as exc:
            raise ValueError(
                "logo data URI's base64 payload could not be decoded as an "
                f"image: {exc}"
            ) from exc
    return PILImage.open(path)


def logo_image_kwargs(path: str) -> dict[str, str | bool]:
    """``drawsvg.Image`` kwargs that embed a logo from a data URI or file path.

    A data URI is already a self-contained ``data:`` href, so it is passed
    through unembedded (HTML-escaped, since it is directive-authored text
    landing verbatim in an ``xlink:href`` attribute); a file path is read and
    base64-embedded as usual, where drawsvg generates its own href from the
    decoded bytes.
    """
    if path.startswith("data:"):
        return {"path": html.escape(path), "embed": False}
    return {"path": path, "embed": True}


def marker_fill_color(fill: str, theme: Theme) -> str:
    """Resolve a marker fill keyword/colour to an SVG fill value.

    ``open`` renders the theme's knockout fill; ``solid`` uses the station
    fill; anything else is taken as a literal colour, directive-
    authored text that is HTML-escaped here before it lands in an SVG
    attribute (a no-op on every legitimate CSS colour form).
    """
    if fill == MARKER_FILL_OPEN:
        return theme.knockout_fill
    if fill == MARKER_FILL_SOLID:
        return theme.station_fill
    return html.escape(fill)


def marker_corner_radius(shape: str, r: float) -> float:
    """Corner radius for a marker glyph of half-size ``r``.

    ``square`` is left with sharp corners; every other shape rounds fully
    (``r``), giving circles, capsules and stadium-ended pills.
    """
    return 0.0 if shape == MARKER_SHAPE_SQUARE else r


@dataclass
class _LegendRow:
    """One row of the legend: a label plus the line(s) its swatch shows."""

    label: str
    lines: tuple[MetroLine, ...]


def _combo_standalone_members(graph: MetroGraph, line_ids: tuple[str, ...]) -> set[str]:
    """Return combo members that also travel alone somewhere.

    A member is "stand-alone" if it traverses an edge that is not shared by
    every other member of the combo, i.e. the line breaks away from the bundle
    to a destination the rest do not reach. Such a line keeps its own legend
    row in addition to the combo row, so the diagram's lone segment is labelled.
    """
    edges_by_line: dict[str, set[tuple[str, str]]] = {lid: set() for lid in line_ids}
    for e in graph.edges:
        if e.line_id in edges_by_line:
            edges_by_line[e.line_id].add((e.source, e.target))

    nonempty = [edges for edges in edges_by_line.values() if edges]
    shared = set.intersection(*nonempty) if nonempty else set()
    return {lid for lid in line_ids if edges_by_line[lid] - shared}


def _legend_rows(graph: MetroGraph) -> list[_LegendRow]:
    """Return the ordered legend rows for a graph.

    Each metro line that is not part of a ``legend_combo`` gets its own row, in
    definition order. Each combo named in ``graph.legend_combos`` becomes a
    single row whose swatch shows its constituent lines as adjacent stripes. A
    constituent line is suppressed from its own individual row only while it
    travels entirely within the bundle; if it has a stand-alone segment it
    keeps its individual row too (see ``_combo_standalone_members``).
    """
    suppressed_ids: set[str] = set()
    for line_ids, _label in graph.legend_combos:
        suppressed_ids.update(
            set(line_ids) - _combo_standalone_members(graph, line_ids)
        )

    rows: list[_LegendRow] = []
    for ml in graph.lines.values():
        if ml.id in suppressed_ids:
            continue
        rows.append(_LegendRow(label=ml.display_name, lines=(ml,)))

    for line_ids, label in graph.legend_combos:
        members = tuple(graph.lines[lid] for lid in line_ids if lid in graph.lines)
        if members:
            rows.append(_LegendRow(label=label, lines=members))

    return rows


def _logo_gap(graph: MetroGraph) -> float:
    """Gap between the embedded logo and the legend entries.

    An explicit ``%%metro legend_logo_gap:`` wins; otherwise the default gap
    tracks ``font_scale`` so an enlarged logo keeps proportional breathing room.
    """
    if graph.legend_logo_gap is not None:
        return graph.legend_logo_gap
    return LOGO_GAP * graph.font_scale


def _scale_logo_to_content(
    logo_size: tuple[float, float], text_block_height: float, scale: float = 1.0
) -> tuple[float, float]:
    """Scale a logo against the legend's text block, preserving aspect ratio.

    The logo is sized to ``LOGO_SCALE_FACTOR`` of the text block height, then
    multiplied by the user ``scale`` (``%%metro logo_scale:``). A scale above 1
    can make the logo taller than the text block, in which case the legend box
    grows to contain it.
    """
    orig_w, orig_h = logo_size
    if orig_h <= 0:
        return (0.0, 0.0)
    target_h = text_block_height * LOGO_SCALE_FACTOR * scale
    aspect = orig_w / orig_h
    return (target_h * aspect, target_h)


def _scale_logo_to_width(
    logo_size: tuple[float, float], entries_w: float, scale: float
) -> tuple[float, float]:
    """Scale a logo above or below the entries to their width.

    Capped at the standalone logo's height, so a long row of entries does not
    blow it up.
    """
    orig_w, orig_h = logo_size
    if orig_h <= 0 or orig_w <= 0:
        return (0.0, 0.0)
    aspect = orig_w / orig_h
    target_h = min(entries_w * LOGO_SCALE_FACTOR / aspect, LOGO_HEIGHT) * scale
    return (target_h * aspect, target_h)


@dataclass(frozen=True)
class LegendLayout:
    """Where a legend drawn with its top-left at ``(x, y)`` puts everything.

    Entry ``i`` of a key sits in column ``i % columns`` and row
    ``i // columns``; columns are ``column_pitch`` apart.  Marker key entry
    ``i`` takes cell ``marker_offset + i`` of the grid from ``marker_top``.
    """

    width: float
    height: float
    logo: tuple[float, float, float, float] | None
    entries_left: float
    text_top: float
    columns: int
    column_pitch: float
    marker_top: float
    rows: list[_LegendRow]
    marker_offset: int = 0


def _grid_rows(count: int, columns: int) -> int:
    return -(-count // columns)


def legend_layout(
    graph: MetroGraph,
    theme: Theme,
    x: float = 0.0,
    y: float = 0.0,
    logo_size: tuple[float, float] | None = None,
    rows: list[_LegendRow] | None = None,
    wrap: float | None = None,
) -> LegendLayout | None:
    """Lay out the legend box, or None when it has no entries.

    ``logo_size`` is the logo's unscaled ``(width, height)`` when it sits in the
    legend. A horizontal legend fills rows left to right, as many columns as
    keep the box within ``wrap`` px.
    """
    if not graph.lines:
        return None
    if rows is None:
        rows = _legend_rows(graph)
    if not rows:
        return None

    padding = theme.legend_padding
    line_height = theme.legend_line_height
    text_offset = theme.legend_swatch_width + LEGEND_TEXT_GAP
    labels = [row.label for row in rows]
    labels.extend(entry.caption for entry in graph.marker_legend)
    style = text_style(theme.legend_font_size)
    max_text_width = max(
        DEFAULT_TEXT_METRICS.reserve_width(label, style, TextRole.LEGEND_ENTRY)
        for label in labels
    )
    pitch = text_offset + max_text_width + LEGEND_COLUMN_GAP
    side = graph.legend_logo if logo_size else "left"
    logo_gap = _logo_gap(graph) if logo_size else 0.0
    # A horizontal legend runs its marker key on in the lines' rows.
    inline = graph.legend_layout == "horizontal"
    cells = len(rows) + len(graph.marker_legend) if inline else len(rows)

    def arrange(columns: int) -> LegendLayout:
        line_block_h = _grid_rows(cells, columns) * line_height
        marker_block_h = (
            LEGEND_MARKER_GAP
            + _grid_rows(len(graph.marker_legend), columns) * line_height
            if graph.marker_legend and not inline
            else 0.0
        )
        text_block_h = max(line_block_h + marker_block_h, graph.legend_min_height)
        extra = (columns - 1) * pitch
        entries_w = text_offset + max_text_width + extra
        logo_w = logo_h = 0.0
        if logo_size and side in ("left", "right"):
            logo_w, logo_h = _scale_logo_to_content(
                logo_size, text_block_h, graph.logo_scale
            )
        elif logo_size:
            logo_w, logo_h = _scale_logo_to_width(
                logo_size, entries_w, graph.logo_scale
            )
        if side in ("left", "right"):
            content_h = max(text_block_h, logo_h)
            width = padding * 2 + logo_w + logo_gap + text_offset + max_text_width
            width += extra
            height = padding * 2 + content_h
            text_top = y + padding + (content_h - text_block_h) / 2
            logo_y = y + padding + (content_h - logo_h) / 2
            if side == "left":
                logo_x = x + padding
                entries_left = x + padding + (logo_w + logo_gap if logo_size else 0.0)
            else:
                entries_left = x + padding
                logo_x = entries_left + entries_w + logo_gap
        else:
            inner_w = max(entries_w, logo_w)
            width = padding * 2 + inner_w
            height = padding * 2 + logo_h + logo_gap + text_block_h
            entries_left = x + padding + (inner_w - entries_w) / 2
            logo_x = x + padding + (inner_w - logo_w) / 2
            if side == "top":
                logo_y = y + padding
                text_top = logo_y + logo_h + logo_gap
            else:
                text_top = y + padding
                logo_y = text_top + text_block_h + logo_gap
        return LegendLayout(
            width=width,
            height=height,
            logo=(logo_x, logo_y, logo_w, logo_h) if logo_size else None,
            entries_left=entries_left,
            text_top=text_top,
            columns=columns,
            column_pitch=pitch,
            marker_top=text_top
            if inline
            else text_top + line_block_h + LEGEND_MARKER_GAP,
            rows=rows,
            marker_offset=len(rows) if inline else 0,
        )

    if not inline:
        return arrange(1)
    fitted = next(
        (
            layout
            for columns in range(cells, 0, -1)
            if wrap is None or (layout := arrange(columns)).width <= wrap
        ),
        None,
    )
    if fitted is None:
        return arrange(1)
    # As few columns as keep the same number of rows, so the last row is
    # not left nearly empty.
    rows_needed = _grid_rows(cells, fitted.columns)
    return arrange(_grid_rows(cells, rows_needed))


def compute_legend_dimensions(
    graph: MetroGraph,
    theme: Theme,
    logo_size: tuple[float, float] | None = None,
    rows: list[_LegendRow] | None = None,
    wrap: float | None = None,
) -> tuple[float, float]:
    """Compute the width and height of the legend without rendering it.

    Returns (width, height). Returns (0, 0) if there are no lines.
    logo_size is the original (width, height) of the logo image if present.
    """
    layout = legend_layout(graph, theme, logo_size=logo_size, rows=rows, wrap=wrap)
    return (0.0, 0.0) if layout is None else (layout.width, layout.height)


def _render_swatch(
    d: draw.Drawing,
    row: _LegendRow,
    theme: Theme,
    x0: float,
    entry_y: float,
    swatch_width: float,
    inactive_line_ids: frozenset[str] = frozenset(),
) -> None:
    """Draw the colour swatch for a row.

    A single-line row draws one horizontal segment. A combo row draws each
    constituent line as a stripe at a small vertical offset, so the swatch
    reads as a bundle of adjacent lines, each honouring its style.
    """
    if theme.legend_swatch == SWATCH_BULLET:
        _render_bullets(d, row, theme, x0, entry_y, swatch_width, inactive_line_ids)
        return
    n = len(row.lines)
    if n == 1:
        offsets = [0.0]
    else:
        spacing = min(theme.line_width, theme.legend_line_height / (n + 1))
        offsets = [(i - (n - 1) / 2.0) * spacing for i in range(n)]

    for ml, dy in zip(row.lines, offsets):
        dash_kw = line_style_kwargs(ml.style, theme)
        d.append(
            draw.Line(
                x0,
                entry_y + dy,
                x0 + swatch_width,
                entry_y + dy,
                stroke=effective_line_color(ml, theme, inactive_line_ids),
                stroke_width=theme.line_width,
                stroke_linecap=theme.line_cap,
                **dash_kw,
                **_swatch_paint_class(theme, ml, inactive_line_ids),
            )
        )


_BULLET_DIAMETER = 0.85
_BULLET_FONT = 0.6


def _render_bullets(
    d: draw.Drawing,
    row: _LegendRow,
    theme: Theme,
    x0: float,
    entry_y: float,
    swatch_width: float,
    inactive_line_ids: frozenset[str],
) -> None:
    """Draw a row as a disc per line in its colour, carrying the line's code;
    discs that would overrun the swatch overlap to fit it."""
    diameter = _BULLET_DIAMETER * theme.legend_line_height
    n = len(row.lines)
    step = diameter * 1.1
    if n > 1 and (n - 1) * step + diameter > swatch_width:
        step = max(swatch_width - diameter, 0.0) / (n - 1)
    for i, ml in enumerate(row.lines):
        muted = ml.id in inactive_line_ids
        fill = effective_line_color(ml, theme, inactive_line_ids)
        paint = line_paint_class(theme, ml, muted, "fill")
        cx = x0 + diameter / 2 + i * step
        d.append(
            draw.Circle(
                cx,
                entry_y,
                diameter / 2,
                fill=fill,
                **({"class_": paint} if paint else {}),
            )
        )
        shades = (
            color_pair(theme, "muted_line_color")
            if muted
            else line_color_pair(theme, ml)
        )
        d.append(
            draw.Text(
                ordinal_code(ml.palette_index + 1, theme.line_codes),
                _BULLET_FONT * diameter,
                cx,
                entry_y,
                fill=readable_text_color(*shades),
                font_family=theme.label_font_family,
                font_weight="bold",
                text_anchor="middle",
                dy=TEXT_VCENTER_DY,
            )
        )


def _swatch_paint_class(
    theme: Theme, line: MetroLine, inactive_line_ids: frozenset[str]
) -> dict[str, str]:
    paint = line_paint_class(theme, line, line.id in inactive_line_ids, "stroke")
    return {"class_": paint} if paint else {}


def render_legend(
    d: draw.Drawing,
    graph: MetroGraph,
    theme: Theme,
    x: float,
    y: float,
    inactive_line_ids: frozenset[str] = frozenset(),
    logo_path: str | None = None,
    logo_path_light: str | None = None,
    logo_path_dark: str | None = None,
    logo_size: tuple[float, float] | None = None,
    wrap: float | None = None,
) -> None:
    """Render a legend showing all metro lines and their colors.

    Positioned at (x, y), rendering downward. If a logo path and logo_size are
    provided, the logo is embedded inside the legend box on the
    ``%%metro legend_logo:`` side of the line entries.

    ``logo_path`` is the always-shown single-path logo (backwards compatible).
    ``logo_path_light`` and ``logo_path_dark`` select adaptive rendering via
    SVG masks: each variant is shown only in its respective color-scheme mode.
    Either variant may be omitted to produce a single-mode adaptive logo
    (e.g. light-only or dark-only).
    """
    layout = legend_layout(graph, theme, x, y, logo_size, wrap=wrap)
    if layout is None:
        return

    line_height = theme.legend_line_height
    swatch_width = theme.legend_swatch_width
    text_offset = swatch_width + LEGEND_TEXT_GAP

    frame: dict[str, object] = {}
    if theme.legend_stroke and theme.legend_stroke_width:
        frame = {
            "stroke": theme.legend_stroke,
            "stroke_width": theme.legend_stroke_width,
        }
    d.append(
        draw.Rectangle(
            x,
            y,
            layout.width,
            layout.height,
            rx=theme.legend_corner_radius,
            ry=theme.legend_corner_radius,
            fill=theme.legend_fill,
            class_=_ns("nf-metro-legend-bg"),
            **frame,
        )
    )

    has_adaptive = bool(logo_path_light) or bool(logo_path_dark)
    active_logo = logo_path_dark or logo_path_light or logo_path
    if active_logo and layout.logo is not None:
        logo_x, logo_y, scaled_w, scaled_h = layout.logo
        if has_adaptive:
            dark_mask_id, light_mask_id = _adaptive_logo_mask_ids()
            defs_parts = []
            if logo_path_dark:
                defs_parts.append(
                    f'<mask id="{dark_mask_id}" maskContentUnits="objectBoundingBox">'
                    f'<rect width="1" height="1" fill="light-dark(#000,#fff)"/>'
                    f"</mask>"
                )
            if logo_path_light:
                defs_parts.append(
                    f'<mask id="{light_mask_id}" maskContentUnits="objectBoundingBox">'
                    f'<rect width="1" height="1" fill="light-dark(#fff,#000)"/>'
                    f"</mask>"
                )
            d.append(draw.Raw(f"<defs>{''.join(defs_parts)}</defs>"))
            if logo_path_dark:
                d.append(
                    draw.Image(
                        logo_x,
                        logo_y,
                        scaled_w,
                        scaled_h,
                        mask=f"url(#{dark_mask_id})",
                        **logo_image_kwargs(logo_path_dark),
                    )
                )
            if logo_path_light:
                d.append(
                    draw.Image(
                        logo_x,
                        logo_y,
                        scaled_w,
                        scaled_h,
                        mask=f"url(#{light_mask_id})",
                        **logo_image_kwargs(logo_path_light),
                    )
                )
        elif logo_path:
            d.append(
                draw.Image(
                    logo_x,
                    logo_y,
                    scaled_w,
                    scaled_h,
                    **logo_image_kwargs(logo_path),
                )
            )

    for i, row in enumerate(layout.rows):
        left = layout.entries_left + (i % layout.columns) * layout.column_pitch
        entry_y = (
            layout.text_top + (i // layout.columns) * line_height + line_height / 2
        )

        _render_swatch(
            d,
            row,
            theme,
            left,
            entry_y,
            swatch_width,
            inactive_line_ids,
        )

        d.append(
            draw.Text(
                row.label,
                theme.legend_font_size,
                left + text_offset,
                entry_y,
                fill=theme.legend_text_color,
                font_family=theme.label_font_family,
                dy=TEXT_VCENTER_DY,
                class_=_ns("nf-metro-legend-text"),
            )
        )

    if graph.marker_legend:
        _render_marker_key(d, graph, theme, layout, text_offset, line_height)


def _render_marker_key(
    d: draw.Drawing,
    graph: MetroGraph,
    theme: Theme,
    layout: LegendLayout,
    text_offset: float,
    line_height: float,
) -> None:
    """Render the marker shape/fill key, below the line entries or inline after them."""
    r = LEGEND_MARKER_RADIUS
    stroke = theme.marker_stroke
    stroke_cls = _ns("nf-metro-marker-stroke")
    for i, entry in enumerate(graph.marker_legend, start=layout.marker_offset):
        left_x = layout.entries_left + (i % layout.columns) * layout.column_pitch
        swatch_cx = left_x + theme.legend_swatch_width / 2
        entry_y = (
            layout.marker_top + (i // layout.columns) * line_height + line_height / 2
        )
        fill = marker_fill_color(entry.style.fill, theme)
        if entry.style.shape == MARKER_SHAPE_CIRCLE:
            d.append(
                draw.Circle(
                    swatch_cx,
                    entry_y,
                    r,
                    fill=fill,
                    stroke=stroke,
                    stroke_width=theme.station_stroke_width,
                    class_=stroke_cls,
                )
            )
        else:
            half_w = (
                r * LEGEND_MARKER_PILL_RATIO
                if entry.style.shape == MARKER_SHAPE_PILL
                else r
            )
            rx = marker_corner_radius(entry.style.shape, r)
            d.append(
                draw.Rectangle(
                    swatch_cx - half_w,
                    entry_y - r,
                    half_w * 2,
                    r * 2,
                    rx=rx,
                    ry=rx,
                    fill=fill,
                    stroke=stroke,
                    stroke_width=theme.station_stroke_width,
                    class_=stroke_cls,
                )
            )
        d.append(
            draw.Text(
                entry.caption,
                theme.legend_font_size,
                left_x + text_offset,
                entry_y,
                fill=theme.legend_text_color,
                font_family=theme.label_font_family,
                dy=TEXT_VCENTER_DY,
                class_=_ns("nf-metro-legend-text"),
            )
        )
