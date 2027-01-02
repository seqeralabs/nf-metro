"""No corridor choice moves when only a gap width changes.

The corridor stage chooses every connection's corridor and then widens gaps
for the record's seats
(:func:`~nf_metro.layout.envelope_settlement.widen_gaps_for_seats`), and later
settlement widens more.  A choice that read a gap's width could
therefore answer differently from the placement it is drawn at.

At the last corridor stage of each committed map, every grid boundary is
widened by 40 and 200 px, every boundary of an axis by 100 px together, and
each boundary narrowed to a quarter of its gap.  Each change goes through
production's own write (``translation_ownership`` and ``apply_translation``,
then ``reanchor_junctions``), and the paths chosen from the changed copy must
equal the paths chosen from the original.  A change whose choice raises counts
as a move.

Narrowing never happens after the choice in production, so a map whose choice
moves only under narrowing is listed in :data:`NARROWING_MOVES`.  The list is
strict and may only shrink: an entry that stops moving fails until it is
removed.
"""

from __future__ import annotations

import ast
import copy
import inspect
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path

import pytest
from conftest import repository_maps
from corpus_sweep import corpus_check, per_map_cache

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.convert import convert_dag
from nf_metro.layout import engine, envelope_settlement
from nf_metro.layout.constants import (
    COORD_TOLERANCE,
    SAME_COORD_TOLERANCE,
    SETTLEMENT_QUANTUM,
)
from nf_metro.layout.corridor_plan import CorridorPath
from nf_metro.layout.envelope_settlement import (
    COLUMN_AXIS,
    ROW_AXIS,
    SettlementAxisGeometry,
    apply_translation,
    quantised_allocation,
    translation_ownership,
)
from nf_metro.layout.geometry import section_bbox_span
from nf_metro.layout.pass_metrics import graph_radius_context
from nf_metro.layout.phases._common import iter_fold_lr_exit_straight_runs
from nf_metro.layout.phases.junctions import reanchor_junctions
from nf_metro.layout.routing import common as routing_common
from nf_metro.layout.routing import grid_order
from nf_metro.layout.routing import inter_section_handlers as handlers
from nf_metro.layout.routing import normalize as routing_normalize
from nf_metro.layout.routing.context import (
    _compute_bypass_gap_indices,
    build_active_routing_context,
)
from nf_metro.layout.routing.families import RouteFamilyId
from nf_metro.layout.routing.grid_order import InBand, InGap, deciding
from nf_metro.layout.routing.offsets import compute_station_offsets
from nf_metro.parser.model import MetroGraph, Port, PortSide
from nf_metro.render.plan import RenderPlan
from nf_metro.render.svg import build_render_plan

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
TOPOLOGIES = ROOT / "examples" / "topologies"
FAR_SIDE_ENTRY = ROOT / "tests" / "data" / "landing_deal" / "multi_source.mmd"

WIDENINGS = (40.0, 200.0)
AXIS_WIDENING = 100.0
NARROWED_TO = 0.25

NARROWING_MOVES: dict[str, frozenset[str]] = {
    "examples/genomeassembly_staggered.mmd": frozenset(
        {"y3-0.75", "y7-0.75", "y8-0.75"}
    ),
    "examples/showcase/seqinspector.mmd": frozenset({"y1-0.75"}),
}
"""Per map, the narrowings its choice moves under.  A coordinate carried by a
section spanning several rows is ordered against a later row by pixel band
edges, so a later row narrowed past it reorders them.  Owner: #2094 7rp-8."""


@dataclass(frozen=True)
class Source:
    """A map as the gallery and docs lay it out: a committed file, converted
    from *input_format* with *lines* when it is a workflow export."""

    path: Path
    input_format: str | None = None
    lines: str | None = None

    @property
    def name(self) -> str:
        rel = self.path.relative_to(ROOT).as_posix()
        return rel if self.lines is None else f"{rel} (lines {self.lines})"

    def text(self) -> str:
        text = self.path.read_text()
        if self.lines is None:
            return text
        assert self.input_format is not None
        return convert_dag(text, self.input_format, lines=self.lines)  # type: ignore[arg-type]


