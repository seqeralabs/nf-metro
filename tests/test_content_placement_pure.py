"""Content-placement phases are idempotent and pure.

The anchor layer is structural and frozen; the content-placement phases
position content as a function of those frozen anchors plus section
structure.  Two declarative properties pin that:

* *Idempotence*: applying a phase a second time, back-to-back on its own
  output, is a no-op (``P(P(x)) == P(x)``).  A phase that reads its own prior
  output (e.g. selecting or sorting by current Y) moves content on the second
  call.
* *Purity*, strictly stronger: the Y a phase assigns to every station it
  governs is a function of the **frozen anchors** (port positions, and the
  trunk Y derived from them) plus **structure** (tracks, edges, columns) ONLY
  -- never of the mutable, intermediate non-anchor state that earlier phases
  happen to have left behind (current station Y, section ``bbox`` geometry).

Probe: every placement phase is wrapped so that, at each call, it runs once on
the real input and once after *perturbing* the non-anchor state
(deterministically scrambling every non-port station's Y and every section's
bbox top/height, holding all port anchors frozen).  A pure phase governs the
same stations and lands each at the same Y both times; any station the phase
moves in either run whose final Y differs between the two runs is a purity
leak.  The probe then restores the real input and makes the genuine call,
followed by a second application whose movement is an idempotence failure,
and restores the single-application result so the rest of the pipeline runs
unperturbed.  Each probe is self-contained, so every phase shares one layout
pass and a failure names the offending phase and property.

All content-placement phases are pure and idempotent, so these guards admit no
exceptions: they are the machine-checked counterpart to #487's anchor-frozen
guard.

Refs #491, #488, #487, #485, #465.
"""

from __future__ import annotations

import ast
import inspect
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import (
    CONTENT_PLACEMENT_PHASES,
    KNOWN_FINAL_GUARD_ABORTS,
    Diff,
    compute_corpus_layout,
    content_corpus,
    corpus_params,
    diff_station_coords,
    restore_graph_state,
    snapshot_graph_state,
)

import nf_metro.layout.engine as engine
from nf_metro.layout.phases.guards import LayoutInvariantError
from nf_metro.parser.model import MetroGraph

TOL = 1e-3

CORPUS = content_corpus()


def _perturb(graph: MetroGraph) -> None:
    """Deterministically scramble the non-anchor state.

    Every non-port station's Y and every section's bbox top/height is shifted by
    a station/section-indexed amount; port stations (the frozen inter-section
    anchors) are left untouched, so the perturbation only stresses the mutable
    state a pure phase must not depend on.
    """
    ports = set(graph.ports)
    for i, (sid, st) in enumerate(sorted(graph.stations.items())):
        if sid in ports:
            continue
        st.y += ((i % 7) - 3) * 13.0
    for j, sec in enumerate(sorted(graph.sections.values(), key=lambda s: s.id)):
        sec.bbox_y += ((j % 5) - 2) * 11.0
        sec.bbox_h += ((j % 3) + 1) * 9.0


def _make_idempotence_probe(original, diffs: list[Diff]):
    """Wrap ``original`` to check ``P(P(x)) == P(x)`` locally, recording into
    ``diffs`` any station added, removed or moved by the second application."""

    def probe(graph: MetroGraph, *args, **kwargs):
        original(graph, *args, **kwargs)
        snap1 = snapshot_graph_state(graph)
        after1 = snap1[0]

        original(graph, *args, **kwargs)
        after2 = snapshot_graph_state(graph)[0]

        diffs.extend(diff_station_coords(after1, after2))

        restore_graph_state(graph, snap1)

    return probe


