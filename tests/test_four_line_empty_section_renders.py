"""Two four-line maps with an empty section render."""

from __future__ import annotations

import warnings

import pytest

from nf_metro.api import render_string

FOUR_LINE_MAPS = {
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


@pytest.mark.parametrize("name", sorted(FOUR_LINE_MAPS))
def test_a_four_line_map_with_an_empty_section_renders(name: str) -> None:
    assert _render(FOUR_LINE_MAPS[name]).lstrip().startswith("<")