def _committed() -> list[Source]:
    out = [
        Source(ROOT / rel)
        for rel in repository_maps()
        if not Path(rel).name.startswith("seed_")
    ]
    nextflow = FIXTURES / "nextflow"
    out.extend(Source(path, "nextflow") for path in sorted(nextflow.rglob("*.mmd")))
    snakemake = FIXTURES / "snakemake"
    for dot in sorted(snakemake.glob("*.rulegraph.dot")):
        out.append(Source(dot, "snakemake"))
    out.append(
        Source(snakemake / "variant_calling.rulegraph.dot", "snakemake", "sections")
    )
    out.append(Source(nextflow / "flat_pipeline.mmd", "nextflow", "graph"))
    return out


SOURCES = _committed()


def choose(graph: MetroGraph) -> dict[tuple[str, str, str], CorridorPath]:
    """The corridor paths the corridor stage chooses from *graph*'s placement."""
    with graph_radius_context(graph):
        with deciding(graph):
            ctx = build_active_routing_context(graph, compute_station_offsets(graph))
        return dict(handlers.corridor_paths(ctx))


def boundary_gap(
    graph: MetroGraph, axis: SettlementAxisGeometry, boundary: int
) -> float | None:
    """The least distance from a box that stays to a box *boundary* moves.

    A box that starts before the boundary but reaches past the moved band's
    near edge spans the gap rather than bounding it.
    """
    name = "x" if axis is COLUMN_AXIS else "y"
    own = translation_ownership(graph, axis, boundary)
    boxed = {k for k, s in graph.sections.items() if s.bbox_w > 0 and s.bbox_h > 0}
    moved = set(own.moved_section_ids) & boxed
    if not moved:
        return None
    far = min(section_bbox_span(graph.sections[k], name)[0] for k in moved)
    spanning = set(own.spanning_section_ids) | {
        k for k in boxed - moved if section_bbox_span(graph.sections[k], name)[1] > far
    }
    bounding = boxed - moved - spanning
    if not bounding:
        return None
    return far - max(section_bbox_span(graph.sections[k], name)[1] for k in bounding)


Step = tuple[SettlementAxisGeometry, int, float]


def gap_changes(graph: MetroGraph) -> list[tuple[str, list[Step]]]:
    """Every gap change the ratchet applies, each with its label."""
    out: list[tuple[str, list[Step]]] = []
    for axis, name in ((COLUMN_AXIS, "x"), (ROW_AXIS, "y")):
        last = max(map(axis.start_index, graph.sections.values()), default=0)
        for b in range(1, last + 1):
            if not translation_ownership(graph, axis, b).moved_section_ids:
                continue
            for amount in WIDENINGS:
                out.append((f"{name}{b}+{int(amount)}", [(axis, b, amount)]))
            gap = boundary_gap(graph, axis, b)
            if gap is not None and gap > 2:
                cut = 1 - NARROWED_TO
                out.append((f"{name}{b}-{cut}", [(axis, b, -cut * gap)]))
        if last >= 1:
            out.append(
                (
                    f"{name}*+{int(AXIS_WIDENING)}",
                    [(axis, b, AXIS_WIDENING) for b in range(1, last + 1)],
                )
            )
    return out


def apply_gap_change(graph: MetroGraph, steps: list[Step]) -> None:
    for axis, boundary, amount in steps:
        apply_translation(
            graph, axis, translation_ownership(graph, axis, boundary), amount
        )
    reanchor_junctions(graph)


@dataclass
class _Stage:
    """What one map's layout and render show of its last corridor stage."""

    graph: MetroGraph | None = None
    """The placement the last corridor stage chose from."""
    final: MetroGraph | None = None
    """The finished layout, before the render."""
    paths: dict[tuple[str, str, str], CorridorPath] = field(default_factory=dict)
    chosen: bool = False
    translations: list[float] = field(default_factory=list)
    """Every translation applied after the first corridor choice."""
    row_gap_refusals: list[str] = field(default_factory=list)
    """Each reading, after the first choice and outside it, that a row gap
    cannot hold its run."""


@contextmanager
def _watching_the_corridor_stage(stage: _Stage) -> Iterator[None]:
    decide = handlers.decide_corridor_paths
    translate = envelope_settlement.apply_translation
    band_fits = routing_common._inter_row_band_fits

    def decided(graph: MetroGraph) -> None:
        stage.graph = copy.deepcopy(graph)
        decide(graph)
        assert graph._corridor_plan is not None
        stage.paths = dict(graph._corridor_plan.paths)
        stage.chosen = True

    def translated(graph: MetroGraph, axis, ownership, amount: float) -> None:  # noqa: ANN001
        if stage.chosen:
            stage.translations.append(amount)
        translate(graph, axis, ownership, amount)

    def fits(upper_bottom: float, lower_top: float) -> bool:
        answer = band_fits(upper_bottom, lower_top)
        if stage.chosen and not answer:
            caller = inspect.stack()[1].function
            stage.row_gap_refusals.append(
                f"{caller}: {upper_bottom:.1f}..{lower_top:.1f}"
            )
        return answer

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(handlers, "decide_corridor_paths", decided)
        mp.setattr(envelope_settlement, "apply_translation", translated)
        mp.setattr(routing_common, "_inter_row_band_fits", fits)
        yield


