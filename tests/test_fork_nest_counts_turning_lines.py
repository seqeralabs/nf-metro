"""A fork branch nests inside the lanes that turn with it, not inside a line
of its exit that forks the other way."""

from __future__ import annotations

from pathlib import Path

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.render.svg import build_render_plan

STRAIGHT_DROP = (
    Path(__file__).parent
    / "fixtures"
    / "regressions"
    / "perp_entry_column_straight_drop.mmd"
)
TURNING = ("__junction_sec1__exit_right", "sec4__entry_top", "l0")
DROPPING = ("sec3__exit_bottom", "sec4__entry_top", "l1")


def test_a_branch_alone_in_its_turn_arrives_on_the_side_it_comes_from() -> None:
    """l0 leaves sec1's right exit beside l1, which forks up to sec2, and
    turns down alone to sec4's top entry.  It reaches the entry from the
    right, so it takes the lane right of l1's straight drop into the same
    entry and does not cross it."""
    graph = prepare_graph(
        STRAIGHT_DROP.read_text(), source_dir=str(STRAIGHT_DROP.parent)
    )
    plan = build_render_plan(graph, resolve_theme(graph))
    drawn = {
        (r.edge.source, r.edge.target, r.line_id): list(r.points) for r in plan.routes
    }
    approach, lane = drawn[TURNING][-3][0], drawn[TURNING][-1][0]
    assert approach > lane > drawn[DROPPING][-1][0]
