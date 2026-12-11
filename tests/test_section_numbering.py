"""Tests for connectivity-aware section numbering.

After layout, automatic sections follow connected visual routes.  Parallel
branches complete before their join, while authored numbers stay fixed.
"""

from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree

import pytest
from corpus_sweep import corpus_check, corpus_layout

from nf_metro.api import render_string
from nf_metro.layout.engine import compute_layout
from nf_metro.parser.mermaid import parse_metro_mermaid, parse_metro_mermaid_file
from nf_metro.parser.model import MetroGraph

EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "examples"
FIXTURES = Path(__file__).parent / "fixtures"


@corpus_check(
    sorted(
        path
        for root in (EXAMPLES_DIR, FIXTURES)
        for path in root.rglob("*.mmd")
        if "%%metro number:" in path.read_text(encoding="utf-8")
    )
)
def test_layout_preserves_authored_section_numbers(mmd_path: Path) -> None:
    sections = corpus_layout(mmd_path).sections.values()
    for section in sections:
        if section.number_override is not None:
            assert section.number == section.number_override, section.id


def _load(name: str) -> MetroGraph:
    """Parse and lay out an example pipeline."""
    text = (EXAMPLES_DIR / f"{name}.mmd").read_text()
    g = parse_metro_mermaid(text)
    compute_layout(g)
    return g


def _ordered_section_ids(graph: MetroGraph, *, row: int | None = None) -> list[str]:
    return [
        section.id
        for section in sorted(
            (
                section
                for section in graph.sections.values()
                if row is None or section.grid_row == row
            ),
            key=lambda section: section.number,
        )
    ]


def _badge_texts(svg: ElementTree.Element) -> dict[str, str]:
    return {
        section_id: element.text or ""
        for element in svg.iter()
        if (section_id := element.get("data-section-id")) is not None
        and element.tag.endswith("}text")
        and "nf-metro-section-label" not in (element.get("class") or "").split()
    }


# Module-scoped fixtures to avoid redundant compute_layout calls.


@pytest.fixture(scope="module")
def variantprioritization():
    return _load("variantprioritization")


@pytest.fixture(scope="module")
def rnaseq_auto():
    return _load("rnaseq_auto")


@pytest.fixture(scope="module")
def longread_variant_calling():
    return _load("longread_variant_calling")


@pytest.fixture(scope="module")
def leftward_bypass():
    return _load("topologies/bypass_left_entry_from_right")


@pytest.fixture(scope="module")
def asymmetric_tree():
    return _load("topologies/asymmetric_tree")


