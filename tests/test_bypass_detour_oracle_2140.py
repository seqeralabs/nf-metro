"""Tier C oracle: a bypass is one whole-lane detour around the stations it skips.

A line that passes a station it does not stop at is drawn either straight past
the station's lane or as one detour, displaced a whole lane pitch to the far
side and centred over the stations it skips.
:func:`check_bypass_is_one_whole_lane_detour` states that on the drawn geometry,
so a bypass defect of any family shows up as a named clause rather than as a
prose description of a render.

The oracle is report-only: the corpus carries real violations, so
``KNOWN_BYPASS_WITNESSES`` lists each ``(fixture, clause)`` pair that fires and
the issue behind it.  A fixture that violates an unlisted clause fails, and so
does a listed pair the fixture does not exhibit, so closing a defect means
deleting its entry.

Covers:

* Unit: minimal reproductions of the strike, double-drawn, unshared-loop and
  off-centre families fire exactly the clauses their defect names.
* Negatives: the tight and label-rake bypass fixtures are clean.
* Meaningfulness: perturbing a clean bypass after routing fires only the
  clause the perturbation breaks.
* Corpus: every fixture matches the witness list in both directions.
"""

from __future__ import annotations

import warnings
from functools import lru_cache
from pathlib import Path

import pytest

from nf_metro.convert.nextflow import convert_nextflow_dag
from nf_metro.convert.snakemake import convert_snakemake_dag
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.routing import compute_station_offsets, route_edges_centred
from nf_metro.layout.routing.invariants import (
    BYPASS_DETOUR_CLAUSES,
    CHECK_REGISTRY,
    BypassDetourViolation,
    check_bypass_is_one_whole_lane_detour,
)
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import MetroGraph

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = REPO_ROOT / "examples"
FIXTURES = REPO_ROOT / "tests" / "fixtures"

_STRIKES_OWN_STATION = (
    "#2219: a line's direct leg past a station it stops at gets no bypass node, so "
    "it runs straight through that station's marker"
)
_STRIKES_FOREIGN_STATION = (
    "#2140: a leg of a line that does not stop at the station crosses its marker pill"
)

