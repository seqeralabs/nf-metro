"""A bypass loop rides its source's lane, and leads a perpendicular exit's order.

A bypass helper is no station its line stops at.  One level with a station or
port that holds a lane of its own lies on that run and takes the run's lanes,
so its line changes lane on the leg from its source, never along the level.
On a run of helpers alone (a loop's own leg), each line holds the lane it holds
at the loop's source (every node it reaches back through such helpers), and so
does a flow-side exit port carrying one line that the loop alone feeds.  The
lane plan builds this into its runs: such a helper rides its sources' run.
Sources on two runs or two lanes, two lines riding a node onto one lane, and a
riding line stepping lanes along a level edge all fail closed.  A run feeding
a perpendicular exit beside a loop riding another run takes, on the lines they
share, the order the loop left its source in.
"""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import NamedTuple

import pytest
from test_lane_plan import CURATED, ROOT, _laid_out, _map_digest, _pinned_digests, _rel

import nf_metro.layout.lane_plan as lane_plan_module
from nf_metro.api import prepare_graph, render_string
from nf_metro.layout.constants import SAME_Y_TOLERANCE
from nf_metro.layout.geometry import perpendicular_port_sides
from nf_metro.layout.routing.context import _section_lane_frame
from nf_metro.parser.model import Edge, MetroGraph, Port, PortSide, Station, is_bypass_v

REGRESSIONS = ROOT / "tests" / "fixtures" / "regressions"
TOPOLOGIES = ROOT / "examples" / "topologies"

RIDING_WITNESSES = [
    ROOT / "tests" / "fixtures" / "co_column_feeders_shared_diagonal_bt.mmd",
    REGRESSIONS / "departure_order_level_exit_feeder.mmd",
    REGRESSIONS / "approach_order_carry_sandwich.mmd",
    TOPOLOGIES / "member_channel_runway_candidate_outside_band.mmd",
]
ON_RUN_WITNESSES = [
    TOPOLOGIES / "fan_branch_additional_outputs.mmd",
    REGRESSIONS / "departure_order_carry_replay.mmd",
    ROOT
    / "tests"
    / "fixtures"
    / "curve_invariant_repros"
    / "bt_bottom_entry_rise_from_junction.mmd",
]
LEVEL_EXIT_WITNESSES = [
    ROOT / "examples" / "guide" / "05f_banner_labels.mmd",
    ROOT / "examples" / "showcase" / "seqinspector.mmd",
    TOPOLOGIES / "multirow_source_stacked_fan.mmd",
]
SEAM = REGRESSIONS / "departure_order_perpendicular_seam.mmd"


def _perpendicular(graph: MetroGraph, port_id: str) -> bool:
    port = graph.ports[port_id]
    return port.side in perpendicular_port_sides(graph.section_for_port(port).direction)


def _loop_sources(graph: MetroGraph, helper: str, line_id: str) -> set[str]:
    """Every node *line_id* reaches back from *helper* through helpers."""
    section_id = graph.stations[helper].section_id
    found: set[str] = set()
    seen: set[str] = set()
    stack = [helper]
    while stack:
        node = stack.pop()
        if not is_bypass_v(node):
            found.add(node)
        elif node not in seen:
            seen.add(node)
            stack.extend(
                e.source
                for e in graph.edges_to(node)
                if e.line_id == line_id
                and graph.stations[e.source].section_id == section_id
            )
    return found


def _loop_keys(graph: MetroGraph) -> dict[tuple[str, str], set[str]]:
    """Each loop-borne ``(node, line)``, helper or loop-only flow-side
    single-line exit port, with its loop sources."""
    keys: dict[tuple[str, str], set[str]] = {}
    for helper in graph.stations:
        if not is_bypass_v(helper):
            continue
        for line_id in graph.station_lines(helper):
            sources = _loop_sources(graph, helper, line_id)
            keys[(helper, line_id)] = sources
            for edge in graph.edges_from(helper):
                port = graph.ports.get(edge.target)
                if (
                    edge.line_id == line_id
                    and port is not None
                    and not port.is_entry
                    and not _perpendicular(graph, edge.target)
                    and graph.station_lines(edge.target) == [line_id]
                    and all(e.source == helper for e in graph.edges_to(edge.target))
                ):
                    keys[(edge.target, line_id)] = sources
    return keys


