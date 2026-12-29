"""A settled re-route that rebuilds exit turns from the prior disposition
renders."""

from __future__ import annotations

import warnings

import pytest

from nf_metro.api import render_string

# The prior-disposition exit-turn rebuild must start from the offsets the
# observation was handed; from offsets the provisional build already moved, the
# re-route differs from the pass it settles.
OFFSET_REBUILD_REPROS = {
    "four_line_bypass": """\
%%metro line: l0 | Assemble | #e6194b
%%metro line: l1 | Polish | #3cb44b
%%metro line: l2 | Stats | #4363d8
%%metro line: l3 | Trim | #f58231
graph LR
    subgraph sec0 [Quant 0]
        s0n1 -->|l2| s0n2
    end
    subgraph sec1 [Filter_Call 1]
        s1n0 -->|l0| s1n1
        s1n2 -->|l0| s1n3
        s1n3 -->|l3| s1n4
    end
    subgraph sec2 [Sort_Polish_Pca 2]
    end
    s0n2 -->|l0,l3| s1n0
    s1n4 -->|l1| s2n0
    s0n1 -->|l1| s1n4
    s0n2 -->|l2| s2n0
""",
    "four_line_reentry": """\
%%metro line: l0 | Assemble | #e6194b
%%metro line: l1 | Polish | #3cb44b
%%metro line: l2 | Stats | #4363d8
%%metro line: l3 | Trim | #f58231
graph LR
    subgraph sec0 [Quant 0]
        s0n0 -->|l1,l2| s0n1
        s0n1 -->|l0,l2| s0n2
        s0n0 -->|l3| s0n2
    end
    subgraph sec1 [Filter_Call 1]
        s1n0 -->|l0| s1n1
        s1n1 -->|l0| s1n2
        s1n2 -->|l0| s1n3
        s1n3 -->|l3| s1n4
        s1n0 -->|l3| s1n3
    end
    subgraph sec2 [Sort_Polish_Pca 2]
    end
    s0n2 -->|l0,l3| s1n0
    s1n4 -->|l0,l3| s2n0
    s1n1 -->|l0| s2n1
    s0n1 -->|l1| s1n4
    s0n2 -->|l2| s2n0
    s0n2 -->|l3| s2n1
""",
}


def _render(text: str) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return render_string(text)


@pytest.mark.parametrize("name", sorted(OFFSET_REBUILD_REPROS))
def test_a_prior_disposition_rebuild_renders(name: str) -> None:
    assert _render(OFFSET_REBUILD_REPROS[name]).lstrip().startswith("<")