# (fixture path relative to the repo root, clause) -> "#issue: why it fires".
KNOWN_BYPASS_WITNESSES: dict[tuple[str, str], str] = {
    **{
        (path, "marker_strike"): _STRIKES_OWN_STATION
        for path in (
            "examples/differentialabundance.mmd",
            "examples/differentialabundance_default.mmd",
            "examples/genomeassembly.mmd",
            "examples/genomic_pipeline.mmd",
            "examples/guide/05_file_icons.mmd",
            "examples/guide/05c_files_icon.mmd",
            "examples/guide/05d_folder_icon.mmd",
            "examples/guide/05f_banner_labels.mmd",
            "examples/longread_variant_calling.mmd",
            "examples/riboseq_metro.mmd",
            "examples/showcase/seqinspector.mmd",
            "examples/topologies/bt_entry_bypass_on_spread_diagonal.mmd",
            "examples/topologies/bt_entry_same_line_bypass_on_chain.mmd",
            "examples/topologies/convergent_offrow_exit_climb.mmd",
            "examples/topologies/fan_top_entry_over_tall_section.mmd",
            "examples/topologies/junction_entry_lane_step.mmd",
            "examples/topologies/multicarrier_offrow_exit_climb.mmd",
            "examples/topologies/packed_cell_left_entry_under_neighbour.mmd",
            "examples/topologies/render_labelwrap_row_gap.mmd",
            "examples/topologies/single_line_dual_source_stacked_exit.mmd",
            "examples/topologies/symmetric_join_exit_port_centre.mmd",
            "examples/topologies/top_entry_two_corridors_split_targets.mmd",
            "examples/variantbenchmarking.mmd",
            "examples/variantbenchmarking_auto.mmd",
            "tests/fixtures/curve_invariant_repros/riboseq_band_hop_zero_length_seam.mmd",
            "tests/fixtures/curve_invariant_repros/riboseq_inter_row_corridor.mmd",
            "tests/fixtures/curve_invariant_repros/rl_return_row_convergence.mmd",
            "tests/fixtures/da_pipeline.mmd",
            "tests/fixtures/genomeassembly_organellar.mmd",
            "tests/fixtures/regressions/cross_column_perp_entry_overflow.mmd",
            "tests/fixtures/regressions/entry_trunk_row_bow.mmd",
            "tests/fixtures/regressions/perp_entry_column_feeder_conflict.mmd",
            "tests/fixtures/regressions/perp_entry_column_merge_feeder.mmd",
            "tests/fixtures/regressions/perp_entry_column_opposite_side_fan.mmd",
            "tests/fixtures/regressions/perp_exit_single_feeder_landing.mmd",
            "tests/fixtures/regressions/stacked_collector_fanin.mmd",
            "tests/fixtures/target_entry_runway_bypass.mmd",
            "tests/fixtures/tb_exit_terminal_on_carrier.mmd",
        )
    },
    (
        "tests/fixtures/regressions/perp_entry_column_straight_drop.mmd",
        "marker_strike",
    ): _STRIKES_FOREIGN_STATION,
    **{
        (path, "loop_off_centre"): (
            "#2114: the bypassed stations sit off the centre of their bypass loop"
        )
        for path in (
            "examples/guide/05_file_icons.mmd",
            "examples/guide/05c_files_icon.mmd",
            "examples/guide/05d_folder_icon.mmd",
            "examples/topologies/sectionless_skip_over_two_markers.mmd",
            "tests/fixtures/regressions/perp_entry_column_feeder_conflict.mmd",
        )
    },
    **{
        (path, "drawn_twice"): (
            "#2080: one authored edge resolves to several parallel helper paths "
            "instead of one chained bypass"
        )
        for path in (
            "tests/fixtures/regressions/perp_entry_column_feeder_conflict.mmd",
            "tests/fixtures/regressions/perp_entry_column_straight_drop.mmd",
        )
    },
    (
        "examples/topologies/bt_entry_bypass_steps_off_at_port.mmd",
        "stray_helper",
    ): "#2115: a bypass helper sits outside the flow span of the leg it serves",
    (
        "tests/fixtures/regressions/perp_entry_column_feeder_conflict.mmd",
        "needless_detour",
    ): ("#2118: a leg detours round a station that is on neither of its end lanes"),
    (
        "tests/fixtures/regressions/perp_entry_column_feeder_conflict.mmd",
        "unshared_loop",
    ): "#2117: two edges of one line skipping a station get separate bypass helpers",
}


# ---------------------------------------------------------------------------
# Drawing a map and running the oracle
# ---------------------------------------------------------------------------


def _routed(graph: MetroGraph) -> tuple[list, dict]:
    compute_layout(graph)
    offsets = compute_station_offsets(graph)
    return route_edges_centred(graph, station_offsets=offsets), offsets


def _check(graph: MetroGraph, routes: list, offsets: dict):
    return check_bypass_is_one_whole_lane_detour(graph, routes, offsets)


def _violations(text: str) -> list[BypassDetourViolation]:
    graph = parse_metro_mermaid(text)
    routes, offsets = _routed(graph)
    return _check(graph, routes, offsets)


def _clauses(violations: list[BypassDetourViolation]) -> set[str]:
    return {v.clause for v in violations}


def _fixture_graph(path: Path) -> MetroGraph:
    text = path.read_text()
    if "nextflow" in path.relative_to(REPO_ROOT).parts:
        text = convert_nextflow_dag(text)
    elif path.name.endswith(".rulegraph.dot"):
        text = convert_snakemake_dag(text)
    graph = parse_metro_mermaid(text)
    graph.source_dir = str(path.parent)
    return graph


def _corpus() -> list[str]:
    """Repo-relative paths of every map the oracle sweeps.

    ``examples/`` and ``tests/fixtures/`` in full, bar the ``invalid/`` inputs
    that are meant to be rejected: Nextflow DAG fixtures and Snakemake rule
    graphs are converted to maps first.
    """
    found: list[str] = []
    for root in (EXAMPLES, FIXTURES):
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(REPO_ROOT)
            if "invalid" in relative.parts:
                continue
            if path.suffix == ".mmd" or path.name.endswith(".rulegraph.dot"):
                found.append(relative.as_posix())
    return found


