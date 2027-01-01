"""Stage 4.8 decides each same-row continuation, trunk and seam level once.

The continuation carry at the 4.8 open, the row alignment's one solve per group
(trunk pins, a deeper partial's lift, a planned fan's seam), the planned anchor
it writes, the close's pair levelling and Stage 4.8a's drop each have a witness
here.  The maps under ``tests/data/row_level/`` are not glob-swept.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph
from nf_metro.layout import engine
from nf_metro.layout.phases import balancing, grid_snap, row_align
from nf_metro.layout.phases._common import (
    _perp_fed_entry_consumer_y,
    _section_lr_port_anchor_y,
    continuation_track_is_realizable,
    continuation_track_predecessors,
    flow_exit_carrier_anchor,
)
from nf_metro.layout.phases.guards import PhaseInvariantError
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


def test_partial_trunk_enters_bundle_on_its_row() -> None:
    graph = _layout("partial_rises_onto_trunk.mmd")
    plan = build_render_plan(graph, resolve_theme(graph))
    lanes = {
        route.edge.line_id: points
        for route, points in zip(plan.routes, plan.route_polylines, strict=True)
        if route.edge.target == "sec3__entry_left"
    }
    trunk_y = graph.stations["s1n4"].y
    assert all(abs(y - trunk_y) < TOL for _, y in lanes["l1"]), lanes["l1"]
    for line in ("l0", "l2", "l3"):
        assert lanes[line][-1][1] > trunk_y


def test_bottom_fed_partial_stays_on_its_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deeper partial fed from a BOTTOM exit is not lifted onto the row trunk.

    sec1's entry is fed through a junction from sec0's BOTTOM exit, so its
    level is set by that perpendicular feed below the trunk; lifting it would
    turn the feed into a U-turn through the corridor.
    """
    real = engine._align_row_trunk_ys
    depth: dict[str, float] = {}
    rose: list[tuple[str, float, float]] = []

    def spy(graph: MetroGraph, *args: object) -> set[str]:
        before = {
            sid: graph.stations[sid].y for sid in graph.sections["sec1"].station_ids
        }
        depth.update(carrier=before["s1n1"], trunk=graph.stations["s2n0"].y)
        decided = real(graph, *args)
        rose.extend(
            (sid, y, graph.stations[sid].y)
            for sid, y in before.items()
            if graph.stations[sid].y < y - TOL
        )
        return decided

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
def _close_pair_port_writes(
    monkeypatch: pytest.MonkeyPatch,
    before_step: Callable[[MetroGraph, Collection[str]], None] = (
        lambda graph, decided: None
    ),
) -> Iterator[list[str]]:
    """Collect the port ids the Stage 4.8 close's pair levelling writes."""
    writes: list[str] = []
    active: list[bool] = []
    real_set = balancing._set_port_y
    real_step = engine._snap_inter_section_port_pairs

    def set_port_y(graph: MetroGraph, port_id: str, y: float) -> None:
        if active and abs(graph.stations[port_id].y - y) >= TOL:
            writes.append(port_id)
        real_set(graph, port_id, y)

    def step(graph: MetroGraph, decided: Collection[str]) -> None:
        before_step(graph, decided)
        active.append(True)
        try:
            real_step(graph, decided)
        finally:
            active.clear()

    monkeypatch.setattr(balancing, "_set_port_y", set_port_y)
    monkeypatch.setattr(engine, "_snap_inter_section_port_pairs", step)
    yield writes


def test_inter_section_pairs_never_move_a_decided_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The close's pair levelling moves only the pairs no earlier step decided."""
    decided: set[str] = set()

    def record(graph: MetroGraph, levels: Collection[str]) -> None:
        decided.update(levels)

    with _close_pair_port_writes(monkeypatch, record) as writes:
        _layout("planned_centreline_seam.mmd", PLANNED_SEAM_OPTIONS)

    assert "sec3__entry_left" in decided
    assert not decided.intersection(writes)


