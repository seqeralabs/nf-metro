"""Shared test fixtures and helpers for nf-metro test suite."""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import os
import warnings
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from nf_metro.convert import convert_nextflow_dag
from nf_metro.layout.constants import COORD_TOLERANCE
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.routing import compute_station_offsets, route_edges_centred
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import MetroGraph

# Tests assert on plain CLI text. Read at render time, so this has to run
# before any test module imports the CLI.
os.environ.setdefault("NO_COLOR", "1")
# Wide enough that help tables and error panels do not crop the messages the
# assertions look for.
os.environ.setdefault("TERMINAL_WIDTH", "400")
# NO_COLOR alone is not enough: rich-click forces a terminal, keeping bold ANSI
# and hard-wrapped panels, whenever it sees one of these.
for _forces_colour in ("GITHUB_ACTIONS", "FORCE_COLOR", "PY_COLORS", "RICH_CODEX"):
    os.environ.pop(_forces_colour, None)

# --- Graph text constants ---

SIMPLE_LINEAR_TEXT = (
    "%%metro line: main | Main | #ff0000\n"
    "graph LR\n"
    "    a[A]\n"
    "    b[B]\n"
    "    c[C]\n"
    "    a -->|main| b\n"
    "    b -->|main| c\n"
)

DIAMOND_TEXT = (
    "%%metro line: main | Main | #ff0000\n"
    "%%metro line: alt | Alt | #0000ff\n"
    "graph LR\n"
    "    a[A]\n"
    "    b[B]\n"
    "    c[C]\n"
    "    d[D]\n"
    "    a -->|main| b\n"
    "    b -->|main| d\n"
    "    a -->|alt| c\n"
    "    c -->|alt| d\n"
)

TWO_SECTION_TEXT = (
    "%%metro line: main | Main | #ff0000\n"
    "graph LR\n"
    "    subgraph sec1 [Section One]\n"
    "        a[A]\n"
    "        b[B]\n"
    "        a -->|main| b\n"
    "    end\n"
    "    subgraph sec2 [Section Two]\n"
    "        c[C]\n"
    "        d[D]\n"
    "        c -->|main| d\n"
    "    end\n"
    "    b -->|main| c\n"
)


# --- Shared constants ---

# The content-placement phases wrapped by _run_placement / _run_placement_per_row
# in _compute_section_layout (the set guarded by _guard_anchors_frozen). Shared so
# the anchor-frozen test and the idempotence test enumerate the same set and a new
# phase can't be added to one without the other.
# Content-placement phases: each derives the Y it assigns from the frozen
# anchors plus structure alone, which is what lets the purity and anchor-frozen
# guards apply to all of them without exception.  A pass that copies or centres
# on a coordinate an earlier phase settled (the Stage 4.8 close's fork, slide
# and centring steps) cannot satisfy that and is deliberately absent -- see
# CONTRACT.md for those stages.
CONTENT_PLACEMENT_PHASES = (
    "_apply_planned_fan_geometry",  # Stage 4.9
    "_redistribute_fanout_siblings",  # Stage 4.9
    "_fan_free_content_upward",  # Stage 6.1
    "_fan_source_inputs_upward",  # Stage 6.2
    "_apply_half_grid_2branch_symfan",  # Stage 6.3
    "_recenter_loop_side_stations",  # Stage 6.12
)

# Compensation-pass call sites in engine.py, keyed by (stage label,
# attribute name(s) invoked at that stage).  Each corrects a specific
# earlier stage's side effect rather than being derived from graph structure
# directly, so idempotence at end-of-layout is not guaranteed by
# construction and must be checked.
COMPENSATION_PASSES = (
    ("4.7", ("_top_align_row_sections",)),
    ("5.3", ("_top_align_row_bboxes_only",)),
    ("6.6", ("_reanchor_off_track_to_consumer",)),
)


# --- Render corpus ---

