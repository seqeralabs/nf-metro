"""Render-geometry validation reads the drawn SVG as its own oracle (#679).

:func:`~nf_metro.render.validate.validate_render` parses a rendered SVG back
into node markers (embedded manifest), route polylines (drawn ``<path>`` ink),
and label ink boxes (drawn ``<text>`` ink) and checks the picture as drawn --
the geometry the pre-render layout guards never see, including render-time
offsets and the wrapped-label lift.

These tests pin that the clean gallery corpus has zero label strikes, marker
crossings, and offset-collapses; that an injected defect of each kind is caught
while its accepted idiom (a station's own line leaving its marker, a rail
interchange, a same-slot bundle) is not; and that the SVG parser recovers
smoothing corners exactly and breaks at bridge-hop gaps rather than spanning
them.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import pytest
from corpus_sweep import corpus_check, corpus_layout

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.labels import LabelPlacement
from nf_metro.manifest import read_manifest
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import MetroGraph
from nf_metro.render import build_render_plan, emit_render_plan, validate_render
from nf_metro.render.plan import RenderPlan
from nf_metro.render.validate import (
    CHEVRON_OFF_STROKE,
    LABEL_STRIKE,
    MARKER_CROSS,
    OFFSET_COLLAPSE,
    check_chevrons_on_stroke,
    check_marker_crossings,
    drawn_segments,
    parse_rail_station_ids,
    parse_route_polylines,
    parse_station_labels,
)
from nf_metro.themes import THEMES

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
TOPOLOGIES = EXAMPLES / "topologies"


CORPUS = [
    path.relative_to(EXAMPLES).as_posix()
    for path in sorted(EXAMPLES.glob("*.mmd")) + sorted(TOPOLOGIES.glob("*.mmd"))
]
_PLANS = {}


@lru_cache(maxsize=None)
def _layout(rel_name: str) -> MetroGraph:
    path = EXAMPLES / rel_name
    graph = parse_metro_mermaid(path.read_text())
    graph.source_dir = str(path.parent)
    compute_layout(graph)
    return graph


def _render_in_own_style(graph: MetroGraph) -> tuple[str, RenderPlan]:
    """``(svg, plan)`` of a laid-out *graph* in its own style."""
    theme_name = graph.style if graph.style in THEMES else "default"
    plan = build_render_plan(graph, THEMES[theme_name])
    return emit_render_plan(plan), plan


@lru_cache(maxsize=None)
def _render(rel_name: str) -> str:
    svg, _PLANS[rel_name] = _render_in_own_style(_layout(rel_name))
    return svg


@corpus_check(CORPUS, path_of=lambda name: EXAMPLES / name)
def test_clean_corpus_has_no_render_geometry_findings(name: str) -> None:
    """Gallery renders have no label, marker, or offset geometry defects."""
    svg, plan = _render_in_own_style(corpus_layout(EXAMPLES / name))
    findings = validate_render(svg, plan=plan)
    strikes = [f for f in findings if f.kind == LABEL_STRIKE]
    assert not strikes, f"{name}: {[f.message for f in strikes]}"
    crossings = [f for f in findings if f.kind == MARKER_CROSS]
    assert not crossings, f"{name}: {[f.message for f in crossings]}"
    collapses = [f for f in findings if f.kind == OFFSET_COLLAPSE]
    assert not collapses, f"{name}: {[f.message for f in collapses]}"
    chevrons = [f for f in findings if f.kind == CHEVRON_OFF_STROKE]
    assert not chevrons, f"{name}: {[f.message for f in chevrons]}"


def _a_foreign_label(svg: str) -> tuple[str, float, float, str]:
    """A station label plus a line that station does not carry.

    Returns ``(station_id, label_x, label_y, foreign_line_id)`` for a label
    whose station omits at least one defined line, so a segment drawn across it
    is an unambiguous strike by a non-consumer.
    """
    manifest = read_manifest(svg)
    nodes = {n["id"]: n for n in manifest["nodes"]}
    all_lines = [grp["id"] for grp in manifest["groups"]]
    for placement, _font_size in parse_station_labels(svg):
        node = nodes.get(placement.station_id)
        if node is None:
            continue
        foreign = [lid for lid in all_lines if lid not in node.get("groups", ())]
        if foreign:
            return placement.station_id, placement.x, placement.y, foreign[0]
    raise AssertionError("no label with a non-consumer line found")


def _inject_segment(
    svg: str, line_id: str, p1: tuple[float, float], p2: tuple[float, float]
) -> str:
    seg = (
        f'<path d="M{p1[0]},{p1[1]} L{p2[0]},{p2[1]}" '
        f'class="metro-line-{line_id}" data-line-id="{line_id}" />'
    )
    return svg.replace("</svg>", seg + "</svg>")


def test_validate_render_flags_injected_strike() -> None:
    """A foreign line drawn through a label's centre is reported as a strike."""
    svg = _render("rnaseq_sections.mmd")
    station_id, x, y, foreign = _a_foreign_label(svg)
    struck = _inject_segment(svg, foreign, (x - 40, y), (x + 40, y))

    findings = validate_render(struck)
    strikes = [f for f in findings if f.kind == LABEL_STRIKE]
    assert len(strikes) == 1
    assert strikes[0].line_id == foreign
    assert strikes[0].station_id == station_id


