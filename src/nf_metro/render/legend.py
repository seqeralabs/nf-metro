"""Legend generation for metro map SVGs."""

from __future__ import annotations

__all__ = [
    "LegendLayout",
    "LegendSlot",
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


def _rasterize_svg_logo(svg_bytes: bytes) -> "PILImageType":
    """Rasterize SVG logo bytes via ``resvg_py`` so Pillow can read dimensions."""
    import resvg_py
    from PIL import Image as PILImage

    try:
        svg_text = svg_bytes.decode("utf-8")
        png_bytes = resvg_py.svg_to_bytes(svg_string=svg_text)
        return PILImage.open(BytesIO(png_bytes))
    except (UnicodeDecodeError, ValueError, OSError) as exc:
        raise ValueError(f"logo SVG could not be parsed or rasterized: {exc}") from exc


def open_logo_image(path: str) -> "PILImageType":
    """Open a logo image from a data URI or a file path.

    SVG files and ``data:image/svg+xml;base64,...`` URIs are rasterized with
    ``resvg_py`` for dimension measurement while preserving vector embedding.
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
            mime = header.split(";", 1)[0].strip().lower()
            if mime == "data:image/svg+xml":
                return _rasterize_svg_logo(decoded)
            return PILImage.open(BytesIO(decoded))
        except (binascii.Error, UnidentifiedImageError, OSError) as exc:
            raise ValueError(
                "logo data URI's base64 payload could not be decoded as an "
                f"image: {exc}"
            ) from exc
    if Path(path).suffix.lower() == ".svg":
        return _rasterize_svg_logo(Path(path).read_bytes())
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

    @property
    def named_line_id(self) -> str | None:
        """The line whose display name is this row's label, if there is one."""
        if len(self.lines) == 1 and self.label == self.lines[0].display_name:
            return self.lines[0].id
        return None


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
class LegendSlot:
    """Where one key entry sits: its left edge and width, and its centre
    ``top + index * line_height + line_height / 2``."""

    x: float
    top: float
    index: int
    width: float


@dataclass(frozen=True)
class LegendLayout:
    """Where a legend drawn with its top-left at ``(x, y)`` puts everything.

    ``slots`` holds the line entries, then the marker key entries, in order;
    ``grid`` gives each one's ``(column, row)``.  ``end`` puts each swatch
    after its label, for a legend aligned right.
    """

    width: float
    height: float
    logo: tuple[float, float, float, float] | None
    rows: list[_LegendRow]
    slots: tuple[LegendSlot, ...]
    grid: tuple[tuple[int, int], ...]
    end: bool = False

    @property
    def columns(self) -> int:
        return max(column for column, _ in self.grid) + 1

    def cell(self, i: int) -> tuple[int, int]:
        """``(column, row)`` of entry ``i``."""
        return self.grid[i]


def _offsets(widths: list[float], room: float, align: str) -> list[float]:
    """Each item's start along a run *room* long, items *widths* long with
    ``LEGEND_COLUMN_GAP`` between them, placed as *align* says."""
    gap = LEGEND_COLUMN_GAP
    slack = room - (sum(widths) + gap * (len(widths) - 1))
    first, step = 0.0, gap
    if align == "right":
        first = slack
    elif align == "center":
        first = slack / 2
    elif align == "between" and len(widths) > 1:
        step = gap + slack / (len(widths) - 1)
    elif align == "evenly":
        first = slack / (len(widths) + 1)
        step = gap + first
    offsets = []
    for width in widths:
        offsets.append(first)
        first += width + step
    return offsets


def _packed(widths: list[float], room: float) -> list[list[int]]:
    """Entries in rows, each filled left to right as far as *room* allows."""
    rows: list[list[int]] = []
    used = 0.0
    for i, width in enumerate(widths):
        if rows and used + LEGEND_COLUMN_GAP + width <= room + 1e-6:
            rows[-1].append(i)
            used += LEGEND_COLUMN_GAP + width
        else:
            rows.append([i])
            used = width
    return rows


def _balanced(widths: list[float], count: int) -> list[list[int]]:
    """The narrowest packing of *widths* into at most *count* rows."""
    n = len(widths)
    spans = sorted(
        {
            sum(widths[i : j + 1]) + LEGEND_COLUMN_GAP * (j - i)
            for i in range(n)
            for j in range(i, n)
        }
    )
    return next(
        packed
        for room in spans
        if room >= max(widths) and len(packed := _packed(widths, room)) <= count
    )


def _slots(
    groups: list[list[int]] | None,
    across: bool,
    natural: list[float],
    group_w: list[float],
    run: tuple[float, float],
    align: str,
    tops: tuple[float, float],
    lines: int,
) -> tuple[tuple[LegendSlot, ...], tuple[tuple[int, int], ...]]:
    """Each entry's slot and ``(column, row)``, for :func:`legend_layout`.

    *run* is the left edge and length the entries take; *tops* the tops of
    the line block and of a stacked marker key.
    """
    left, room = run
    text_top, marker_top = tops
    count = len(natural)
    slots: list[LegendSlot] = [LegendSlot(0.0, 0.0, 0, 0.0)] * count
    grid: list[tuple[int, int]] = [(0, 0)] * count
    if across and groups is not None:
        for r, g in enumerate(groups):
            widths = [natural[i] for i in g]
            offsets = _offsets(widths, room, align)
            for k, (i, offset, w) in enumerate(zip(g, offsets, widths)):
                slots[i] = LegendSlot(left + offset, text_top, r, w)
                grid[i] = (k, r)
        return tuple(slots), tuple(grid)
    columns = [list(range(count))] if groups is None else groups
    for c, (g, start) in enumerate(zip(columns, _offsets(group_w, room, align))):
        for k, i in enumerate(g):
            # Aligned right, an entry ends at its column's right edge.
            w = natural[i] if align == "right" else group_w[c]
            x = left + start + (group_w[c] - w)
            if groups is None and i >= lines:
                slots[i] = LegendSlot(x, marker_top, i - lines, w)
            else:
                slots[i] = LegendSlot(x, text_top, k, w)
            grid[i] = (c, k)
    return tuple(slots), tuple(grid)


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
    legend. A horizontal legend packs its entries into rows at their own
    widths, in as few rows as keep the box within ``wrap`` px, and those rows
    as even as they can be.

    A set ``legend_width`` or ``legend_height`` sizes the box instead: a
    horizontal legend fills each row as far as the width allows, a vertical
    one each column as far as the height allows, and a size too small for
    the entries or the logo grows to the least that holds them.
    ``legend_align`` places the entries in the room they leave; unset, they
    sit left, or centred under or over a wider logo.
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
    natural = [
        text_offset + DEFAULT_TEXT_METRICS.advance(label, style, TextRole.LEGEND_ENTRY)
        for label in labels
    ]
    side = graph.legend_logo if logo_size else "left"
    logo_gap = _logo_gap(graph) if logo_size else 0.0
    horizontal = graph.legend_layout == "horizontal"
    width_req, height_req = graph.legend_width, graph.legend_height
    count, lines = len(labels), len(rows)
    markers = count - lines

    def arrange(groups: list[list[int]] | None, across: bool = False) -> LegendLayout:
        """The box for *groups* of entries: rows when *across*, else columns;
        None is the classic stack, the marker key below the lines."""
        if groups is None:
            line_block_h = lines * line_height
            marker_block_h = (
                LEGEND_MARKER_GAP + markers * line_height if markers else 0.0
            )
            group_w = [text_offset + max_text_width]
            entries_w = group_w[0]
        elif across:
            line_block_h = len(groups) * line_height
            marker_block_h = 0.0
            group_w = [
                sum(natural[i] for i in g) + LEGEND_COLUMN_GAP * (len(g) - 1)
                for g in groups
            ]
            entries_w = max(group_w)
        else:
            line_block_h = max(len(g) for g in groups) * line_height
            marker_block_h = 0.0
            group_w = [max(natural[i] for i in g) for g in groups]
            entries_w = sum(group_w) + LEGEND_COLUMN_GAP * (len(groups) - 1)
        text_block_h = max(line_block_h + marker_block_h, graph.legend_min_height)
        # Without legend_width/legend_height the box takes its natural size;
        # fill_w and fill_h only ever grow it.
        fill_w = (width_req or 0.0) - padding * 2
        fill_h = (height_req or 0.0) - padding * 2
        logo_w = logo_h = 0.0
        if logo_size and side in ("left", "right"):
            logo_w, logo_h = _scale_logo_to_content(
                logo_size, text_block_h, graph.logo_scale
            )
        elif logo_size:
            logo_w, logo_h = _scale_logo_to_width(
                logo_size, entries_w, graph.logo_scale
            )
        room = entries_w
        if side in ("left", "right"):
            content_h = max(text_block_h, logo_h, fill_h)
            if groups is None:
                natural_w = (
                    padding * 2 + logo_w + logo_gap + text_offset + max_text_width
                )
            else:
                natural_w = padding * 2 + logo_w + logo_gap + entries_w
            width = max(natural_w, width_req or 0.0)
            room += width - natural_w
            height = padding * 2 + content_h
            text_top = y + padding + (content_h - text_block_h) / 2
            logo_y = y + padding + (content_h - logo_h) / 2
            if side == "left":
                logo_x = x + padding
                entries_left = x + padding + (logo_w + logo_gap if logo_size else 0.0)
            else:
                entries_left = x + padding
                logo_x = entries_left + entries_w + logo_gap + (width - natural_w)
        else:
            inner_w = max(entries_w, logo_w, fill_w)
            width = padding * 2 + inner_w
            natural_h = padding * 2 + logo_h + logo_gap + text_block_h
            height = max(natural_h, height_req or 0.0)
            if graph.legend_align is None:
                entries_left = x + padding + (inner_w - entries_w) / 2
            else:
                entries_left, room = x + padding, inner_w
            logo_x = x + padding + (inner_w - logo_w) / 2
            top = y + padding + (height - natural_h) / 2
            if side == "top":
                logo_y = top
                text_top = logo_y + logo_h + logo_gap
            else:
                text_top = top
                logo_y = text_top + text_block_h + logo_gap
        align = graph.legend_align or "left"
        marker_top = text_top + line_block_h + LEGEND_MARKER_GAP
        slots, grid = _slots(
            groups,
            across,
            natural,
            group_w,
            (entries_left, room),
            align,
            (text_top, marker_top),
            lines,
        )
        return LegendLayout(
            width=width,
            height=height,
            logo=(logo_x, logo_y, logo_w, logo_h) if logo_size else None,
            rows=rows,
            slots=tuple(slots),
            grid=tuple(grid),
            end=align == "right",
        )

    if horizontal and width_req is not None:
        # Each row as full as the width allows, beside a logo as tall as the
        # rows it would take.
        for most in range(1, count + 1):
            room = width_req - padding * 2
            if logo_size and side in ("left", "right"):
                text_block_h = max(most * line_height, graph.legend_min_height)
                logo_w = _scale_logo_to_content(
                    logo_size, text_block_h, graph.logo_scale
                )[0]
                room -= logo_w + logo_gap
            packed = _packed(natural, room)
            if len(packed) <= most:
                return arrange(packed, True)
    if not horizontal and height_req is not None:
        if arrange(None).height <= height_req:
            return arrange(None)
        for per_column in range(count - 1, 0, -1):
            columns = [
                list(range(i, min(i + per_column, count)))
                for i in range(0, count, per_column)
            ]
            flowed = arrange(columns)
            if flowed.height <= height_req or per_column == 1:
                return flowed
    if not horizontal:
        return arrange(None)
    for most in range(1, count + 1):
        layout = arrange(_balanced(natural, most), True)
        if wrap is None or layout.width <= wrap or most == count:
            return layout
    raise AssertionError("unreachable")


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

    for slot, row in zip(layout.slots, layout.rows):
        entry_y = slot.top + slot.index * line_height + line_height / 2
        left = _swatch_left(layout, slot, swatch_width)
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
            _entry_text(
                row.label, layout, slot, theme, entry_y, line_id=row.named_line_id
            )
        )

    if graph.marker_legend:
        _render_marker_key(d, graph, theme, layout, line_height)


