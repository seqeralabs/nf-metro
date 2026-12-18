"""Placement invariants for the bundled legend+logo block.

The ``%%metro legend:`` directive positions the joint block (the legend with
its embedded logo). Bare corner keywords stay content-anchored with the
historical overlap fallback; the explicit ``| canvas``, ``| dx,dy`` and
absolute ``x,y`` forms pin the block precisely and skip that fallback.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nf_metro.api import resolve_theme
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.routing import route_edges_centred
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.render import svg as S
from nf_metro.render.constants import CANVAS_PADDING
from nf_metro.render.section_header import resolve_all_section_headers
from nf_metro.themes import DEFAULT_DARK_THEME

EXAMPLES = Path(__file__).parent.parent / "examples"
EXAMPLE_TOPOLOGIES = EXAMPLES / "topologies"

# rnaseq_sections has content filling its lower-right (so a content `br`
# overlaps a section and relocates); differentialabundance has a clear
# lower-right (so `br` lands without relocating). Exercising both proves
# the invariants generalise across the two overlap regimes.
FIXTURES = [
    EXAMPLES / "rnaseq_sections.mmd",
    EXAMPLES / "differentialabundance.mmd",
]


def _with_legend(path: Path, directive: str) -> str:
    """Return the fixture text with its legend directive replaced."""
    body = [
        ln
        for ln in path.read_text().splitlines()
        if not ln.strip().startswith("%%metro legend:")
    ]
    return f"%%metro legend: {directive}\n" + "\n".join(body) + "\n"


def _place(text: str, source_dir: Path):
    """Run the render-time legend placement and return its geometry.

    Returns (graph, (lx, ly, lw, lh, show), max_x, max_y, content_left).
    """
    graph = parse_metro_mermaid(text)
    graph.source_dir = str(source_dir)
    compute_layout(graph)
    offsets = S.compute_station_offsets(graph)
    routes = route_edges_centred(graph, station_offsets=offsets)
    polylines = [S.apply_route_offsets(route, offsets) for route in routes]
    content_origin = S._content_origin(graph, polylines, False, padding=CANVAS_PADDING)
    max_x, max_y = S._compute_canvas_bounds(graph, routes, False)
    placement = graph.legend_placement
    resolved_logo = S.resolve_logo_file(graph.logo_path, graph.source_dir)
    logo_in_legend = bool(resolved_logo) and placement.position != "none"
    logo_w, logo_h = (
        S.compute_logo_dimensions(resolved_logo) if resolved_logo else (0.0, 0.0)
    )
    res = S._position_legend(
        graph,
        DEFAULT_DARK_THEME,
        max_x,
        max_y,
        CANVAS_PADDING,
        logo_in_legend,
        logo_w,
        logo_h,
        placement,
        routes,
        {},
        content_origin,
    )
    return graph, res, max_x, max_y, content_origin[0], routes


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda p: p.stem)
def test_legend_absolute_coordinates_land_exactly(fixture):
    """`legend: X,Y` pins the block top-left to exactly (X, Y)."""
    graph, (lx, ly, _lw, _lh, show), *_ = _place(
        _with_legend(fixture, "137,529"), fixture.parent
    )
    assert graph.legend_placement.at == (137.0, 529.0)
    assert show
    assert lx == pytest.approx(137.0)
    assert ly == pytest.approx(529.0)


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda p: p.stem)
def test_legend_offset_applies_and_skips_fallback(fixture):
    """`legend: br | dx,dy` lands at the br anchor plus the offset.

    The block must NOT relocate to bottom-left even when the br anchor would
    overlap a section (the historical fallback is disabled for explicit pins).
    """
    dx, dy = 40.0, -30.0
    _g, (lx, ly, lw, lh, show), max_x, max_y, _cl, _routes = _place(
        _with_legend(fixture, f"br | {dx:+},{dy:+}"), fixture.parent
    )
    assert show
    inset = S.LEGEND_INSET
    assert lx == pytest.approx(max_x - lw - inset + dx)
    assert ly == pytest.approx(max_y - lh - inset + dy)


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda p: p.stem)
def test_legend_canvas_anchor_pins_bottom_right(fixture):
    """`legend: br | canvas` pins the block to the canvas bottom-right.

    Even when the corner overlaps a section (rnaseq_sections), the block stays
    pinned right rather than relocating to the bottom-left.
    """
    _g, (lx, ly, lw, lh, show), max_x, max_y, content_left, _routes = _place(
        _with_legend(fixture, "br | canvas"), fixture.parent
    )
    assert show
    inset = S.LEGEND_INSET
    assert lx == pytest.approx(max_x - lw - inset)
    assert ly == pytest.approx(max_y - lh - inset)
    # Pinned to the right, not dumped at the content-left margin.
    assert lx > content_left + lw


def test_bare_corner_keeps_overlap_fallback():
    """Backward-compat lock: a bare `legend: br` that overlaps still relocates.

    rnaseq_sections' lower-right is occupied, so the casual corner keyword must
    keep falling back to the bottom-left below content (unchanged behaviour).
    """
    fixture = EXAMPLES / "rnaseq_sections.mmd"
    _g, (lx, ly, _lw, lh, show), _max_x, max_y, content_left, _routes = _place(
        _with_legend(fixture, "br"), fixture.parent
    )
    assert show
    assert lx == pytest.approx(content_left)
    assert ly > max_y - lh


def test_default_bottom_legend_clears_a_wrapped_header():
    """The default `bottom` legend must not land under a wrapped header.

    top_entry_header_clash's second section wraps its title onto two lines in
    ``below`` mode, reaching past its own section box; the legend's default
    bottom placement must account for that reach, not just the section boxes.
    """
    fixture = EXAMPLE_TOPOLOGIES / "top_entry_header_clash.mmd"
    graph = parse_metro_mermaid(fixture.read_text())
    compute_layout(graph)
    offsets = S.compute_station_offsets(graph)
    routes = route_edges_centred(graph, station_offsets=offsets)
    polylines = [S.apply_route_offsets(route, offsets) for route in routes]
    theme = resolve_theme(graph)
    header_placements = resolve_all_section_headers(
        graph, theme.section_label_font_size, polylines, theme.title_font_size
    )
    max_x, max_y = S._compute_canvas_bounds(graph, routes, False, header_placements)
    lx, ly, lw, lh, show = S._position_legend(
        graph,
        theme,
        max_x,
        max_y,
        CANVAS_PADDING,
        False,
        0.0,
        0.0,
        graph.legend_placement,
        routes,
        header_placements,
        S._content_origin(graph, polylines, False, padding=CANVAS_PADDING),
    )
    assert show
    assert not S._legend_overlaps_headers(lx, ly, lw, lh, header_placements)


def test_keyword_legend_never_overlaps_routes():
    """A bare corner keyword relocates so the block clears all routes.

    On legend_logo_placement the QC line runs across the lower-left where a
    bare `bl` would sit, so auto-placement must move the block off the route.
    """
    fixture = EXAMPLES / "legend_logo_placement.mmd"
    _g, (lx, ly, lw, lh, show), _mx, _my, _cl, routes = _place(
        _with_legend(fixture, "bl"), fixture.parent
    )
    assert show
    assert not S._legend_overlaps_routes(
        lx, ly, lw, lh, routes, S.LEGEND_ROUTE_CLEARANCE
    )


def test_explicit_pin_warns_on_route_overlap():
    """An explicit pin is honoured as placed but warns when it hits a route."""
    fixture = EXAMPLES / "legend_logo_placement.mmd"
    with pytest.warns(UserWarning, match="overlaps a section or route"):
        _place(_with_legend(fixture, "bl | canvas"), fixture.parent)