def _render_watched(
    stage: _Stage, text: str, input_format: str | None = None, source_dir: str = ""
) -> RenderPlan:
    """*text* laid out and rendered as the public API does, into *stage*."""
    with warnings.catch_warnings(), _watching_the_corridor_stage(stage):
        warnings.simplefilter("ignore")
        graph = prepare_graph(
            text,
            input_format=input_format,  # type: ignore[arg-type]
            source_dir=source_dir,
        )
        stage.final = copy.deepcopy(graph)
        return build_render_plan(graph, resolve_theme(graph))


@per_map_cache(copy_result=False)
def corridor_stage(source: Source) -> _Stage:
    """*source* laid out and rendered, watched."""
    stage = _Stage()
    try:
        _render_watched(
            stage, source.text(), source.input_format, str(source.path.parent)
        )
    except Exception:  # noqa: BLE001 - an abort after the corridor stage leaves the stage to check
        pass
    return stage


def _moves(
    graph: MetroGraph, base: dict[tuple[str, str, str], CorridorPath]
) -> dict[str, str]:
    moves: dict[str, str] = {}
    for label, steps in gap_changes(graph):
        changed = copy.deepcopy(graph)
        try:
            apply_gap_change(changed, steps)
            got = choose(changed)
        except Exception as err:  # noqa: BLE001 - a raising choice is a move
            moves[label] = f"raises {type(err).__name__}: {str(err)[:120]}"
            continue
        differ = sorted(
            "|".join(key)
            for key in base.keys() | got.keys()
            if base.get(key) != got.get(key)
        )
        if differ:
            moves[label] = ", ".join(differ[:3]) + (" ..." if len(differ) > 3 else "")
    return moves


@corpus_check(SOURCES, path_of=lambda source: source.path)
def test_corridor_choice_reads_no_gap_width(source: Source) -> None:
    stage = corridor_stage(source)
    if stage.graph is None:
        pytest.skip("no corridor stage")
    assert choose(copy.deepcopy(stage.graph)) == stage.paths, (
        "choosing again from the stage's placement differs from the stage"
    )
    assert [a for a in stage.translations if not a > 0] == []
    moves = _moves(stage.graph, stage.paths)
    expected = NARROWING_MOVES.get(source.name, frozenset())
    unexpected = {k: v for k, v in moves.items() if k not in expected}
    assert unexpected == {}, f"{source.name}: the choice moves with a gap width"
    assert expected <= moves.keys(), (
        f"{source.name}: listed narrowings no longer move, remove them from "
        f"NARROWING_MOVES: {sorted(expected - moves.keys())}"
    )


@pytest.mark.parametrize("deficit", [-5.0, -1e-9, 0.0])
def test_a_deficit_met_allocates_nothing(deficit: float) -> None:
    assert quantised_allocation(deficit) == 0.0


@pytest.mark.parametrize("deficit", [1e-9, 0.5, 1.0, 2.5, 40.0])
def test_a_deficit_short_allocates_a_positive_widening(deficit: float) -> None:
    """Every translation after the corridor choice is an allocation of a
    positive deficit, so it widens: a gap never narrows past the choice."""
    amount = quantised_allocation(deficit)
    assert amount >= max(deficit, 2 * SETTLEMENT_QUANTUM)


@corpus_check(SOURCES, path_of=lambda source: source.path)
def test_emission_reads_each_row_gap_as_the_choice_did(source: Source) -> None:
    """The choice reads every row gap as holding its run, because placement
    widens it to fit.  Nothing routed after the choice, in layout or render,
    reads a row gap as too narrow and detours instead."""
    stage = corridor_stage(source)
    if not stage.chosen:
        pytest.skip("no corridor stage")
    assert stage.row_gap_refusals == []