CORPUS = _corpus()
WITNESS_FIXTURES = sorted({path for path, _clause in KNOWN_BYPASS_WITNESSES})


@lru_cache(maxsize=None)
def _fixture_clauses(relative: str) -> frozenset[str]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = _fixture_graph(REPO_ROOT / relative)
        routes, offsets = _routed(graph)
        return frozenset(_clauses(_check(graph, routes, offsets)))


# ---------------------------------------------------------------------------
# Unit: reproductions fire the clauses their defect names
# ---------------------------------------------------------------------------

# Two co-row feeders share one diagonal and the direct leg of l0 runs past the
# station it stops at.
CO_ROW_FEEDERS = """
%%metro line: l0 | Red | #e6194b
%%metro line: l1 | Green | #3cb44b
%%metro line: l2 | Blue | #4363d8

graph LR
    subgraph sec0 [Quant]
        s0n0[stats]
        s0n1[BAM_ALIGN]
        s0n0 -->|l0| s0n1
    end
    subgraph sec1 [Export]
        s1n0[sort_filter]
        s1n1[report]
        s1n0 -->|l0,l2| s1n1
    end
    s0n1 -->|l0,l1| s1n0
    s0n0 -->|l0,l2| s1n0
"""

# Two edges of one line skip the same station and each gets its own helper.
STACKED_HELPERS = """
%%metro line: a | A | #e6194b
%%metro line: b | B | #3cb44b
%%metro line: c | C | #4363d8
%%metro line: d | D | #f58231

graph LR
    subgraph one [One]
        p[P]
        q[Q]
        r[vcf_fastqc]
        s[pca_report]
        p -->|a,b,c,d| q
        q -->|a,b,d| r
        r -->|a,b,d| s
        q -->|c| s
    end
    subgraph two [Two]
        t[T]
        u[U]
        t -->|b,c,d| u
    end
    q -->|c| t
"""

# One authored edge skips several stations and is drawn along parallel paths.
CHAINED_SKIP = """
%%metro line: m1 | L1 | #3cb44b
%%metro line: m2 | L2 | #4363d8
graph LR
    subgraph z0 [Zone 0]
        q0x1[Q0X1]
    end
    subgraph z1 [Zone 1]
        %%metro direction: LR
        q1x0[Q1X0]
        q1x1[Q1X1]
        q1x2[Q1X2]
        q1x3[Q1X3]
        q1x0 -->|m1| q1x1
        q1x1 -->|m2| q1x2
        q1x2 -->|m2| q1x3
    end
    subgraph z2 [Zone 2]
        q2x0[Q2X0]
    end
    q0x1 -->|m1| q1x1
    q1x1 -->|m1| q2x0
    q1x3 -->|m2| q2x0
"""


def test_co_row_feeder_leg_strikes_the_station_it_stops_at() -> None:
    (violation,) = _violations(CO_ROW_FEEDERS)
    assert violation.clause == "marker_strike"
    assert violation.source_id == "s0n0"
    assert violation.target_id == "sec0__exit_right_0"
    assert violation.line_id == "l0"
    assert violation.station_id == "s0n1"


def test_stacked_helpers_fire_strike_unshared_loop_and_off_centre() -> None:
    assert _clauses(_violations(STACKED_HELPERS)) == {
        "marker_strike",
        "unshared_loop",
        "loop_off_centre",
    }


def test_chained_skip_fires_strike_and_drawn_twice() -> None:
    assert _clauses(_violations(CHAINED_SKIP)) == {"marker_strike", "drawn_twice"}


def test_violation_message_names_clause_line_and_station() -> None:
    (violation,) = _violations(CO_ROW_FEEDERS)
    message = violation.message()
    assert violation.clause in message
    assert "l0" in message
    assert "s0n1" in message


# ---------------------------------------------------------------------------
# Negatives: a whole-lane detour is clean
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["bypass_v_tight", "bypass_label_rake"])
def test_whole_lane_detour_fixtures_are_clean(name: str) -> None:
    text = (EXAMPLES / "topologies" / f"{name}.mmd").read_text()
    assert _violations(text) == []


