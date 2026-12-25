"""A RIGHT-entry cross-row wrap's lead-out must clear same-line sibling descents.

A RIGHT-entry cross-row wrap leads out of its source, turns down into a
bypass band, then runs on to the target column.  When a same-line descent from
another source already runs down the gap just right of the source column, a
source-hugging lead-out corner turns down a few px from it and the two turns
read as one merged corner (the "self-meet").  The lead-out must carry its
horizontal further right and turn down clear of that sibling descent.

Covers:

* Targeted: ``target_entry_runway_bypass`` -- the Branch A l1 output turns
  down to the RIGHT of both feeder descents that share its gap.
* Corpus happy-path: no shipped fixture routes two same-line, different-edge
  vertical descents so close in one gap that they merge (bar the one
  documented dogleg-exempt case), so the rule under test adds no merge.
"""

from __future__ import annotations

from itertools import pairwise
from pathlib import Path

import pytest
from conftest import vertical_legs
from corpus_sweep import corpus_check, corpus_routed

from nf_metro.layout.constants import COORD_TOLERANCE, CURVE_RADIUS
from nf_metro.layout.routing.common import segments_properly_cross

REPO_ROOT = Path(__file__).resolve().parent.parent
TOPOLOGIES = REPO_ROOT / "examples" / "topologies"
EXAMPLES = REPO_ROOT / "examples"
FIXTURES = REPO_ROOT / "tests" / "fixtures"

# A deliberately-exempt same-line dogleg (see test_dogleg_exempt_trunk_invariant):
# its two ``wrap`` legs sit a dogleg apart by design, so the merged-descent
# heuristic below flags it as a known, accepted exemption rather than a defect.
KNOWN_MERGED_DESCENT_EXEMPTIONS = {"dogleg_exempt_sameline.mmd"}


def _route(path: Path):
    graph, routes, _offsets = corpus_routed(path, centred=True, max_station_columns=15)
    return graph, routes


def _descent_in_band(
    routes, source: str, target_prefix: str, x_lo: float, x_hi: float
) -> tuple[float, float, float]:
    """The leftmost vertical leg of the ``source -> target`` route inside
    ``[x_lo, x_hi]``, as its X and the Y range it spans."""
    for r in routes:
        if r.edge.source == source and r.edge.target.startswith(target_prefix):
            legs = [leg for leg in vertical_legs(r.points) if x_lo <= leg[0] <= x_hi]
            assert legs, f"{source}->{target_prefix} has no vertical leg in the gap"
            return min(legs)
    raise AssertionError(f"no route {source}->{target_prefix}")


def test_branch_a_leadout_clears_feeder_descents() -> None:
    """Branch A's l1 output turns down clear of the feeder descents that share
    the gap just right of its column, so no two turns self-meet.  The lane plan
    seats the wrap descent and the fan branch in the gap; the lead-out keeps a
    full corner radius from each it runs beside, on whichever side its slot
    lies, and passes the turn of one it does not run beside at least a corner
    radius off its end."""
    graph, routes = _route(FIXTURES / "target_entry_runway_bypass.mmd")

    # The Branch A / Branch B column gap the three lines descend through.
    branch_a, branch_b = (graph.sections[s] for s in ("branch_a", "branch_b"))
    gap_lo, gap_hi = branch_a.bbox_x + branch_a.bbox_w, branch_b.bbox_x
    branch_a_leadout = _descent_in_band(
        routes, "branch_a__exit_right", "branch_b__entry_right", gap_lo, gap_hi
    )
    feeder_l1_descent = _descent_in_band(
        routes, "__junction_align__exit_right", "feeder_l1__entry_right", gap_lo, gap_hi
    )
    feeder_l2_turn = _descent_in_band(
        routes, "__junction_feeder_l2__exit_right", "target__entry_left", gap_lo, gap_hi
    )

    x, top, bottom = branch_a_leadout
    for name, (other_x, other_top, other_bottom) in (
        ("Feeder L1 descent", feeder_l1_descent),
        ("Feeder L2 turn", feeder_l2_turn),
    ):
        beside = min(bottom, other_bottom) - max(top, other_top)
        assert abs(x - other_x) > CURVE_RADIUS or -beside >= CURVE_RADIUS, (
            f"Branch A lead-out {branch_a_leadout} meets the {name} "
            f"{(other_x, other_top, other_bottom)}"
        )


def _merged_same_line_descents(routes) -> list[str]:
    """Same-line, different-edge vertical descents that merge into one corner.

    Two inter-section verticals of the same line that neither coincide (a fused
    track, X within tolerance) nor separate clearly (X at least a curve radius
    apart) draw as one thick doubled corner where their Y ranges overlap.
    """
    inter = [r for r in routes if getattr(r, "is_inter_section", False)]
    hits: list[str] = []
    for i, ra in enumerate(inter):
        for rb in inter[i + 1 :]:
            if ra.edge.line_id != rb.edge.line_id:
                continue
            if (ra.edge.source, ra.edge.target) == (rb.edge.source, rb.edge.target):
                continue
            for xa, la, ha in vertical_legs(ra.points):
                for xb, lb, hb in vertical_legs(rb.points):
                    dx = abs(xa - xb)
                    overlap = min(ha, hb) - max(la, lb)
                    if (
                        COORD_TOLERANCE < dx <= CURVE_RADIUS
                        and overlap > COORD_TOLERANCE
                    ):
                        hits.append(
                            f"{ra.edge.line_id}: {ra.edge.source}->{ra.edge.target} "
                            f"(x={xa:.0f}) merges {rb.edge.source}->{rb.edge.target} "
                            f"(x={xb:.0f})"
                        )
    return hits


