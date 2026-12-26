"""The accepted corridor-cohort plan is persisted once and read, never recompiled.

``_settle_render_geometry`` runs the corridor-cohort compiler at exactly one
observation, the post-settlement aperture pass.  The plan that pass accepts is
stored on the ``RoutePlan`` it publishes; every later observation in the same
settle call reads it.
"""

from __future__ import annotations

import copy
import json
import math
import os
import pickle
import subprocess
import sys
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
from packed_cell_aperture import PACKED_CELL, direct_assembled_past_reference

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout import route_plan as route_plan_module
from nf_metro.layout.constants import COORD_TOLERANCE_FINE
from nf_metro.layout.route_plan import RoutePlan, serialize_route_plan
from nf_metro.layout.routing import (
    centrelines,
    core,
    corridor_cohort_integration,
    member_geometry,
    planning,
)
from nf_metro.render import svg

ROOT = Path(__file__).parents[1]

MERGE_RIGHT_ENTRY = "examples/topologies/merge_right_entry.mmd"

# Its accepted plan holds the member segments the solve seats on runs the
# corridor record does not draw.
SEATED_SEGMENTS = "tests/fixtures/regressions/cross_column_perp_entry_overflow.mmd"

GRANTED_FIXTURES = (
    MERGE_RIGHT_ENTRY,
    "examples/topologies/plan_owned_distinct_lane_separation.mmd",
    "tests/fixtures/curve_invariant_repros/trunk_lane_taken_by_turning_line.mmd",
    "tests/fixtures/regressions/perp_entry_column_merge_feeder.mmd",
    "tests/fixtures/regressions/plan_owned_distinct_lane_separation_reordered.mmd",
)


@dataclass
class _SettleCall:
    observations: int = 0
    compile_observations: list[int] = field(default_factory=list)
    solve_observations: list[int] = field(default_factory=list)
    executions: list[planning.RoutePlanningExecution] = field(default_factory=list)

    @property
    def accepting(self) -> list[planning.RoutePlanningExecution]:
        return [
            execution
            for execution in self.executions
            if execution.accepted_corridor_cohort_plan is not None
        ]


@dataclass
class _Trace:
    calls: list[_SettleCall] = field(default_factory=list)


@contextmanager
def _traced(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Trace]:
    """Count compiles, solves and planning passes per settle call."""
    trace = _Trace()
    stack: list[_SettleCall] = []

    real_settle = svg._settle_render_geometry

    def settle(*args, **kwargs):
        call = _SettleCall()
        stack.append(call)
        trace.calls.append(call)
        try:
            return real_settle(*args, **kwargs)
        finally:
            stack.pop()

    real_observe = svg.observe_route_edges_centred

    def observe(*args, **kwargs):
        if stack:
            stack[-1].observations += 1
        return real_observe(*args, **kwargs)

    real_compile = member_geometry._compile_corridor_cohorts

    def compile_cohorts(*args, **kwargs):
        stack[-1].compile_observations.append(stack[-1].observations)
        return real_compile(*args, **kwargs)

    real_solve = corridor_cohort_integration.solve_corridor_cohorts

    def solve(*args, **kwargs):
        stack[-1].solve_observations.append(stack[-1].observations)
        return real_solve(*args, **kwargs)

    real_prepare = planning.prepare_route_system_planning

    def prepare(*args, **kwargs):
        execution = real_prepare(*args, **kwargs)
        if stack:
            stack[-1].executions.append(execution)
        return execution

    monkeypatch.setattr(svg, "_settle_render_geometry", settle)
    monkeypatch.setattr(svg, "observe_route_edges_centred", observe)
    monkeypatch.setattr(member_geometry, "_compile_corridor_cohorts", compile_cohorts)
    monkeypatch.setattr(corridor_cohort_integration, "solve_corridor_cohorts", solve)
    monkeypatch.setattr(planning, "prepare_route_system_planning", prepare)
    monkeypatch.setattr(core, "prepare_route_system_planning", prepare)
    yield trace


def _render(path: str) -> RoutePlan:
    """Render *path* and return the plan the render publishes."""
    source = ROOT / path
    graph = prepare_graph(source.read_text(), source_dir=str(source.parent))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        observed = svg.build_observed_render_plan(graph, resolve_theme(graph))
    return observed.route_plan