def _off_source_lane(graph: MetroGraph) -> list[tuple[str, str, int, dict[str, int]]]:
    lanes = graph._lane_plan.tracks.lanes
    return [
        (node, line_id, lanes[(node, line_id)], at_sources)
        for (node, line_id), sources in sorted(_loop_keys(graph).items())
        if (
            at_sources := {
                source: lanes[(source, line_id)]
                for source in sorted(sources)
                if (source, line_id) in lanes
            }
        )
        and set(at_sources.values()) != {lanes[(node, line_id)]}
    ]


@pytest.mark.parametrize("path", CURATED, ids=_rel)
def test_every_loop_rides_its_source_lane(path: Path) -> None:
    graph = _laid_out(path).graph
    if graph is None or graph._lane_plan is None:
        return
    assert _off_source_lane(graph) == []


@pytest.mark.parametrize("path", RIDING_WITNESSES, ids=_rel)
def test_a_loop_off_its_sources_run_takes_their_lane(path: Path) -> None:
    graph = _laid_out(path).graph
    assert graph is not None
    assert _loop_keys(graph)
    assert _off_source_lane(graph) == []


class _Built(NamedTuple):
    """One section's runs as built, before and after its loops ride."""

    ins: dict[tuple[str, str], list[str]]
    run_of: dict[str, str]
    runs: dict[str, list[str]]
    riders: dict[str, list[lane_plan_module._Rider]]


def _built_sections(path: Path) -> dict[str, _Built]:
    """Every section's runs, from the last lane plan a render of *path*
    builds."""
    built: dict[str, _Built] = {}
    real = lane_plan_module._Tracks._loop_riders

    def spy(self, section_id, node_set, ins, runs, run_of, level_run_of):  # type: ignore[no-untyped-def]
        before = dict(run_of)
        riders = real(self, section_id, node_set, ins, runs, run_of, level_run_of)
        built[section_id] = _Built(ins, before, runs, riders)
        return riders

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(lane_plan_module._Tracks, "_loop_riders", spy)
        render_string(path.read_text(), source_dir=str(path.parent))
    return built


def _sources(ins: dict[tuple[str, str], list[str]], node: str, lid: str) -> set[str]:
    found: set[str] = set()
    seen: set[str] = set()
    stack = [node]
    while stack:
        at = stack.pop()
        if not is_bypass_v(at):
            found.add(at)
        elif at not in seen:
            seen.add(at)
            stack.extend(ins.get((at, lid), []))
    return found


@pytest.mark.parametrize("path", ON_RUN_WITNESSES, ids=_rel)
def test_a_helper_on_its_source_run_is_left_on_it(path: Path) -> None:
    """A helper already on its sources' run keeps its place among the run's
    members, so the run's other lines are placed beside it as they were."""
    on_run = []
    for sec in _built_sections(path).values():
        riding = {r.node for riders in sec.riders.values() for r in riders}
        for node, own in sec.run_of.items():
            lines = {lid for target, lid in sec.ins if target == node}
            source_runs = {
                sec.run_of[source]
                for lid in lines
                for source in _sources(sec.ins, node, lid)
            }
            if is_bypass_v(node) and source_runs == {own}:
                on_run.append(node)
                assert node not in riding
                assert node in sec.runs[own]
    assert on_run
    assert _map_digest(_laid_out(path)) == _pinned_digests()[_rel(path)]


