"""A row-group snaps onto its grid by relative position alone.

The grid origin is read as a residue ``y % pitch``, so moving a row vertically
can wrap that residue past a whole pitch and renumber every slot.  A station
exactly midway between two slots must land on the same one of them either way,
and stations tied together (an edge, or one hub's same-column fan) must all
take the same direction so the fan keeps its spacing.

Two snaps share the tie rule: the Stage 4.8 seat rounds the LEFT/RIGHT port
anchors, and Stage 6.4 rounds the stations.
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph
from nf_metro.layout import engine
from nf_metro.layout.phases import grid_snap
from nf_metro.layout.phases.canvas import translate_graph
from nf_metro.layout.phases.planned_fans import planned_fan_layout_station_ids
from nf_metro.parser.model import MetroGraph

EXAMPLES = Path(__file__).parents[1] / "examples"

# Corpus maps whose Stage 6.4 snap meets a station midway between slots.
TIED_FIXTURES = (
    "differentialabundance.mmd",
    "riboseq_metro.mmd",
    "rnaseq_metro.mmd",
    "topologies/co_row_feeders_shared_diagonal.mmd",
    "topologies/exit_lane_rise_bundle_order.mmd",
    "topologies/near_edge_exit_corner.mmd",
    "topologies/packed_cell_right_exit_left_entry_wrap.mmd",
    "topologies/paired_input_fan_branch_tree.mmd",
    "topologies/symmetric_deadend_fanout.mmd",
    "topologies/top_descent_over_left_entry.mmd",
)

# Corpus maps whose Stage 4.8 seat meets a port anchor midway between slots.
SEAT_TIED_FIXTURES = (
    "genomic_pipeline.mmd",
    "rnaseq_auto.mmd",
    "rnaseq_metro.mmd",
    "rnaseq_sections.mmd",
    "rnaseq_sections_manual.mmd",
    "topologies/exit_row_sibling_branches.mmd",
    "topologies/multicarrier_offrow_exit_climb.mmd",
    "topologies/rowmate_tb_side_entry_top_align.mmd",
    "topologies/stacked_split_left_entry_drop.mmd",
    "topologies/stacked_split_right_entry_drop.mmd",
)

# Fractions of the group pitch: each whole pitch renumbers every slot, and the
# fractional parts wrap the origin residue past zero for most origins.
OFFSET_PITCHES = (1.0, 1.5, 2.25, 3.0, -1.0, -2.75)
# Offsets off the 0.001 px lattice the group origin is rounded to, so each
# residue rounds differently from where it sat before the move.
OFFSETS_PX = (1e-4, 1 / 3, 0.1234567, 13.0001, 22.0005, -5.4321, 100 / 7, 333.3333333)
# A moved row snaps to an origin rounded afresh to 0.001 px.
ORIGIN_ROUNDING_PX = 1e-3


def _offsets(pitch: float) -> tuple[float, ...]:
    return (*(round(k * pitch, 1) for k in OFFSET_PITCHES), *OFFSETS_PX)


_SnapCall = tuple[
    MetroGraph,
    float,
    list[str],
    dict[str, list[str]],
    frozenset[str],
    frozenset[str],
    tuple[str, float] | None,
    frozenset[str],
]


def _group_snap_calls(text: str, source_dir: Path = EXAMPLES) -> list[_SnapCall]:
    """Each Stage 6.4 group snap's input, frozen as it reached the snap.

    The port-write predicate is frozen as the set of ports it admits, so a
    replay on a copied graph reads the copy.
    """
    calls: list[_SnapCall] = []
    original = grid_snap._snap_group_to_grid

    def record(
        graph,
        pitch,
        sec_ids,
        convergence_sources,
        held_exits,
        may_write,
        origin_ref,
        fan_fixed,
    ):
        writable = frozenset(pid for pid in graph.ports if may_write(pid))
        calls.append(
            deepcopy(
                (
                    graph,
                    pitch,
                    sec_ids,
                    convergence_sources,
                    held_exits,
                    writable,
                    origin_ref,
                    fan_fixed,
                )
            )
        )
        original(
            graph,
            pitch,
            sec_ids,
            convergence_sources,
            held_exits,
            may_write,
            origin_ref,
            fan_fixed,
        )

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(grid_snap, "_snap_group_to_grid", record)
        prepare_graph(text, source_dir=str(source_dir), bare=True)
    return calls


def _group_station_ids(graph: MetroGraph, sec_ids: list[str]) -> list[str]:
    return sorted(
        sid
        for sec_id in sec_ids
        if (section := graph.sections.get(sec_id)) is not None
        for sid in section.station_ids
        if sid in graph.stations
    )


def _tied_ids(graph: MetroGraph, sec_ids: list[str], pitch: float) -> set[str]:
    """Group stations sitting midway between two slots of the group's grid."""
    origin_info = grid_snap._group_grid_origin(graph, sec_ids, pitch)
    if origin_info is None:
        return set()
    origin = origin_info[0]
    return {
        sid
        for sid in _group_station_ids(graph, sec_ids)
        if grid_snap._is_slot_tie(graph.stations[sid].y, origin, pitch)
    }


