"""Stage 4.8 decides each same-row continuation, trunk and seam level once.

The continuation carry at the 4.8 open, the row alignment's one solve per group
(trunk pins, a deeper partial's lift, a planned fan's seam), the planned anchor
it writes, Stage 4.8a's drop and Stage 5.5's pair levelling each have a witness
here.  The maps under ``tests/data/row_level/`` are not glob-swept.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph
from nf_metro.layout import engine
from nf_metro.layout.phases import balancing
from nf_metro.layout.phases._common import (
    _perp_fed_entry_consumer_y,
    continuation_track_is_realizable,
    continuation_track_predecessors,
)
from nf_metro.layout.phases.planned_fans import planned_fan_layout_station_ids
from nf_metro.layout.phases.row_align import _solve_group_offsets
from nf_metro.parser.model import MetroGraph, PortSide, Section
from nf_metro.render.svg import build_render_plan, emit_render_plan
from nf_metro.themes import resolve_theme

DATA = Path(__file__).parent / "data" / "row_level"
TOL = 0.5
# The option set the planned centreline seam needs: a symmetric diamond under
# center_ports makes sec2's fork a planned fan whose centreline crosses into sec3.
PLANNED_SEAM_OPTIONS: Mapping[str, object] = {
    "center_ports": True,
    "stroke_scale": 1.5,
    "diamond_style": "symmetric",
    "line_order": "span",
}


def _layout(name: str, options: Mapping[str, object] | None = None) -> MetroGraph:
    path = DATA / name
    return prepare_graph(
        path.read_text(), source_dir=str(path.parent), layout_options=options
    )


def _render(graph: MetroGraph) -> str:
    return emit_render_plan(build_render_plan(graph, resolve_theme(graph)))


def _ys(graph: MetroGraph, ids: tuple[str, ...]) -> dict[str, float]:
    return {sid: graph.stations[sid].y for sid in ids}


def _one_level(ys: Mapping[str, float]) -> bool:
    return max(ys.values()) - min(ys.values()) < TOL


@contextmanager
def _at_snap(
    monkeypatch: pytest.MonkeyPatch, stage: str, probe: Callable[[MetroGraph], None]
) -> Iterator[None]:
    """Run *probe* on the graph at the first ``_snap`` of *stage*."""
    real = engine._snap
    seen: list[bool] = []

    def spy(graph: MetroGraph, phase_id: str, *args: object, **kwargs: object) -> None:
        if phase_id == stage and not seen:
            seen.append(True)
            probe(graph)
        real(graph, phase_id, *args, **kwargs)

    monkeypatch.setattr(engine, "_snap", spy)
    yield
    assert seen, f"Stage {stage} never snapped"


def test_continuation_lanes_settled_at_row_alignment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every realizable continuation is on its predecessor's lane at Stage 4.8.

    The carry runs at the alignment's open, before the trunk targets are read,
    so the row is levelled against final lanes; no later stage has to re-seat a
    chain the alignment already measured.
    """
    off_lane: list[tuple[str, str, float, float]] = []

    def probe(graph: MetroGraph) -> None:
        planned = planned_fan_layout_station_ids(graph)
        for node, predecessor in continuation_track_predecessors(graph).items():
            if node in planned or not continuation_track_is_realizable(
                graph, node, predecessor
            ):
                continue
            node_y = graph.stations[node].y
            pred_y = graph.stations[predecessor].y
            if abs(node_y - pred_y) >= TOL:
                off_lane.append((node, predecessor, node_y, pred_y))

    with _at_snap(monkeypatch, "4.8", probe):
        _layout("continuation_chains_at_row_alignment.mmd")

    assert not off_lane


def test_partial_rises_onto_row_trunk() -> None:
    """A partial deeper than the carrier trunk, fed only from it, rises onto it.

    sec1 carries part of sec0's bundle; its whole chain, its entry and sec0's
    exit share sec0's trunk level instead of stepping down at the seam.
    """
    graph = _layout("partial_rises_onto_trunk.mmd")

    run = _ys(
        graph,
        ("sec0__exit_right", "sec1__entry_left", "s1n0", "s1n1", "s1n2", "s1n4"),
    )
    assert _one_level(run), run
    assert abs(run["s1n0"] - graph.stations["s0n0"].y) < TOL
    _render(graph)