def _a_carried_label(svg: str) -> tuple[LabelPlacement, dict, str]:
    manifest = read_manifest(svg)
    nodes = {n["id"]: n for n in manifest["nodes"]}
    placement = next(
        pl for pl, _ in parse_station_labels(svg) if nodes[pl.station_id].get("groups")
    )
    node = nodes[placement.station_id]
    return placement, node, node["groups"][0]


def test_a_carried_line_leaving_its_station_through_the_label_is_exempt() -> None:
    """The station's own line, drawn from its marker, may cross its name."""
    svg = _render("rnaseq_sections.mmd")
    placement, node, carried = _a_carried_label(svg)
    over = _inject_segment(
        svg, carried, (node["x"], node["y"]), (placement.x, placement.y)
    )
    assert not validate_render(over)


def test_a_carried_line_elsewhere_through_the_label_is_a_strike() -> None:
    """The same line on another path, clear of the station, strikes the name."""
    svg = _render("rnaseq_sections.mmd")
    placement, node, carried = _a_carried_label(svg)
    over = _inject_segment(
        svg,
        carried,
        (placement.x - 40, placement.y),
        (placement.x + 40, placement.y),
    )
    strikes = [f for f in validate_render(over) if f.kind == LABEL_STRIKE]
    assert [(f.line_id, f.station_id) for f in strikes] == [
        (carried, placement.station_id)
    ]


ROOT = Path(__file__).resolve().parent.parent

_COLUMN_THROUGH_LABELS = pytest.mark.xfail(
    strict=True,
    reason=(
        "a column's lines run through labels the render places beside other stations"
    ),
)


@pytest.mark.parametrize(
    "path",
    [
        "tests/fixtures/regressions/departure_order_rejoining_rotation.mmd",
        "tests/data/hash_seed_determinism/label_strike_lever_state.mmd",
        pytest.param(
            "tests/fixtures/regressions/cross_column_perp_entry_overflow.mmd",
            marks=_COLUMN_THROUGH_LABELS,
        ),
        pytest.param(
            "tests/fixtures/regressions/departure_order_fork_port_stop.mmd",
            marks=_COLUMN_THROUGH_LABELS,
        ),
        pytest.param(
            "tests/data/canvas_placement/f8400369.mmd", marks=_COLUMN_THROUGH_LABELS
        ),
        pytest.param(
            "tests/data/canvas_placement/f8404589.mmd", marks=_COLUMN_THROUGH_LABELS
        ),
        pytest.param(
            "tests/data/gate_witnesses/f8404544.mmd", marks=_COLUMN_THROUGH_LABELS
        ),
    ],
    ids=lambda path: Path(path).stem,
)
def test_a_station_s_own_line_crosses_its_label_only_from_its_marker(
    path: str,
) -> None:
    source = ROOT / path
    graph = prepare_graph(source.read_text(), source_dir=str(source.parent))
    plan = build_render_plan(graph, resolve_theme(graph))
    svg = emit_render_plan(plan)
    nodes = {n["id"]: n for n in read_manifest(svg)["nodes"]}
    struck = sorted(
        (f.station_id, f.line_id)
        for f in validate_render(svg, plan=plan)
        if f.kind == LABEL_STRIKE
        and f.line_id in nodes.get(f.station_id, {}).get("groups", ())
    )
    assert not struck


# Line ``a`` runs right, rounds a quarter-circle corner down through its
# midpoint, and lifts the pen across a bridge gap from y=100 to y=120.
_CHEVRON_ROUTE = (
    '<path d="M0,0 L40,0 C51.0457,0,60,8.9543,60,20 L60,100 M60,120 L60,200" '
    'class="metro-line-a" data-line-id="a" />'
)
_DIAGONAL = (0.5**0.5, 0.5**0.5)
_CORNER_MID = (40 + 20 * 0.5**0.5, 20 - 20 * 0.5**0.5)