_ROOT = Path(__file__).parent.parent
_EXAMPLES = _ROOT / "examples"
_NEXTFLOW = _ROOT / "tests" / "fixtures" / "nextflow"


def content_corpus(*, include_rails: bool = False) -> list[tuple[str, Path, bool]]:
    """``(fixture_id, path, is_nextflow)`` for every ``.mmd`` in the render
    corpus -- the gallery examples, topology/guide fixtures, test fixtures and
    the Nextflow-DAG fixtures (which need ``convert_nextflow_dag`` first).

    Shared by the declarative-property tests (idempotence and purity) so they
    exercise the same fixtures.

    Fixtures with a ``rails`` line-spread section are excluded unless
    *include_rails*: a rail section's internal geometry is produced by the
    self-contained rail pipeline (which overwrites the normal content-placement
    phases), so the per-phase idempotence/purity contract those tests assert
    does not apply to it.
    """

    def _uses_rails(path: Path) -> bool:
        return "line_spread: rails" in path.read_text()

    items: list[tuple[str, Path, bool]] = []
    for d, tag in [
        (_EXAMPLES, "examples"),
        (_EXAMPLES / "topologies", "topologies"),
        (_EXAMPLES / "guide", "guide"),
        (_ROOT / "tests" / "fixtures", "tests"),
    ]:
        for p in sorted(d.glob("*.mmd")):
            if not include_rails and _uses_rails(p):
                continue
            items.append((f"{tag}/{p.stem}", p, False))
    for p in sorted(_NEXTFLOW.glob("*.mmd")):
        items.append((f"nextflow/{p.stem}", p, True))
    return items


# Corpus ids whose validated layout aborts on the final render guards, keyed by
# ``content_corpus`` id. The co-column BT witness is a test-only fixture, not a
# gallery render.
KNOWN_FINAL_GUARD_ABORTS: dict[str, str] = {
    "tests/co_column_feeders_shared_diagonal_bt": (
        "_guard_fan_merge_no_partition_crossing (l2/l0 cross at s0n0) "
        "fires; the defect is intrinsic to the test-only BT co-column witness"
    ),
}


def _probe_layout_aborts() -> dict[str, tuple[type[BaseException], str]]:
    from nf_metro.layout.fan_plans import FanRouteInvariantError
    from nf_metro.layout.routing.convergences import ConvergenceInvariantError
    from nf_metro.layout.routing.exit_turns import ExitTurnInvariantError

    return {
        "tests/fixtures/curve_invariant_repros/riboseq_band_hop_zero_length_seam.mmd": (
            RuntimeError,
            "member geometry plan route-member-geometry|",
        ),
        "tests/fixtures/hash_seed_determinism/seed_41.mmd": (
            ConvergenceInvariantError,
            "convergence system route-system|",
        ),
        "tests/fixtures/regressions/perp_entry_column_straight_drop.mmd": (
            ExitTurnInvariantError,
            "exit-turn plan exit-turn-plan|",
        ),
        "tests/data/hash_seed_determinism/fan_boundary_drift_report.mmd": (
            FanRouteInvariantError,
            "planned fan fan-plan|",
        ),
        "tests/data/rail_witnesses/rail_exit_feeds_fold_entry.mmd": (
            ExitTurnInvariantError,
            "exit-turn plan exit-turn-plan|",
        ),
        "tests/data/rail_witnesses/rail_section_on_fold_column.mmd": (
            ExitTurnInvariantError,
            "exit-turn plan exit-turn-plan|",
        ),
    }


# Maps whose routing aborts at their laid-out geometry: the layout's label probe
# routes that geometry and raises the render's abort, by type and message start.
PROBE_LAYOUT_ABORTS = _probe_layout_aborts()