def test_bottom_fed_partial_stays_on_its_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deeper partial fed from a BOTTOM exit is not lifted onto the row trunk.

    sec1's entry is fed through a junction from sec0's BOTTOM exit, so its
    level is set by that perpendicular feed below the trunk; lifting it would
    turn the feed into a U-turn through the corridor.
    """
    real = engine._align_row_trunk_ys
    depth: dict[str, float] = {}
    rose: list[tuple[str, float, float]] = []

    def spy(graph: MetroGraph, *args: object) -> None:
        before = {
            sid: graph.stations[sid].y for sid in graph.sections["sec1"].station_ids
        }
        depth.update(carrier=before["s1n1"], trunk=graph.stations["s2n0"].y)
        real(graph, *args)
        rose.extend(
            (sid, y, graph.stations[sid].y)
            for sid, y in before.items()
            if graph.stations[sid].y < y - TOL
        )

    monkeypatch.setattr(engine, "_align_row_trunk_ys", spy)
    graph = _layout("bottom_fed_partial.mmd")

    assert graph.ports["sec0__exit_bottom"].side is PortSide.BOTTOM
    assert depth["carrier"] > depth["trunk"] + TOL
    assert not rose
    _render(graph)


def test_planned_centreline_seam_holds_its_head_lane() -> None:
    """A planned fan's centreline crosses its seam level, at its head's lane.

    The seam equality joins sec2 and sec3 in the alignment's one solve, so
    sec3 moves rigidly until its consumer run meets sec2's centreline.
    """
    graph = _layout("planned_centreline_seam.mmd", PLANNED_SEAM_OPTIONS)

    run = _ys(graph, ("s2n0", "s2n1", "sec2__exit_right", "sec3__entry_left", "s3n0"))
    assert _one_level(run), run


def test_headed_plan_centreline_reads_head_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A planned fan's anchor takes its outside head's lane before Stage 4.9.

    Stage 4.9 materialises the plan from its anchor, so the plan's centreline
    run continues level out of the section's exit.
    """
    levels: dict[str, float] = {}

    def probe(graph: MetroGraph) -> None:
        levels.update(_ys(graph, ("s0n0", "s0n1", "s0n2", "sec0__exit_right")))

    with _at_snap(monkeypatch, "4.9", probe):
        _layout("headed_plan_anchor.mmd")

    assert _one_level(levels), levels


@contextmanager
def _stage_5_5_port_writes(
    monkeypatch: pytest.MonkeyPatch,
    before_stage: Callable[[MetroGraph], None] = lambda graph: None,
) -> Iterator[list[str]]:
    """Collect the port ids Stage 5.5's pair levelling writes."""
    writes: list[str] = []
    active: list[bool] = []
    real_set = balancing._set_port_y
    real_stage = engine._snap_inter_section_port_pairs

    def set_port_y(graph: MetroGraph, port_id: str, y: float) -> None:
        if active and abs(graph.stations[port_id].y - y) >= TOL:
            writes.append(port_id)
        real_set(graph, port_id, y)

    def stage(graph: MetroGraph) -> None:
        before_stage(graph)
        active.append(True)
        try:
            real_stage(graph)
        finally:
            active.clear()

    monkeypatch.setattr(balancing, "_set_port_y", set_port_y)
    monkeypatch.setattr(engine, "_snap_inter_section_port_pairs", stage)
    yield writes