_OVERLAPPING_ROWS = (
    "rows overlap in pixels: a channel stated in a gap sits inside the box "
    "beside it, and grid order hides that crossing"
)
_ROWS_SIDE_BY_SIDE = (
    "two rows in different columns stand at one height: a channel stated in "
    "the gap above the later row lies above a station of the earlier one"
)
_BOX_PAST_ITS_BAND = (
    "a box reaches past its row band into the next gap, so a channel stated "
    "in that gap lies inside the box"
)
PROVENANCE_EXCEPTIONS: dict[str, str] = {
    "examples/topologies/packed_cell_right_exit_left_entry_wrap.mmd": (
        _BOX_PAST_ITS_BAND
    ),
    "examples/topologies/packed_cell_right_exit_left_entry_wrap_y90.mmd": (
        _BOX_PAST_ITS_BAND
    ),
    "tests/fixtures/tb_exit_terminal_on_carrier.mmd": _BOX_PAST_ITS_BAND,
    "examples/topologies/reversed_section_junction_reseat.mmd": _ROWS_SIDE_BY_SIDE,
    **{
        f"tests/fixtures/run_patterns/fork_top_exit_to_{name}.mmd": _OVERLAPPING_ROWS
        for name in (
            "bottom_entry_above_and_left_entry_below_right",
            "left_entry_below_right_and_right_entry_above_right",
            "left_entry_above_right_and_right_entry_below_left",
            "left_entry_above_right_and_right_entry_below_left_bt_to_lr",
            "right_entry_below_left_and_right_entry_above_left",
        )
    },
}
"""Maps whose stated provenance their finished pixels contradict, with why.
The list is strict and may only shrink.  Owner: #2094 7rp-8, which sizes gaps
at placement."""


def _side(lo: float, hi: float, value: float) -> int:
    if value < lo - COORD_TOLERANCE:
        return -1
    return 1 if value > hi + COORD_TOLERANCE else 0


def provenance_faults(graph: MetroGraph) -> list[str]:
    """Each place the corridor choice, run again on *graph*'s finished
    layout, states a run in a gap or band that its pixels contradict.

    A part stated :class:`InGap` or :class:`InBand` must lie on the side of
    each box it is tested against that its slot says, wherever the slot puts
    it wholly before or after the box; and a run that grid order says cannot
    meet a box must not cross that box's interior in pixels.  A coordinate so
    stated that grid order sets before or after a station
    (:func:`~nf_metro.layout.routing.grid_order.reaches`) must lie there in
    pixels too.
    """
    faults: list[str] = []
    real = grid_order.run_meets
    real_reaches = grid_order.reaches

    def caller() -> str:
        return next(
            frame.function
            for frame in inspect.stack()[2:]
            if "segment" not in frame.function
            and frame.function != "_clear_channel_x_in_band"
        )

    def reaches(graph, axis, placed, v, station, sign, need):  # noqa: ANN001, ANN202
        kv = grid_order.placed_key(graph, axis, placed, v)
        ks = grid_order.key(graph, axis, station)
        if isinstance(placed, (InGap, InBand)) and None not in (kv, ks) and kv != ks:
            at = grid_order.coord(station, axis)
            if _side(at, at, v) != (1 if kv > ks else -1):
                faults.append(
                    f"{caller()}: {placed} at {axis}={v:.1f} against {station.id}"
                )
        return real_reaches(graph, axis, placed, v, station, sign, need)

    def meets(graph, section, fixed_axis, run, v, e0, e1):  # noqa: ANN001, ANN202
        answer = real(graph, section, fixed_axis, run, v, e0, e1)
        other = "x" if fixed_axis == "y" else "y"

        for part, value, axis in (
            (run.at, v, fixed_axis),
            (run.start, e0, other),
            (run.end, e1, other),
        ):
            if not isinstance(part, (InGap, InBand)):
                continue
            slot = 2 * part.band - (1 if isinstance(part, InGap) else 0)
            c0, c1 = grid_order.span(section, axis)
            stated = -1 if slot < 2 * c0 else (1 if slot > 2 * c1 else 0)
            if stated and _side(*section_bbox_span(section, axis), value) != stated:
                faults.append(
                    f"{caller()}: {part} at {axis}={value:.1f} against {section.id}"
                )
        fixed, extent = answer
        if fixed is False or extent is False:
            f_lo, f_hi = section_bbox_span(section, fixed_axis)
            o_lo, o_hi = section_bbox_span(section, other)
            a, b = sorted((e0, e1))
            if f_lo + 0.5 < v < f_hi - 0.5 and a < o_hi - 0.5 and b > o_lo + 0.5:
                faults.append(
                    f"{caller()}: grid order hides a crossing of {section.id}"
                )
        return answer

    with pytest.MonkeyPatch.context() as mp:
        for module in (grid_order, routing_common, routing_normalize):
            mp.setattr(module, "run_meets", meets)
        mp.setattr(handlers, "reaches", reaches)
        choose(graph)
    return sorted(set(faults))


