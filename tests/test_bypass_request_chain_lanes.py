"""A request's loop lane is decided once, on settled Stage 1.1 tracks.

A request rides the lane its own parser chain holds, else the lane a same-side
request from its source's level run holds at its first column, else a fresh
lane; a request with a chain takes the nearest whole-pitch lane no station but
its own chain helpers holds in any column the detour crosses.  Nothing after
the resolver moves a coordinate it wrote, and the Stage 6.12 window plan's
bubble centring holds each seat's column anchor and every chain helper the
resolver re-seated or spliced a line onto.
"""

from __future__ import annotations

import warnings
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

import pytest
from conftest import (
    RIGHT_ENTRY_WRAP_LANE_ABORT,
    lane_reach_param,
    parse_and_layout,
)

import nf_metro.layout.bypass_requests as bypass_requests
import nf_metro.layout.lane_plan as lane_plan
import nf_metro.layout.phases.single_section as single_section
import nf_metro.layout.window_plan as window_plan
from nf_metro.api import prepare_graph
from nf_metro.layout.bypass_requests import (
    ChainColumnSkipped,
    SectionBypassHelpers,
    request_lane_helpers,
    request_seat_anchors,
    withdraw_bypass_requests,
)
from nf_metro.layout.constants import LINE_GAP
from nf_metro.parser.model import BypassRequest, MetroGraph, Station, is_bypass_v
from nf_metro.render.svg import build_render_plan
from nf_metro.themes import resolve_theme

ROOT = Path(__file__).resolve().parent.parent
CANVAS = ROOT / "tests" / "data" / "canvas_placement"
REGRESSIONS = ROOT / "tests" / "fixtures" / "regressions"

DRAFT_OFF_LANE = REGRESSIONS / "approach_order_draft_off_lane.mmd"
SEAM = REGRESSIONS / "departure_order_perpendicular_seam.mmd"
# Two requests of one column and side leave sec0's level run from either side
# of a re-entry into it: l3 from s0n0 on its chain, l2 from s0n3.
FEEDER_CONFLICT = REGRESSIONS / "perp_entry_column_feeder_conflict.mmd"
GUIDE_05 = ROOT / "examples" / "guide" / "05_file_icons.mmd"
# Each map's chain request plans a fresh lane of its own.
FRESH_CHAIN_LANES = [
    DRAFT_OFF_LANE,
    lane_reach_param(CANVAS / "f8402283.mmd"),
    CANVAS / "f8500171.mmd",
]
# Two chain requests of different lines share one lane round each other's chain.
SHARED_CHAINS = CANVAS / "f8402199.mmd"
CHAIN_MAPS = [*FRESH_CHAIN_LANES, SHARED_CHAINS]


class _Planned(NamedTuple):
    request: BypassRequest
    plan: bypass_requests._Plan
    layers: dict[str, int]


class _Resolved(NamedTuple):
    section_id: str
    plans: list[_Planned]
    layers: dict[str, int]
    tracks: dict[str, float]
    found: SectionBypassHelpers


def _ids(path: Path) -> str:
    return path.stem