def test_inter_section_pairs_never_move_a_decided_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stage 5.5 levels only the pairs Stage 4.8 left undecided."""
    decided: set[str] = set()

    def record(graph: MetroGraph) -> None:
        decided.update(graph._row_decided_port_ids)

    with _stage_5_5_port_writes(monkeypatch, record) as writes:
        _layout("planned_centreline_seam.mmd", PLANNED_SEAM_OPTIONS)

    assert "sec3__entry_left" in decided
    assert not decided.intersection(writes)


def test_inter_section_pairs_never_move_a_perpendicular_fed_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stage 5.5 leaves an entry fed by a perpendicular exit on its consumer row.

    sec2's LEFT entry is fed by sec1's perpendicular exit; levelling it with
    that exit would draw the climb into its consumer as a diagonal.
    """
    perp_fed: set[str] = set()

    def record(graph: MetroGraph) -> None:
        perp_fed.update(
            pid
            for pid, port in graph.ports.items()
            if _perp_fed_entry_consumer_y(graph, pid, port) is not None
        )

    with _stage_5_5_port_writes(monkeypatch, record) as writes:
        graph = _layout("planned_centreline_seam.mmd", PLANNED_SEAM_OPTIONS)

    assert "sec2__entry_left" in perp_fed
    assert not perp_fed.intersection(writes)
    assert {e.target for e in graph.edges_from("sec2__entry_left")} == {"s2n0"}
    assert graph.stations["sec2__entry_left"].y == graph.stations["s2n0"].y


def _station_ys(graph: MetroGraph, section_id: str) -> list[float]:
    return [
        graph.stations[sid].y
        for sid in graph.sections[section_id].station_ids
        if not graph.stations[sid].is_port
    ]


def test_dropped_consumer_seam_exit_follows_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stage 4.8a carries a dropped consumer's seam exit down with its content.

    sec2 (TB) is dropped a step to clear its side entry; its RIGHT exit feeds
    the facing entry of grid-adjacent sec3, so it keeps its Stage 3.4 gap past
    the trailing station instead of landing on it (a station-as-elbow).
    """
    gap: dict[str, float] = {}

    def probe(graph: MetroGraph) -> None:
        gap["3.4"] = graph.stations["sec2__exit_right"].y - graph.stations["s2n3"].y

    with _at_snap(monkeypatch, "3.4", probe):
        graph = _layout("seam_exit_follows_drop.mmd")

    assert "sec2" in graph._carrier_clearance_shifted
    exit_y = graph.stations["sec2__exit_right"].y
    assert exit_y - graph.stations["s2n3"].y == pytest.approx(gap["3.4"])
    assert all(abs(exit_y - y) > 10.0 for y in _station_ys(graph, "sec2"))


@pytest.mark.parametrize(
    ("name", "consumer", "exit_id", "target_id"),
    [
        (
            "cross_row_exit_keeps_target.mmd",
            "sec3",
            "sec3__exit_left",
            "sec4__entry_right",
        ),
        ("bypass_exit_keeps_row.mmd", "sec1", "sec1__exit_left", None),
    ],
    ids=["cross-row-target", "bypass-under-run"],
)
def test_dropped_consumer_non_seam_exits_keep_their_y(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    consumer: str,
    exit_id: str,
    target_id: str | None,
) -> None:
    """A dropped consumer's exit that is not a same-row seam keeps its Y.

    A cross-row exit is aligned to its target's entry, and a far-side exit's
    row is read by the bypass under-run below the boxes it passes; neither
    follows the drop.
    """
    exit_ys: dict[str, float] = {}

    def at(stage: str) -> Callable[[MetroGraph], None]:
        def probe(graph: MetroGraph) -> None:
            exit_ys[stage] = graph.stations[exit_id].y

        return probe

    with _at_snap(monkeypatch, "4.7", at("4.7")):
        with _at_snap(monkeypatch, "4.8", at("4.8")):
            graph = _layout(name)

    assert consumer in graph._carrier_clearance_shifted
    assert exit_ys["4.8"] == pytest.approx(exit_ys["4.7"])
    if target_id is not None:
        assert graph.stations[exit_id].y == pytest.approx(graph.stations[target_id].y)
    _render(graph)


def test_dropped_consumer_trailing_edge_port_stays_on_its_box(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stage 4.8a moves the ports on the box edge its drop grows.

    sec2 (TB) is dropped a step and its box grows at the bottom; its BOTTOM
    exit rides that edge rather than staying a step inside the box.
    """
    seen: dict[str, object] = {}

    def probe(graph: MetroGraph) -> None:
        section = graph.sections["sec2"]
        seen["shifted"] = set(graph._carrier_clearance_shifted)
        seen["edge"] = section.bbox_y + section.bbox_h
        seen["exit"] = graph.stations["sec2__exit_bottom"].y

    with _at_snap(monkeypatch, "4.8", probe):
        graph = _layout("trailing_edge_port_follows_drop.mmd")

    assert "sec2" in seen["shifted"]
    assert seen["exit"] == pytest.approx(seen["edge"])
    _render(graph)


