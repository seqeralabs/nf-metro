"""A comparison viewer for whole map renders, shared by the HTML review pages.

One viewer shows several renders of the same map ("views"). The reader flips
between them in place, sees them side by side, or sees a difference blend of
two, and zooms with every view drawn at one shared scale, so a flip shows only
what really moved. ``scripts/build_render_diff.py`` and the ``decision-page``
skill both build their pages from it.

A page inlines :data:`CSS` and :data:`JS` once and calls :func:`viewer` per
map. The CSS reads its colours from ``--cv-*`` custom properties that the host
page maps onto its own palette. The script exposes ``window.CompareViewer``
with ``setView(root, key)`` and ``radios(group)`` for host scripts.
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass
from html import escape
from pathlib import Path

_HERE = Path(__file__).resolve().parent
CSS = (_HERE / "compare_viewer.css").read_text(encoding="utf-8")
JS = (_HERE / "compare_viewer.js").read_text(encoding="utf-8")

_SVG_OPEN_RE = re.compile(r"<svg\b[^>]*>", re.DOTALL)
_VIEWBOX_RE = re.compile(
    r'\bviewBox="\s*[-\d.]+[\s,]+[-\d.]+[\s,]+([\d.]+)[\s,]+([\d.]+)'
)
_SIZE_RE = re.compile(r'\b(width|height)="([\d.]+)(?:px)?"')


@dataclass(frozen=True)
class View:
    """One render of the map.

    *body* is the media markup (an ``<img>`` or inline ``<svg>``), or ``None``
    when there is no render; *missing* is then the text shown in its place.
    *size* is the render's natural ``(width, height)``; when unknown the
    script reads it from the loaded image.
    """

    key: str
    tab: str
    caption: str
    body: str | None
    size: tuple[float, float] | None = None
    missing: str = "No render"


def svg_size(svg: str) -> tuple[float, float] | None:
    """Natural size of an SVG document from its root ``viewBox`` or size."""
    m = _SVG_OPEN_RE.search(svg)
    if not m:
        return None
    root = m.group(0)
    vb = _VIEWBOX_RE.search(root)
    if vb:
        return float(vb.group(1)), float(vb.group(2))
    dims = dict(_SIZE_RE.findall(root))
    if "width" in dims and "height" in dims:
        return float(dims["width"]), float(dims["height"])
    return None


def image_size(path: Path) -> tuple[float, float] | None:
    """Natural size of a PNG or SVG file, or ``None`` for other formats."""
    suffix = path.suffix.lower()
    if suffix == ".svg":
        return svg_size(path.read_text(encoding="utf-8", errors="replace"))
    if suffix == ".png":
        head = path.read_bytes()[:24]
        if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
            w, h = struct.unpack(">II", head[16:24])
            return float(w), float(h)
    return None


def _figure(v: View) -> str:
    if v.body is None:
        media = f'<div class="cv-media cv-none"><span>{escape(v.missing)}</span></div>'
    else:
        size = f' data-w="{v.size[0]:g}" data-h="{v.size[1]:g}"' if v.size else ""
        media = f'<div class="cv-media"{size}>{v.body}</div>'
    return (
        f'<figure class="cv-fig" data-v="{escape(v.key)}">{media}'
        f"<figcaption>{v.caption}</figcaption></figure>"
    )


def viewer(views: list[View], label: str, default: str | None = None) -> str:
    """Markup for one map's viewer. *label* names the map for screen readers.

    *default* is the key of the view shown first: a view's key, ``"both"`` or
    ``"diff"``; the first view when omitted.
    """
    if not views:
        raise ValueError("a viewer needs at least one view")
    keys = [v.key for v in views]
    if len(set(keys)) != len(keys):
        raise ValueError(f"duplicate view keys {keys}")
    tabs = ""
    if len(views) > 1:
        radio = '<button type="button" role="radio" aria-checked="false"'
        buttons = [f'{radio} data-v="{escape(v.key)}">{v.tab}</button>' for v in views]
        buttons.append(f'{radio} data-v="both">Side by side</button>')
        if sum(v.body is not None for v in views) >= 2:
            buttons.append(f'{radio} data-v="diff">Difference</button>')
        tabs = (
            '<div class="cv-views" role="radiogroup" aria-label="View">'
            f"{''.join(buttons)}</div>"
        )
    zoom = "".join(
        f'<button type="button" data-z="{z}" aria-pressed="false">{name}</button>'
        for z, name in ((1, "Fit"), (2, "2×"), (4, "4×"))
    )
    first = default or keys[0]
    return (
        f'<div class="cv" data-default="{escape(first)}">'
        f'<div class="cv-bar">{tabs}'
        f'<div class="cv-zoom" role="group" aria-label="Zoom">{zoom}</div></div>'
        '<p class="cv-cap" aria-live="polite"></p>'
        f'<div class="cv-port" tabindex="0" role="group" aria-label="{escape(label)}">'
        f'<div class="cv-stage">{"".join(_figure(v) for v in views)}</div></div>'
        '<p class="cv-hint"></p></div>'
    )