def _snapped(call: _SnapCall, dy: float) -> dict[str, float]:
    graph, pitch, sec_ids, convergence_sources, held_exits, writable, ref, fixed = (
        deepcopy(call)
    )
    translate_graph(graph, 0.0, dy)
    grid_snap._snap_group_to_grid(
        graph,
        pitch,
        sec_ids,
        convergence_sources,
        held_exits,
        lambda sid: sid not in graph.ports or sid in writable,
        ref,
        fixed,
    )
    return {
        sid: graph.stations[sid].y - dy for sid in _group_station_ids(graph, sec_ids)
    }


def _tied_calls(fixture: str) -> list[_SnapCall]:
    path = EXAMPLES / fixture
    calls = _group_snap_calls(path.read_text(), path.parent)
    tied = [c for c in calls if _tied_ids(c[0], c[2], c[1])]
    assert tied, f"{fixture} no longer meets a half-pitch tie at Stage 6.4"
    return tied


_SeatCall = tuple[
    MetroGraph, float, dict[str, list[str]], dict[str, tuple[float, list[str]]]
]


def _seat_call(text: str, source_dir: Path = EXAMPLES) -> _SeatCall:
    """The Stage 4.8 seat's input on the final pass, frozen as it reached it."""
    calls: list[_SeatCall] = []
    original = engine._seat_row_anchors

    def record(graph, y_spacing, carriers, centred):
        calls.append(deepcopy((graph, y_spacing, dict(carriers), dict(centred))))
        return original(graph, y_spacing, carriers, centred)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(engine, "_seat_row_anchors", record)
        prepare_graph(text, source_dir=str(source_dir), bare=True)
    return calls[-1]


def _seat_tied_ports(call: _SeatCall) -> dict[str, tuple[list[str], float]]:
    """Each port anchor tied between slots, with its snap group and pitch."""
    graph, y_spacing, *_ = call
    planned = planned_fan_layout_station_ids(graph)
    tied: dict[str, tuple[list[str], float]] = {}
    for sec_ids, pitch in grid_snap._snap_groups(graph, y_spacing):
        vote = grid_snap._grid_origin_vote(graph, sec_ids, pitch, planned)
        if vote is None:
            continue
        for pid in grid_snap._seat_anchor_ports(graph, sec_ids):
            if grid_snap._is_slot_tie(graph.stations[pid].y, vote[0], pitch):
                tied[pid] = (sec_ids, pitch)
    return tied


def _seated(call: _SeatCall, dy: float, reflect: bool = False) -> MetroGraph:
    """The graph the seat leaves, run on its input moved by *dy* (and mirrored)."""
    graph, y_spacing, carriers, centred = deepcopy(call)
    sign = -1.0 if reflect else 1.0
    if reflect:
        for st in graph.stations.values():
            st.y = -st.y
        for port in graph.ports.values():
            port.y = -port.y
    translate_graph(graph, 0.0, dy)
    centred = {
        sec_id: (sign * anchor_y + dy, moved)
        for sec_id, (anchor_y, moved) in centred.items()
    }
    grid_snap._seat_row_anchors(graph, y_spacing, carriers, centred)
    translate_graph(graph, 0.0, -dy)
    return graph


def _seat_inputs(fixture: str) -> _SeatCall:
    path = EXAMPLES / fixture
    call = _seat_call(path.read_text(), path.parent)
    assert _seat_tied_ports(call), f"{fixture} no longer meets a tie at the seat"
    return call


@pytest.mark.parametrize("fixture", SEAT_TIED_FIXTURES)
def test_tied_seat_places_ports_identically_after_vertical_offset(
    fixture: str,
) -> None:
    call = _seat_inputs(fixture)
    pitch = call[1]
    ports = sorted(call[0].ports)
    base = _seated(call, 0.0)
    base_ys = {pid: base.stations[pid].y for pid in ports}
    for dy in _offsets(pitch):
        moved = _seated(call, dy)
        moved_ys = {pid: moved.stations[pid].y for pid in ports}
        drift = {
            p: (base_ys[p], moved_ys[p]) for p in ports if base_ys[p] != moved_ys[p]
        }
        assert moved_ys == pytest.approx(base_ys, abs=ORIGIN_ROUNDING_PX), (
            f"{fixture} offset {dy}: {drift}"
        )


