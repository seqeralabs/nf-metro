"""A merge feeder into a LEFT entry descends on the target's own left (#1825).

Several forking sources to the right of a leftmost-column target converge on its
LEFT entry port, so the parser inserts a merge junction standing in front of that
port.  Each feeder drops in the strip left of the target's box and enters from
there; a descent in the gap right of the box would run its last leg leftward
across the whole interior to reach the port's edge.
"""

from __future__ import annotations

import warnings

from conftest import vertical_legs

from nf_metro.api import prepare_graph
from nf_metro.render.svg import build_render_plan
from nf_metro.themes import resolve_theme

_FIXTURE = """%%metro title: left-entry merge feeder
%%metro line: rib | Ribo | #e6007e
%%metro grid: aln, nvt | 0,0
%%metro grid: orf, psi, te | 0,1
graph LR
    subgraph aln [Alignment]
        umi_dedup[UMI dedup]
    end
    subgraph nvt [Novel]
        stringtie[StringTie]
    end
    subgraph orf [ORF calling]
        star_hybrid[STAR hybrid]
        orf_merge[Merge ORF]
        star_hybrid -->|rib| orf_merge
    end
    subgraph psi [P-site]
        ribowaltz[riboWaltz]
        quantify[Quantify]
        ribowaltz -->|rib| quantify
    end
    subgraph te [TE]
        te_prep[TE prep]
        te_calc[TE calc]
        te_prep -->|rib| te_calc
    end
    umi_dedup -->|rib| star_hybrid
    umi_dedup -->|rib| ribowaltz
    stringtie -->|rib| star_hybrid
    stringtie -->|rib| te_prep
    orf_merge -->|rib| quantify
"""


def test_left_entry_merge_feeder_descends_on_target_left() -> None:
    """The source and the target share a column on two rows, so no order of
    grid gaps says which way the run between their risers travels: the ports
    do, and the feeder drops left of the box it enters."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(_FIXTURE)
        plan = build_render_plan(graph, resolve_theme(graph))
    left = plan.graph.sections["orf"].bbox_x
    feeders = [
        route
        for route in plan.routes
        if route.edge.target.startswith("__merge_orf__entry_left")
    ]
    assert {route.edge.source for route in feeders} == {
        "__junction_aln__exit_right",
        "__junction_nvt__exit_right",
    }
    for route in feeders:
        descent = vertical_legs(route.points)[-1][0]
        assert descent < left, (route.edge.source, route.points)