def _swatch_left(layout: LegendLayout, slot: LegendSlot, swatch_width: float) -> float:
    return slot.x + slot.width - swatch_width if layout.end else slot.x


def _entry_text(
    label: str,
    layout: LegendLayout,
    slot: LegendSlot,
    theme: Theme,
    entry_y: float,
    line_id: str | None = None,
) -> draw.Text:
    """An entry's label: after its swatch, or ending before it when aligned right.

    *line_id* marks the text as that line's display name."""
    text_offset = theme.legend_swatch_width + LEGEND_TEXT_GAP
    anchor = {"text_anchor": "end"} if layout.end else {}
    return draw.Text(
        label,
        theme.legend_font_size,
        slot.x + slot.width - text_offset if layout.end else slot.x + text_offset,
        entry_y,
        fill=theme.legend_text_color,
        font_family=theme.label_font_family,
        dy=TEXT_VCENTER_DY,
        class_=_ns("nf-metro-legend-text"),
        **anchor,
        **({"data-line-id": line_id} if line_id else {}),
    )


def _render_marker_key(
    d: draw.Drawing,
    graph: MetroGraph,
    theme: Theme,
    layout: LegendLayout,
    line_height: float,
) -> None:
    """Render the marker shape/fill key, below the line entries or inline after them."""
    r = LEGEND_MARKER_RADIUS
    stroke = theme.marker_stroke
    stroke_cls = _ns("nf-metro-marker-stroke")
    slots = layout.slots[len(layout.rows) :]
    for slot, entry in zip(slots, graph.marker_legend):
        left_x = _swatch_left(layout, slot, theme.legend_swatch_width)
        swatch_cx = left_x + theme.legend_swatch_width / 2
        entry_y = slot.top + slot.index * line_height + line_height / 2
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
        d.append(_entry_text(entry.caption, layout, slot, theme, entry_y))