@contextmanager
def _recording_resolver(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[list[_Resolved]]:
    """Every resolver call of a layout, with its plans and the tracks it left."""
    calls: list[_Resolved] = []
    plans: list[_Planned] = []
    plan_request = bypass_requests._plan_request
    resolve = single_section.resolve_section_bypass_requests

    def planning(graph, section, request, layers, tracks):  # type: ignore[no-untyped-def]
        plan = plan_request(graph, section, request, layers, tracks)
        if plan is not None:
            plans.append(_Planned(request, plan, dict(layers)))
        return plan

    def resolving(graph, section, sub, layers, tracks, *args):  # type: ignore[no-untyped-def]
        plans.clear()
        found = resolve(graph, section, sub, layers, tracks, *args)
        calls.append(
            _Resolved(section.id, list(plans), dict(layers), dict(tracks), found)
        )
        return found

    monkeypatch.setattr(bypass_requests, "_plan_request", planning)
    monkeypatch.setattr(single_section, "resolve_section_bypass_requests", resolving)
    yield calls


def _laid_out(path: Path) -> MetroGraph:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return parse_and_layout(path.read_text(), source_dir=str(path.parent))


def _served(
    graph: MetroGraph, request: BypassRequest, layers: dict[str, int]
) -> set[int]:
    bypassed = (graph.stations[sid].bypasses_station_id for sid in request.chain)
    return {layers[sid] for sid in bypassed if sid is not None and sid in layers}


@pytest.mark.parametrize("path", CHAIN_MAPS, ids=_ids)
def test_a_chain_request_needs_its_lane_free_across_its_whole_loop(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chain request's lane must be free from the first column its loop
    holds to the last, including the columns its chain helpers pass round."""
    with _recording_resolver(monkeypatch) as calls:
        graph = _laid_out(path)
    chained = 0
    for call in calls:
        for request, plan, layers in call.plans:
            served = _served(graph, request, layers)
            if not any(sid in layers for sid in request.chain):
                assert plan.crossed == set(plan.columns)
                continue
            chained += 1
            assert not served & set(plan.columns)
            held = served | set(plan.columns)
            assert plan.crossed == set(range(min(held), max(held) + 1))
    assert chained


def test_a_station_passed_in_a_column_its_own_chain_serves_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The parser keeps a chain's columns out of its request's skipped
    stations, so layers that put a skipped station in one raise."""
    plan_request = bypass_requests._plan_request
    with _recording_resolver(monkeypatch) as calls:
        graph = _laid_out(DRAFT_OFF_LANE)
    call, request = next(
        (call, planned.request)
        for call in calls
        for planned in call.plans
        if _served(graph, planned.request, call.layers)
    )
    section = graph.sections[call.section_id]
    assert plan_request(graph, section, request, call.layers, call.tracks)
    (served,) = _served(graph, request, call.layers)
    moved = min(request.skipped)
    layers = {**call.layers, moved: served}
    with pytest.raises(ChainColumnSkipped, match=moved):
        plan_request(graph, section, request, layers, call.tracks)


@pytest.mark.parametrize("path", FRESH_CHAIN_LANES, ids=_ids)
def test_a_chain_request_takes_the_nearest_whole_lane_free_across_its_detour(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _recording_resolver(monkeypatch) as calls:
        _laid_out(path)
    checked = 0
    for call in calls:
        for request, plan, _layers in call.plans:
            own = [sid for sid in request.chain if sid in call.tracks]
            if not own:
                continue
            checked += 1
            lane = call.tracks[own[0]]
            assert {call.tracks[sid] for sid in own} == {lane}
            anchor = call.tracks[plan.anchors[plan.first]]
            steps = (lane - anchor) / LINE_GAP
            assert steps != 0 and steps == pytest.approx(round(steps))

            def held(track: float, own: list[str] = own) -> list[str]:
                return [
                    sid
                    for sid, layer in call.layers.items()
                    if sid not in own
                    and layer in plan.crossed
                    and abs(call.tracks[sid] - track) < LINE_GAP - 1e-6
                ]

            assert not held(lane), (call.section_id, request.line_id)
            inward = lane - (1 if steps > 0 else -1) * LINE_GAP
            assert inward == pytest.approx(anchor) or held(inward)
    assert checked


@pytest.mark.parametrize("path", CHAIN_MAPS, ids=_ids)
def test_one_helper_per_column_and_side_a_chain_helper_first(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No request helper is minted on a seat a parser chain helper holds."""
    with _recording_resolver(monkeypatch) as calls:
        graph = _laid_out(path)
    for call in calls:
        seats = graph._bypass_request_state.seats[call.section_id].seats
        cells = [(seat.layer, seat.track) for seat in seats.values()]
        cells += [(call.layers[sid], call.tracks[sid]) for sid in call.found.chain_ids]
        assert len(cells) == len(set(cells)), (call.section_id, sorted(cells))


def test_a_spliced_chain_helper_is_withdrawn_from_the_spliced_line_only() -> None:
    graph = _laid_out(SHARED_CHAINS)
    state = graph._bypass_request_state
    spliced_lines = defaultdict(set)
    for helper_id, line_id in state.spliced:
        spliced_lines[helper_id].add(line_id)
    assert spliced_lines
    for helper_id, lines in spliced_lines.items():
        own = set(graph.station_lines(helper_id)) - lines
        assert own, helper_id
    assert state.authored_edges is not None and state.authored_trace is not None
    authored = {(e.source, e.target, e.line_id) for e in state.authored_edges}
    trace = state.authored_trace.authored_edges
    state.resolved_edges = None
    withdraw_bypass_requests(graph)
    assert {(e.source, e.target, e.line_id) for e in graph.edges} == authored
    assert graph.route_resolution is not None
    assert graph.route_resolution.authored_edges == trace


@pytest.mark.parametrize(
    "path", [*CHAIN_MAPS, CANVAS / "f8404507.mmd", GUIDE_05], ids=_ids
)
def test_no_stage_1_1_step_after_the_resolver_moves_a_seat_it_read(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stations a seat is placed from keep the tracks the resolver left,
    and the lane-side bypass-V alignment leaves every chain helper it rode."""
    align_bypass_v = single_section._align_bypass_v_to_lane_side
    moved: list[tuple[str, object, object]] = []
    with _recording_resolver(monkeypatch) as calls:

        def aligning(sub, section, graph, seated):  # type: ignore[no-untyped-def]
            (call,) = [c for c in calls if c.section_id == section.id][-1:]
            seats = graph._bypass_request_state.seats[section.id].seats.values()
            read = {s.column_anchor for s in seats} | {s.lane_anchor for s in seats}
            read |= call.found.chain_ids
            read &= set(sub.stations)
            before = {sid: (sub.stations[sid].x, sub.stations[sid].y) for sid in read}
            for sid in read:
                if sub.stations[sid].track != call.tracks.get(sid):
                    moved.append((sid, call.tracks.get(sid), sub.stations[sid].track))
            align_bypass_v(sub, section, graph, seated)
            for sid, xy in before.items():
                if (sub.stations[sid].x, sub.stations[sid].y) != xy:
                    moved.append((sid, xy, (sub.stations[sid].x, sub.stations[sid].y)))

        monkeypatch.setattr(single_section, "_align_bypass_v_to_lane_side", aligning)
        _laid_out(path)
    assert any(call.plans for call in calls)
    assert not moved


def _window_plan_moves(
    monkeypatch: pytest.MonkeyPatch, path: Path
) -> tuple[MetroGraph, dict[str, tuple[float, float]]]:
    """The laid-out graph and each station's x before and after the last
    Stage 6.12 window plan."""
    real = window_plan.place_window_stations
    xs: dict[str, tuple[float, float]] = {}

    def recording(graph: MetroGraph, decided: lane_plan.LanePlan | None) -> None:
        before = {sid: st.x for sid, st in graph.stations.items()}
        real(graph, decided)
        xs.clear()
        xs.update({sid: (x, graph.stations[sid].x) for sid, x in before.items()})

    monkeypatch.setattr(window_plan, "place_window_stations", recording)
    return _laid_out(path), xs


@pytest.mark.parametrize(
    "path", [CANVAS / "f8404507.mmd", SHARED_CHAINS, CANVAS / "f8500171.mmd"], ids=_ids
)
def test_bubble_centring_holds_every_seat_anchor_and_re_seated_chain_helper(
    monkeypatch: pytest.MonkeyPatch, path: Path
) -> None:
    graph, xs = _window_plan_moves(monkeypatch, path)
    state = graph._bypass_request_state
    held = {
        seat.column_anchor for r in state.seats.values() for seat in r.seats.values()
    }
    held |= {sid for record in state.seats.values() for sid in record.chain_ids}
    assert held <= request_lane_helpers(graph) | request_seat_anchors(graph)
    assert xs
    assert all(xs[sid][0] == xs[sid][1] for sid in held)


def test_a_chain_helper_the_resolver_left_in_place_centres_like_any_bypass_v(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither a ridden chain helper it did not move nor a lane anchor is held."""
    with _recording_resolver(monkeypatch) as calls:
        graph, xs = _window_plan_moves(monkeypatch, GUIDE_05)
    state = graph._bypass_request_state
    ridden = {sid for call in calls for sid in call.found.chain_ids}
    lane_anchors = {
        s.lane_anchor for r in state.seats.values() for s in r.seats.values()
    }
    free = (ridden | lane_anchors) - request_lane_helpers(graph)
    free -= request_seat_anchors(graph)
    assert ridden & free
    assert any(xs[sid][0] != xs[sid][1] for sid in free)


@pytest.mark.parametrize(
    "path",
    [
        lane_reach_param(CANVAS / "f8402199.mmd"),
        lane_reach_param(CANVAS / "f8402283.mmd"),
        pytest.param(CANVAS / "f8404507.mmd", marks=RIGHT_ENTRY_WRAP_LANE_ABORT),
        CANVAS / "f8500171.mmd",
        DRAFT_OFF_LANE,
        SEAM,
    ],
    ids=_ids,
)
def test_a_map_whose_request_lane_met_a_station_renders(path: Path) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
        build_render_plan(graph, resolve_theme(graph))


def _request_helpers(graph: MetroGraph, request: BypassRequest) -> set[str]:
    """The bypass helpers *request*'s line reaches from its source."""
    found: set[str] = set()
    stack = [request.source]
    while stack:
        for edge in graph.edges_from(stack.pop()):
            if (
                edge.line_id == request.line_id
                and is_bypass_v(edge.target)
                and edge.target not in found
            ):
                found.add(edge.target)
                stack.append(edge.target)
    return found


@pytest.mark.parametrize(
    "path", [FEEDER_CONFLICT, *CHAIN_MAPS, SEAM, GUIDE_05], ids=_ids
)
def test_requests_from_two_runs_never_share_a_helper(path: Path) -> None:
    """A helper carries loops from one source run of the lane plan: a request
    whose source lies on another run than a column-side's lane holder takes a
    lane and helper of its own."""
    run_of: dict[str, dict[str, str]] = {}
    riders = lane_plan._Tracks._loop_riders

    def spy(self, section_id, node_set, ins, runs, runs_of, level_run_of):  # type: ignore[no-untyped-def]
        run_of[section_id] = dict(runs_of)
        return riders(self, section_id, node_set, ins, runs, runs_of, level_run_of)

    with pytest.MonkeyPatch.context() as mp, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        mp.setattr(lane_plan._Tracks, "_loop_riders", spy)
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    riding: dict[str, set[str]] = defaultdict(set)
    for request in graph.bypass_requests:
        runs = run_of[request.section_id]
        for helper in _request_helpers(graph, request):
            riding[helper].add(runs[request.source])
    shared = {helper: runs for helper, runs in riding.items() if len(runs) > 1}
    assert not shared
    if path == FEEDER_CONFLICT:
        (l2,) = [r for r in graph.bypass_requests if r.line_id == "l2"]
        (l3,) = [r for r in graph.bypass_requests if r.line_id == "l3"]
        assert run_of["sec0"][l2.source] != run_of["sec0"][l3.source]
        assert l3.chain[0] not in _request_helpers(graph, l2)


@pytest.mark.parametrize(("holder", "opened"), [("other", True), ("mine", False)])
def test_a_lane_another_run_decided_holds_its_slot(holder: str, opened: bool) -> None:
    """A lane decided for another source run has no helper on the tracks yet,
    so a fresh lane opens past it rather than seating a second helper there."""
    sub = MetroGraph()
    sub.add_station(Station("a", "a", section_id="s"))
    planned = bypass_requests._Plan([1], {1: "a"}, 1, (0, 2), frozenset({1}))
    key = (1, 1.0, holder)
    lane_of = {key: (LINE_GAP, "a")}
    tracks = {"a": 0.0}
    lane = bypass_requests._fresh_lane(
        sub, planned, 1.0, [], {"a": 1}, tracks, lane_of, "mine"
    )
    assert lane == LINE_GAP
    assert lane_of[key][0] == (2 * LINE_GAP if opened else LINE_GAP)