def test_inter_section_pairs_never_move_a_perpendicular_fed_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The close's pair levelling leaves an entry fed by a perpendicular exit on
    its consumer row.

    sec2's LEFT entry is fed by sec1's perpendicular exit; levelling it with
    that exit would draw the climb into its consumer as a diagonal.
    """
    perp_fed: set[str] = set()

    def record(graph: MetroGraph, _decided: Collection[str]) -> None:
        perp_fed.update(
            pid
            for pid, port in graph.ports.items()
            if _perp_fed_entry_consumer_y(graph, pid, port) is not None
        )

    with _close_pair_port_writes(monkeypatch, record) as writes:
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


ROOT = Path(__file__).resolve().parent.parent


def _layout_rel(rel: str) -> MetroGraph:
    path = ROOT / rel
    return prepare_graph(path.read_text(), source_dir=str(path.parent))


SUBRUN = "tests/fixtures/regressions/riboseq_row_trunk_subrun.mmd"


def test_through_stretch_levels_its_seam_ports_without_raising_a_box(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``center_ports`` through-stretch drops onto its deepest trunk.

    Preprocessing, alignment and novel_transcripts share one through-trunk;
    every seam port of the stretch leaves the close on one level, and the solve
    raises no member's box.
    """
    members = (
        "preprocessing",
        "alignment",
        "novel_transcripts",
        "orf_calling",
        "psite_id",
        "te",
        "reporting",
    )
    stretches = (
        (
            "preprocessing__exit_right",
            "alignment__entry_left",
            "alignment__exit_right",
            "novel_transcripts__entry_left",
        ),
        (
            "orf_calling__exit_right",
            "psite_id__entry_left",
            "psite_id__exit_right",
            "te__entry_left",
            "te__exit_right",
            "reporting__entry_left",
        ),
    )
    real = engine._align_row_trunk_ys
    raised: list[tuple[str, float, float]] = []

    def spy(graph: MetroGraph, *args: object) -> set[str]:
        tops = {sid: graph.sections[sid].bbox_y for sid in members}
        decided = real(graph, *args)
        raised.extend(
            (sid, top, graph.sections[sid].bbox_y)
            for sid, top in tops.items()
            if graph.sections[sid].bbox_y < top - TOL
        )
        return decided

    monkeypatch.setattr(engine, "_align_row_trunk_ys", spy)
    graph = _layout_rel(SUBRUN)

    for seam_ports in stretches:
        levels = _ys(graph, seam_ports)
        assert _one_level(levels), levels
    assert not raised


def test_close_centres_full_bundle_columns_on_their_anchor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each full-bundle column leaves the close centred on its section's port
    anchor, on every pass."""
    real = engine._snap
    off: list[tuple[str, float, list[float]]] = []
    closes: list[str] = []

    def spy(graph: MetroGraph, phase_id: str, *args: object, **kwargs: object):
        real(graph, phase_id, *args, **kwargs)
        if phase_id != "4.8":
            return
        closes.append(phase_id)
        for sec_id, column in (
            ("novel_transcripts", ("salmon_quant", "hybrid_gtf_out")),
            ("psite_id", ("plastid_psite", "ribowaltz")),
        ):
            anchor = _section_lr_port_anchor_y(graph, graph.sections[sec_id])
            ys = [graph.stations[s].y for s in column]
            if anchor is None or abs(anchor - (max(ys) + min(ys)) / 2.0) >= TOL:
                off.append((sec_id, anchor, ys))

    monkeypatch.setattr(engine, "_snap", spy)
    _layout_rel(SUBRUN)

    assert closes
    assert not off


def test_seat_votes_its_origin_without_planned_fan_stations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The seat reads the group grid from the stations a fan plan does not own,
    and leaves the plan's stations where the plan put them.  Sec_y holds only
    plan stations, so it gives no vote and its entry is not rounded."""
    real = engine._seat_row_anchors
    seen: dict[str, object] = {}

    def spy(graph: MetroGraph, y_spacing: float, *args: object) -> object:
        planned = planned_fan_layout_station_ids(graph)
        before = {sid: graph.stations[sid].y for sid in planned}
        entry_y = graph.stations["sec_y__entry_left"].y
        seat = real(graph, y_spacing, *args)
        (group,) = [g for g in seat.groups if "sec_main" in g.section_ids]
        residues: dict[float, int] = {}
        for sec_id in group.section_ids:
            for sid in graph.sections[sec_id].station_ids:
                st = graph.stations[sid]
                if sid in planned or st.is_port or st.off_track:
                    continue
                key = round(st.y % group.pitch, 1)
                residues[key] = residues.get(key, 0) + 1
        seen.update(
            origin=round(group.origin, 1),
            mode=max(residues, key=residues.__getitem__),
            moved=[s for s, y in before.items() if graph.stations[s].y != y],
            sec_y=[g.section_ids for g in seat.groups if "sec_y" in g.section_ids],
            entry=(entry_y, graph.stations["sec_y__entry_left"].y),
        )
        return seat

    monkeypatch.setattr(engine, "_seat_row_anchors", spy)
    _layout_rel("examples/topologies/fanout_hub_two_line_trunk.mmd")

    assert seen["origin"] == seen["mode"], seen
    assert seen["moved"] == []
    assert seen["sec_y"] == []
    entry_before, entry_after = seen["entry"]
    assert entry_after == entry_before


def test_divergence_restore_ports_are_seated_by_the_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fork's entry is the divergence-restore group's: the Stage 4.8 seat
    seats it with its hub, so it leaves the hold and Stage 6.4 keeps it."""
    port = "fusion_sec__entry_left"
    real = engine._snap_all_y_to_grid
    moves: list[float] = []

    def snap_all_y_to_grid(graph: MetroGraph, *args: object) -> None:
        assert port not in graph._row_seat_refs["hold"]
        before = graph.stations[port].y
        real(graph, *args)
        moves.append(graph.stations[port].y - before)

    monkeypatch.setattr(engine, "_snap_all_y_to_grid", snap_all_y_to_grid)
    _layout_rel("examples/topologies/symmetric_diamond_odd_slot_entry.mmd")

    assert moves
    assert all(abs(dy) < 1e-9 for dy in moves)


def test_a_port_both_held_and_left_to_the_symmetric_steps_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A divergence-restore port has one owner: a rule set that also leaves it
    to the close's symmetric-fork steps raises at the seat."""
    port = "fusion_sec__entry_left"
    monkeypatch.setattr(grid_snap, "symfan_close_port_ids", lambda graph: {port})
    monkeypatch.setattr(
        grid_snap, "_divergence_restore_ports", lambda graph: frozenset({port})
    )
    with pytest.raises(PhaseInvariantError, match="also placed by the close"):
        _layout_rel("examples/topologies/symmetric_diamond_odd_slot_entry.mmd")