def _variant_probe_aborts() -> dict[tuple[str, str], tuple[type[BaseException], str]]:
    from nf_metro.layout.fan_plans import FanRouteInvariantError
    from nf_metro.layout.routing.convergences import ConvergenceInvariantError
    from nf_metro.layout.routing.exit_turns import ExitTurnInvariantError

    fan = (FanRouteInvariantError, "planned fan fan-plan|")
    member = (RuntimeError, "member geometry plan route-member-geometry|")
    exit_turn = (ExitTurnInvariantError, "exit-turn plan exit-turn-plan|")
    topologies = "examples/topologies"
    multiline = f"{topologies}/bottom_exit_stacked_right_entry_multiline_branch.mmd"
    return {
        (f"{topologies}/bottom_entry_fan_side_targets.mmd", "leaf:ingest"): fan,
        (multiline, "leaf:source"): fan,
        (f"{topologies}/merge_bottom_row_bypass.mmd", "leaf:src_fanA"): (
            ConvergenceInvariantError,
            "convergence system route-system|",
        ),
        (f"{topologies}/multi_frame_exit_lane_settlement.mmd", "leaf:vertical_up"): (
            fan
        ),
        (f"{topologies}/stacked_multiline_left_exit_drop.mmd", "leaf:source"): fan,
        (f"{topologies}/stacked_split_left_entry_drop.mmd", "leaf:source"): fan,
        (f"{topologies}/tb_bottom_exit_bundle_jog.mmd", "leaf:up"): fan,
        (f"{topologies}/tb_right_entry_stack.mmd", "leaf:upper"): fan,
        (f"{topologies}/bottom_exit_stacked_right_entry_fan.mmd", "m0"): fan,
        (multiline, "r180"): fan,
        (multiline, "r270"): member,
        (multiline, "m0"): fan,
        (multiline, "m90"): member,
        (multiline, "m180"): fan,
        (f"{topologies}/bt_perp_left_entry_right_exit.mmd", "r180"): fan,
        (f"{topologies}/orbit_perp_exit_back_row_entry.mmd", "r270"): exit_turn,
        (f"{topologies}/orbit_perp_exit_back_row_entry.mmd", "m90"): exit_turn,
        (f"{topologies}/samerow_bypass_joins_flat_bundle_rl.mmd", "r90"): fan,
        (f"{topologies}/samerow_bypass_joins_flat_bundle_rl.mmd", "m270"): fan,
    }


# Generated variants of corpus maps whose routing aborts at their laid-out
# geometry, keyed by the map's repo-relative path and the variant: ``leaf:<id>``
# for a leaf appended to section ``<id>``, or an orientation name for the map's
# image under that rotation or reflection.
VARIANT_PROBE_ABORTS = _variant_probe_aborts()


def variant_probe_abort(
    path: Path, variant: str
) -> tuple[type[BaseException], str] | None:
    """*path*'s :data:`VARIANT_PROBE_ABORTS` entry for *variant*, if any."""
    rel = path.resolve().relative_to(_ROOT.resolve()).as_posix()
    return VARIANT_PROBE_ABORTS.get((rel, variant))


def probe_layouts(
    text: str,
    abort: tuple[type[BaseException], str] | None = None,
    **prepare_kwargs: Any,
) -> list[MetroGraph]:
    """Each layout the label probe saw while *text* was laid out.

    With *abort*, laying out must raise it, by type and message start, and the
    last layout is the one whose routing aborted.
    """
    import copy
    import re

    from nf_metro.api import prepare_graph
    from nf_metro.layout import engine

    seen: list[MetroGraph] = []
    real = engine._residual_label_overlaps

    def probe(graph: MetroGraph) -> Any:
        seen.append(copy.deepcopy(graph))
        return real(graph)

    with (
        warnings.catch_warnings(),
        mock.patch.object(engine, "_residual_label_overlaps", probe),
        pytest.raises(abort[0], match=re.escape(abort[1]))
        if abort is not None
        else contextlib.nullcontext(),
    ):
        warnings.simplefilter("ignore")
        prepare_graph(text, **prepare_kwargs)
    return seen