@pytest.mark.parametrize("path", LEVEL_EXIT_WITNESSES, ids=_rel)
def test_a_rider_level_with_a_multi_line_exit_holds_its_lane_into_it(
    path: Path,
) -> None:
    """A riding helper left level with an exit port of its former run that
    other lines or feeders keep there reaches it on the lane it rides."""
    graph = _laid_out(path).graph
    assert graph is not None
    lanes = graph._lane_plan.tracks.lanes
    borne = _loop_keys(graph)
    level = []
    for edge in graph.edges:
        if not is_bypass_v(edge.source) or edge.target not in graph.ports:
            continue
        section = graph.sections[graph.stations[edge.source].section_id]
        lateral = _section_lane_frame(graph, section).secondary.get
        if (edge.target, edge.line_id) not in borne and abs(
            lateral(graph.stations[edge.source]) - lateral(graph.stations[edge.target])
        ) <= SAME_Y_TOLERANCE:
            level.append((edge.source, edge.target, edge.line_id))
    assert level
    for helper, port_id, line_id in level:
        assert lanes[(helper, line_id)] == lanes[(port_id, line_id)]


def test_a_perpendicular_exit_feeder_follows_the_loop_order() -> None:
    """q1x2 and the loop round it both feed z1's right exit (perpendicular to
    its TB flow): the loop's lines take q1x2's lanes nearest the loop, in the
    loop's order, so the loop joins q1x2's bundle at the exit uncrossed, and
    q1x2 keeps m4 before m2 as z1's left entry hands them over.  m4 rides its
    own request chain round q1x1, so the loop round q1x2 carries m1 alone."""
    render_string(SEAM.read_text(), source_dir=str(SEAM.parent))
    graph = _laid_out(SEAM).graph
    assert graph is not None
    lanes = graph._lane_plan.tracks.lanes
    loop = "__bypass_q1x2_q1x0_b2"
    riding = graph.station_lines(loop)
    assert riding == ["m1"]
    ordered = sorted(graph.station_lines("q1x2"), key=lambda lid: lanes[("q1x2", lid)])
    assert ordered[-len(riding) :] == sorted(riding, key=lambda lid: lanes[(loop, lid)])
    assert ordered.index("m4") < ordered.index("m2")


# ---- fail closed


def _planner(graph: MetroGraph) -> lane_plan_module._Tracks:
    """A planner over *graph* with no perpendicular port."""
    tracks = lane_plan_module._Tracks.__new__(lane_plan_module._Tracks)
    tracks.graph = graph
    tracks.lanes = {}
    tracks.perpendicular = lambda port_id: False  # type: ignore[method-assign]
    return tracks


def _graph(*edges: tuple[str, str, str]) -> MetroGraph:
    graph = MetroGraph()
    for node in sorted({n for a, b, _ in edges for n in (a, b)}):
        graph.add_station(Station(node, node, section_id="s"))
    for source, target, line_id in edges:
        graph.add_edge(Edge(source, target, line_id))
    return graph


def _section(
    graph: MetroGraph,
    runs: dict[str, list[str]],
    tracks: lane_plan_module._Tracks | None = None,
    level: dict[str, float] | None = None,
) -> tuple[lane_plan_module._Section, lane_plan_module._Tracks]:
    """*graph*'s one section ``s`` with *runs*, its riders taken off them.
    Each run lies on its own lane coordinate unless *level* places the nodes;
    nodes on one coordinate form one level run."""
    tracks = tracks or _planner(graph)
    lateral = level or {
        n: float(i) for i, members in enumerate(runs.values()) for n in members
    }
    tracks.lateral = lambda node, section_id: lateral[node]  # type: ignore[method-assign]
    ins: dict[tuple[str, str], list[str]] = {}
    outs: dict[tuple[str, str], list[str]] = {}
    for e in graph.edges:
        ins.setdefault((e.target, e.line_id), []).append(e.source)
        outs.setdefault((e.source, e.line_id), []).append(e.target)
    runs = {key: list(members) for key, members in runs.items()}
    run_of = {n: key for key, members in runs.items() for n in members}
    level_run_of = {n: f"y{lateral[n]}" for n in run_of}
    riders = tracks._loop_riders(
        "s", set(graph.stations), ins, runs, run_of, level_run_of
    )
    sec = lane_plan_module._Section(
        "s",
        sorted(graph.stations),
        ins,
        outs,
        runs,
        run_of,
        level_run_of,
        set(),
        riders,
    )
    return sec, tracks