def _chevron_svg(
    centre: tuple[float, float],
    heading: tuple[float, float],
    line_id: str = "a",
    size: float = 4.0,
    stroke: float = 1.5,
) -> str:
    (cx, cy), (ux, uy) = centre, heading
    bx, by = cx - ux * size, cy - uy * size
    w1 = (bx - uy * size, by + ux * size)
    w2 = (bx + uy * size, by - ux * size)
    chevron = (
        f'<path d="M{w1[0]},{w1[1]} L{cx + ux * size},{cy + uy * size} '
        f'L{w2[0]},{w2[1]}" stroke-width="{stroke}" '
        f'class="metro-direction-{line_id}" data-line-id="{line_id}" />'
    )
    return f"<svg>{_CHEVRON_ROUTE}{chevron}</svg>"


@pytest.mark.parametrize(
    ("centre", "heading"),
    [
        ((20.0, 0.0), (1.0, 0.0)),
        (_CORNER_MID, _DIAGONAL),
        ((60.0, 94.0), (0.0, 1.0)),
    ],
    ids=["straight-run", "on-rounded-corner", "clear-of-gap"],
)
def test_chevron_on_its_drawn_stroke_is_clean(
    centre: tuple[float, float], heading: tuple[float, float]
) -> None:
    """A chevron on its line's painted curve, heading along it, is accepted."""
    assert check_chevrons_on_stroke(_chevron_svg(centre, heading)) == []


@pytest.mark.parametrize(
    ("centre", "heading", "line_id", "problem"),
    [
        ((55.0, 0.0), (1.0, 0.0), "a", "off its line's drawn stroke"),
        (_CORNER_MID, (1.0, 0.0), "a", "off its line's drawn tangent"),
        ((20.0, 0.0), (-1.0, 0.0), "a", "off its line's drawn tangent"),
        ((60.0, 97.0), (0.0, 1.0), "a", "bridge gap"),
        ((20.0, 0.0), (1.0, 0.0), "b", "no drawn stroke of its line"),
    ],
    ids=[
        "leg-point-inside-corner",
        "leg-heading-inside-corner",
        "reversed",
        "reaching-into-gap",
        "on-another-line",
    ],
)
def test_chevron_off_its_drawn_stroke_is_flagged(
    centre: tuple[float, float],
    heading: tuple[float, float],
    line_id: str,
    problem: str,
) -> None:
    """A chevron off its own line's ink, misaligned, or in a gap is a finding."""
    findings = check_chevrons_on_stroke(_chevron_svg(centre, heading, line_id))
    assert [f.kind for f in findings] == [CHEVRON_OFF_STROKE]
    assert findings[0].line_id == line_id
    assert problem in findings[0].message


def test_validate_render_runs_the_chevron_check() -> None:
    """An off-stroke chevron in a real render surfaces through validate_render."""
    svg = _render("directional_flow.mmd")
    line_id = read_manifest(svg)["groups"][0]["id"]
    stray = (
        f'<path d="M-30,-30 L-22,-26 L-30,-22" stroke-width="1.5" '
        f'class="metro-direction-{line_id}" data-line-id="{line_id}" />'
    )
    findings = validate_render(svg.replace("</svg>", stray + "</svg>"))
    assert [f.line_id for f in findings if f.kind == CHEVRON_OFF_STROKE] == [line_id]


def test_no_manifest_yields_no_findings() -> None:
    """An SVG without an embedded manifest has nothing addressable to validate."""
    plain = '<svg xmlns="http://www.w3.org/2000/svg"><path d="M0,0 L9,9"/></svg>'
    assert validate_render(plain) == []


def test_parser_collapses_smoothing_curve_to_its_corner() -> None:
    """A rounded corner is read back as the sharp corner its legs meet at."""
    svg = (
        '<path d="M0,0 L40,0 C45.5228,0,50,4.4772,50,10 L50,50" '
        'class="metro-line-x" data-line-id="x" />'
    )
    (line_id, subpaths) = parse_route_polylines(svg)[0]
    assert line_id == "x"
    assert subpaths == [[(0.0, 0.0), (50.0, 0.0), (50.0, 50.0)]]


def test_parser_breaks_at_bridge_hop_gap() -> None:
    """A second ``M`` (a bridge hop) starts a new subpath, never a span across."""
    svg = '<path d="M0,0 L40,0 M60,0 L100,0" class="metro-line-x" data-line-id="x" />'
    (_, subpaths) = parse_route_polylines(svg)[0]
    assert subpaths == [[(0.0, 0.0), (40.0, 0.0)], [(60.0, 0.0), (100.0, 0.0)]]