def _make_purity_probe(
    original, leaks: list[tuple[str, float, float]], genuine: Callable | None = None
):
    """Wrap ``original`` so each call records any non-anchor-state dependence
    into ``leaks`` and then leaves the genuine single-application result.

    The closing genuine application is ``genuine`` (default ``original``), so an
    idempotence probe can check that call on the real input."""

    def probe(graph: MetroGraph, *args, **kwargs):
        pre = snapshot_graph_state(graph)
        before_y = {sid: s.y for sid, s in graph.stations.items()}

        original(graph, *args, **kwargs)
        base_after = {sid: s.y for sid, s in graph.stations.items()}
        governed = {
            sid for sid in base_after if abs(base_after[sid] - before_y[sid]) > TOL
        }

        restore_graph_state(graph, pre)
        _perturb(graph)
        pert_before = {sid: s.y for sid, s in graph.stations.items()}
        original(graph, *args, **kwargs)
        pert_after = {sid: s.y for sid, s in graph.stations.items()}
        governed |= {
            sid for sid in pert_after if abs(pert_after[sid] - pert_before[sid]) > TOL
        }

        for sid in governed:
            if abs(base_after[sid] - pert_after[sid]) > TOL:
                leaks.append((sid, base_after[sid], pert_after[sid]))

        restore_graph_state(graph, pre)
        (genuine or original)(graph, *args, **kwargs)

    return probe


_PLACEMENT_WRAPPERS = {"_run_placement", "_run_placement_per_row"}


def _indirect_placement_wrapper_uses() -> list[str]:
    """Every reference in ``src/`` to a placement wrapper other than a direct
    call in ``engine.py``: an alias or a call from elsewhere would wire a phase
    that :func:`_phases_wired_through_run_placement` cannot see."""
    src_root = Path(engine.__file__).resolve().parents[1]
    engine_path = Path(engine.__file__).resolve()
    uses: list[str] = []
    for path in sorted(src_root.rglob("*.py")):
        tree = ast.parse(path.read_text(), str(path))
        called = {
            id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)
        }
        for node in ast.walk(tree):
            name = (
                node.id
                if isinstance(node, ast.Name)
                else node.attr
                if isinstance(node, ast.Attribute)
                else node.name
                if isinstance(node, ast.alias)
                else None
            )
            if name not in _PLACEMENT_WRAPPERS:
                continue
            if path == engine_path and id(node) in called:
                continue
            uses.append(f"{path.relative_to(src_root)}:{node.lineno}")
    return uses


def _phases_wired_through_run_placement() -> set[str]:
    """``__name__`` of every phase ``engine.py`` passes to ``_run_placement`` or
    ``_run_placement_per_row``, read from the source rather than a run."""
    wrappers = _PLACEMENT_WRAPPERS
    tree = ast.parse(inspect.getsource(engine))
    forwarding = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_run_placement_per_row"
    )
    forwarded = {id(node) for node in ast.walk(forwarding)}
    wired: set[str] = set()
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in wrappers
            and id(node) not in forwarded
        ):
            continue
        phase = node.args[3]
        assert isinstance(phase, ast.Name), (
            f"engine.py:{node.lineno} passes {ast.unparse(phase)} to "
            f"{node.func.id}; name the phase so this guard can resolve it"
        )
        wired.add(getattr(engine, phase.id).__name__)
    return wired