LOOP = "__bypass_b__a"


def test_a_loop_takes_its_sources_lanes_on_their_run() -> None:
    graph = _graph(
        ("a", LOOP, "l0"), ("a", LOOP, "l1"), (LOOP, "c", "l0"), (LOOP, "c", "l1")
    )
    sec, tracks = _section(graph, {"top": ["a", "c"], "low": [LOOP]})
    assert "low" not in sec.runs
    assert sec.run_of[LOOP] == "top"
    tracks._seat_riders(sec, "top", lambda node, lid: {"l0": 2, "l1": 3}[lid])
    assert tracks.lanes == {(LOOP, "l0"): 2, (LOOP, "l1"): 3}


def test_a_loop_only_flow_exit_rides_with_its_loop() -> None:
    exit_id = "s__exit_right"
    graph = _graph(("a", LOOP, "l0"), (LOOP, exit_id, "l0"))
    graph.ports[exit_id] = Port(exit_id, "s", PortSide.RIGHT, is_entry=False)
    sec, tracks = _section(graph, {"top": ["a"], "low": [LOOP, exit_id]})
    assert sec.run_of[exit_id] == "top"
    tracks._seat_riders(sec, "top", lambda node, lid: 1)
    assert tracks.lanes[(exit_id, "l0")] == 1


def test_a_loop_only_perpendicular_exit_keeps_its_own_run() -> None:
    exit_id = "s__exit_bottom"
    graph = _graph(("a", LOOP, "l0"), (LOOP, exit_id, "l0"))
    graph.ports[exit_id] = Port(exit_id, "s", PortSide.BOTTOM, is_entry=False)
    tracks = _planner(graph)
    tracks.perpendicular = lambda port_id: True  # type: ignore[method-assign]
    sec, _ = _section(graph, {"top": ["a"], "low": [LOOP, exit_id]}, tracks)
    assert sec.run_of[exit_id] == "low"


def test_a_leg_running_level_into_a_landing_rides_the_landing() -> None:
    """The leg lies on the landing's straight, on a part of its own: it takes
    the landing's lane, so the line changes lane on the leg from ``a``."""
    graph = _graph(("a", LOOP, "l0"), (LOOP, "c", "l0"))
    sec, _ = _section(
        graph,
        {"top": ["a"], "leg": [LOOP], "low": ["c"]},
        level={"a": 0.0, LOOP: 1.0, "c": 1.0},
    )
    assert sec.run_of[LOOP] == "low"
    assert sec.riders == {"low": [lane_plan_module._Rider(LOOP, "l0", ("c",))]}


def test_a_leg_where_a_loop_joins_a_straight_stays_on_its_part() -> None:
    """l1 runs level along the straight from ``a`` into the leg and l0 drops
    onto it from ``b``: the leg is where the loop joins the straight, so its
    own part orders the two, as at any re-entry of a straight."""
    graph = _graph(
        ("a", LOOP, "l1"), ("b", LOOP, "l0"), (LOOP, "c", "l0"), (LOOP, "c", "l1")
    )
    sec, _ = _section(
        graph,
        {"top": ["a"], "leg": [LOOP], "up": ["b"], "low": ["c"]},
        level={"a": 0.0, LOOP: 0.0, "b": -1.0, "c": 2.0},
    )
    assert sec.riders == {}
    assert sec.run_of[LOOP] == "leg"


def test_two_lines_riding_one_lane_of_a_helper_raise() -> None:
    graph = _graph(
        ("a", LOOP, "l0"), ("b", LOOP, "l1"), (LOOP, "c", "l0"), (LOOP, "c", "l1")
    )
    sec, tracks = _section(graph, {"top": ["a", "b", "c"], "low": [LOOP]})
    with pytest.raises(RuntimeError, match="holds there"):
        tracks._seat_riders(sec, "top", lambda node, lid: 1)