def test_accepted_cohort_plan_is_persisted_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The published record is the accepting execution's, carried onto the
    canvas by the one move that places the map."""
    moves: list[tuple[float, float]] = []
    place = svg._move_onto_the_canvas

    def capture_move(graph, settled, move):
        moves.append(move)
        return place(graph, settled, move)

    monkeypatch.setattr(svg, "_move_onto_the_canvas", capture_move)
    with _traced(monkeypatch) as trace:
        published = _render(SEATED_SEGMENTS)

    record = published.accepted_corridor_cohort_plan
    assert record is not None, "the published plan carries no accepted cohort plan"
    assert all(len(call.accepting) <= 1 for call in trace.calls)
    (accepting,) = trace.calls[-1].accepting
    (move,) = moves
    assert accepting.accepted_corridor_cohort_plan.translated(move) == record
    cohorts = accepting.member_geometry.corridor_cohorts
    assert cohorts is not None
    segment = corridor_cohort_integration.AcceptedCorridorOwnerKind.MEMBER_SEGMENT
    assert [owner.kind for owner in record.owners] == [segment] * len(
        cohorts.allocations
    )
    assert record.owners


def test_serialized_published_plan_carries_the_accepted_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _traced(monkeypatch):
        published = _render(MERGE_RIGHT_ENTRY)

    record = published.accepted_corridor_cohort_plan
    assert record is not None
    text = serialize_route_plan(published)
    stored = json.loads(text)["accepted_corridor_cohort_plan"]
    assert stored["plan_id"] == record.plan_id
    assert len(stored["owners"]) == len(record.owners)
    assert stored["coordinate_translations"] == []
    assert serialize_route_plan(copy.deepcopy(published)) == text
    assert serialize_route_plan(pickle.loads(pickle.dumps(published))) == text


def test_frozenset_serializes_as_a_list_sorted_by_json_form() -> None:
    value = frozenset({("b", 2), ("a", 10), ("a", 9)})
    assert route_plan_module._json_value(value) == [["a", 10], ["a", 9], ["b", 2]]
    assert route_plan_module._json_value(frozenset({"z", "m", "a"})) == [
        "a",
        "m",
        "z",
    ]


def test_serialized_plan_is_independent_of_the_hash_seed() -> None:
    script = (
        "import hashlib, warnings\n"
        "from pathlib import Path\n"
        "from nf_metro.api import prepare_graph, resolve_theme\n"
        "from nf_metro.layout.route_plan import serialize_route_plan\n"
        "from nf_metro.render import svg\n"
        f"path = Path({str(ROOT / MERGE_RIGHT_ENTRY)!r})\n"
        "graph = prepare_graph(path.read_text(), source_dir=str(path.parent))\n"
        "observed = svg.build_observed_render_plan(graph, resolve_theme(graph))\n"
        "text = serialize_route_plan(observed.route_plan)\n"
        "print(hashlib.sha256(text.encode()).hexdigest())\n"
    )
    digests = set()
    for seed in ("0", "1", "4242"):
        completed = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PYTHONHASHSEED": seed,
                "PYTHONPATH": str(ROOT / "src"),
            },
            cwd=ROOT,
        )
        assert completed.returncode == 0, completed.stderr[-400:]
        digests.add(completed.stdout.strip())
    assert len(digests) == 1


def _trunk_frame(owner_id: str, delta: float):
    """A convergence-trunk frame of *owner_id* moving its trunk by *delta*."""
    return corridor_cohort_integration.AcceptedCorridorOwnerFrame(
        corridor_cohort_integration.AcceptedCorridorOwnerKind.CONVERGENCE_TRUNK,
        f"convergence-trunk|{owner_id}",
        owner_id,
        (f"member|{owner_id}", ("source", "target", "line"), 2),
        1,
        100.0,
        100.0 + delta,
    )


def test_moved_grant_selects_its_plan_without_diagnostics() -> None:
    """The plans a corridor grant moved are read from the accepted record
    alone: a trunk frame that moves a published convergence plan's trunk names
    that plan, one that leaves its trunk where it is or belongs to no published
    plan does not, and the plan's diagnostics change nothing."""
    published = _render(MERGE_RIGHT_ENTRY)
    assert published.diagnostics
    plan_id = str(published.convergence_plans[0].id)

    def moved(*frames) -> tuple[frozenset[str], frozenset[str]]:
        owners = tuple(sorted(frames, key=corridor_cohort_integration._owner_order))
        record = corridor_cohort_integration.AcceptedCorridorCohortPlan(
            corridor_cohort_integration._accepted_plan_id(owners, ()), owners
        )
        plan = replace(published, accepted_corridor_cohort_plan=record)
        return (
            svg._corridor_grant_moved_plan_ids(plan),
            svg._corridor_grant_moved_plan_ids(replace(plan, diagnostics=())),
        )

    assert moved(
        _trunk_frame(plan_id, 4.0), _trunk_frame("convergence|unpublished", 4.0)
    ) == ({plan_id}, {plan_id})
    assert moved(_trunk_frame(plan_id, COORD_TOLERANCE_FINE / 2)) == (
        frozenset(),
        frozenset(),
    )


