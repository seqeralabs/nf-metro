"""A seat block lies whole on one side of a lane it does not hold, so it
holds no two lanes the channel's order puts either side of one whose stretch
it cannot straddle."""

from __future__ import annotations

from pathlib import Path

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.render.svg import build_render_plan

RIBOSEQ_BAND_HOP = (
    Path(__file__).parent
    / "fixtures"
    / "curve_invariant_repros"
    / "riboseq_band_hop_zero_length_seam.mmd"
)
ANNOTATION = ("novel_transcripts__exit_right", "orf_calling__entry_left", "annotation")
RNASEQ = ("__junction_alignment__exit_right", "te_gene__entry_left", "rnaseq")


def _verticals(points: list[tuple[float, float]]) -> list[float]:
    return [a[0] for a, b in zip(points, points[1:], strict=False) if a[0] == b[0]]


def test_the_riser_ordered_past_a_packed_gap_descent_is_drawn_past_it() -> None:
    """The record orders annotation's riser on the far side of rnaseq's
    descent between P-site and Gene-level TE from the bundle it shares a port
    with: it is seated there, and the two lines do not cross."""
    graph = prepare_graph(
        RIBOSEQ_BAND_HOP.read_text(), source_dir=str(RIBOSEQ_BAND_HOP.parent)
    )
    plan = build_render_plan(graph, resolve_theme(graph))
    drawn = {
        (r.edge.source, r.edge.target, r.line_id): list(r.points) for r in plan.routes
    }
    riser = _verticals(drawn[ANNOTATION])[0]
    descent = _verticals(drawn[RNASEQ])[-1]
    assert riser < descent