def test_a_line_whose_sources_hold_two_lanes_raises() -> None:
    graph = _graph(("a", LOOP, "l0"), ("b", LOOP, "l0"), (LOOP, "c", "l0"))
    sec, tracks = _section(graph, {"top": ["a", "b", "c"], "low": [LOOP]})
    with pytest.raises(RuntimeError, match="on lanes"):
        tracks._seat_riders(sec, "top", lambda node, lid: {"a": 0, "b": 1}[node])


def test_a_line_whose_sources_lie_on_two_runs_raises() -> None:
    graph = _graph(("a", LOOP, "l0"), ("b", LOOP, "l0"), (LOOP, "c", "l0"))
    with pytest.raises(RuntimeError, match="not from one run"):
        _section(graph, {"top": ["a", "c"], "mid": ["b"], "low": [LOOP]})


def test_a_helper_sharing_its_run_with_a_station_stays_on_it() -> None:
    graph = _graph(
        ("a", LOOP, "l0"), ("b", LOOP, "l1"), (LOOP, "c", "l0"), (LOOP, "c", "l1")
    )
    sec, _ = _section(graph, {"top": ["a", "c"], "low": ["b", LOOP]})
    assert sec.riders == {}
    assert sec.runs["low"] == ["b", LOOP]


def test_a_helper_level_into_its_landing_takes_the_landing_run() -> None:
    graph = _graph(("a", LOOP, "l0"), (LOOP, "c", "l0"))
    sec, _ = _section(graph, {"top": ["a"], "low": [LOOP, "c"]})
    assert sec.riders == {}
    assert sec.run_of[LOOP] == "low"


def test_a_helper_whose_lines_leave_two_other_runs_raises() -> None:
    graph = _graph(
        ("a", LOOP, "l0"), ("b", LOOP, "l1"), (LOOP, "c", "l0"), (LOOP, "c", "l1")
    )
    with pytest.raises(RuntimeError, match="from runs"):
        _section(graph, {"top": ["a", "c"], "mid": ["b"], "low": [LOOP]})


def test_a_riding_line_stepping_lanes_along_a_level_edge_raises() -> None:
    graph = _graph(("a", LOOP, "l0"), (LOOP, "c", "l0"))
    sec, tracks = _section(
        graph,
        {"top": ["a"], "leg": [LOOP], "low": ["c"]},
        level={"a": 0.0, LOOP: 1.0, "c": 1.0},
    )
    tracks.lanes[("c", "l0")] = 0
    tracks._seat_riders(sec, "low", lambda node, lid: 0)
    tracks.lanes[("c", "l0")] = 1
    with pytest.raises(RuntimeError, match="steps"):
        tracks._check_rider_steps(sec)
    tracks.lanes[("c", "l0")] = 0
    tracks._check_rider_steps(sec)


LED = "__bypass_n__a"


def _led_section(
    loop_lanes: dict[str, int],
    fed_by_loop: tuple[str, ...],
    source_on_mid: bool = False,
) -> tuple[lane_plan_module._Section, lane_plan_module._Tracks]:
    """Run ``mid`` holds ``n``, fed l0 and l1 by the left entry and l2 by
    ``b``; a loop from ``a`` on run ``top`` (or on ``mid`` itself) feeds
    *fed_by_loop* beside it into the bottom exit, perpendicular to the flow."""
    entry, exit_id = "s__entry_left", "s__exit_bottom"
    graph = _graph(
        (entry, "n", "l0"),
        (entry, "n", "l1"),
        ("b", "n", "l2"),
        *(("a", LED, lid) for lid in fed_by_loop),
        *((LED, exit_id, lid) for lid in fed_by_loop),
        *(("n", exit_id, lid) for lid in ("l0", "l1", "l2")),
    )
    graph.ports[entry] = Port(entry, "s", PortSide.LEFT, is_entry=True)
    graph.ports[exit_id] = Port(exit_id, "s", PortSide.BOTTOM, is_entry=False)
    tracks = _planner(graph)
    tracks.perpendicular = lambda port_id: port_id == exit_id  # type: ignore[method-assign]
    mid = (
        [entry, "a", "b", "n", exit_id] if source_on_mid else [entry, "b", "n", exit_id]
    )
    runs = {"low": [LED], "mid": mid} | ({} if source_on_mid else {"top": ["a"]})
    sec, _ = _section(graph, runs, tracks)
    for lid, lane in loop_lanes.items():
        tracks.lanes[(LED, lid)] = lane
    return sec, tracks