@corpus_check(SOURCES, path_of=lambda source: source.path)
def test_stated_provenance_holds_at_the_finished_layout(source: Source) -> None:
    stage = corridor_stage(source)
    if stage.final is None:
        pytest.skip("the layout does not finish")
    faults = provenance_faults(copy.deepcopy(stage.final))
    if source.name in PROVENANCE_EXCEPTIONS:
        assert faults, f"{source.name} holds its provenance: unlist it"
        return
    assert faults == []


def _levelled_pairs(graph: MetroGraph) -> dict[str, str]:
    """Each port placement levelled, and the entry it was levelled with."""
    return {
        port_id: port.levelled_with
        for port_id, port in graph.ports.items()
        if port.levelled_with is not None
    }


@corpus_check(SOURCES, path_of=lambda source: source.path)
def test_a_levelled_fold_exit_is_recorded_exactly_at_the_choice(
    source: Source,
) -> None:
    """At the corridor choice, a port records the entry it was levelled with
    exactly when it is a fold's side exit running straight to that entry."""
    stage = corridor_stage(source)
    if stage.graph is None:
        pytest.skip("no corridor stage")
    graph = stage.graph
    recorded = _levelled_pairs(graph)
    straight = {
        port_id: tgt.id
        for port_id, tgt in iter_fold_lr_exit_straight_runs(graph, SAME_COORD_TOLERANCE)
    }
    assert recorded == straight


@corpus_check(SOURCES, path_of=lambda source: source.path)
def test_a_levelled_pair_chosen_straight_stays_level_in_the_finished_layout(
    source: Source,
) -> None:
    """A levelled pair whose connection the choice takes as one straight run
    at the shared y must be level in the finished layout, or that run is
    drawn as a step.  A pair chosen to go round a box or take a bypass does
    not run at that level, so it need not stay level."""
    stage = corridor_stage(source)
    if stage.graph is None or stage.final is None:
        pytest.skip("the layout does not finish")
    graph = stage.final
    families = _levelled_families(stage)
    steps = {
        exit_id: graph.stations[entry_id].y - graph.stations[exit_id].y
        for exit_id, entry_id in _levelled_pairs(stage.graph).items()
        if RouteFamilyId.SAME_Y_STRAIGHT in families[exit_id]
    }
    assert {k: dy for k, dy in steps.items() if abs(dy) > SAME_COORD_TOLERANCE} == {}


# Each map sets a TB fold in row 1 feeding, from its side exit, a section in
# row 2 a column beyond a bystander, so placement levels the exit with the
# entry it feeds.
_RIGHT_EXIT_PAST_BYSTANDER = """\
%%metro line: a | A | #e41a1c
%%metro line: b | B | #377eb8
%%metro grid: s | 0,1
%%metro grid: t | 2,2
%%metro grid: m | 1,1

graph LR
    subgraph s [Source]
        %%metro direction: TB
        %%metro exit: right | a,b
        s1 -->|a,b| s2
    end
    subgraph t [Target]
        %%metro direction: LR
        %%metro entry: left | a,b
        t1 -->|a,b| t2
    end
    subgraph m [Bystander]
        m1[M1]
    end
    s2 -->|a,b| t1
"""

_LEFT_EXIT_PAST_A_TARGET_ROW_BOX = """\
%%metro line: a | A | #e41a1c
%%metro line: b | B | #377eb8
%%metro grid: s | 2,1
%%metro grid: t | 0,2
%%metro grid: m | 1,1
%%metro grid: n | 1,2

graph LR
    subgraph s [Source]
        %%metro direction: TB
        %%metro exit: left | a,b
        s1 -->|a,b| s2
    end
    subgraph t [Target]
        %%metro direction: RL
        %%metro entry: right | a,b
        t1 -->|a,b| t2
    end
    subgraph m [Bystander]
        m1[M1]
    end
    subgraph n [Lower]
        n1[N1]
    end
    s2 -->|a,b| t1
"""

