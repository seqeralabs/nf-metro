"""Falsification of the record turn-radius check: a record route's planned
exit turn is held, on each flank, at the radius the cohort construction
gives the record's routes."""

from __future__ import annotations

import pytest
from test_exit_turn_planner import ROOT, _observe

import nf_metro.layout.routing.core as routing_core
from nf_metro.layout.routing.centrelines import drawn_on_record
from nf_metro.layout.routing.exit_turns import ExitTurnInvariantError

MAPS = {
    "differentialabundance": (
        ROOT / "examples" / "differentialabundance.mmd",
        "__junction_differential__exit_right",
    ),
    "genomeassembly_staggered": (
        ROOT / "examples" / "genomeassembly_staggered.mmd",
        "__junction_raw_asm__exit_right",
    ),
}


def _corrupt(
    monkeypatch: pytest.MonkeyPatch, source: str, flank: int, restate: bool
) -> None:
    original = routing_core._spread_diagonal_bundles

    def corrupt(routes, ctx):
        original(routes, ctx)
        route = next(
            item
            for item in routes
            if item.edge.source == source
            and item.exit_turn_segment_rank is not None
            and drawn_on_record(ctx, (item.edge.source, item.edge.target, item.line_id))
        )
        index = route.exit_turn_segment_rank + flank
        route.curve_radii[index] += 1.0
        if restate:
            route.record_concentric_corner(index, 0.0, route.curve_radii[index])

    monkeypatch.setattr(routing_core, "_spread_diagonal_bundles", corrupt)


@pytest.mark.parametrize("name", MAPS)
def test_an_unchanged_record_turn_passes(name: str) -> None:
    _observe(MAPS[name][0])


@pytest.mark.parametrize("restate", (False, True), ids=("plain", "restated"))
@pytest.mark.parametrize("flank", (-1, 0), ids=("incoming", "outgoing"))
@pytest.mark.parametrize("name", MAPS)
def test_a_changed_record_turn_radius_is_rejected(
    monkeypatch: pytest.MonkeyPatch, name: str, flank: int, restate: bool
) -> None:
    path, source = MAPS[name]
    _corrupt(monkeypatch, source, flank, restate)
    with pytest.raises(ExitTurnInvariantError, match="cohort radius"):
        _observe(path)