def layout_at_probe(
    text: str, abort: tuple[type[BaseException], str], **prepare_kwargs: Any
) -> MetroGraph:
    """The layout a map reaches when its label probe raises *abort*, for a
    placement property of a map whose routing aborts."""
    return probe_layouts(text, abort, **prepare_kwargs)[-1]


def _lane_reach_abort(
    *, raised: bool = True, line: str = "a returning line"
) -> pytest.MarkDecorator:
    from nf_metro.layout.phases.guards import PhaseInvariantError

    return pytest.mark.xfail(
        raises=PhaseInvariantError if raised else None,
        strict=True,
        reason=f"the lane plan seats {line} "
        "past the vertical bundle's line count, so the marker outgrows the "
        "label room reserved at sizing and the Stage 6.12b guard raises",
    )


# Maps, by stem, whose vertical bundle a returning line widens past its line
# count, as in the co-column BT witness above.
LANE_REACH_ABORT = _lane_reach_abort()
LANE_REACH_STEMS = frozenset({"unpatched_mates_resized", "f8402283"})
# A line carried in a lane straight across a seam into a vertical bundle with
# fewer lines reaches past that bundle the same way.
INHERITED_LANE_REACH_ABORT = _lane_reach_abort(
    line="a line inherited straight across a seam"
)


def lane_reach_param(path: Path, *, raised: bool = True) -> Any:
    """*path*, as a strict xfail when its map is a lane-reach abort; *raised*
    False for a harness that reports the abort as its own failure."""
    if path.stem in LANE_REACH_STEMS:
        return pytest.param(path, marks=_lane_reach_abort(raised=raised))
    return path


def corpus_params(
    corpus: list[tuple[str, Path, bool]], *, unpacked: bool = True
) -> list:
    """Parametrize list for a ``content_corpus`` sweep that validates the layout.

    Corpus entries in :data:`KNOWN_FINAL_GUARD_ABORTS` are strict xfails on
    ``LayoutInvariantError``. *unpacked* spreads each entry across three
    arguments; otherwise the whole tuple is one argument.
    """
    from nf_metro.layout.phases.guards import LayoutInvariantError

    params = []
    for entry in corpus:
        reason = KNOWN_FINAL_GUARD_ABORTS.get(entry[0])
        marks = (
            []
            if reason is None
            else [
                pytest.mark.xfail(
                    raises=LayoutInvariantError, strict=True, reason=reason
                )
            ]
        )
        params.append(
            pytest.param(*entry, marks=marks)
            if unpacked
            else pytest.param(entry, marks=marks)
        )
    return params


def strict_render_corpus() -> list[tuple[str, Path, bool]]:
    """The :func:`content_corpus` with its rails maps, plus every other map a
    routing invariant is held to: the showcase, theme and live examples, the
    topology test fixtures and two named regression maps.

    This is the corpus ``test_every_corpus_map_renders_strictly`` holds to every
    Tier-A and Tier-B runtime check, so a map dropped from it loses those checks.
    """
    items = content_corpus(include_rails=True)
    for d, tag in [
        (_EXAMPLES / "showcase", "showcase"),
        (_EXAMPLES / "themes", "themes"),
        (_EXAMPLES / "live", "live"),
        (_ROOT / "tests" / "fixtures" / "topologies", "tests/topologies"),
    ]:
        items.extend((f"{tag}/{p.stem}", p, False) for p in sorted(d.glob("*.mmd")))
    for rel in (
        "regressions/stacked_collector_fanin.mmd",
        "hash_seed_determinism/seed_72.mmd",
    ):
        p = _ROOT / "tests" / "fixtures" / rel
        items.append((f"tests/{rel.removesuffix('.mmd')}", p, False))
    return items