_LEFT_EXIT_PAST_A_FOLD = """\
%%metro line: a | A | #e41a1c
%%metro line: b | B | #377eb8
%%metro line: c | C | #4daf4a
%%metro grid: s | 2,1
%%metro grid: t | 0,2
%%metro grid: m | 1,1

graph LR
    subgraph s [Source]
        %%metro direction: TB
        %%metro exit: left | a,b
        s1 -->|a,b| s2
    end
    subgraph t [Target]
        %%metro direction: RL
        %%metro entry: right | a,b,c
        t1 -->|a,b,c| t2
    end
    subgraph m [Bystander]
        %%metro direction: TB
        %%metro exit: left | c
        m1 -->|c| m2
    end
    s2 -->|a,b| t1
    m2 -->|c| t1
"""


def _laid_out(text: str) -> tuple[_Stage, RenderPlan]:
    """*text* laid out and rendered, raising on any abort, watched."""
    stage = _Stage()
    plan = _render_watched(stage, text)
    return stage, plan


def _record(record: object) -> dict[str, object]:
    return dict(record.values.entries)  # type: ignore[attr-defined]


def _clips(
    a: tuple[float, float], b: tuple[float, float], box: tuple[float, ...]
) -> bool:
    """Whether the segment *a*-*b* passes through the open box
    ``(x0, y0, x1, y1)`` (Liang-Barsky)."""
    t0, t1 = 0.0, 1.0
    dx, dy = b[0] - a[0], b[1] - a[1]
    for p, q in (
        (-dx, a[0] - box[0]),
        (dx, box[2] - a[0]),
        (-dy, a[1] - box[1]),
        (dy, box[3] - a[1]),
    ):
        if p == 0:
            if q <= 0:
                return False
        elif p < 0:
            t0 = max(t0, q / p)
        else:
            t1 = min(t1, q / p)
    return t1 - t0 > 1e-9


def _drawn_faults(plan: RenderPlan) -> list[str]:
    """Each drawn run that enters a box not holding both its ends, and each
    line whose drawn runs step apart at a port."""
    graph = _record(plan.graph)
    sections = {k: _record(v) for k, v in graph["sections"].entries}  # type: ignore[attr-defined]
    stations = {k: _record(v) for k, v in graph["stations"].entries}  # type: ignore[attr-defined]
    runs = {}
    for route, polyline in zip(plan.routes, plan.route_polylines, strict=True):
        edge = _record(_record(route)["edge"])
        runs[(edge["source"], edge["target"], edge["line_id"])] = polyline
    faults = []
    margin = SAME_COORD_TOLERANCE
    for (src, tgt, line), polyline in runs.items():
        ends = {stations[src]["section_id"], stations[tgt]["section_id"]}
        for sid, s in sections.items():
            x, y, w, h = (float(s[k]) for k in ("bbox_x", "bbox_y", "bbox_w", "bbox_h"))  # type: ignore[arg-type]
            if w <= 0 or ends == {sid}:
                continue
            box = (x + margin, y + margin, x + w - margin, y + h - margin)
            if any(_clips(a, b, box) for a, b in pairwise(polyline)):
                faults.append(f"{src}->{tgt} {line} enters {sid}")
        for (_, into, other), before in runs.items():
            if into == src and other == line and before[-1] != polyline[0]:
                faults.append(f"{line} steps at {src}: {before[-1]} to {polyline[0]}")
    return faults


def _levelled_families(stage: _Stage) -> dict[str, set[RouteFamilyId]]:
    """Per levelled exit at the choice, the families of its connections
    into the entry it was levelled with."""
    assert stage.graph is not None
    return {
        exit_id: {
            path.family
            for key, path in stage.paths.items()
            if key[:2] == (exit_id, entry_id)
        }
        for exit_id, entry_id in _levelled_pairs(stage.graph).items()
    }


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(
            (
                FIXTURES / "run_patterns" / "left_exit_to_right_entry_below_left.mmd"
            ).read_text(),
            id="left-exit",
        ),
        pytest.param(_RIGHT_EXIT_PAST_BYSTANDER, id="right-exit"),
    ],
)
def test_a_levelled_run_passing_under_a_bystander_goes_straight(text: str) -> None:
    """The bystander stands between the two ends on the fold's grid row, but
    its box ends above the levelled run, so the pair joins straight: no gap
    widens for it, and Target stays where the choice placed it, level with
    the exit."""
    stage, plan = _laid_out(text)
    families = _levelled_families(stage)
    (exit_id,) = families
    assert stage.graph is not None and stage.final is not None
    bystander = stage.graph.sections["m"]
    assert bystander.bbox_y + bystander.bbox_h < stage.graph.stations[exit_id].y
    assert families[exit_id] == {RouteFamilyId.SAME_Y_STRAIGHT}
    assert stage.translations == []
    chosen, final = stage.graph.sections["t"], stage.final.sections["t"]
    assert (final.bbox_x, final.bbox_y) == (chosen.bbox_x, chosen.bbox_y)
    entry_id = _levelled_pairs(stage.graph)[exit_id]
    level = stage.final.stations[entry_id].y - stage.final.stations[exit_id].y
    assert abs(level) <= SAME_COORD_TOLERANCE
    assert _drawn_faults(plan) == []


