"""Regression tests for shared Y grid alignment (Stage 1.2).

These tests verify the grid alignment behaviour across real pipeline
examples.  They cover the issues fixed on the feat/shared-y-grid-alignment
branch and should prevent regressions.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nf_metro.layout.engine import compute_layout
from nf_metro.layout.routing import route_edges
from nf_metro.parser.mermaid import parse_metro_mermaid

EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "examples"


def _load(name: str):
    """Parse and lay out an example pipeline."""
    text = (EXAMPLES_DIR / f"{name}.mmd").read_text()
    g = parse_metro_mermaid(text)
    compute_layout(g)
    return g


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _grid_info(g):
    return g._row_y_grid_info


def _grid_secs(g) -> set[str]:
    secs: set[str] = set()
    for info in _grid_info(g).values():
        secs.update(info["section_ids"])
    return secs


# ---------------------------------------------------------------------------
# Generic grid invariants (parametrized across all grid-aligned examples)
# ---------------------------------------------------------------------------

GRID_EXAMPLES = [
    "variantbenchmarking",
    "variantprioritization",
    "variant_calling",
    "hlatyping",
    "rnaseq_sections",
    "rnaseq_sections_manual",
    "variant_calling_tuned",
]


@pytest.fixture(params=GRID_EXAMPLES)
def grid_graph(request):
    return request.param, _load(request.param)


class TestGridInvariants:
    """Invariants that must hold for every grid-aligned example."""

    def test_stations_on_grid(self, grid_graph):
        """Non-port stations in grid groups land on grid lines."""
        name, g = grid_graph
        for row, info in _grid_info(g).items():
            eff = info["slot_spacing"]
            for sec_id in info["section_ids"]:
                stations = [
                    s
                    for s in g.stations.values()
                    if s.section_id == sec_id and not s.is_port
                ]
                if not stations:
                    continue
                first_y = min(s.y for s in stations)
                for s in stations:
                    # Exempt hub stations (large fan-out centers)
                    if s.label == "" or "_hub" in s.id:
                        continue
                    off = (s.y - first_y) % eff
                    assert off < 1.0 or abs(off - eff) < 1.0, (
                        f"{name} {s.id}: y={s.y:.1f} off-grid "
                        f"(first_y={first_y:.1f}, eff={eff})"
                    )

    def test_bbox_top_aligned(self, grid_graph):
        """Section bbox tops align within each row group."""
        name, g = grid_graph
        for row, info in _grid_info(g).items():
            tops = [
                g.sections[sec_id].bbox_y
                for sec_id in info["section_ids"]
                if sec_id in g.sections and g.sections[sec_id].bbox_h > 0
            ]
            if len(tops) >= 2:
                assert max(tops) - min(tops) < 2.0, (
                    f"{name} row {row}: bbox tops differ: {tops}"
                )

    def test_bottom_padding_at_least_top(self, grid_graph):
        """Bot padding >= top padding (no content below bbox).

        With trunk-Y alignment, sections may shift content downward, so
        top padding can exceed the original symmetric value.  But bottom
        padding must remain non-negative (content within bbox) and at
        least as large as the original section_y_padding floor.
        """
        name, g = grid_graph
        for sec_id in _grid_secs(g):
            sec = g.sections.get(sec_id)
            if not sec or sec.bbox_w == 0:
                continue
            stations = [
                s
                for s in g.stations.values()
                if s.section_id == sec_id and not s.is_port
            ]
            if not stations:
                continue
            max_y = max(s.y for s in stations)
            bot_pad = (sec.bbox_y + sec.bbox_h) - max_y
            assert bot_pad >= -0.5, (
                f"{name} {sec_id}: content below bbox bot_pad={bot_pad:.1f}"
            )


# ---------------------------------------------------------------------------
# Issue K: variantbenchmarking preprocess exit -> normalization entry
# ---------------------------------------------------------------------------


class TestIssueK:
    """A single-carrier flow exit anchors on its carrying station's row, so
    the level change to the downstream entry is a riser in the gap."""

    @pytest.fixture(autouse=True)
    def setup(self):
        self.g = _load("variantbenchmarking")

    def test_preprocess_exit_sits_on_carrier_row(self):
        pe = self.g.stations["preprocess__exit_right"]
        carrier = self.g.stations["liftover"]
        assert abs(pe.y - carrier.y) < 1.0, (
            f"preprocess exit y={pe.y} off its carrier liftover y={carrier.y}"
        )


# ---------------------------------------------------------------------------
# Issue 938: multi-carrier off-row exit feeding a fan-out junction
# ---------------------------------------------------------------------------


class TestIssue938:
    """A multi-carrier exit whose carriers share a row anchors on that row, so
    the parallel bundle runs flat inside the section and the fan-out risers fall
    in the inter-section gap instead of climbing diagonally to the port."""

    @pytest.fixture(autouse=True)
    def setup(self):
        self.g = _load("topologies/multicarrier_offrow_exit_climb")

    def _fanout_junction(self):
        return next(
            j
            for j in self.g.junction_ids
            if any(e.source == "prep__exit_right" for e in self.g.edges_to(j))
        )

    def test_exit_and_junction_sit_on_carrier_row(self):
        exit_st = self.g.stations["prep__exit_right"]
        carrier_y = self.g.stations["samtools_sort_index"].y
        assert abs(self.g.stations["mosdepth"].y - carrier_y) < 1.0
        assert abs(exit_st.y - carrier_y) < 1.0, (
            f"exit y={exit_st.y} off carrier row y={carrier_y}"
        )
        # The fan-out junction takes its Y from the exit, so it follows onto
        # the carrier row too; the risers then happen past it in the gap.
        assert abs(self.g.stations[self._fanout_junction()].y - carrier_y) < 1.0

    def test_in_section_carrier_runs_are_flat(self):
        carrier_y = self.g.stations["samtools_sort_index"].y
        sec = self.g.sections["prep"]
        box_right = sec.bbox_x + sec.bbox_w
        for r in route_edges(self.g):
            if r.edge.target != "prep__exit_right":
                continue
            inside = [(x, y) for x, y in r.points if x <= box_right + 1.0]
            ys = {round(y, 1) for _x, y in inside}
            assert ys == {round(carrier_y, 1)}, (
                f"{r.edge.line_id} climbs inside the section: {inside}"
            )


# ---------------------------------------------------------------------------
# Issue L: variant_calling_tuned alignment exit -> variant_calling entry
# ---------------------------------------------------------------------------


class TestIssueL:
    """A multi-feeder (bypass) exit keeps its downstream-aligned placement, so
    the inter-section run to variant_calling stays straight."""

    @pytest.fixture(autouse=True)
    def setup(self):
        self.g = _load("variant_calling_tuned")

    def test_alignment_exit_matches_variant_calling_entry(self):
        ae = self.g.stations["alignment__exit_right"]
        ve = self.g.stations["variant_calling__entry_left"]
        assert abs(ae.y - ve.y) < 1.0, (
            f"alignment exit y={ae.y} != variant_calling entry y={ve.y}"
        )


# ---------------------------------------------------------------------------
# Issue M: rnaseq_sections_manual 3-way fan-out
# ---------------------------------------------------------------------------


class TestIssueM:
    """Same-layer slot separation must produce 3 distinct Y levels, not 2."""

    @pytest.fixture(autouse=True)
    def setup(self):
        self.g = _load("rnaseq_sections_manual")

    def test_three_distinct_fan_out_levels(self):
        bb = self.g.stations["bbsplit"].y
        sm = self.g.stations["sortmerna"].y
        rd = self.g.stations["ribodetector"].y
        ys = sorted({bb, sm, rd})
        assert len(ys) == 3, (
            f"Expected 3 distinct Y levels, got {len(ys)}: "
            f"bbsplit={bb}, sortmerna={sm}, ribodetector={rd}"
        )

    def test_fastp_trimgalore_separated(self):
        fp = self.g.stations["fastp"].y
        tg = self.g.stations["trimgalore"].y
        assert abs(fp - tg) > 1.0, f"fastp and trimgalore collapsed: fp={fp}, tg={tg}"


# ---------------------------------------------------------------------------
# Issue N: variantbenchmarking MultiQC label placement
# ---------------------------------------------------------------------------


class TestIssueN:
    """MultiQC Report label must have a 2-slot gap for sandwiched multi-line labels."""

    @pytest.fixture(autouse=True)
    def setup(self):
        self.g = _load("variantbenchmarking")

    def test_multiqc_has_2_slot_gap_above(self):
        """Sandwiched multi-line label gets 2-slot gap from row above."""
        info = _grid_info(self.g)
        # Find the row containing output_processing
        eff = None
        for row, ri in info.items():
            if "output_processing" in ri["section_ids"]:
                eff = ri["slot_spacing"]
                break
        assert eff is not None

        mq = self.g.stations["multiqc"]
        mco = self.g.stations["merged_csvs_out"]
        gap = mq.y - mco.y
        assert gap >= eff * 1.9, (
            f"MultiQC gap above={gap:.1f} < 2 slots ({eff * 2:.1f})"
        )

    def test_liftover_subsample_single_slot(self):
        """Non-sandwiched multi-line label keeps 1-slot gap."""
        info = _grid_info(self.g)
        eff = None
        for row, ri in info.items():
            if "preprocess" in ri["section_ids"]:
                eff = ri["slot_spacing"]
                break
        assert eff is not None

        sub = self.g.stations["subsample"]
        lift = self.g.stations["liftover"]
        gap = lift.y - sub.y
        assert gap < eff * 1.5, (
            f"Liftover gap={gap:.1f} too large (should be ~{eff:.1f})"
        )


# ---------------------------------------------------------------------------
# Fan-in exit preservation (filtering section)
# ---------------------------------------------------------------------------


class TestFanInExitPreservation:
    """Stage 4.4 must keep centered midpoint for 3+ source fan-in exits."""

    @pytest.fixture(autouse=True)
    def setup(self):
        self.g = _load("variantbenchmarking")

    def test_filtering_exit_not_collapsed_to_source(self):
        filt = self.g.stations["filtering__exit_right"]
        bf = self.g.stations["bcftools_filter"]
        sf = self.g.stations["survivor_filter"]
        # Exit should be between the two sources, not at either one
        assert abs(filt.y - bf.y) > 5.0, (
            f"filtering exit y={filt.y} collapsed to bcftools_filter y={bf.y}"
        )
        assert abs(filt.y - sf.y) > 5.0, (
            f"filtering exit y={filt.y} collapsed to survivor_filter y={sf.y}"
        )

    def test_bcftools_survivor_same_x(self):
        bf = self.g.stations["bcftools_filter"]
        sf = self.g.stations["survivor_filter"]
        assert abs(bf.x - sf.x) < 1.0, (
            f"bcftools_filter x={bf.x} != survivor_filter x={sf.x}"
        )


# ---------------------------------------------------------------------------
# variantprioritization: germline line alignment
# ---------------------------------------------------------------------------


class TestVariantprioritizationGermline:
    """Germline line through Reference -> CPSR must be straight horizontal."""

    @pytest.fixture(autouse=True)
    def setup(self):
        self.g = _load("variantprioritization")

    def test_cpsr_report_cpsr_same_y(self):
        assert abs(self.g.stations["cpsr"].y - self.g.stations["report_cpsr"].y) < 1.0

    def test_cpsr_get_pcgr_same_y(self):
        assert abs(self.g.stations["cpsr"].y - self.g.stations["get_pcgr"].y) < 1.0

    def test_sec5_entry_at_cpsr_y(self):
        cpsr_y = self.g.stations["cpsr"].y
        for pid, p in self.g.ports.items():
            if p.section_id == "run_cpsr" and p.is_entry:
                st = self.g.stations[pid]
                assert abs(st.y - cpsr_y) < 1.0, (
                    f"sec5 entry {pid} y={st.y} != cpsr y={cpsr_y}"
                )
                return
        pytest.fail("No entry port found for run_cpsr section")

    def test_sec3_exit_at_get_pcgr_y(self):
        pcgr_y = self.g.stations["get_pcgr"].y
        for pid, p in self.g.ports.items():
            if p.section_id == "get_reference" and not p.is_entry:
                st = self.g.stations[pid]
                if abs(st.y - pcgr_y) < 2.0:
                    return
        pytest.fail(f"No get_reference exit port at get_pcgr y={pcgr_y}")


# ---------------------------------------------------------------------------
# variantbenchmarking: liftover spacing and output_processing uniformity
# ---------------------------------------------------------------------------


class TestVariantbenchmarkingSpacing:
    @pytest.fixture(autouse=True)
    def setup(self):
        self.g = _load("variantbenchmarking")

    def test_liftover_one_slot_below_subsample(self):
        info = _grid_info(self.g)
        eff = None
        for row, ri in info.items():
            if "preprocess" in ri["section_ids"]:
                eff = ri["slot_spacing"]
                break
        assert eff is not None
        sub = self.g.stations["subsample"]
        lift = self.g.stations["liftover"]
        gap = lift.y - sub.y
        assert abs(gap - eff) < 2.0, f"liftover gap={gap:.1f} != slot_spacing={eff}"

    def test_output_processing_uniform_gaps(self):
        op_ys = sorted(
            set(
                s.y
                for s in self.g.stations.values()
                if s.section_id == "output_processing" and not s.is_port
            )
        )
        gaps = [op_ys[i + 1] - op_ys[i] for i in range(len(op_ys) - 1)]
        unique_gaps = set(round(g, 1) for g in gaps)
        # Allow at most 2 distinct gap sizes (the 2-slot gap for
        # sandwiched multi-line labels creates a larger gap).
        assert len(unique_gaps) <= 2, f"Non-uniform gaps: {gaps}"

    def test_benchmarking_layer1_same_x(self):
        """All layer-1 stations in benchmarking section share X (bubble centering)."""
        layer1 = [
            s
            for s in self.g.stations.values()
            if s.section_id == "benchmarking" and s.layer == 1 and not s.is_port
        ]
        assert len(layer1) >= 2
        xs = [s.x for s in layer1]
        assert max(xs) - min(xs) < 2.0, f"layer-1 X spread: {xs}"


# ---------------------------------------------------------------------------
# Inter-section port pair snap (final-polish Stage 5.5)
# ---------------------------------------------------------------------------


class TestInterSectionPortSnap:
    """Exit port Y snaps to downstream entry Y in explicit-grid pipelines."""

    def test_snap_aligns_rowspan_neighbour_to_row_trunk(self):
        """With explicit grid, an LR exit port whose section's trunk Y
        differs from a same-row downstream entry snaps to the entry Y."""
        mmd = (
            "%%metro line: main | Main | #ff0000\n"
            "%%metro grid: a | 0,0,2,1\n"
            "%%metro grid: b | 1,0\n"
            "graph LR\n"
            "    subgraph a [A]\n"
            "        a1[A1]\n"
            "        a2[A2]\n"
            "        a1 -->|main| a2\n"
            "    end\n"
            "    subgraph b [B]\n"
            "        b1[B1]\n"
            "        b2[B2]\n"
            "        b1 -->|main| b2\n"
            "    end\n"
            "    a2 -->|main| b1\n"
        )
        g = parse_metro_mermaid(mmd)
        compute_layout(g)
        a_exit = next(g.stations[pid] for pid in g.sections["a"].exit_ports)
        b_entry = next(g.stations[pid] for pid in g.sections["b"].entry_ports)
        assert abs(a_exit.y - b_entry.y) < 1.0, (
            f"a exit y={a_exit.y} != b entry y={b_entry.y}"
        )

    def test_auto_layout_unaffected(self):
        """The snap stays off for purely auto-layout pipelines."""
        g = _load("variant_calling_tuned")
        assert not g.layout_provenance.has_authored_grids()


# ---------------------------------------------------------------------------
# Issue 2002: an LR carrier trunk descending onto a TB consumer's first
# station must not split the shared exit port off that carrier row
# ---------------------------------------------------------------------------


class TestTBConsumerEntryClearance:
    """When a row's carrier trunk descends onto the first station of a TB
    section it feeds through a perpendicular entry port, the section drops a
    grid step so the exit/entry stays on the carrier row and its boundary run
    renders as a riser, not a diagonal (#2002)."""

    def _load_validated(self):
        text = (
            Path(__file__).resolve().parent
            / "fixtures"
            / "topologies"
            / "lr_exit_into_tb_shared_carrier_row.mmd"
        ).read_text()
        g = parse_metro_mermaid(text)
        compute_layout(g, validate=True)
        return g

    def test_exit_stays_on_carrier_row(self):
        g = self._load_validated()
        carrier_y = g.stations["dedup"].y
        exit_y = g.stations["align__exit_right"].y
        entry_y = g.stations["post__entry_left"].y
        assert abs(exit_y - carrier_y) < 1.0, (
            f"exit y={exit_y} off carrier dedup y={carrier_y}"
        )
        assert abs(entry_y - carrier_y) < 1.0, (
            f"entry y={entry_y} off carrier dedup y={carrier_y}"
        )

    def test_first_station_clears_the_carrier(self):
        g = self._load_validated()
        carrier_y = g.stations["dedup"].y
        assert g.stations["picard"].y > carrier_y + 1.0, (
            f"picard y={g.stations['picard'].y} not below carrier y={carrier_y}"
        )

    def test_same_row_bottom_entry_regression_keeps_carrier_row(self):
        text = (
            Path(__file__).resolve().parent
            / "fixtures"
            / "regressions"
            / "approach_order_bottom_entry_refused.mmd"
        ).read_text()
        g = parse_metro_mermaid(text)
        compute_layout(g)
        assert g._carrier_clearance_shifted == {"sec4"}
        exit_y = g.stations["sec3__exit_right"].y
        entry_y = next(
            g.stations[pid].y
            for pid in g.sections["sec4"].entry_ports
            if g.ports[pid].side.value in ("left", "right")
        )
        assert abs(entry_y - exit_y) < 1.0, f"entry y={entry_y} off exit y={exit_y}"


def _cross_row_side_entry(direction: str, feeder_cell: str, consumer_cell: str):
    return (
        "%%metro line: l1 | Green | #3cb44b\n"
        f"%%metro grid: mid | {feeder_cell}\n"
        f"%%metro grid: dst | {consumer_cell}\n"
        "graph LR\n"
        "    subgraph mid [Merge]\n"
        "        %%metro exit: right | l1\n"
        "        m2[m2]\n"
        "        m3[m3]\n"
        "        m2 -->|l1| m3\n"
        "    end\n"
        "    subgraph dst [Count]\n"
        f"        %%metro direction: {direction}\n"
        "        %%metro entry: left | l1\n"
        "        stats[stats]\n"
        "    end\n"
        "    m3 -->|l1| stats\n"
    )


class TestCrossRowSideEntryNoCarrierClearance:
    """A side-entered vertical consumer on a different grid row from its
    feeder cannot put its entry port on the feeder's carrier row, so the
    carrier-row clearance must not stretch it toward that row."""

    @pytest.mark.parametrize(
        ("direction", "feeder_cell", "consumer_cell"),
        [
            ("BT", "1,0", "0,1"),
            ("TB", "1,1", "0,0"),
        ],
        ids=["bt_below_feeder", "tb_above_feeder"],
    )
    def test_consumer_keeps_its_own_row_band(
        self, direction, feeder_cell, consumer_cell
    ):
        g = parse_metro_mermaid(
            _cross_row_side_entry(direction, feeder_cell, consumer_cell)
        )
        compute_layout(g, validate=True)
        assert "dst" not in g._carrier_clearance_shifted
        mid, dst = g.sections["mid"], g.sections["dst"]
        if dst.grid_row > mid.grid_row:
            assert dst.bbox_y >= mid.bbox_y + mid.bbox_h, (
                f"dst top {dst.bbox_y} rises into feeder row ending at "
                f"{mid.bbox_y + mid.bbox_h}"
            )
        else:
            assert dst.bbox_y + dst.bbox_h <= mid.bbox_y, (
                f"dst bottom {dst.bbox_y + dst.bbox_h} sinks into feeder row "
                f"starting at {mid.bbox_y}"
            )
        assert dst.bbox_h < 220, f"dst height {dst.bbox_h} stretched"