def test_content_placement_phases_complete():
    """Completeness guard (#503): the phases wired through the ``_run_placement``
    wrapper in ``engine.py`` must equal the guarded ``CONTENT_PLACEMENT_PHASES``
    set.

    ``_run_placement`` is the chokepoint for every *pure* content-placement
    phase, and it records each ``fn.__name__`` into
    ``engine._PLACEMENT_PHASES_RUN``.  Coordinate-inheritance passes (Stage
    4.8's and 6.7a's ``_carry_continuation_tracks`` and the 6.7b/6.7c/6.7d passes)
    read a coordinate an earlier phase settled, so purity cannot hold for them
    and they are called directly; CONTRACT.md carries their stage entries.

    - A new content phase wired through ``_run_placement`` but left out of
      ``CONTENT_PLACEMENT_PHASES`` shows up as *wired but unguarded* and fails
      here -- forcing the dev to register it, at which point the purity and
      anchor-frozen guards make it declarative.  Every call site counts,
      including one no corpus map reaches.
    - A stale name in ``CONTENT_PLACEMENT_PHASES`` that no longer runs shows up
      as *guarded but never run* and fails too.  The corpus (which includes
      ``center_ports`` fixtures, exercising the gated 6.3 / 6.7 phases) is laid
      out in order until every guarded phase has run, so a pass stops at the
      first maps that cover the set and a failure has walked the whole corpus.
    """
    guarded = set(CONTENT_PLACEMENT_PHASES)
    indirect = _indirect_placement_wrapper_uses()
    assert not indirect, (
        "placement wrappers reached other than by a direct call in engine.py, "
        f"where the wiring scan cannot read the phase: {indirect}"
    )
    wired_not_guarded = _phases_wired_through_run_placement() - guarded
    assert not wired_not_guarded, (
        "content-placement phase(s) run through _run_placement but missing from "
        f"CONTENT_PLACEMENT_PHASES (so unguarded by purity / anchor-frozen): "
        f"{sorted(wired_not_guarded)}. Register them in tests/conftest.py."
    )

    engine._PLACEMENT_PHASES_RUN.clear()
    for fid, path, is_nf in CORPUS:
        try:
            compute_corpus_layout(path, is_nf)
        except LayoutInvariantError:
            if fid not in KNOWN_FINAL_GUARD_ABORTS:
                raise
        if guarded <= engine._PLACEMENT_PHASES_RUN:
            break
    guarded_not_run = guarded - engine._PLACEMENT_PHASES_RUN
    assert not guarded_not_run, (
        "CONTENT_PLACEMENT_PHASES lists phase(s) never run via _run_placement on "
        f"the corpus (stale entry?): {sorted(guarded_not_run)}."
    )


@pytest.mark.parametrize(
    "fid,path,is_nf", corpus_params(CORPUS), ids=[fid for fid, _, _ in CORPUS]
)
def test_placement_phase_is_pure_and_idempotent(fid, path, is_nf, monkeypatch):
    """Every content-placement phase is pure and idempotent on ``fid``.

    Each phase's probe snapshots, measures and restores the genuine
    single-application result around its own phase call, so all phases'
    probes coexist in one layout pass without perturbing the pipeline or each
    other, covering every (fixture, phase, property) triple in one layout.
    """
    leaks_by_phase: dict[str, list[tuple[str, float, float]]] = {}
    diffs_by_phase: dict[str, list[Diff]] = {}
    for phase_name in CONTENT_PLACEMENT_PHASES:
        leaks_by_phase[phase_name] = []
        diffs_by_phase[phase_name] = []
        original = getattr(engine, phase_name)
        monkeypatch.setattr(
            engine,
            phase_name,
            _make_purity_probe(
                original,
                leaks_by_phase[phase_name],
                _make_idempotence_probe(original, diffs_by_phase[phase_name]),
            ),
        )

    compute_corpus_layout(path, is_nf)

    impure = {name: leaks for name, leaks in leaks_by_phase.items() if leaks}
    non_idempotent = {name: diffs for name, diffs in diffs_by_phase.items() if diffs}
    failures = []
    if impure:
        failures.append(
            f"content-placement phase(s) not pure on {fid}: perturbing non-anchor "
            f"state (current Y + section bbox) changed where they placed content. "
            f"Leaks per phase (station: baseline_y -> perturbed_y): "
            + "; ".join(
                f"{name}: {[(s, round(a, 1), round(b, 1)) for s, a, b in leaks[:8]]}"
                for name, leaks in impure.items()
            )
        )
    if non_idempotent:
        failures.append(
            f"content-placement phase(s) not idempotent on {fid}: applying twice "
            f"moved content. Stations per phase (station: first -> second): "
            + "; ".join(
                f"{name}: {[(s, a, b) for s, a, b in diffs[:8]]}"
                for name, diffs in non_idempotent.items()
            )
        )
    assert not failures, "\n".join(failures)