def compute_corpus_layout(path: Path, is_nextflow: bool) -> MetroGraph:
    """Parse a corpus ``.mmd`` (converting from a Nextflow DAG first when
    ``is_nextflow``) and run the validated layout, returning the graph."""
    text = path.read_text()
    if is_nextflow:
        text = convert_nextflow_dag(text)
    graph = parse_metro_mermaid(text)
    graph.source_dir = str(path.parent)
    compute_layout(graph, validate=True)
    return graph


# --- Mutable-geometry snapshot/restore ---

Coords = dict[str, tuple[float, float]]
Diff = tuple[str, tuple[float, float] | None, tuple[float, float] | None]


def snapshot_stations(graph: MetroGraph) -> Coords:
    """Capture every station ``(x, y)`` only.

    Cheaper than :func:`snapshot_graph_state` for a read-only diff that
    never needs to restore bboxes or ports afterwards.
    """
    return {sid: (s.x, s.y) for sid, s in graph.stations.items()}


def snapshot_graph_state(graph: MetroGraph) -> tuple[Coords, Coords, Coords]:
    """Capture every station ``(x, y)``, section ``(bbox_y, bbox_h)``, and
    port ``(x, y)``.

    Every port also exists as a station with the same id (``add_port``), so
    the station dict alone already reflects a port's current position; the
    separate ``Port`` object (``graph.ports``) is snapshotted too because a
    probe that calls a real phase a second time and then restores only the
    station side would leave ``graph.ports`` at the second call's position,
    desyncing the two id-aliased objects for the rest of the pipeline.
    """
    bboxes = {sec.id: (sec.bbox_y, sec.bbox_h) for sec in graph.sections.values()}
    ports = {pid: (p.x, p.y) for pid, p in graph.ports.items()}
    return snapshot_stations(graph), bboxes, ports


def _write_xy(objects: dict, coords: Coords) -> None:
    """Write each ``coords`` entry's ``(x, y)`` onto the same-id object in
    ``objects``, skipping any id absent from ``objects``."""
    for oid, (x, y) in coords.items():
        obj = objects.get(oid)
        if obj is not None:
            obj.x, obj.y = x, y


def restore_graph_state(graph: MetroGraph, snap: tuple[Coords, Coords, Coords]) -> None:
    """Write a :func:`snapshot_graph_state` result back onto ``graph``."""
    stations, bboxes, ports = snap
    _write_xy(graph.stations, stations)
    for sid, (y, h) in bboxes.items():
        sec = graph.sections.get(sid)
        if sec is not None:
            sec.bbox_y, sec.bbox_h = y, h
    _write_xy(graph.ports, ports)


def diff_station_coords(before: Coords, after: Coords, tol: float = 1e-6) -> list[Diff]:
    """Return per-station ``(id, before, after)`` diffs beyond ``tol``.

    Shared by the content-placement idempotence probe and the
    compensation-pass end-of-layout replay so both compare snapshots the
    same way.
    """
    diffs: list[Diff] = []
    for sid, (x1, y1) in before.items():
        if sid not in after:
            diffs.append((sid, (x1, y1), None))
        elif abs(after[sid][0] - x1) > tol or abs(after[sid][1] - y1) > tol:
            diffs.append((sid, (x1, y1), after[sid]))
    for sid in after.keys() - before.keys():
        diffs.append((sid, None, after[sid]))
    return diffs


# --- Parse/layout helpers ---


def _exit_turn_error() -> type[Exception]:
    from nf_metro.layout.routing.exit_turns import ExitTurnInvariantError

    return ExitTurnInvariantError


def known_curve_abort(*issues: str, reason: str) -> pytest.MarkDecorator:
    """Strict xfail for a map whose render aborts on a tracked curve defect."""
    from nf_metro.layout.routing.invariants import CurveInvariantError

    return pytest.mark.xfail(
        raises=CurveInvariantError,
        strict=True,
        reason=f"{', '.join(issues)}: {reason}",
    )


