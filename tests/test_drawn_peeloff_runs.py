"""The corridor runs of a bundle, as drawn: the riser each line peels off on,
the track each trunk takes in a shared band, and the lane each feed holds."""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any

import pytest
from conftest import curve_abort_softened, is_curve_abort_fixture

from nf_metro.api import RenderConfig, prepare_graph, render_graph_result, resolve_theme
from nf_metro.layout.constants import COORD_TOLERANCE
from nf_metro.layout.routing.common import RoutedPath, port_peeloff_tail

ROOT = Path(__file__).resolve().parents[1]

EdgeKey = tuple[str, str, str]

# Two feeds of l1 reach sec3's bottom entry, one from sec2 beside l0 and one
# from sec1's junction.
SAME_LINE_FEEDS = """\
%%metro title: Fuzz 8400125
%%metro line: l0 | Markdup_Cluster | #e6194b
%%metro line: l1 | Fastqc | #3cb44b

graph LR
    subgraph sec1 [Count 1]
        %%metro direction: TB
        s1n0[filter]
    end
    subgraph sec2 [Classify 2]
        s2n0[trim_call]
        s2n1[filter]
        s2n2[POLISH]
        s2n3[report_trim]
        s2n4[bin_cluster_sort]
        s2n0 -->|l0,l1| s2n1
        s2n1 -->|l0| s2n3
        s2n3 -->|l0,l1| s2n4
        s2n1 -->|l1| s2n2
        s2n2 -->|l1| s2n3
    end
    subgraph sec3 [Summarise 3]
        %%metro direction: BT
        s3n0[gather]
        s3n1[summarise]
        s3n2[polish_polish]
        s3n0 -->|l0| s3n2
        s3n1 -->|l1| s3n2
    end
    subgraph sec4 [Assemble 4]
        %%metro direction: TB
        s4n0[bam]
        s4n1[cluster]
        s4n0 -->|l0| s4n1
    end
    s2n4 -->|l0| s3n0
    s3n2 -->|l0| s4n0
    s1n0 -->|l1| s2n0
    s2n0 -->|l1| s3n1
    s1n0 -->|l1| s3n1
"""

# l0, l1 and l2 leave sec1 as one bundle into sec2's top entry.
TOP_ENTRY_BUNDLE = """\
%%metro title: Fuzz 8402588
%%metro style: seqera
%%metro line: l0 | Count | #e6194b
%%metro line: l1 | Polish | #3cb44b
%%metro line: l2 | Bam | #4363d8
%%metro line: l3 | Call_Classify | #f58231
%%metro line: l4 | Markdup | #911eb4

graph LR
    subgraph sec0 [Bin 0]
        s0n0[pca]
        s0n1[call]
        s0n0 -->|l0,l1,l2| s0n1
    end
    subgraph sec1 [Export 1]
        s1n0[vcf]
        s1n1[polish_qc]
        s1n2[stats_classify]
        s1n0 -->|l0,l2,l4| s1n1
        s1n1 -->|l0,l2,l4| s1n2
    end
    subgraph sec2 [Qc_Summarise_Summarise 2]
        %%metro entry: top | l0, l1, l2, l3, l4
        s2n0[cluster]
        s2n1[CLASSIFY]
        s2n2[cluster]
        s2n3[classify_vcf]
        s2n0 -->|l0,l1,l2| s2n1
        s2n1 -->|l0| s2n3
        s2n1 -->|l1,l4| s2n2
        s2n2 -->|l1,l4| s2n3
    end
    s0n1 -->|l0,l2| s1n0
    s1n2 -->|l0,l1,l2| s2n0
    s0n1 -->|l1| s1n2
    s0n1 -->|l3| s2n3
    s1n2 -->|l4| s2n1
"""


def _map_path(source: str, tmp_path: Path) -> Path:
    """*source* written out as a map."""
    path = tmp_path / "map.mmd"
    path.write_text(source)
    return path


def _edge_key(route: RoutedPath) -> EdgeKey:
    return route.edge.source, route.edge.target, route.line_id


def _drawn(path: Path) -> dict[EdgeKey, Any]:
    """Every drawn route of *path*, by edge."""
    with warnings.catch_warnings(), curve_abort_softened(is_curve_abort_fixture(path)):
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
        plan = render_graph_result(
            graph, resolve_theme(graph, mode=None), RenderConfig()
        ).plan
    return {_edge_key(route): route for route in plan.routes}