class TestSectionNumberingOrder:
    """Automatic numbers should follow connected visual routes."""

    def test_numbers_are_sequential(self, variantprioritization):
        """Section numbers should be 1..N with no gaps."""
        numbers = sorted(s.number for s in variantprioritization.sections.values())
        assert numbers == list(range(1, len(variantprioritization.sections) + 1))

    @staticmethod
    @corpus_check(sorted(EXAMPLES_DIR.rglob("*.mmd")))
    def test_all_examples_sequential_with_only_cross_row_route_returns(mmd_path):
        """Backward edges should only rejoin a completed route from another row."""
        if not parse_metro_mermaid_file(mmd_path).sections:
            pytest.skip("no sections to number")
        g = corpus_layout(mmd_path)
        drawn = {sid for sid, s in g.sections.items() if s.draws_box}
        numbers = sorted(g.sections[sid].number for sid in drawn)
        assert numbers == list(range(1, len(drawn) + 1)), (
            f"{mmd_path.name}: section numbers not sequential: {numbers}"
        )
        section_edges = {
            (source, target)
            for source, target in (
                g.section_dag.section_edges if g.section_dag else set()
            )
            if source in drawn and target in drawn
        }

        def lane(sid: str) -> int:
            return g.sections[sid].grid_row

        for source, target in section_edges:
            if g.sections[source].number < g.sections[target].number:
                continue
            earlier_predecessors = [
                predecessor
                for predecessor, candidate in section_edges
                if candidate == target
                and g.sections[predecessor].number < g.sections[target].number
            ]
            assert lane(source) != lane(target)
            assert any(
                lane(predecessor) == lane(target)
                for predecessor in earlier_predecessors
            ), (
                f"{mmd_path.name}: {source!r} rejoins {target!r} without an "
                "earlier predecessor continuing along the target row"
            )

    def test_connected_routes_precede_secondary_inputs(self, variantprioritization):
        assert _ordered_section_ids(variantprioritization) == [
            "preprocessing",
            "format_files",
            "get_reference",
            "run_cpsr",
            "run_pcgr",
        ]

    def test_longread_primary_route_precedes_secondary_inputs(
        self, longread_variant_calling
    ):
        assert _ordered_section_ids(longread_variant_calling) == [
            "preprocessing",
            "small_variants",
            "phasing",
            "structural_variants",
            "jointcalling",
            "annotation",
            "cnv_calling",
            "tr_calling",
            "reports",
        ]

    def test_connected_flow_precedes_a_disconnected_rowmate(self, leftward_bypass):
        assert _ordered_section_ids(leftward_bypass, row=0) == [
            "source",
            "target",
            "blocker",
        ]

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            (
                "guide/03_fan_out",
                [
                    "preprocessing",
                    "wgs_analysis",
                    "wes_analysis",
                    "panel_analysis",
                    "annotation",
                ],
            ),
            (
                "guide/04_directions",
                [
                    "preprocessing",
                    "rna_analysis",
                    "dna_analysis",
                    "postprocessing",
                    "reporting",
                ],
            ),
            (
                "rnaseq_auto",
                [
                    "preprocessing",
                    "genome_align",
                    "pseudo_align",
                    "postprocessing",
                    "qc_report",
                ],
            ),
            (
                "topologies/around_below_ep_col_gt0",
                ["source", "middle", "target"],
            ),
            (
                "topologies/around_section_below",
                ["source", "middle", "target"],
            ),
            (
                "topologies/corridor_narrow_gap_fallback",
                ["source", "tall", "target"],
            ),
            (
                "topologies/bottom_row_climb_clear_corridor",
                ["feed", "mid_a", "mid_b", "dest", "low"],
            ),
            (
                "topologies/convergence_stacked_sink",
                ["prep", "align", "dedup", "aux", "repeats", "merge_pt", "report"],
            ),
            (
                "topologies/junction_entry_align",
                ["pre", "src", "dst_a", "dst_b", "beta_extra_1", "beta_extra_2"],
            ),
            (
                "topologies/merge_trunk_over_low_section",
                ["ingest", "tall", "proc2", "collect", "sub"],
            ),
        ],
    )
    def test_reviewed_render_order(self, name, expected):
        graph = _load(name)
        assert _ordered_section_ids(graph) == expected

    @pytest.mark.parametrize("rail_mode", [False, True], ids=["default", "rails"])
    @pytest.mark.parametrize(
        ("position", "number", "expected"),
        [
            ("first", 0, {"first": 0, "second": 1, "third": 2}),
            ("first", 3, {"first": 3, "second": 1, "third": 2}),
            ("second", 7, {"first": 1, "second": 7, "third": 2}),
        ],
    )
    def test_authored_number_is_reserved_while_automatic_numbers_fill_gaps(
        self, rail_mode: bool, position: str, number: int, expected: dict[str, int]
    ) -> None:
        text = (FIXTURES / "rail_section_badge_overrides.mmd").read_text()
        text = text.replace("        %%metro number: 3\n", "")
        heading = f"    subgraph {position} [{position.title()}]\n"
        text = text.replace(heading, f"{heading}        %%metro number: {number}\n")
        if not rail_mode:
            text = text.replace("%%metro line_spread: rails\n", "")
        graph = parse_metro_mermaid(text)
        compute_layout(graph)
        assert {
            sid: section.number for sid, section in graph.sections.items()
        } == expected
        svg = ElementTree.fromstring(render_string(text))
        assert _badge_texts(svg) == {
            sid: str(value) for sid, value in expected.items() if value
        }

        if rail_mode:
            # Force a grid tie so repeat layouts must use declaration order.
            for section in graph.sections.values():
                section.grid_row = section.grid_col = 0
            compute_layout(graph)
            section_tops = [section.bbox_y for section in graph.sections.values()]
            assert section_tops == sorted(section_tops)
            compute_layout(graph)
            assert [s.bbox_y for s in graph.sections.values()] == section_tops

    @pytest.mark.parametrize(
        ("override", "expected"),
        [
            ("", {"alpha": "1", "beta": "2", "gamma": "3"}),
            ("        %%metro number: 2\n", {"alpha": "2", "beta": "1", "gamma": "3"}),
        ],
        ids=["automatic", "authored"],
    )
    def test_rail_badges_follow_panel_order(
        self, override: str, expected: dict[str, str]
    ) -> None:
        text = f"""%%metro line: main | Main | #1f77b4
graph LR
    subgraph gamma [Gamma]
        c[C]
    end
    subgraph alpha [Alpha]
{override}        a[A]
    end
    subgraph beta [Beta]
        b[B]
    end
    a -->|main| b
    b -->|main| c
"""
        rail_text = "%%metro line_spread: rails\n" + text
        rail_graph = parse_metro_mermaid(rail_text)
        compute_layout(rail_graph)
        rail_panels = sorted(rail_graph.sections.values(), key=lambda s: s.bbox_y)
        assert [section.id for section in rail_panels] == ["alpha", "beta", "gamma"]
        assert _badge_texts(ElementTree.fromstring(render_string(text))) == expected
        assert (
            _badge_texts(ElementTree.fromstring(render_string(rail_text))) == expected
        )

    def test_fold_return_row_numbered_after_forward_row(self, rnaseq_auto):
        """RL sections after a fold should have higher numbers than all
        LR sections in the preceding sweep."""
        lr_nums = [
            s.number
            for s in rnaseq_auto.sections.values()
            if s.direction in ("LR", "TB")
        ]
        rl_nums = [
            s.number for s in rnaseq_auto.sections.values() if s.direction == "RL"
        ]
        if lr_nums and rl_nums:
            assert min(rl_nums) > max(lr_nums), (
                f"RL sections {rl_nums} should all be > LR/TB sections {lr_nums}"
            )

    def test_asymmetric_top_row_sequential(self, asymmetric_tree):
        top_row = sorted(
            (s for s in asymmetric_tree.sections.values() if s.grid_row == 0),
            key=lambda s: s.grid_col,
        )
        nums = [s.number for s in top_row]
        for i in range(len(nums) - 1):
            assert nums[i] < nums[i + 1], f"Top row numbers not increasing: {nums}"

    def test_authored_number_zero_disables_section_number(self):
        text = (FIXTURES / "section_number_zero.mmd").read_text()
        graph = parse_metro_mermaid(text)
        compute_layout(graph)

        assert graph.sections["first"].number == 0
        assert graph.sections["first"].number_override == 0
        assert graph.sections["second"].number == 1
        assert graph.sections["third"].number == 0
        assert graph.sections["fourth"].number == 2