def test_directional_chevrons_are_not_parsed_as_routes() -> None:
    """``metro-direction-*`` chevrons carry ``data-line-id`` but are not routes."""
    svg = (
        '<path d="M0,0 L9,9" class="metro-line-x" data-line-id="x" />'
        '<path d="M3,3 L6,6" class="metro-direction-x" data-line-id="x" />'
    )
    parsed = parse_route_polylines(svg)
    assert [line_id for line_id, _ in parsed] == ["x"]


@pytest.mark.parametrize("prefix", ["", "pre-"])
def test_per_line_paint_classes_are_not_parsed_as_routes(prefix: str) -> None:
    """A swatch or label carrying only the paint class is not a route element."""
    svg = (
        f'<path d="M0,0 L9,9" class="{prefix}metro-line-x '
        f'{prefix}nf-metro-line-paint-x-stroke" data-line-id="x" />'
        f'<line x1="0" y1="0" x2="9" y2="0" '
        f'class="{prefix}nf-metro-line-paint-x-stroke" />'
    )
    parsed = parse_route_polylines(svg)
    assert [line_id for line_id, _ in parsed] == ["x"]


@pytest.mark.parametrize(
    "name", ["differentialabundance_default.mmd", "genomic_pipeline.mmd"]
)
def test_real_render_routes_split_on_bridge_gaps(name: str) -> None:
    """A real render with bridged edges yields multi-subpath routes, none empty."""
    if name not in CORPUS:
        pytest.skip(f"{name} not in renderable corpus")
    routes = parse_route_polylines(_render(name))
    assert routes
    assert all(sub for _, subs in routes for sub in subs)
    assert any(len(subs) > 1 for _, subs in routes)


def test_corpus_is_nonempty() -> None:
    """The corpus sweep actually collected fixtures (guards a silent empty-glob
    that would make the regression lock vacuous)."""
    assert len(CORPUS) > 30


@pytest.mark.parametrize("name", ["line_spread.mmd", "sarek_metro.mmd"])
def test_rail_interchange_crossing_is_exempt_yet_detectable(name: str) -> None:
    """A line through a rail interchange knob is exempt, not a marker cross.

    Bypassing the rail exemption surfaces the same crossing, so the clean
    result is the exemption working, not the check missing the geometry.
    """
    if name not in CORPUS:
        pytest.skip(f"{name} not in renderable corpus")
    svg = _render(name)
    manifest = read_manifest(svg)
    routes = parse_route_polylines(svg)

    assert not check_marker_crossings(svg, manifest, routes)

    rails = parse_rail_station_ids(svg)
    assert rails, f"{name} has no rail markers to exempt"
    svg_no_rail = svg
    for sid in rails:
        svg_no_rail = svg_no_rail.replace(
            f'data-station-id="{sid}"', "data-station-id="
        )
    unexempted = check_marker_crossings(svg_no_rail, manifest, routes)
    struck = {f.station_id for f in unexempted}
    assert struck & rails, f"{name}: rail exemption masked nothing real"


def test_injected_marker_cross_through_non_consumer_is_caught() -> None:
    """A foreign line drawn over a non-rail station marker is a marker cross."""
    svg = _render("rnaseq_sections.mmd")
    manifest = read_manifest(svg)
    rails = parse_rail_station_ids(svg)
    all_lines = [grp["id"] for grp in manifest["groups"]]
    node, foreign = next(
        (n, lid)
        for n in manifest["nodes"]
        if n["id"] not in rails and n.get("groups")
        for lid in all_lines
        if lid not in n["groups"]
    )
    r = node.get("r", 5.0)
    struck = _inject_segment(
        svg, foreign, (node["x"] - r, node["y"]), (node["x"] + r, node["y"])
    )
    crossings = [
        f
        for f in validate_render(struck)
        if f.kind == MARKER_CROSS and f.station_id == node["id"]
    ]
    assert len(crossings) == 1
    assert crossings[0].line_id == foreign


def _parallel_drawn_pair(svg: str) -> tuple[str, str, float, float, float, float]:
    """A distinct horizontal line pair one offset step apart on a shared x-run.

    Returns ``(line_a, line_b, y_a, y_b, x_lo, x_hi)``; raises if none exists.
    """
    segs = drawn_segments(parse_route_polylines(svg))
    for i, (la, a1, a2) in enumerate(segs):
        if abs(a1[1] - a2[1]) > 0.1 or abs(a2[0] - a1[0]) < 24:
            continue
        for lb, b1, b2 in segs[i + 1 :]:
            if lb == la or abs(b1[1] - b2[1]) > 0.1:
                continue
            if not 3.4 <= abs(b1[1] - a1[1]) <= 4.6:
                continue
            x_lo = max(min(a1[0], a2[0]), min(b1[0], b2[0]))
            x_hi = min(max(a1[0], a2[0]), max(b1[0], b2[0]))
            if x_hi - x_lo >= 24:
                return la, lb, a1[1], b1[1], x_lo, x_hi
    raise AssertionError("no offset-step-separated horizontal pair found")