def test_a_group_left_without_an_anchor_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A voted group whose every seatable port the symmetric-fork rule takes
    has nothing to seat its grid on, and the seat raises."""
    monkeypatch.setattr(
        grid_snap, "symfan_close_port_ids", lambda graph: set(graph.ports)
    )
    with pytest.raises(PhaseInvariantError, match="has no anchor"):
        _layout_rel("examples/topologies/row_trunk_partial_through_line.mmd")


def test_close_levels_a_facing_pair_it_did_not_decide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Alignment's exit and the entry it feeds share one Y after the close and
    at the end."""
    pair = ("alignment__exit_right",)
    levels: dict[str, tuple[float, float]] = {}

    def partner(graph: MetroGraph) -> str:
        frontier, entries = [pair[0]], set()
        while frontier:
            for edge in graph.edges_from(frontier.pop()):
                if edge.target in graph.junction_ids:
                    frontier.append(edge.target)
                elif edge.target in graph.ports and graph.ports[edge.target].is_entry:
                    entries.add(edge.target)
        row = graph.sections["alignment"].grid_row
        (entry,) = [
            pid
            for pid in entries
            if graph.ports[pid].side is PortSide.LEFT
            and graph.sections[graph.ports[pid].section_id].grid_row == row
        ]
        return entry

    def probe(graph: MetroGraph) -> None:
        entry = partner(graph)
        levels["4.8"] = (graph.stations[pair[0]].y, graph.stations[entry].y)

    with _at_snap(monkeypatch, "4.8", probe):
        graph = _layout_rel("examples/topologies/row_trunk_partial_through_line.mmd")
    levels["end"] = (graph.stations[pair[0]].y, graph.stations[partner(graph)].y)

    for stage, (exit_y, entry_y) in levels.items():
        assert abs(exit_y - entry_y) < TOL, (stage, exit_y, entry_y)


def test_symmetric_recentre_leaves_a_centre_ports_map_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a ``center_ports`` map the close centres every full-bundle column
    before its symmetric-fork recentre, so the recentre moves nothing."""
    real = engine._recenter_full_bundle_columns
    moved: list[str] = []

    def spy(graph: MetroGraph, *args: object) -> None:
        before = {sid: st.y for sid, st in graph.stations.items()}
        real(graph, *args)
        moved.extend(
            sid for sid, y in before.items() if abs(graph.stations[sid].y - y) > TOL
        )

    monkeypatch.setattr(engine, "_recenter_full_bundle_columns", spy)
    graph = _layout_rel("examples/riboseq_metro.mmd")

    assert graph.center_ports
    assert moved == []


@pytest.mark.parametrize(
    "rel",
    [
        "tests/data/row_level/partial_rises_onto_trunk.mmd",
        "tests/fixtures/curve_invariant_repros/riboseq_inter_row_corridor.mmd",
    ],
    ids=["lift", "drop"],
)
def test_a_shifted_section_carries_its_box(
    monkeypatch: pytest.MonkeyPatch, rel: str
) -> None:
    """The row solve moves a section's box with its content for either sign,
    so the gap from its top marker to its box top is unchanged."""
    real = row_align._shift_group
    gaps: list[tuple[str, float, float]] = []

    def gap(graph: MetroGraph, section: Section) -> float:
        ys = [
            graph.stations[sid].y
            for sid in section.station_ids
            if sid in graph.stations and not graph.stations[sid].is_port
        ]
        return min(ys) - section.bbox_y

    def spy(graph: MetroGraph, group: list[Section], offsets: dict[str, float]):
        before = {s.id: gap(graph, s) for s in group}
        moved = real(graph, group, offsets)
        gaps.extend((s.id, before[s.id], gap(graph, s)) for s in moved)
        return moved

    monkeypatch.setattr(row_align, "_shift_group", spy)
    _layout_rel(rel)

    assert gaps
    for sid, before, after in gaps:
        assert after == pytest.approx(before), (sid, before, after)


def test_carrier_owned_exits_sit_on_their_carrier() -> None:
    graph = _layout_rel("tests/data/loop_rider_witnesses/f8500957.mmd")
    checked = 0
    for pid in graph.ports:
        port = graph.ports[pid]
        section = graph.sections[port.section_id]
        anchor = flow_exit_carrier_anchor(graph, pid, section, graph.junction_ids)
        if anchor is None:
            continue
        checked += 1
        assert abs(graph.stations[pid].y - anchor[0]) < TOL, (pid, anchor)
    assert checked