# ---------------------------------------------------------------------------
# Meaningfulness: perturb a clean bypass after routing
# ---------------------------------------------------------------------------


def _tight_bypass() -> tuple[MetroGraph, list, dict, str]:
    """``bypass_v_tight`` routed, plus the id of its one bypass helper."""
    text = (EXAMPLES / "topologies" / "bypass_v_tight.mmd").read_text()
    graph = parse_metro_mermaid(text)
    routes, offsets = _routed(graph)
    (helper,) = [sid for sid in graph.stations if sid.startswith("__bypass_")]
    assert _check(graph, routes, offsets) == []
    return graph, routes, offsets, helper


def test_part_lane_detour_fires_alone() -> None:
    graph, routes, offsets, helper = _tight_bypass()
    anchor = graph.stations["m1"]
    graph.stations[helper].y = anchor.y + graph._resolved_y_spacing / 2
    assert _clauses(_check(graph, routes, offsets)) == {"part_lane_detour"}


def test_needless_detour_fires_alone() -> None:
    graph, routes, offsets, helper = _tight_bypass()
    skipped = graph.stations[graph.stations[helper].bypasses_station_id]
    skipped.y += 3 * graph._resolved_y_spacing
    assert _clauses(_check(graph, routes, offsets)) == {"needless_detour"}


def test_stray_helper_fires_alone() -> None:
    graph, routes, offsets, helper = _tight_bypass()
    graph.stations[helper].bypasses_station_id = "s1"
    assert _clauses(_check(graph, routes, offsets)) == {"stray_helper"}


# ---------------------------------------------------------------------------
# Registration and the witness list's own integrity
# ---------------------------------------------------------------------------


def test_oracle_is_registered_as_a_tier_c_check() -> None:
    (spec,) = [
        s for s in CHECK_REGISTRY if s.fn is check_bypass_is_one_whole_lane_detour
    ]
    assert spec.tier == "C"
    assert {"#2140", "#2219"} <= set(spec.issue_pin)


def test_witness_clauses_name_real_clauses() -> None:
    unknown = sorted(
        k for k in KNOWN_BYPASS_WITNESSES if k[1] not in BYPASS_DETOUR_CLAUSES
    )
    assert not unknown, (
        f"unknown clause in KNOWN_BYPASS_WITNESSES: {unknown}. "
        f"Known clauses: {sorted(BYPASS_DETOUR_CLAUSES)}"
    )


def test_witness_fixtures_are_in_the_corpus() -> None:
    missing = sorted(set(WITNESS_FIXTURES) - set(CORPUS))
    assert not missing, f"witness list names fixtures the sweep does not run: {missing}"


def test_witness_reasons_name_an_issue() -> None:
    unpinned = sorted(
        k for k, why in KNOWN_BYPASS_WITNESSES.items() if not why.startswith("#")
    )
    assert not unpinned, f"witness entries without an issue pin: {unpinned}"


# ---------------------------------------------------------------------------
# Corpus: the witness list is exact in both directions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("relative", CORPUS)
def test_no_unlisted_bypass_violation(relative: str) -> None:
    listed = {clause for path, clause in KNOWN_BYPASS_WITNESSES if path == relative}
    unlisted = sorted(_fixture_clauses(relative) - listed)
    assert not unlisted, (
        f"{relative} violates {unlisted}: a bypass is one whole-lane detour around "
        "the stations it skips. Fix the defect, or list the pair in "
        "KNOWN_BYPASS_WITNESSES with the issue behind it."
    )


@pytest.mark.parametrize("relative", WITNESS_FIXTURES)
def test_listed_bypass_witness_fires(relative: str) -> None:
    listed = {clause for path, clause in KNOWN_BYPASS_WITNESSES if path == relative}
    stale = sorted(listed - _fixture_clauses(relative))
    assert not stale, (
        f"{relative} does not violate {stale}. Remove the entries from "
        "KNOWN_BYPASS_WITNESSES so the clause is enforced there."
    )