def test_offset_collapse_caught_when_spread_pair_drawn_flush() -> None:
    """An offset-spread pair drawn onto one Y collapses into a single stroke."""
    svg = _render("genomic_pipeline.mmd")
    plan = _PLANS["genomic_pipeline.mmd"]
    clean = validate_render(svg, plan=plan)
    assert not [f for f in clean if f.kind == OFFSET_COLLAPSE]

    line_a, line_b, _y_a, y_b, x_lo, x_hi = _parallel_drawn_pair(svg)
    merged = _inject_segment(svg, line_a, (x_lo + 2, y_b), (x_hi - 2, y_b))
    collapses = [
        f for f in validate_render(merged, plan=plan) if f.kind == OFFSET_COLLAPSE
    ]
    assert collapses
    assert collapses[0].line_id in {line_a, line_b}
    assert f"'{line_a}'" in collapses[0].message
    assert f"'{line_b}'" in collapses[0].message


def test_same_slot_bundle_is_not_offset_collapse() -> None:
    """Distinct lines the regime put on one slot draw flush without a finding.

    An interchange (rail) bundle assigns two distinct lines one shared slot;
    when such a pair draws flush the validator must recognise the assigned gap
    is sub-step and raise nothing, unlike a real collapse (a pair the regime
    spread by a full step drawn onto one stroke).  The engine spreads every
    ordinary bundle, so a genuine same-slot pair is located from the assigned
    geometry and forced onto one drawn stroke to exercise the tolerance.
    """
    from nf_metro.render.validate import (
        _PITCH_MIN,
        _RUN_MIN,
        _expected_line_segments,
        _flush_run,
    )

    name = "rail_mode.mmd"
    svg = _render(name)
    plan = _PLANS[name]
    expected = _expected_line_segments(plan)

    def h_runs(line: str) -> list[tuple[float, float, float]]:
        return [
            (min(s[0][0], s[1][0]), max(s[0][0], s[1][0]), s[0][1])
            for s in expected.get(line, [])
            if abs(s[0][1] - s[1][1]) < 0.1 and abs(s[1][0] - s[0][0]) >= _RUN_MIN
        ]

    lines = sorted(expected)
    pair = next(
        (
            (la, lb, max(xa0, xb0), min(xa1, xb1), (ya + yb) / 2)
            for i, la in enumerate(lines)
            for lb in lines[i + 1 :]
            for xa0, xa1, ya in h_runs(la)
            for xb0, xb1, yb in h_runs(lb)
            if abs(ya - yb) < _PITCH_MIN
            and min(xa1, xb1) - max(xa0, xb0) >= _RUN_MIN + 2
        ),
        None,
    )
    assert pair is not None, f"{name} has no same-slot assigned distinct-line run"
    line_a, line_b, x_lo, x_hi, y = pair

    merged = _inject_segment(svg, line_a, (x_lo + 1, y), (x_hi - 1, y))
    merged = _inject_segment(merged, line_b, (x_lo + 1, y), (x_hi - 1, y))

    drawn = drawn_segments(parse_route_polylines(merged))
    flushed = any(
        {la, lb} == {line_a, line_b} and _flush_run((a1, a2), (b1, b2)) is not None
        for i, (la, a1, a2) in enumerate(drawn)
        for lb, b1, b2 in drawn[i + 1 :]
    )
    assert flushed, "injected same-slot pair did not draw flush"

    collapses = [
        f
        for f in validate_render(merged, plan=plan)
        if f.kind == OFFSET_COLLAPSE
        and f"'{line_a}'" in f.message
        and f"'{line_b}'" in f.message
    ]
    assert not collapses, (
        f"same-slot bundle {line_a!r}/{line_b!r} wrongly flagged as an offset collapse"
    )


def test_station_label_entities_are_read_back_as_characters():
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg"><text class="nf-metro-station-label"'
        ' data-station-id="a" x="0" y="0" font-size="12"><tspan>A &amp; B</tspan>'
        "<tspan>&#160;</tspan><tspan>C</tspan></text></svg>"
    )
    ((placement, _size),) = parse_station_labels(svg)
    assert placement.text == "A & B\n\u00a0\nC"