def test_dropped_bt_consumer_trailing_edge_port_stays_on_its_box(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stage 4.8a moves a BT consumer's TOP ports with the edge its drop grows.

    sec1 (BT) runs upward, so its drop lifts the content and grows the box at
    the top; its TOP exit rides that edge rather than staying inside the box.
    """
    seen: dict[str, object] = {}

    def probe(graph: MetroGraph) -> None:
        section = graph.sections["sec1"]
        seen["shifted"] = set(graph._carrier_clearance_shifted)
        seen["edge"] = section.bbox_y
        seen["exit"] = graph.stations["sec1__exit_top"].y

    with _at_snap(monkeypatch, "4.8", probe):
        graph = _layout("bt_trailing_edge_port_follows_drop.mmd")

    assert "sec1" in seen["shifted"]
    assert seen["exit"] == pytest.approx(seen["edge"])
    _render(graph)


def test_carry_declines_a_lane_another_line_runs_along() -> None:
    """A node is not carried onto a lane another of its lines already runs along.

    ``l1`` runs level from ``src`` past ``pred`` into ``node``; lifting ``node``
    onto ``pred``'s lane would run ``l1`` through ``pred``'s marker.  A node
    already on the lane, or a joining line off it, leaves the carry free.
    """
    graph = prepare_graph(
        """
%%metro line: l0 | Pred | #e6194b
%%metro line: l1 | Join | #3cb44b
graph LR
    subgraph work [Work]
        src
        pred
        node
        src -->|l1| node
        pred -->|l0| node
    end
"""
    )
    for layer, (sid, x, y) in enumerate(
        (("src", 0.0, 100.0), ("pred", 100.0, 100.0), ("node", 200.0, 140.0))
    ):
        station = graph.stations[sid]
        station.layer, station.x, station.y = layer, x, y

    assert not continuation_track_is_realizable(graph, "node", "pred")
    graph.stations["node"].y = 100.0
    assert continuation_track_is_realizable(graph, "node", "pred")
    graph.stations["node"].y = 140.0
    graph.stations["src"].y = 60.0
    assert continuation_track_is_realizable(graph, "node", "pred")


def _sections(*ids: str) -> list[Section]:
    return [Section(id=sid, name=sid) for sid in ids]


def test_group_offsets_solved_once_from_pins_and_seams() -> None:
    """Trunk pins and seam equalities give each section one rigid offset.

    ``a`` is pinned 40 down; the seam ``a -> b`` needs ``b`` 10 below ``a``, so
    ``b`` takes 50.  The unpinned seam ``c -> d`` normalises to a smallest
    offset of 0, so content only moves down.
    """
    a, b, c, d = _sections("a", "b", "c", "d")
    seams = [("a", "b", 100.0, 90.0), ("c", "d", 80.0, 100.0)]

    offsets, accepted = _solve_group_offsets([a, b, c, d], {"a": 40.0}, seams)

    assert offsets == {"a": 40.0, "b": 50.0, "c": 20.0, "d": 0.0}
    assert accepted == {"a", "b", "c", "d"}


def test_group_offsets_drop_an_inconsistent_seam() -> None:
    """A component whose seams contradict its pins keeps its pins alone."""
    a, b = _sections("a", "b")
    seams = [("a", "b", 100.0, 90.0)]

    offsets, accepted = _solve_group_offsets([a, b], {"a": 40.0, "b": 0.0}, seams)

    assert offsets == {"a": 40.0, "b": 0.0}
    assert not accepted