def test_a_merging_run_takes_one_merge_of_the_loop_and_entry_orders() -> None:
    """The loop holds l0 before l2 and the entry hands over l1 before l0:
    the run takes l1, l0, l2, honouring both."""
    sec, tracks = _led_section({"l0": 0, "l2": 1}, ("l0", "l2"))
    order = tracks._loop_led_order(
        sec, sec.runs["mid"], ["l2", "l0", "l1"], {"s__entry_left": ["l1", "l0"]}
    )
    assert order == ["l1", "l0", "l2"]


def test_a_loop_and_an_entry_ordering_lines_both_ways_raise() -> None:
    sec, tracks = _led_section({"l1": 0, "l0": 1}, ("l0", "l1"))
    with pytest.raises(RuntimeError, match="which cycle"):
        tracks._loop_led_order(
            sec, sec.runs["mid"], ["l0", "l1", "l2"], {"s__entry_left": ["l0", "l1"]}
        )


def test_a_loop_riding_the_run_being_placed_adds_no_order() -> None:
    """The loop's lanes are its sources' lanes in the run being placed, so it
    orders the shared lines as the run does, before it is seated."""
    sec, tracks = _led_section({}, ("l0", "l2"), source_on_mid=True)
    assert sec.run_of[LED] == "mid"
    assert tracks._loop_led_chains(sec, sec.runs["mid"]) == []


def test_a_loop_riding_a_run_not_yet_placed_raises() -> None:
    sec, tracks = _led_section({}, ("l0", "l2"))
    with pytest.raises(RuntimeError, match="undecided"):
        tracks._loop_led_chains(sec, sec.runs["mid"])


# ---- corpus witnesses

WITNESSES = ROOT / "tests" / "data" / "loop_rider_witnesses"
WITNESS_OPTIONS: dict[str, dict[str, object]] = {
    "f8400507.mmd": {"section_y_gap": 80.0, "center_ports": True},
}


def _level_steps(graph: MetroGraph) -> list[tuple[str, str, str, int, int]]:
    """Each level, flow-side in-section edge from or to a helper along which
    its line changes lane."""
    lanes = graph._lane_plan.tracks.lanes
    steps = []
    for edge in graph.edges:
        if not (is_bypass_v(edge.source) or is_bypass_v(edge.target)):
            continue
        ends = (graph.stations[edge.source], graph.stations[edge.target])
        if ends[0].section_id != ends[1].section_id or ends[0].section_id is None:
            continue
        if any(
            n in graph.ports and _perpendicular(graph, n)
            for n in (edge.source, edge.target)
        ):
            continue
        lateral = _section_lane_frame(
            graph, graph.sections[ends[0].section_id]
        ).secondary.get
        if abs(lateral(ends[0]) - lateral(ends[1])) > SAME_Y_TOLERANCE:
            continue
        here = lanes[(edge.source, edge.line_id)]
        there = lanes[(edge.target, edge.line_id)]
        if here != there:
            steps.append((edge.source, edge.target, edge.line_id, here, there))
    return steps


@pytest.mark.parametrize("path", sorted(WITNESSES.glob("*.mmd")), ids=lambda p: p.name)
def test_a_corpus_loop_lays_out_with_no_lane_step_along_a_level(path: Path) -> None:
    """Loops level with a landing station or exit port (f8402567, f8500957,
    w2_00186), a helper carrying one line level from its source and another
    as a loop (f8400507), and a loop riding the run that orders a
    perpendicular exit beside it (f8500609) all lay out, and no line steps
    lanes along a level edge of a helper."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(
            path.read_text(),
            layout_options=WITNESS_OPTIONS.get(path.name),
            source_dir=str(path.parent),
            output_format="svg",
        )
    assert _level_steps(graph) == []
