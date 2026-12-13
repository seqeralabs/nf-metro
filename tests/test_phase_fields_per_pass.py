"""Each layout pass reads only the marks it wrote itself.

The half-grid and symfan-trunk sets are rebuilt by every pass of
``_compute_section_layout``, and nothing the Stage 4.8 close decides outlives
the graph it ran on.
"""

from __future__ import annotations

import json
import subprocess
import sys
import warnings
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph
from nf_metro.layout import engine
from nf_metro.parser.model import MetroGraph

ROOT = Path(__file__).resolve().parent.parent
RIBOSEQ = ROOT / "examples" / "riboseq_metro.mmd"
NOVEL = ROOT / "tests" / "fixtures" / "topologies" / "novel_transcripts_repro.mmd"


def _layout(path: Path) -> MetroGraph:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return prepare_graph(path.read_text(), source_dir=str(path.parent))


def test_every_pass_opens_with_empty_half_grid_marks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = engine._snap
    opens: list[tuple[int, int]] = []

    def spy(graph: MetroGraph, phase_id: str, *args: object, **kwargs: object):
        if phase_id == "1.1":
            opens.append(
                (len(graph.half_grid_station_ids), len(graph.symfan_trunk_station_ids))
            )
        real(graph, phase_id, *args, **kwargs)

    monkeypatch.setattr(engine, "_snap", spy)
    _layout(RIBOSEQ)

    assert len(opens) > 1
    assert set(opens) == {(0, 0)}


_FRESH = """
import json, sys, warnings
from pathlib import Path
from nf_metro.api import prepare_graph
path = Path(sys.argv[1])
warnings.simplefilter("ignore")
graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
print(json.dumps({sid: [st.x, st.y] for sid, st in graph.stations.items()}))
"""


def test_a_layout_is_unaffected_by_an_earlier_one_in_the_same_process() -> None:
    _layout(RIBOSEQ)
    after = _layout(NOVEL)
    fresh = json.loads(
        subprocess.run(
            [sys.executable, "-c", _FRESH, str(NOVEL)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )

    assert {sid: [st.x, st.y] for sid, st in after.stations.items()} == fresh
