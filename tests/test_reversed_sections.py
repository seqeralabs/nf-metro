"""The set of reversed sections across the example corpus is locked.

``detect_reversed_sections`` decides which sections deliver their bundle in
reversed lane order; routing and its invariant checker both read it.  The
snapshot in ``tests/data/reversed_sections_snapshot.json`` records the set for
every fixture under ``examples/`` and ``examples/topologies/``, so a change to
the detector or to the layout feeding it shows up as a named fixture whose set
moved.

Regenerate after an intended change with ``python tests/test_reversed_sections.py``.
"""

from __future__ import annotations

import json
import warnings
from pathlib import Path

from corpus_sweep import corpus_check, corpus_layout

from nf_metro.layout.engine import compute_layout
from nf_metro.layout.routing.reversal import detect_reversed_sections
from nf_metro.parser.mermaid import parse_metro_mermaid_file

EXAMPLES_DIR = Path(__file__).parent.parent / "examples"
SNAPSHOT_PATH = Path(__file__).parent / "data" / "reversed_sections_snapshot.json"


def _fixture_path(key: str) -> Path:
    return EXAMPLES_DIR / f"{key}.mmd"


def _reversed_sections(path: Path) -> list[str]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = parse_metro_mermaid_file(path, max_station_columns=15)
        compute_layout(graph)
    return sorted(detect_reversed_sections(graph))


SNAPSHOT: dict[str, list[str]] = json.loads(SNAPSHOT_PATH.read_text())


@corpus_check(sorted(SNAPSHOT), path_of=_fixture_path)
def test_reversed_sections_match_snapshot(key: str) -> None:
    graph = corpus_layout(_fixture_path(key), 15)
    assert sorted(detect_reversed_sections(graph)) == SNAPSHOT[key]


if __name__ == "__main__":
    paths = sorted(EXAMPLES_DIR.glob("*.mmd")) + sorted(
        (EXAMPLES_DIR / "topologies").glob("*.mmd")
    )
    fresh = {
        (f"topologies/{p.stem}" if p.parent.name == "topologies" else p.stem): (
            _reversed_sections(p)
        )
        for p in paths
    }
    SNAPSHOT_PATH.write_text(json.dumps(fresh, indent=1, sort_keys=True) + "\n")
