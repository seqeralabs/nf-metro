"""Drawn record runs keep their clearance off boxes and headers.

``check_record_run_clearance`` measures the final polylines against the
settled section boxes and header keepouts with its own arithmetic, so a record
that seats a run too close cannot vouch for itself.  The guard runs in every
render, so every corpus map that draws passes it; these tests show it is not
vacuous.
"""

from __future__ import annotations

import re
import warnings
from pathlib import Path

import pytest

import nf_metro.layout.corridor_order as corridor_order
from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout.constants import INTER_ROW_EDGE_CLEARANCE
from nf_metro.layout.phases.guards import FoldThresholdError
from nf_metro.layout.routing.invariants import (
    RecordRunClearanceError,
    check_record_run_clearance,
)
from nf_metro.render.svg import build_render_plan

ROOT = Path(__file__).resolve().parent.parent

# The maps on which a record hug planted at 2 px drew without any other abort.
HUG_PLANT_MAPS = (
    ROOT / "examples" / "genomeassembly.mmd",
    ROOT / "tests" / "fixtures" / "regressions" / "approach_order_tied_risers.mmd",
    ROOT / "examples" / "topologies" / "convergence_fold_diamond.mmd",
    ROOT / "examples" / "topologies" / "dogleg_exempt_distinct.mmd",
    ROOT / "examples" / "topologies" / "merge_trunk_out_of_range_section.mmd",
    ROOT / "examples" / "topologies" / "fan_in_merge.mmd",
)


def _plan(path: Path):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
        return build_render_plan(graph, resolve_theme(graph))


@pytest.mark.parametrize("path", HUG_PLANT_MAPS, ids=lambda path: path.stem)
def test_a_record_seated_against_a_box_aborts_the_render(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _plan(path)
    monkeypatch.setattr(corridor_order, "EDGE_TO_BUNDLE_CLEARANCE", 2.0)
    monkeypatch.setattr(corridor_order, "hug_clearance", lambda _axis, _c: 2.0)
    with pytest.raises((RecordRunClearanceError, FoldThresholdError)) as raised:
        _plan(path)
    # A map with a fold threshold reports the abort as the threshold's fault.
    cause = raised.value
    if isinstance(cause, FoldThresholdError):
        cause = cause.__cause__
    assert isinstance(cause, RecordRunClearanceError)
    assert re.search(r"short of (16|26)px", str(cause))


def test_a_run_moved_toward_a_foreign_box_is_reported() -> None:
    """``convergence_fold_diamond``'s record run under Branch Right clears that
    box by exactly the row clearance; one pixel closer is reported, against
    that box and no other."""
    plan = _plan(ROOT / "examples" / "topologies" / "convergence_fold_diamond.mmd")
    graph = plan.graph
    keepouts = {sid: item.keepout for sid, item in plan.header_placements.items()}
    polylines = [list(points) for points in plan.route_polylines]
    assert not check_record_run_clearance(graph, plan.routes, polylines, keepouts)

    box = graph.sections["branch_right"]
    bottom = box.bbox_y + box.bbox_h
    (index, seg) = next(
        (index, seg)
        for index, points in enumerate(polylines)
        for seg, ((x0, y0), (x1, y1)) in enumerate(zip(points, points[1:]))
        if y0 == y1
        and min(x0, x1) < box.bbox_x + box.bbox_w
        and max(x0, x1) > box.bbox_x
        and y0 - bottom == pytest.approx(INTER_ROW_EDGE_CLEARANCE)
    )
    (x0, y0), (x1, y1) = polylines[index][seg : seg + 2]
    polylines[index][seg : seg + 2] = [(x0, y0 - 1.0), (x1, y1 - 1.0)]

    found = check_record_run_clearance(graph, plan.routes, polylines, keepouts)
    assert [(item.section_id, item.keepout, item.limit) for item in found] == [
        ("branch_right", "box", INTER_ROW_EDGE_CLEARANCE)
    ]
    assert found[0].distance == pytest.approx(INTER_ROW_EDGE_CLEARANCE - 1.0)