# tests/data/canvas_placement/f8404507.mmd's render abort.
RIGHT_ENTRY_WRAP_LANE_ABORT = known_curve_abort(
    "#2094",
    reason="the right-entry wraps into sec2__entry_right pick their descent "
    "channels from each source bundle's fan rank, not the entry's planned "
    "lane, so l3's wrap from sec0's junction lands on l1's channel and fuses "
    "with it",
)


# Fixtures whose render aborts on a tracked curve defect, keyed by path from the
# repo root; test_known_curve_aborts.py pins each abort.
CURVE_ABORT_FIXTURES: dict[str, pytest.MarkDecorator] = {
    "tests/fixtures/regressions/perp_entry_column_feeder_conflict.mmd": (
        known_curve_abort(
            "#2148",
            "#2149",
            "#2131",
            "#2130",
            reason="sec3's TOP entry crosses l0, l1 and l2 over l3 in its own "
            "turn; __junction_sec1__exit_right's LEFT-entry corner into sec2 "
            "crosses its lines "
            "and draws radius 21.5 for 22.0; l1 and l3 fuse on one approach "
            "channel into sec3; bypass helpers overlay sec0's and sec2's runs",
        )
    ),
    "tests/fixtures/regressions/perp_entry_column_opposite_side_fan.mmd": (
        known_curve_abort(
            "#2124",
            "#2148",
            "#2125",
            "#2127",
            reason="sec0's RL TOP exit seats its lines in LR order; sec2's "
            "BOTTOM entry crosses l1 and l4 in its own turn and overlays l0 and "
            "l4 on its drop; __junction_sec0__exit_top's fan corners into sec1 are "
            "non-concentric; s1n2->s1n3 lays l1 on l2's lane",
        )
    ),
    "tests/fixtures/regressions/perp_entry_column_straight_drop.mmd": (
        pytest.mark.xfail(
            raises=_exit_turn_error(),
            strict=True,
            reason="the exit-turn planner reads the record, and planned differs "
            "from drawn at the straight continuation: straight continuation "
            "changed source lane at sec0's TOP exit, ahead of two curve defects",
        )
    ),
    "tests/fixtures/regressions/cohort_grant_beside_seated_runs.mmd": (
        known_curve_abort(
            "#2149",
            "#2155",
            reason="__junction_sec2__exit_bottom's LEFT-entry corner into sec3 "
            "pinches l0 and l1 through non-concentric arc centres; l0 and l4 "
            "overlay on one descent channel; l3's turn into "
            "__merge_sec3__entry_left__l3 rounds to radius 1 of the 10 requested",
        )
    ),
}


# Fixtures whose routing aborts before any render, keyed by path from the repo
# root: bypass nesting lifts a leg its member geometry plan owns, so
# validate_member_geometry_emission rejects the second owner of that coordinate
# test_route_plan.py pins each abort.
ROUTE_EMISSION_ABORT_FIXTURES = frozenset(
    {
        "tests/fixtures/curve_invariant_repros/riboseq_band_hop_zero_length_seam.mmd",
    }
)


def is_curve_abort_fixture(path: Path) -> bool:
    """True when *path* is one of :data:`CURVE_ABORT_FIXTURES`."""
    resolved = path.resolve()
    return any((_ROOT / rel).resolve() == resolved for rel in CURVE_ABORT_FIXTURES)


@contextlib.contextmanager
def curve_abort_softened(active: bool = True) -> Iterator[None]:
    """Downgrade the render-time curve abort to a warning while *active*.

    Patches only the renderer's call; layout scores candidates with the same
    check, so permissive mode would change the geometry under test.
    """
    if not active:
        yield
        return

    import nf_metro.render.svg as svg
    from nf_metro.layout.routing.invariants import CurveInvariantError
    from nf_metro.parser.model import PermissiveGuardWarning

    check = svg.assert_render_curve_invariants

    def warn_instead(*args: Any, **kwargs: Any) -> None:
        try:
            check(*args, **kwargs)
        except CurveInvariantError as err:
            warnings.warn(str(err), PermissiveGuardWarning, stacklevel=2)

    with mock.patch.object(svg, "assert_render_curve_invariants", warn_instead):
        yield