def test_a_box_of_the_target_row_on_the_levelled_run_keeps_the_bypass() -> None:
    """A box in the target's row meets the run in pixels: the pair takes a
    bypass, and its levelled record survives to the finished layout."""
    stage, _ = _laid_out(_LEFT_EXIT_PAST_A_TARGET_ROW_BOX)
    graph = stage.graph
    assert graph is not None
    target, lower = graph.sections["t"], graph.sections["n"]
    assert lower.grid_row == target.grid_row
    run_y = graph.stations["s__exit_left"].y
    assert lower.bbox_y < run_y < lower.bbox_y + lower.bbox_h
    assert _levelled_families(stage) == {"s__exit_left": {RouteFamilyId.BYPASS_FAMILY}}
    assert stage.final is not None
    assert stage.final.ports["s__exit_left"].levelled_with == "t__entry_right"


def test_a_box_of_the_source_row_reaching_the_levelled_run_keeps_the_bypass() -> None:
    """A fold beside the source, in the source's row only, reaches down to the
    levelled run.  Grid order cannot see it from the target's row, so only
    the source's own band, read in pixels, finds it in the way."""
    stage, _ = _laid_out(_LEFT_EXIT_PAST_A_FOLD)
    graph = stage.graph
    assert graph is not None
    source, target, fold = (graph.sections[k] for k in ("s", "t", "m"))
    assert (fold.grid_row, fold.grid_row_span) == (source.grid_row, 1)
    assert target.grid_row > source.grid_row
    run_y = graph.stations["s__exit_left"].y
    assert fold.bbox_y < run_y < fold.bbox_y + fold.bbox_h
    assert _levelled_families(stage) == {
        "s__exit_left": {RouteFamilyId.BYPASS_FAMILY},
        "m__exit_left": {RouteFamilyId.SAME_Y_STRAIGHT},
    }


def _fold_facing_away(
    source: str, target: str, exit_side: str, flow: str, *, bystander: bool
) -> str:
    """A TB fold at *source* whose *exit_side* exit faces away from the
    target below at *target*, which takes the lines in on the side facing
    the fold; with *bystander*, a box stands in the column between them."""
    entry_side = "left" if flow == "LR" else "right"
    grid = "%%metro grid: m | 1,1\n" if bystander else ""
    box = "    subgraph m [Bystander]\n        m1[M1]\n    end\n" if bystander else ""
    return (
        "%%metro line: a | A | #e41a1c\n"
        "%%metro line: b | B | #377eb8\n"
        f"%%metro grid: s | {source}\n"
        f"%%metro grid: t | {target}\n"
        f"{grid}\n"
        "graph LR\n"
        "    subgraph s [Source]\n"
        "        %%metro direction: TB\n"
        f"        %%metro exit: {exit_side} | a,b\n"
        "        s1 -->|a,b| s2\n"
        "    end\n"
        "    subgraph t [Target]\n"
        f"        %%metro direction: {flow}\n"
        f"        %%metro entry: {entry_side} | a,b\n"
        "        t1 -->|a,b| t2\n"
        "    end\n"
        f"{box}"
        "    s2 -->|a,b| t1\n"
    )


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(
            _fold_facing_away("0,1", "2,2", "left", "LR", bystander=True),
            id="left-exit-past-bystander",
        ),
        pytest.param(
            _fold_facing_away("2,1", "0,2", "right", "RL", bystander=True),
            id="right-exit-past-bystander",
        ),
        pytest.param(
            (TOPOLOGIES / "tb_left_exit_to_left_entry_below_right.mmd").read_text(),
            id="left-exit-adjacent",
        ),
        pytest.param(
            _fold_facing_away("1,1", "0,2", "right", "RL", bystander=False),
            id="right-exit-adjacent",
        ),
    ],
)
def test_a_levelled_exit_facing_away_from_its_target_does_not_run_back_through_its_box(
    text: str,
) -> None:
    """A straight run out of an exit facing away from the target would
    cross the fold's own box, so that box meets the run: it
    goes round, and every drawn run keeps out of every box but its own."""
    stage, plan = _laid_out(text)
    families = _levelled_families(stage)
    assert len(families) == 1
    assert RouteFamilyId.SAME_Y_STRAIGHT not in next(iter(families.values()))
    assert _drawn_faults(plan) == []


