"""The inter-phase state protocol: declared ``graph._*`` channels.

The section-layout pipeline (``layout/engine.py``) is a long sequence of
numbered stages that hand intermediate results to each other through private
fields stashed on the :class:`~nf_metro.parser.model.MetroGraph`.  Left as bare
attribute pokes, those fields form an undocumented protocol that only holds
while stage ordering never changes: a reader stage silently sees a stale or
default value if its writer stage is reordered away or skipped.

This module makes that protocol explicit data:

* :data:`CANONICAL_STAGE_ORDER` is the single ordered list of section-layout
  stage ids (mirrored by the engine's ``_snap`` checkpoints).
* :data:`PHASE_FIELD_REGISTRY` declares every inter-phase field with its writer
  stage, the stages that read it, and *why* it exists.
* :func:`require_phase_field`, called just before a read, enforces
  write-before-read for the fields whose reader genuinely depends on the writer
  having run, raising :class:`PhaseInvariantError` under ``validate=True`` --
  generalising the hand-written ``graph._consumers_grid_snapped`` guard.

The registry is kept in sync with the dataclass fields, the engine stage list,
and ``CONTRACT.md`` by ``tests/test_phase_state_registry.py``, so a new bare
poke or a drifted document reds CI rather than rotting silently.

:class:`GuardSpec`, the schema for one ``validate=True`` guard, sits here too.
The guard registries that use it (``phases/guards.py`` and
``routing/invariants.py``) sit on opposite sides of the layout/routing boundary,
so their shared schema belongs in a module with no module-level ``nf_metro``
imports of its own; that also puts it beside the stage vocabulary its
``first_valid_stage`` draws on.  :func:`call_guard`, the one call path for every
``_guard_*`` function, sits here for the same reason: ``render/`` calls guards
too.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

if TYPE_CHECKING:
    from nf_metro.parser.model import MetroGraph

# Lifecycle-phase markers for fields whose writer or reader is not one of the
# numbered section-layout stages.  They stand in for a stage id in a
# ``PhaseFieldSpec`` so a channel that crosses a subsystem boundary (parse ->
# routing, rail-mode layout, the bypass-pass control wrapper) is declarable as
# data alongside the inter-stage channels.

# Populated before Stage 1.1: parse/resolve rewrites or the spacing resolution
# in ``compute_layout``, before the stage pipeline begins.
PRE_LAYOUT = "pre-layout"
# Written or read after the stage pipeline has positioned every station: by
# routing, render, or the closing validate guards.
POST_LAYOUT = "post-layout"
# Owned by one station-offset computation. The allocator publishes derived
# marker metadata with its offset map, and bbox, guard, and render consumers
# read both as one result.
STATION_OFFSET_LAYOUT = "station-offset-layout"
# Owned by the opt-in rail-mode layout (``layout/rail_mode.py``), a
# self-contained path that runs instead of the numbered section pipeline.
RAIL_LAYOUT = "rail-layout"
# The corridor stage that closes each positioning pass after its last
# placement stage (``layout/corridor_plan.py``).
CORRIDOR_STAGE = "corridor"

# Non-stage phases a writer_stage / reader_stage may name in place of a
# CANONICAL_STAGE_ORDER id.
NON_STAGE_PHASES: tuple[str, ...] = (
    PRE_LAYOUT,
    POST_LAYOUT,
    STATION_OFFSET_LAYOUT,
    RAIL_LAYOUT,
    CORRIDOR_STAGE,
)

# Section-layout stage ids in execution order.  Mirrors the ``_snap(graph, ...)``
# checkpoints in ``engine._compute_section_layout`` and its Pass C helpers;
# ``test_phase_state_registry`` asserts the two stay identical.  Note ``6.15a``
# runs before ``6.15``.
CANONICAL_STAGE_ORDER: tuple[str, ...] = (
    "1.1", "1.2", "1.3", "1.4", "1.5",
    "2.1",
    "3.1", "3.2", "3.3", "3.4",
    "4.1", "4.2", "4.3", "4.4", "4.5", "4.6", "4.7", "4.8", "4.9",
    "5.1", "5.2", "5.3", "5.4",
    "6.1", "6.2", "6.3", "6.4", "6.6", "6.10",
    "6.12", "6.12a", "6.12b", "6.12c",
    "6.13", "6.14", "6.15a", "6.15",
)  # fmt: skip


class FieldEnforcement(Enum):
    """How strongly :func:`require_phase_field` polices a declared field.

    ``REQUIRE_WRITER`` -- the reader trusts data the writer stage produces, so
    reading before that stage has run is a bug; raise under ``validate=True``.

    ``FALLBACK`` -- the read site is designed to tolerate the unwritten
    (default/empty/``None``) value, so an early or absent read is harmless.  The
    field is registered for documentation and drift-detection only; no runtime
    check fires.
    """

    REQUIRE_WRITER = "require_writer"
    FALLBACK = "fallback"


@dataclass(frozen=True)
class PhaseFieldSpec:
    """One inter-phase ``graph._*`` field, declared as data.

    ``writer_stage`` / ``reader_stages`` are ids from :data:`CANONICAL_STAGE_ORDER`
    (``writer_stage`` may also be :data:`PRE_LAYOUT`).  ``run_condition_attr``, when
    set, names a truthy ``MetroGraph`` attribute that gates whether the writer
    stage runs at all; a ``REQUIRE_WRITER`` check is skipped when it is falsy, so a
    conditionally-skipped writer does not trip a false positive.
    """

    name: str
    writer_stage: str
    reader_stages: tuple[str, ...]
    enforcement: FieldEnforcement
    why: str
    run_condition_attr: str | None = None


PHASE_FIELD_REGISTRY: dict[str, PhaseFieldSpec] = {
    "_row_y_grid_info": PhaseFieldSpec(
        name="_row_y_grid_info",
        writer_stage="1.2",
        reader_stages=("4.2", "6.3", "6.4", "6.12"),
        enforcement=FieldEnforcement.REQUIRE_WRITER,
        why=(
            "row-grid metadata from Stage 1.2's _align_row_y_grids; the grid-group "
            "port snap, fan re-centre, grid snap and half-pitch expansion read it "
            "to group same-row sections onto a shared pitch"
        ),
    ),
    "half_grid_station_ids": PhaseFieldSpec(
        name="half_grid_station_ids",
        writer_stage="6.3",
        reader_stages=("6.4", "6.12"),
        enforcement=FieldEnforcement.REQUIRE_WRITER,
        why=(
            "2-branch symfan stations Stage 6.3 places at half-pitch; Stage 6.4's "
            "grid snap must skip them or it snaps their intentional half-grid Y to "
            "the full grid, and Stage 6.12's orphan expansion reads the set to "
            "find members whose pair partner moved to a full row.  Cleared at the "
            "start of every pass; Stages 4.9 and 6.4 and the Stage 4.8 close "
            "(its centring and its seat) also mark half-pitch members"
        ),
        run_condition_attr="center_ports",
    ),
    "post_layout_half_grid_station_ids": PhaseFieldSpec(
        name="post_layout_half_grid_station_ids",
        writer_stage=POST_LAYOUT,
        reader_stages=(POST_LAYOUT,),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "half-pitch spine branches a station-rooted reconvergence fan can "
            "only be recognised on once layout has settled; separate from "
            "half_grid_station_ids so a placement stage reading that channel "
            "cannot see a mark written after it ran, and read only by the "
            "grid-alignment invariants, which union the two"
        ),
    ),
    "symfan_trunk_station_ids": PhaseFieldSpec(
        name="symfan_trunk_station_ids",
        writer_stage="6.3",
        reader_stages=("6.4",),
        enforcement=FieldEnforcement.REQUIRE_WRITER,
        why=(
            "source/trunk stations of a 2-branch symfan Stage 6.3 leaves on the "
            "section's local frame; Stage 6.4's grid snap must skip them or it "
            "drags them onto a rowspan neighbour's fractional row-grid origin"
        ),
        run_condition_attr="center_ports",
    ),
    "downstream_anchored_exit_ids": PhaseFieldSpec(
        name="downstream_anchored_exit_ids",
        writer_stage="3.1",
        reader_stages=("6.4",),
        enforcement=FieldEnforcement.REQUIRE_WRITER,
        why=(
            "flow-side exit ports Stage 3.1 seated on their downstream bundle Y; "
            "Stage 6.4's grid snap keeps one still level with that bundle on it "
            "rather than rounding it onto its own section's grid"
        ),
    ),
    "_bypass_request_state": PhaseFieldSpec(
        name="_bypass_request_state",
        writer_stage="1.1",
        reader_stages=(
            "1.2",
            "3.1",
            "4.4",
            "4.7",
            "4.8",
            "5.3",
            "6.12",
            "6.13",
            "6.15a",
        ),
        enforcement=FieldEnforcement.REQUIRE_WRITER,
        why=(
            "the request-helper seat record Stage 1.1 decides per section; the "
            "stages that need a MARGIN loop before it is a station read its seat, "
            "and the close of Stage 6.12 seats it before the lane plan is sealed "
            "(bypass_requests.section_seats raises for a section with requests "
            "before its Stage 1.1)"
        ),
    ),
    "_consumers_grid_snapped": PhaseFieldSpec(
        name="_consumers_grid_snapped",
        writer_stage="6.4",
        reader_stages=("6.6",),
        enforcement=FieldEnforcement.REQUIRE_WRITER,
        why=(
            "readiness flag set right after the Stage 6.4 snap so the off-track "
            "reanchor re-pins against final consumer Ys; _reanchor_off_track_to_"
            "consumer carries its own always-on guard on this field"
        ),
    ),
    "_carrier_clearance_shifted": PhaseFieldSpec(
        name="_carrier_clearance_shifted",
        writer_stage="4.8",
        reader_stages=("6.15",),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "section ids Stage 4.8a dropped to open a side-entered vertical "
            "consumer's entry clearance, reassigned in full each pass (empty "
            "when nothing shifted); Stage 6.15 refits their box tops to hug the "
            "dropped content, reading the empty default as a no-op"
        ),
    ),
    "_fork_file_below": PhaseFieldSpec(
        name="_fork_file_below",
        writer_stage="4.8",
        reader_stages=("5.2", "6.6"),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "each symmetric-fork branch file's side, decided where the 4.8 close "
            "orients the fork, reassigned in full each pass; the off-track "
            "placement and its reanchor read it instead of re-evaluating the side "
            "rule, and read the empty default as no fork file"
        ),
    ),
    "_side_entry_sources": PhaseFieldSpec(
        name="_side_entry_sources",
        writer_stage="3.2",
        reader_stages=("3.2", "5.4"),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "each vertical-flow side entry Stage 3.2 levelled with a same-row "
            "feeder, reassigned in full each pass; every stage close from 3.2 "
            "derives the port from its feeder and the Stage 5.4 compaction "
            "leaves it in place, reading the empty default as no levelled entry"
        ),
    ),
    "_side_entry_mirrors": PhaseFieldSpec(
        name="_side_entry_mirrors",
        writer_stage="3.2",
        reader_stages=("3.2", "3.4", "4.7"),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "each side entry whose consumer Stage 3.2 mirrored across the seam "
            "from its feeder, reassigned in full each pass; the TB exit push "
            "and the row top-align (3.4, 4.7) leave the mirrored section where "
            "the mirror put it, and every stage close from 3.2 checks it stayed "
            "there"
        ),
    ),
    "_diagonal_windows": PhaseFieldSpec(
        name="_diagonal_windows",
        writer_stage="6.12",
        reader_stages=("6.12b", POST_LAYOUT),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "each horizontal-flow diagonal's window, sealed by the Stage 6.12 "
            "window plan; routing emits it as recorded and the column-edge "
            "levelling keeps its ports, and both read None (before the plan, "
            "reset each pass) as no record"
        ),
    ),
    "_co_row_groups": PhaseFieldSpec(
        name="_co_row_groups",
        writer_stage="6.12",
        reader_stages=(POST_LAYOUT,),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "each co-row diagonal group member's group and window, sealed by "
            "the Stage 6.12 window plan; routing plans its groups with route "
            "systems the plan cannot see, and under validate raises when they "
            "differ from the record, reading None (before the plan, reset each "
            "pass) as no record"
        ),
    ),
    "_row_seat_refs": PhaseFieldSpec(
        name="_row_seat_refs",
        writer_stage="4.8",
        reader_stages=("6.4",),
        enforcement=FieldEnforcement.REQUIRE_WRITER,
        why=(
            "the Stage 4.8 seat's hand-off, port ids only, reassigned in full each "
            "pass: 'hold' names the divergence-restore group's ports, the only "
            "LR/RL ports Stage 6.4 may still write, and 'refs' maps each seated "
            "snap group to the port whose Y carries its grid origin"
        ),
    ),
    "_struct_height_below_top": PhaseFieldSpec(
        name="_struct_height_below_top",
        writer_stage="6.15a",
        reader_stages=("6.13",),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "settled structural extents snapshotted after Stage 6.15a; the "
            "Stage 6.13 inter-row cascade reads it for fidelity checks and "
            "falls back to live bbox heights when the snapshot is empty "
            "(default before 6.15a)"
        ),
    ),
    "_placement_ref_y": PhaseFieldSpec(
        name="_placement_ref_y",
        writer_stage="6.1",
        reader_stages=("6.1", "6.2"),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "station Ys frozen by _snapshot_placement_refs before Stages 6.1/6.2; "
            "_ref_y reads it and falls back to the live Y "
            "for any station the snapshot does not cover"
        ),
    ),
    "_placement_ref_bbox_top": PhaseFieldSpec(
        name="_placement_ref_bbox_top",
        writer_stage="6.1",
        reader_stages=("6.1", "6.2"),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "section bbox tops frozen alongside _placement_ref_y; _ref_bbox_top "
            "reads it and falls back to the live top for any section the snapshot "
            "does not cover"
        ),
    ),
    "_base_y_spacing": PhaseFieldSpec(
        name="_base_y_spacing",
        writer_stage=PRE_LAYOUT,
        reader_stages=("5.2", "6.6"),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "content pitch recorded before the spread loop widens y_spacing, and "
            "only when y_spacing is auto-resolved; single-trunk off-track lift and "
            "rail layout read it with a None/getattr fallback when it is unset"
        ),
    ),
    "_resolved_x_spacing": PhaseFieldSpec(
        name="_resolved_x_spacing",
        writer_stage=PRE_LAYOUT,
        reader_stages=("5.2", "6.6"),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "resolved column pitch, refreshed on every spread-loop pass so it "
            "tracks the widened x_spacing that pass places branches on (unlike "
            "_base_y_spacing, which is frozen once at the base value); a "
            "vertical-flow (TB/BT) section's off-track band is offset by this "
            "cross-axis pitch, read with a None/getattr fallback to X_SPACING "
            "when it is unset"
        ),
    ),
    "_resolved_y_spacing": PhaseFieldSpec(
        name="_resolved_y_spacing",
        writer_stage=POST_LAYOUT,
        reader_stages=(),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "settled row pitch recorded once the spacing search finishes, after "
            "the stage pipeline and the spread loop, so the pitch that search "
            "chose is observable rather than implicit; no layout stage reads it, "
            "and the rail path returns before the search runs and leaves it None"
        ),
    ),
    "_cross_column_perp_bridge_ports": PhaseFieldSpec(
        name="_cross_column_perp_bridge_ports",
        writer_stage="3.4",
        reader_stages=(POST_LAYOUT,),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "perpendicular entry port IDs whose feeder descends outside the "
            "section's box, so the port holds the section's column and routing "
            "bridges the gap with an L-shaped lead-in; cleared at the start of "
            "every layout pass and filled by that pass's Stage 3.2 entry-port "
            "and Stage 3.4 exit-port alignment, then pruned at the end of the "
            "pass of any port whose feeders all descend inside the pass's final "
            "box, since later stages can widen a box over a descent the "
            "alignment judged outside it; routing's render-curve invariant "
            "(also the geometric bypass pass's curve probe) relaxes its hard "
            "abort to a warning only for failures confined to lead-ins into these "
            "ports, tolerating the empty default"
        ),
    ),
    "_fold_compressed_sections": PhaseFieldSpec(
        name="_fold_compressed_sections",
        writer_stage=PRE_LAYOUT,
        reader_stages=("1.1", POST_LAYOUT),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "sections a lowered fold threshold relocated onto a return row, "
            "recorded at parse time; the fold-exit-side guard at the Stage 1.1 "
            "checkpoint and the render fold-abort chokepoint read the set and "
            "tolerate its empty default when no fold compression occurred"
        ),
    ),
    "_lane_plan": PhaseFieldSpec(
        name="_lane_plan",
        writer_stage="6.12",
        reader_stages=(STATION_OFFSET_LAYOUT, POST_LAYOUT),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "the layout's lane plan record, cleared when each positioning pass "
            "starts and decided once at the close of Stage 6.12; every "
            "station-offset computation reads it through lane_plan_of, which "
            "raises before the decision, and routing's record consumers through "
            "recorded_lane_plan; 'Lane plan record' in layout/CONTRACT.md "
            "states its lifetime"
        ),
    ),
    "_corridor_plan": PhaseFieldSpec(
        name="_corridor_plan",
        writer_stage=CORRIDOR_STAGE,
        reader_stages=(POST_LAYOUT,),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "the layout's corridor plan, cleared when each positioning pass "
            "starts and decided once at the corridor stage that closes it; "
            "dispatch and every inter-section handler read each connection's "
            "path through corridor_path, which raises before the decision; "
            "'Corridor plan' in layout/CONTRACT.md states its lifetime"
        ),
    ),
    "_lanes_between": PhaseFieldSpec(
        name="_lanes_between",
        writer_stage=CORRIDOR_STAGE,
        reader_stages=(CORRIDOR_STAGE, POST_LAYOUT),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "per section, the sections a decided corridor run passes under on "
            "its way over it, cleared with the corridor plan when each "
            "positioning pass starts and written when the corridor stage reads "
            "its record inputs; section header placement reads it to fit the "
            "header beneath those runs' lanes, tolerating the empty default "
            "before the stage"
        ),
    ),
    "_rail_y": PhaseFieldSpec(
        name="_rail_y",
        writer_stage="1.1",
        reader_stages=("3.1", "6.12", POST_LAYOUT),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "per-section {line_id: rail_y} map: a per-section rail section's "
            "entry is laid at Stage 1.1 into the section subgraph and reaches "
            "the graph at Stage 2.1, the map being cleared when each "
            "positioning pass starts; whole-graph rail mode (RAIL_LAYOUT) "
            "writes every entry.  Stage 3.1 seats rail ports on it, the lane "
            "plan reads a rail section's lanes from it at the 6.12 seal, and "
            "the rail router, label placement and rail guards read it, "
            "falling back to the empty default when rail mode is off"
        ),
    ),
    "_rail_lay": PhaseFieldSpec(
        name="_rail_lay",
        writer_stage="1.1",
        reader_stages=("6.12", POST_LAYOUT),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "each per-section rail panel's interior relative to its box, "
            "recorded by the rail lay at Stage 1.1 and joined by its ports when "
            "Stage 3.1 seats them, cleared when each positioning pass starts; "
            "the rail-interior guard reads it at the Stage 6.12 seal and at "
            "layout end (after every stage from 2.1 under validate), and a "
            "rail section with no record fails it"
        ),
    ),
    "_defer_final_guards": PhaseFieldSpec(
        name="_defer_final_guards",
        writer_stage=PRE_LAYOUT,
        reader_stages=(POST_LAYOUT,),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "pass-control flag compute_layout sets while the layout passes "
            "run so the final-geometry guards defer on transient state; the "
            "breeze-through and after-final guards read it, tolerating the False "
            "default"
        ),
    ),
    "_after_final_deferred": PhaseFieldSpec(
        name="_after_final_deferred",
        writer_stage=POST_LAYOUT,
        reader_stages=(POST_LAYOUT,),
        enforcement=FieldEnforcement.FALLBACK,
        why=(
            "flag the after-final checkpoint sets when it is reached but deferred, "
            "so compute_layout runs the checkpoint once on the settled, band-lifted "
            "geometry; read by compute_layout, tolerating the False default"
        ),
    ),
}


def require_phase_field(graph: "MetroGraph", name: str) -> None:
    """Assert ``graph.<name>`` is safe to read, enforcing write-before-read.

    Call this immediately before reading a declared field.  For a
    :attr:`FieldEnforcement.REQUIRE_WRITER` field, raises
    :class:`PhaseInvariantError` when the field's writer stage has not yet run in
    the current pass -- but only while ``graph._validate_active`` is set, and only
    when the field's ``run_condition_attr`` (if any) is truthy.  On the production
    (``validate=False``) path this is a registry lookup plus a flag check.
    """
    spec = PHASE_FIELD_REGISTRY[name]
    if (
        spec.enforcement is FieldEnforcement.REQUIRE_WRITER
        and getattr(graph, "_validate_active", False)
        and (
            spec.run_condition_attr is None
            or getattr(graph, spec.run_condition_attr, False)
        )
        and spec.writer_stage not in graph._stages_completed
    ):
        # Local import: PhaseInvariantError lives in phases.guards, which imports
        # heavily from the layout package; importing it at module load would risk
        # a cycle.
        from nf_metro.layout.phases.guards import PhaseInvariantError

        raise PhaseInvariantError(
            f"{name} read before its writer Stage {spec.writer_stage} ran "
            f"(completed stages: {graph._stages_completed}); {spec.why}"
        )


@dataclass(frozen=True)
class GuardSpec:
    """One ``validate=True`` guard, with the dispatch and classification data
    the guard runner reads.  ``GUARD_REGISTRY`` is the single source: the
    ``_BISECTION_FIRST_VALID`` thresholds are derived from these specs.

    ``fn`` is the guard function; every guard takes ``(graph, phase)`` and the
    optional keyword inputs named in ``needs`` (a subset of ``offsets``,
    ``routes``, ``section_y_gap``, ``section_y_padding``).  The dispatcher
    passes exactly those keywords, so heterogeneous signatures need no
    wrapping.

    ``bisection_safe`` guards run at every Pass C checkpoint (gated by
    ``first_valid_stage``, the earliest checkpoint at which their invariant
    holds) as well as at the closing ``after final`` boundary; the rest run
    only at ``after final``.  A guard needing ``routes`` runs only at
    ``after final`` whatever its ``bisection_safe``: routes read the corridor
    plan, which every pass decides after its last Pass C checkpoint.  ``tier``
    is the cost-tier classification (``docs/dev/guard_tiers.md``).

    ``issue_pin`` is the tuple of ``#NNN`` issues a guard was born from; it
    keeps the regression trail as data so consolidating or renaming a guard
    cannot let the original bug be silently re-filed.  ``narrow_reason`` states
    why a guard pinned to an issue stays scoped to its case rather than being
    folded into a broader geometric property -- a required field for any
    issue-pinned guard (``test_issue_pinned_guards_document_why_they_are_narrow``).
    """

    fn: Callable[..., Any]
    tier: str
    needs: frozenset[str] = field(default_factory=frozenset)
    bisection_safe: bool = False
    first_valid_stage: str | None = None
    issue_pin: tuple[str, ...] = ()
    narrow_reason: str | None = None

    @property
    def name(self) -> str:
        return self.fn.__name__


GuardRecorder = Callable[
    [Callable[..., object], tuple[object, ...], dict[str, object]], None
]
_GuardParams = ParamSpec("_GuardParams")
_GuardResult = TypeVar("_GuardResult")

_active_guard_recorder: GuardRecorder | None = None


def call_guard(
    fn: Callable[_GuardParams, _GuardResult],
    /,
    *args: _GuardParams.args,
    **kwargs: _GuardParams.kwargs,
) -> _GuardResult:
    """Call the guard *fn* with *args* and *kwargs*, first reporting the call
    to the recorder installed by :func:`recording_guard_calls`, if any.

    Every ``_guard_*`` call in ``src/`` goes through here, which
    ``tests/test_guard_registry_golden.py`` pins, so the recorder sees the
    complete guard call sequence.  With no recorder installed the only extra
    work is one ``None`` test.
    """
    if _active_guard_recorder is not None:
        _active_guard_recorder(fn, args, kwargs)
    return fn(*args, **kwargs)


@contextmanager
def recording_guard_calls(recorder: GuardRecorder) -> Iterator[None]:
    """Report every :func:`call_guard` call inside the block to *recorder*."""
    global _active_guard_recorder
    previous = _active_guard_recorder
    _active_guard_recorder = recorder
    try:
        yield
    finally:
        _active_guard_recorder = previous