def laid_out(path: str | Path) -> MetroGraph:
    """The graph ``prepare_graph`` lays out for the map at *path*, relative to
    the repository root, with its warnings silenced."""
    from nf_metro.api import prepare_graph

    source = _ROOT / path
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return prepare_graph(source.read_text(), source_dir=str(source.parent))


def parse_and_layout(text: str, source_dir: str = "", **kwargs) -> MetroGraph:
    """Parse Mermaid text and run the full layout pipeline.

    Accepts keyword arguments passed to compute_layout (e.g. x_spacing, y_spacing).

    *source_dir* is the directory the map came from, which is what a
    ``%%metro logo:`` path resolves against: a caller that read the text off
    disk must pass it or the asset only resolves when the process working
    directory happens to match.
    """
    graph = parse_metro_mermaid(text)
    graph.source_dir = source_dir
    compute_layout(graph, **kwargs)
    return graph


def vertical_legs(
    points: Sequence[tuple[float, float]],
) -> list[tuple[float, float, float]]:
    """``(x, y_lo, y_hi)`` of each vertical leg of the polyline *points*."""
    return [
        (a[0], min(a[1], b[1]), max(a[1], b[1]))
        for a, b in zip(points, points[1:])
        if abs(a[0] - b[0]) < COORD_TOLERANCE and abs(a[1] - b[1]) > COORD_TOLERANCE
    ]


def recording_guard_spec(
    spec: Any, calls: list[tuple[str, str]], *, call_through: bool
) -> Any:
    """*spec* with its guard wrapped to append ``(name, phase)`` to *calls*, then
    run the guard when *call_through* and otherwise skip it."""

    @functools.wraps(spec.fn)
    def run(graph: MetroGraph, phase: str, **kwargs: object) -> object:
        calls.append((spec.name, phase))
        return spec.fn(graph, phase, **kwargs) if call_through else None

    return dataclasses.replace(spec, fn=run)


def route_graph(graph: MetroGraph) -> tuple[list[Any], dict[tuple[str, str], float]]:
    """The centred routes and station offsets of an already laid-out *graph*."""
    offsets = compute_station_offsets(graph)
    return route_edges_centred(graph, station_offsets=offsets), offsets


# --- Pytest fixtures ---


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--corpus-check",
        action="append",
        default=[],
        metavar="EXPRESSION",
        help="run only the corpus checks in test_corpus_sweep.py whose "
        "<module>::<function> matches EXPRESSION, a -k style expression of "
        "substrings (repeatable)",
    )


@pytest.fixture
def simple_linear_graph() -> MetroGraph:
    """A 3-node linear chain: a -> b -> c on one line."""
    return parse_metro_mermaid(SIMPLE_LINEAR_TEXT)


@pytest.fixture
def diamond_graph() -> MetroGraph:
    """A 4-node diamond: a -> {b, c} -> d on two lines."""
    return parse_metro_mermaid(DIAMOND_TEXT)


@pytest.fixture
def two_section_graph() -> MetroGraph:
    """Two sections with one inter-section edge, laid out."""
    return parse_and_layout(TWO_SECTION_TEXT)


def render_with_downgrades(source: str) -> tuple[MetroGraph, str, list[str]]:
    """Graph, SVG and permissive-guard downgrade messages of rendering *source*."""
    from nf_metro.api import RenderConfig, prepare_graph, render_graph
    from nf_metro.layout.phases.guards import PermissiveGuardWarning
    from nf_metro.themes import THEMES

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        graph = prepare_graph(source)
        svg = render_graph(graph, THEMES["default"], RenderConfig())
    downgrades = [
        str(w.message) for w in caught if issubclass(w.category, PermissiveGuardWarning)
    ]
    return graph, svg, downgrades