def test_a_levelled_exit_feeding_a_far_side_entry_keeps_the_far_side_wrap() -> None:
    """The exit faces its target, but the RIGHT entry it is levelled with is
    on the target's far side, so a straight run would cross the target's box.
    The far-side wrap owns that connection: the levelled read asks no bypass
    for it, and the lines loop into the port from outside."""
    stage, plan = _laid_out(FAR_SIDE_ENTRY.read_text())
    assert stage.graph is not None
    exit_id, entry_id = next(iter(_levelled_pairs(stage.graph).items()))
    assert stage.graph.ports[entry_id].side is PortSide.RIGHT
    assert stage.graph.stations[exit_id].x < stage.graph.stations[entry_id].x
    assert _levelled_families(stage) == {exit_id: {RouteFamilyId.RIGHT_ENTRY_WRAP}}
    assert _drawn_faults(plan) == []


@pytest.mark.parametrize(
    ("text", "slotted"),
    [
        pytest.param(
            (
                FIXTURES / "run_patterns" / "left_exit_to_right_entry_below_left.mmd"
            ).read_text(),
            False,
            id="clear-run",
        ),
        pytest.param(
            _fold_facing_away("0,1", "2,2", "left", "LR", bystander=True),
            True,
            id="run-through-own-box",
        ),
        pytest.param(FAR_SIDE_ENTRY.read_text(), False, id="far-side-entry"),
    ],
)
def test_a_levelled_pair_takes_bypass_gap_slots_only_when_its_run_meets_a_box(
    text: str, *, slotted: bool
) -> None:
    stage, _ = _laid_out(text)
    graph = stage.final
    assert graph is not None
    pairs = set(_levelled_pairs(graph).items())
    slots = _compute_bypass_gap_indices(graph, set(graph.junction_ids))
    assert any(key[:2] in pairs for key in slots) is slotted


def test_no_layout_pass_reads_a_levelled_record_before_its_stage_6_15a() -> None:
    """A layout pass holds no levelled record until its own Stage 6.15a
    writes one, so nothing read before that stage sees the level an earlier
    pass recorded.  The witness is laid out in several passes and levels its
    fold exit in each."""
    passes = 0
    written = False
    stale: list[tuple[int, str, str]] = []
    layout_once = engine._layout_once
    realign = engine._realign_fold_lr_exit_ports

    def each_pass(graph: MetroGraph, **kwargs: object) -> None:
        nonlocal passes, written
        passes += 1
        written = False
        layout_once(graph, **kwargs)  # type: ignore[arg-type]

    def stage_6_15a(graph: MetroGraph) -> None:
        nonlocal written
        realign(graph)
        written = True

    def read(port: Port) -> str | None:
        value = port.__dict__.get("levelled_with")
        if value is not None and not written:
            stale.append((passes, port.id, value))
        return value

    def write(port: Port, value: str | None) -> None:
        port.__dict__["levelled_with"] = value

    text = (TOPOLOGIES / "fold_left_exit_right_entry.mmd").read_text()
    with pytest.MonkeyPatch.context() as mp, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        mp.setattr(engine, "_layout_once", each_pass)
        mp.setattr(engine, "_realign_fold_lr_exit_ports", stage_6_15a)
        mp.setattr(Port, "levelled_with", property(read, write))
        graph = prepare_graph(text)
        build_render_plan(graph, resolve_theme(graph))
    assert passes > 1
    assert _levelled_pairs(graph)
    assert stale == []


def test_stage_6_15a_records_a_level_and_only_a_pass_start_clears_one() -> None:
    records, clears = set(), set()
    for path in sorted((ROOT / "src" / "nf_metro").rglob("*.py")):
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef):
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Attribute) and t.attr == "levelled_with"
                    for t in node.targets
                ):
                    clear = (
                        isinstance(node.value, ast.Constant)
                        and node.value.value is None
                    )
                    (clears if clear else records).add((path.name, fn.name))
    assert records == {("ports.py", "_realign_fold_lr_exit_ports")}
    assert clears == {("engine.py", "_layout_once")}