def test_zero_section_number_overrides_never_conflict(recwarn):
    text = (
        "graph LR\n"
        "    subgraph one [One]\n"
        "        %%metro number: 1\n"
        "        a[A]\n"
        "    end\n"
        "    subgraph zero_a [ZeroA]\n"
        "        %%metro number: 0\n"
        "        b[B]\n"
        "    end\n"
        "    subgraph zero_b [ZeroB]\n"
        "        %%metro number: 0\n"
        "        c[C]\n"
        "    end\n"
        "    subgraph auto [Auto]\n"
        "        d[D]\n"
        "    end\n"
    )
    graph = parse_metro_mermaid(text)
    compute_layout(graph)
    assert not [w for w in recwarn if "number" in str(w.message)]
    numbers = {sid: s.number for sid, s in graph.sections.items()}
    assert numbers == {"one": 1, "zero_a": 0, "zero_b": 0, "auto": 2}


def test_number_zero_section_draws_no_badge_while_numbered_sections_do():
    svg = ElementTree.fromstring(
        render_string((FIXTURES / "section_number_zero.mmd").read_text())
    )
    circles = {
        element.get("data-section-id")
        for element in svg.iter()
        if element.tag.endswith("}circle")
        and "nf-metro-section-num-circle" in (element.get("class") or "").split()
    }

    assert circles == {"second", "fourth"}
    assert _badge_texts(svg) == {"second": "1", "fourth": "2"}