def _corpus_fixtures() -> list[Path]:
    return (
        sorted(TOPOLOGIES.glob("*.mmd"))
        + sorted(EXAMPLES.glob("*.mmd"))
        + sorted(FIXTURES.glob("*.mmd"))
    )


@corpus_check(_corpus_fixtures())
def test_no_merged_same_line_descents(path: Path) -> None:
    """No shipped fixture merges two same-line descents in one gap (bar the one
    documented dogleg-exempt case)."""
    if path.name in KNOWN_MERGED_DESCENT_EXEMPTIONS:
        pytest.skip("documented same-line dogleg exemption")
    _graph, routes = _route(path)
    merged = _merged_same_line_descents(routes)
    assert not merged, "\n".join(merged)


def _drawn(path: Path) -> dict:
    """The production render's drawn routes, polylines and bridge breaks."""
    import nf_metro.render.bridges as bridges_module
    import nf_metro.render.svg as svg_module
    from nf_metro.api import render_string

    captured: dict = {}
    real = bridges_module.compute_bridges

    def spy(graph, routes, polylines, **kw):  # type: ignore[no-untyped-def]
        breaks = real(graph, routes, polylines, **kw)
        captured.update(graph=graph, routes=routes, polylines=polylines, breaks=breaks)
        return breaks

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(svg_module, "compute_bridges", spy)
        render_string(path.read_text(), source_dir=str(path.parent))
    return captured


def _column(drawn: dict, source: str, target: str, near: float) -> float:
    """X of the ``source -> target`` route's drawn vertical leg nearest *near*."""
    for route, polyline in zip(drawn["routes"], drawn["polylines"], strict=True):
        if (route.edge.source, route.edge.target) == (source, target):
            return min(
                (
                    a[0]
                    for a, b in zip(polyline, polyline[1:])
                    if abs(a[0] - b[0]) < COORD_TOLERANCE
                    and abs(a[1] - b[1]) > COORD_TOLERANCE
                ),
                key=lambda x: abs(x - near),
            )
    raise AssertionError(f"no drawn route {source} -> {target}")


def test_a_wrap_descent_bundles_past_the_fan_branch_it_crosses() -> None:
    """The l1 wrap descent and the l2 fan branch share one gap and no port: the
    descent stands past the branch's turn by at least the spacing separate
    bundles keep, so it crosses the fan's bundle outside the junction's node
    tolerance, under a real bridge."""
    from nf_metro.layout.constants import BUNDLE_TO_BUNDLE_CLEARANCE
    from nf_metro.render.constants import BRIDGE_NODE_TOLERANCE

    drawn = _drawn(FIXTURES / "target_entry_runway_bypass.mmd")
    graph = drawn["graph"]
    junction_x = graph.stations["__junction_feeder_l2__exit_right"].x
    descent = _column(
        drawn, "__junction_align__exit_right", "feeder_l1__entry_right", junction_x
    )
    branch = _column(
        drawn, "__junction_feeder_l2__exit_right", "target__entry_left", junction_x
    )
    assert descent - branch >= BUNDLE_TO_BUNDLE_CLEARANCE - COORD_TOLERANCE
    assert descent - junction_x >= BRIDGE_NODE_TOLERANCE
    risers = {
        _column(drawn, route.edge.source, route.edge.target, junction_x)
        for route in drawn["routes"]
        if route.edge.source == "__junction_feeder_l2__exit_right"
        and route.edge.target == "report__entry_left"
    }
    assert risers and max(risers) < descent
    bridged = [
        brk
        for route in drawn["routes"]
        if (route.edge.source, route.edge.target)
        == ("__junction_align__exit_right", "feeder_l1__entry_right")
        for brk in drawn["breaks"].get(id(route), [])
    ]
    assert any(brk.cut_a[0] <= x <= brk.cut_b[0] for brk in bridged for x in risers)


def test_a_same_line_riser_holds_its_side_of_the_seated_descent() -> None:
    """branch_b's l1 riser lands on the port lane the l1 descent lands on: it
    stands beside its own section, a turn's clearance from the descent, and
    the two meet on the port lane without crossing."""
    drawn = _drawn(FIXTURES / "target_entry_runway_bypass.mmd")
    port_x = drawn["graph"].stations["feeder_l1__entry_right"].x
    descent = _column(
        drawn, "__junction_align__exit_right", "feeder_l1__entry_right", port_x
    )
    riser = _column(drawn, "branch_b__exit_left", "feeder_l1__entry_right", port_x)
    assert abs(riser - descent) >= CURVE_RADIUS
    lines = {
        route.edge.source: polyline
        for route, polyline in zip(drawn["routes"], drawn["polylines"], strict=True)
        if route.edge.target == "feeder_l1__entry_right"
    }
    assert not any(
        segments_properly_cross(*a, *b, reject_collinear_touch=True)
        for a in pairwise(lines["__junction_align__exit_right"])
        for b in pairwise(lines["branch_b__exit_left"])
    )