def _packed_cell_aperture_trace(monkeypatch: pytest.MonkeyPatch) -> _Trace:
    direct_assembled_past_reference(monkeypatch)
    with _traced(monkeypatch) as trace:
        _render(PACKED_CELL)
    return trace


@pytest.mark.parametrize(
    "path", [*GRANTED_FIXTURES, "aperture"], ids=lambda value: Path(value).stem
)
def test_cohorts_compile_at_most_twice_per_settle_call_and_never_after_intent(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock: the compiler and solver run at one observation per settle call."""
    if path == "aperture":
        trace = _packed_cell_aperture_trace(monkeypatch)
    else:
        with _traced(monkeypatch) as trace:
            _render(path)

    compiled = [call for call in trace.calls if call.compile_observations]
    assert compiled
    for call in trace.calls:
        assert len(call.compile_observations) <= 2
        if not call.compile_observations:
            continue
        intent = call.compile_observations[0]
        assert all(rank <= intent for rank in call.compile_observations)
        assert all(rank <= intent for rank in call.solve_observations)


def _accepted_inputs(monkeypatch: pytest.MonkeyPatch, path: str = SEATED_SEGMENTS):
    with _traced(monkeypatch) as trace:
        published = _render(path)
    (execution,) = trace.calls[-1].accepting
    cohorts = execution.member_geometry.corridor_cohorts
    owned = planning._owned_scalar_grants(cohorts, planning._legacy_scalar_ids(cohorts))
    return published.accepted_corridor_cohort_plan, cohorts, owned


def _movable_record_cohorts(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> list[corridor_cohort_integration.CorridorCohortPlan]:
    """The plan each cohort compile of *path* returns when every target the
    corridor record draws enters it movable, as a run the solve may seat.

    The render draws its own compile's plan; the second compile reads copies
    and publishes nothing.
    """
    real_compile = member_geometry._compile_corridor_cohorts
    plans: list[corridor_cohort_integration.CorridorCohortPlan] = []

    def compile_twice(*args, **kwargs):
        result = real_compile(*args, **kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(centrelines, "drawn_on_record", lambda _ctx, _key: False)
            cohorts = real_compile(*args, **kwargs)[0]
        if cohorts is not None:
            plans.append(cohorts)
        return result

    monkeypatch.setattr(member_geometry, "_compile_corridor_cohorts", compile_twice)
    _render(path)
    return plans


def test_accepted_plan_identity_survives_input_permutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lock: the record's identity and order depend on content alone."""
    cohorts = _movable_record_cohorts(
        monkeypatch, "examples/topologies/plan_owned_distinct_lane_separation.mmd"
    )[-1]
    record = corridor_cohort_integration.accept_corridor_cohort_plan(cohorts, (), ())
    permuted = replace(
        cohorts,
        allocations=cohorts.allocations[::-1],
        landings=cohorts.landings[::-1],
    )
    rebuilt = corridor_cohort_integration.accept_corridor_cohort_plan(
        permuted, (), record.coordinate_translations
    )
    assert rebuilt == record
    assert [frame.identity for frame in rebuilt.owners] == [
        frame.identity for frame in record.owners
    ]
    assert len(record.owners) > 3
    assert cohorts.landings


def test_accepted_plan_records_every_moved_coordinate_and_no_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lock: one frame per allocation, landing and owned grant."""
    record, cohorts, owned = _accepted_inputs(monkeypatch)
    assert len(record.owners) == (
        len(cohorts.allocations) + len(cohorts.landings) + len(owned)
    )
    assert record.owners


def _rebuilt(record, owners):
    """A record over *owners* carrying a digest that matches them."""
    translations = record.coordinate_translations
    return corridor_cohort_integration.AcceptedCorridorCohortPlan(
        corridor_cohort_integration._accepted_plan_id(owners, translations),
        owners,
        translations,
    )


def _member_segment(record):
    kind = corridor_cohort_integration.AcceptedCorridorOwnerKind.MEMBER_SEGMENT
    return next(frame for frame in record.owners if frame.kind is kind)


def _drop_owner(record):
    return replace(record, owners=record.owners[:-1])


def _duplicate_owner(record):
    return _rebuilt(record, (*record.owners, record.owners[0]))


def _duplicate_segment(record):
    first = _member_segment(record)
    twin = replace(first, identity=first.identity + "|twin")
    return _rebuilt(record, (*record.owners, twin))


def _change_owner(record):
    first = record.owners[0]
    moved = replace(first, accepted_coordinate=first.accepted_coordinate + 1.0)
    return replace(record, owners=(moved, *record.owners[1:]))


def _reorder_owners(record):
    return replace(record, owners=record.owners[::-1])


def _recipe_of_another_owner(record):
    first = record.owners[0]
    recipe = corridor_cohort_integration.CorridorScalarControlRecipe(
        first.owner_id + "|other", first.source_coordinate, ()
    )
    return replace(first, recipe=recipe)


def _nan_coordinate(record):
    return replace(record.owners[0], accepted_coordinate=math.nan)


def _nan_source(record):
    return replace(record.owners[0], source_coordinate=math.nan)


def _infinite_extent(record):
    return replace(_member_segment(record), longitudinal_extent=(0.0, math.inf))


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        pytest.param(_drop_owner, "does not match its identity", id="dropped-owner"),
        pytest.param(_duplicate_owner, "names an owner twice", id="duplicate-owner"),
        pytest.param(
            _duplicate_segment, "claims a segment twice", id="duplicate-segment"
        ),
        pytest.param(_change_owner, "does not match its identity", id="changed-owner"),
        pytest.param(
            _reorder_owners, "does not match its identity", id="reordered-owners"
        ),
        pytest.param(
            _recipe_of_another_owner,
            "recipe belonging to another owner",
            id="recipe-of-another-owner",
        ),
        pytest.param(_nan_coordinate, "non-finite coordinate", id="nan-coordinate"),
        pytest.param(_nan_source, "non-finite coordinate", id="nan-source"),
        pytest.param(_infinite_extent, "non-finite coordinate", id="infinite-extent"),
    ],
)
def test_accepted_plan_constructor_fails_closed(
    mutate, message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock: a record that is not exactly one coherent decision cannot exist."""
    record, _cohorts, _owned = _accepted_inputs(monkeypatch)
    with pytest.raises(
        corridor_cohort_integration.CorridorCohortCompilationError, match=message
    ):
        mutate(record)


def test_an_observation_holding_an_accepted_plan_may_not_compile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lock: re-observing against a record that may compile is refused."""
    outcomes: list[str] = []
    real_observe = svg.observe_route_edges_centred

    def observe(graph, **kwargs):
        observation = real_observe(graph, **kwargs)
        prior = kwargs.get("reservations")
        accepted = observation.plan.accepted_corridor_cohort_plan
        if accepted is None or prior is None:
            return observation
        holding = replace(prior, accepted_corridor_cohort_plan=accepted)
        with pytest.raises(corridor_cohort_integration.CorridorCohortCompilationError):
            real_observe(graph, **{**kwargs, "reservations": holding})
        reading = real_observe(
            graph,
            **{
                **kwargs,
                "reservations": holding,
                "allow_convergence_clearance_requirements": False,
            },
        )
        assert reading.plan.accepted_corridor_cohort_plan is None
        outcomes.append("refused")
        return observation

    monkeypatch.setattr(svg, "observe_route_edges_centred", observe)
    _render(MERGE_RIGHT_ENTRY)
    assert outcomes == ["refused"]
