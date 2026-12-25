"""A trunk band's slot order carries the lane order of the entry port its lines
descend into, and the trunk-band guard reads that order too."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from port_order_context import port_order_ctx

from nf_metro.api import render_string
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.phases.guards import _guard_trunk_bands_crossing_optimal
from nf_metro.layout.routing import compute_station_offsets
from nf_metro.layout.routing.common import RoutedPath
from nf_metro.layout.routing.normalize import (
    _band_order_deficits,
    _band_port_constraints,
    _coincident_trunk_slots,
    _HTrunk,
)
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import Edge, MetroGraph, Port, PortSide, Section

ROOT = Path(__file__).resolve().parents[1]
RIBOSEQ_MAPS = (
    "examples/riboseq_metro.mmd",
    "tests/fixtures/curve_invariant_repros/riboseq_inter_row_corridor.mmd",
)
RL_RETURN = "tests/fixtures/curve_invariant_repros/rl_return_row_convergence.mmd"
PORT = "dst__entry_left"


def _graph(
    *edges: tuple[str, str, str],
    side: PortSide = PortSide.LEFT,
    direction: str = "LR",
) -> MetroGraph:
    """One section whose entry ``PORT`` the given edges may feed."""
    graph = MetroGraph()
    graph.add_section(Section(id="dst", name="Dst", direction=direction))
    graph.add_port(Port(id=PORT, section_id="dst", side=side))
    for source, target, line in edges:
        graph.add_edge(Edge(source, target, line))
    return graph


def _ctx(graph: MetroGraph, offsets: dict[str, float]) -> SimpleNamespace:
    return port_order_ctx(graph, {(PORT, line): off for line, off in offsets.items()})


def _trunk(
    line: str,
    source: str,
    target: str,
    *,
    y: float = 100.0,
    x_lo: float = 0.0,
    x_hi: float = 300.0,
) -> _HTrunk:
    """A leftward trunk dipping below two risers that climb back to its row."""
    return _HTrunk(
        route=RoutedPath(
            edge=Edge(source, target, line),
            line_id=line,
            points=[(x_hi, y - 80), (x_hi, y), (x_lo, y), (x_lo, y - 80)],
        ),
        idx=1,
        y=y,
        x_lo=x_lo,
        x_hi=x_hi,
        dips_down=True,
        sign_x=-1,
    )


@pytest.mark.parametrize(
    ("side", "direction"),
    [(PortSide.TOP, "LR"), (PortSide.LEFT, "TB")],
    ids=["top-entry", "tb-side-entry"],
)
def test_a_port_whose_lanes_do_not_stack_on_y_decides_no_order(side, direction):
    """Only a side entry of a section whose lanes stack on Y turns the band's
    vertical order into its lane order."""
    graph = _graph(("sa", PORT, "a"), ("sb", PORT, "b"), side=side, direction=direction)
    band = [_trunk("a", "sa", PORT), _trunk("b", "sb", PORT)]
    ctx = _ctx(graph, {"a": 4.0, "b": -4.0})

    assert _band_port_constraints(_coincident_trunk_slots(band), ctx, []) == []


def test_port_ordered_slots_at_one_y_are_a_restack_deficit_only_when_strict():
    """Two slots the port orders, fused on one Y, express both orders at once:
    the restack gate reads that as a deficit, the band guard does not."""
    graph = _graph(("sa", PORT, "a"), ("sb", PORT, "b"))
    band = [_trunk("a", "sa", PORT), _trunk("b", "sb", PORT)]
    ctx = _ctx(graph, {"a": 4.0, "b": -4.0})

    assert _band_order_deficits(band) == []
    assert _band_order_deficits(band, ctx) == []
    assert _band_order_deficits(band, ctx, strict=True) == [(100.0, 0, 0)]


def test_a_port_order_costing_crossings_keeps_the_free_restack_trigger():
    """``b``'s risers cross ``a``'s run when ``b`` sits below it, which the port
    order asks for.  The band honours that order, so the guard finds nothing
    to improve, but the restack gate still fires where the free rule would."""
    graph = _graph(("sa", PORT, "a"), ("sb", PORT, "b"))
    band = [
        _trunk("a", "sa", PORT, y=100.0, x_lo=0.0, x_hi=300.0),
        _trunk("b", "sb", PORT, y=104.0, x_lo=0.0, x_hi=100.0),
    ]
    ctx = _ctx(graph, {"a": 4.0, "b": -4.0})

    assert _band_order_deficits(band) == [(100.0, 1, 0)]
    assert _band_order_deficits(band, ctx) == []
    assert _band_order_deficits(band, ctx, strict=True) == [(100.0, 1, 1)]


def test_a_band_stacked_against_its_port_order_is_a_deficit():
    """Crossings cannot tell the two stackings apart; the port order can."""
    graph = _graph(("sa", PORT, "a"), ("sb", PORT, "b"))
    band = [_trunk("a", "sa", PORT, y=104.0), _trunk("b", "sb", PORT, y=100.0)]
    ctx = _ctx(graph, {"a": 4.0, "b": -4.0})

    assert _band_order_deficits(band) == []
    assert _band_order_deficits(band, ctx) == [(100.0, 0, 0)]
    assert (
        _band_order_deficits(
            [_trunk("a", "sa", PORT, y=100.0), _trunk("b", "sb", PORT, y=104.0)], ctx
        )
        == []
    )


def _layout(relative_path: str) -> MetroGraph:
    path = ROOT / relative_path
    graph = parse_metro_mermaid(path.read_text())
    graph.source_dir = str(path.parent)
    compute_layout(graph)
    return graph


@pytest.mark.parametrize("relative_path", (*RIBOSEQ_MAPS, RL_RETURN))
def test_port_ordered_bands_pass_the_trunk_band_guard(relative_path: str) -> None:
    """The trunk-band guard regroups bands from a narrower route population
    than the restack sees, and reaches the same port-order verdicts there.
    ``rl_return_row_convergence`` holds a band whose port order would pack an
    extra track, which the plan refuses in every pass."""
    graph = _layout(relative_path)
    _guard_trunk_bands_crossing_optimal(
        graph, "test", offsets=compute_station_offsets(graph)
    )
    path = ROOT / relative_path
    assert render_string(path.read_text(), source_dir=str(path.parent))


@pytest.mark.parametrize("relative_path", (*RIBOSEQ_MAPS, RL_RETURN))
def test_port_ordered_maps_settle_identically_across_hash_seeds(
    relative_path: str,
) -> None:
    """The port order is read from the graph's edge lists and the slots, so
    every hash seed settles and renders these maps alike."""
    from hash_seed_oracle import (
        observation_differences,
        observe_paths_across_hash_seeds,
    )

    paths = (ROOT / relative_path,)
    differences = observation_differences(observe_paths_across_hash_seeds(paths))
    assert not differences, differences