@pytest.mark.parametrize(
    ("relative_path", "expected"),
    [
        (
            "examples/topologies/fan_over_top_reach_order.mmd",
            {
                ("__junction_a__exit_right", "c__entry_right", "l1"): 690.0,
                ("b__exit_right", "c__entry_right", "l2"): 686.0,
            },
        ),
        (
            "tests/fixtures/curve_invariant_repros/fan_over_top_flow_feeder.mmd",
            {
                ("__junction_sec1__exit_right", "sec3__entry_right", "l1"): 1390.0,
                ("sec2__exit_right", "sec3__entry_right", "l2"): 1386.0,
            },
        ),
        (
            "tests/fixtures/curve_invariant_repros/inter_row_corridor_overflow.mmd",
            {
                ("__junction_primary__exit_right", "calling__entry_left", "la"): 34.0,
                ("__junction_primary__exit_right", "calling__entry_left", "lc"): 30.0,
            },
        ),
        (
            "tests/fixtures/regressions/riboseq_row_trunk_subrun.mmd",
            {
                (
                    "__junction_alignment__exit_right",
                    "orf_calling__entry_left",
                    "riboseq",
                ): 34.0,
                (
                    "__junction_alignment__exit_right",
                    "orf_calling__entry_left",
                    "tiseq",
                ): 30.0,
            },
        ),
    ],
)
def test_peeloff_riser_is_drawn_on_its_seat(
    relative_path: str, expected: dict[EdgeKey, float]
) -> None:
    drawn = _drawn(ROOT / relative_path)

    assert {key: port_peeloff_tail(drawn[key]).peel_x for key in expected} == expected


@pytest.mark.parametrize(
    ("relative_path", "expected"),
    [
        (
            "examples/topologies/inter_row_exempt_band_order.mmd",
            {
                ("lvl__exit_right", "report__entry_left", "riboseq"): 213.0,
                ("src__exit_right", "model__entry_left", "rnaseq"): 201.0,
            },
        ),
        (
            "examples/topologies/reversed_section_junction_reseat.mmd",
            {
                ("__junction_collate__exit_left", "report_a__entry_bottom", "a"): 200.0,
                ("__junction_collate__exit_left", "report_b__entry_top", "b"): 196.0,
            },
        ),
    ],
    ids=["inter_row_exempt", "reversed_section"],
)
def test_trunk_is_drawn_on_its_band_track(
    relative_path: str, expected: dict[EdgeKey, float]
) -> None:
    """Two trunks share one row-gap band, each on its own track."""
    drawn = _drawn(ROOT / relative_path)

    assert {key: drawn[key].points[2][1] for key in expected} == expected


def test_feeds_of_one_line_into_a_perpendicular_entry_share_its_lane(
    tmp_path: Path,
) -> None:
    """Each feed of l1 into sec3's bottom entry runs its corridor leg on the lane
    l1 holds at the port, so the line is drawn once under the section."""
    drawn = _drawn(_map_path(SAME_LINE_FEEDS, tmp_path))
    legs = {
        source: route.points[-2][1]
        for (source, target, line), route in drawn.items()
        if (target, line) == ("sec3__entry_bottom", "l1")
    }
    assert set(legs) == {"sec2__exit_right", "__junction_sec1__exit_right"}
    assert max(legs.values()) - min(legs.values()) <= COORD_TOLERANCE, legs


def test_a_top_entry_bundle_keeps_its_lanes(tmp_path: Path) -> None:
    """l0 to l2 enter sec2's top entry as one bundle, each on its own riser,
    corridor track and drop."""
    drawn = _drawn(_map_path(TOP_ENTRY_BUNDLE, tmp_path))
    lanes = {}
    for line in ("l0", "l1", "l2"):
        points = drawn["sec1__exit_right", "sec2__entry_top", line].points
        lanes[line] = (points[1][0], points[2][1], points[3][0])

    assert lanes == {
        "l0": pytest.approx((611.692308, 48.0, 774.584615)),
        "l1": pytest.approx((623.692308, 60.0, 762.584615)),
        "l2": pytest.approx((615.692308, 52.0, 770.584615)),
    }


def test_free_confluence_descent_is_drawn_straight() -> None:
    """``l2`` reaches ``sec2``'s left entry on a straight descent in the gap
    slot the lane plan gives it."""
    drawn = _drawn(ROOT / "tests/fixtures/regressions/cohort_reverse_frame_seating.mmd")
    edge = ("__junction___implicit____exit_right", "sec2__entry_left", "l2")
    points = drawn[edge].points

    assert points[3][0] == pytest.approx(points[4][0])