@pytest.mark.parametrize("fixture", TIED_FIXTURES)
def test_tied_row_snaps_identically_after_vertical_offset(fixture: str) -> None:
    for call in _tied_calls(fixture):
        pitch = call[1]
        base = _snapped(call, 0.0)
        for dy in _offsets(pitch):
            moved = _snapped(call, dy)
            drift = {s: (base[s], moved[s]) for s in base if base[s] != moved[s]}
            assert moved == pytest.approx(base, abs=ORIGIN_ROUNDING_PX), (
                f"{fixture} group {call[2]} offset {dy}: {drift}"
            )


def _tied_fans(graph: MetroGraph, tied: set[str]) -> list[list[str]]:
    """Tied same-column stations that share one hub, per hub and column."""
    neighbours: dict[str, set[str]] = {}
    for edge in graph.edges:
        neighbours.setdefault(edge.source, set()).add(edge.target)
        neighbours.setdefault(edge.target, set()).add(edge.source)
    fans = []
    for _hub, nbrs in sorted(neighbours.items()):
        columns: dict[float, list[str]] = {}
        for sid in sorted(nbrs & tied):
            st = graph.stations[sid]
            if not st.is_port and not st.off_track:
                columns.setdefault(round(st.x, 3), []).append(sid)
        fans.extend(members for members in columns.values() if len(members) >= 2)
    return fans


@pytest.mark.parametrize("fixture", TIED_FIXTURES)
def test_tied_fan_moves_as_one(fixture: str) -> None:
    for call in _tied_calls(fixture):
        graph, pitch, sec_ids, *_ = call
        before = {
            sid: graph.stations[sid].y for sid in _group_station_ids(graph, sec_ids)
        }
        after = _snapped(call, 0.0)
        for fan in _tied_fans(graph, _tied_ids(graph, sec_ids, pitch)):
            shifts = {round(after[s] - before[s], 6) for s in fan}
            assert len(shifts) == 1, f"{fixture} fan {fan} split: {shifts}"


FAN = """\
%%metro line: a | A | #e6194b
%%metro line: b | B | #3cb44b
graph LR
    subgraph s [S]
        src[Source]
        hub[Hub]
        up[Upper]
        down[Lower]
        join[Join]
        sink[Sink]
        src -->|a,b| hub
        hub -->|a| up
        hub -->|b| down
        up -->|a| join
        down -->|b| join
        join -->|a,b| sink
    end
"""


def test_tied_two_branch_fan_keeps_its_spacing() -> None:
    """Both branches midway between slots snap the same way, one pitch apart."""
    (call,) = [c for c in _group_snap_calls(FAN) if "s" in c[2]]
    graph, _pitch, sec_ids, *_ = call
    pitch = 40.0
    trunk = 100.0
    for sid in ("src", "hub", "join", "sink"):
        graph.stations[sid].y = trunk
    graph.stations["up"].y = trunk - pitch / 2.0
    graph.stations["down"].y = trunk + pitch / 2.0
    graph.stations["down"].x = graph.stations["up"].x
    frozen = (
        graph,
        pitch,
        sec_ids,
        {},
        frozenset(),
        frozenset(graph.ports),
        None,
        frozenset(),
    )
    for dy in (0.0, *_offsets(pitch)):
        snapped = _snapped(frozen, dy)
        spacing = snapped["down"] - snapped["up"]
        assert spacing == pytest.approx(pitch, abs=ORIGIN_ROUNDING_PX), (dy, snapped)
        assert snapped["hub"] == pytest.approx(trunk, abs=ORIGIN_ROUNDING_PX)


TB_EXIT = Path(__file__).parent / "fixtures" / "tb_exit_terminal_on_carrier.mmd"


def _reflected(call: _SnapCall) -> _SnapCall:
    graph, pitch, sec_ids, convergence_sources, held_exits, writable, ref, fixed = (
        deepcopy(call)
    )
    for st in graph.stations.values():
        st.y = -st.y
    for port in graph.ports.values():
        port.y = -port.y
    return graph, pitch, sec_ids, convergence_sources, held_exits, writable, ref, fixed


@pytest.mark.parametrize("reflect", [False, True], ids=["as-drawn", "reflected"])
def test_unlevelled_tie_rides_with_the_station_more_lines_reach(reflect: bool) -> None:
    """The TE entry port sits midway between its two consumers: one takes
    riboseq, the other rnaseq and, through the first, riboseq too.  Neither
    side levels more relations, so the seat puts the port level with the
    consumer carrying both lines, in either orientation."""
    call = _seat_call(TB_EXIT.read_text(), TB_EXIT.parent)
    assert "te__entry_left" in _seat_tied_ports(call)
    sign = -1.0 if reflect else 1.0
    consumer_y = sign * call[0].stations["te_counts_prep"].y
    for dy in (0.0, *_offsets(call[1])):
        seated = _seated(call, dy, reflect)
        assert seated.stations["te__entry_left"].y == pytest.approx(
            consumer_y, abs=ORIGIN_ROUNDING_PX
        ), (dy, seated.stations["te__entry_left"].y, consumer_y)


DRAFT_OFF_LANE = (
    Path(__file__).parent
    / "fixtures"
    / "regressions"
    / "approach_order_draft_off_lane.mmd"
)


def _draft_off_lane_seat() -> _SeatCall:
    call = _seat_call(DRAFT_OFF_LANE.read_text(), DRAFT_OFF_LANE.parent)
    assert "sec1__entry_left" in _seat_tied_ports(call)
    return call


def _draft_off_lane_snap() -> _SnapCall:
    """Sec1's Stage 6.4 snap on the final pass, after the seat placed its entry."""
    *_, call = (
        c
        for c in _group_snap_calls(DRAFT_OFF_LANE.read_text(), DRAFT_OFF_LANE.parent)
        if c[2] == ["sec1"]
    )
    assert "s1n0" in _tied_ids(call[0], call[2], call[1])
    return call


def _seat_level_run_vote(call: _SeatCall, port_id: str, component: list[str]) -> int:
    graph = call[0]
    sec_ids, pitch = _seat_tied_ports(call)[port_id]
    group_ids = set(_group_station_ids(graph, sec_ids))
    vote = grid_snap._grid_origin_vote(graph, sec_ids, pitch, ())
    assert vote is not None
    tied = {
        sid
        for sid in group_ids
        if grid_snap._is_slot_tie(graph.stations[sid].y, vote[0], pitch)
    }
    return grid_snap._level_run_direction(graph, component, group_ids, tied)


@pytest.mark.parametrize("reflect", [False, True], ids=["as-drawn", "reflected"])
def test_an_unlevelled_tie_carries_on_the_level_run_reaching_it(reflect: bool) -> None:
    """Sec1's entry and first station sit midway between slots, level with
    the fan-out junction below sec0's bottom exit, whose feed descends into
    that row.  Nothing else decides the tie, so the seat puts the entry on
    down (up, reflected), Stage 6.4 takes the station the same way, and the
    feed crosses rows once rather than turning back."""
    seat = _draft_off_lane_seat()
    pitch = seat[1]
    sign = -1.0 if reflect else 1.0
    tied_y = sign * seat[0].stations["sec1__entry_left"].y
    onward = tied_y + sign * pitch / 2.0
    for dy in (0.0, *_offsets(pitch)):
        seated = _seated(seat, dy, reflect)
        assert seated.stations["sec1__entry_left"].y == pytest.approx(
            onward, abs=ORIGIN_ROUNDING_PX
        ), dy

    snap = _draft_off_lane_snap()
    frozen = _reflected(snap) if reflect else snap
    station_onward = frozen[0].stations["s1n0"].y + sign * pitch / 2.0
    for dy in (0.0, *_offsets(pitch)):
        snapped = _snapped(frozen, dy)
        assert snapped["s1n0"] == pytest.approx(
            station_onward, abs=ORIGIN_ROUNDING_PX
        ), dy


def test_a_junction_its_tied_anchor_carries_gives_no_vote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """__junction_sec0__exit_bottom holds its row only while the exit port it
    is derived from does not snap with the tie; anchored on a tied station of
    the group, it moves with the snap and the run through it votes for
    nothing."""
    call = _draft_off_lane_seat()
    component = ["s1n0", "sec1__entry_left"]
    assert _seat_level_run_vote(call, "sec1__entry_left", component) == (
        grid_snap._DOWN
    )
    monkeypatch.setattr(
        grid_snap, "junction_anchor_port", lambda _graph, _jid: "sec1__entry_left"
    )
    assert _seat_level_run_vote(call, "sec1__entry_left", component) == 0


def test_a_merge_junction_on_a_tied_entry_gives_no_vote() -> None:
    """genomic_pipeline's Reporting entry ties level with the merge junctions
    on its own lead-in, which follow the entry through the seat."""
    path = EXAMPLES / "genomic_pipeline.mmd"
    call = _seat_call(path.read_text(), path.parent)
    graph = call[0]
    assert "reporting__entry_left" in _seat_tied_ports(call)
    merges = {
        e.source
        for e in graph.edges
        if e.target == "reporting__entry_left" and e.source in graph.junction_ids
    }
    assert merges
    assert (
        _seat_level_run_vote(call, "reporting__entry_left", ["reporting__entry_left"])
        == 0
    )
