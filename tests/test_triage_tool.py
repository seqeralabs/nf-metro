"""Guards for the layout-invariant triage tool (``nf-metro-layout-triage``).

The tool must read both corpus-sweep failures and per-test failures, and its
finder registry keys must track the live invariant names in
``test_layout_invariants.py``: a key naming a removed/renamed test is dead
code that can never visualise the invariant that actually reds CI. The
rendered-label box must also land on the drawn ``<text>`` glyph rather than
the engine's logical label coordinates.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_BUILD_REVIEW = (
    _REPO_ROOT / ".claude" / "skills" / "nf-metro-layout-triage" / "build_review.py"
)
_INVARIANTS_SRC = _REPO_ROOT / "tests" / "test_layout_invariants.py"


def _load_build_review():
    assert _BUILD_REVIEW.is_file(), f"triage tool missing at {_BUILD_REVIEW}"
    spec = importlib.util.spec_from_file_location("triage_build_review", _BUILD_REVIEW)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_finder_registry_keys_are_live_invariants():
    br = _load_build_review()
    suite_src = _INVARIANTS_SRC.read_text()
    stale = [key for key in br.INVARIANT_FINDERS if f"def {key}(" not in suite_src]
    assert not stale, (
        "triage finder registry names tests that no longer exist in "
        f"test_layout_invariants.py: {stale}"
    )


def test_rendered_label_box_uses_drawn_glyph_coords():
    br = _load_build_review()
    svg = (
        '<svg><text x="932.5" y="135.0" font-size="13.0" text-anchor="middle" '
        'dominant-baseline="hanging" data-station-id="star" '
        'class="nf-metro-station-label">STAR</text></svg>'
    )
    box = br._rendered_label_box(svg, "star")
    assert box is not None
    left, top, width, height = box
    # middle anchor centres the glyph on x; hanging baseline tops it at y.
    assert left + width / 2 == pytest.approx(932.5, abs=0.5)
    assert top == pytest.approx(135.0, abs=0.5)
    assert width > 0 and height > 0
    assert br._rendered_label_box(svg, "nonexistent") is None


def test_label_violator_overlay_marks_glyph_and_expected_marker():
    br = _load_build_review()
    svg = (
        '<svg><text x="960.0" y="135.0" font-size="13.0" text-anchor="middle" '
        'dominant-baseline="hanging" data-station-id="star" '
        'class="nf-metro-station-label">STAR</text></svg>'
    )
    violator = {
        "kind": "label",
        "station_id": "star",
        "expected_x": 932.5,
        "label_x": 960.0,
    }
    annotated, count = br.annotate_svg(svg, [violator])
    assert count == 1
    assert "<rect" in annotated
    # The expected-marker tick is drawn at the station marker X, not label.x.
    assert 'x1="932.5"' in annotated


def test_fail_list_reads_corpus_sweep_failures():
    br = _load_build_review()
    log = """
_____________ test_corpus_map[examples/topologies/fan.mmd] _____________
2 corpus check(s) failed on examples/topologies/fan.mmd:

test_layout_invariants::test_symfan_pairs_share_y
    AssertionError: fan pair off by 3px

test_svg_paths::test_paths_closed
    AssertionError: open path

test_layout_invariants::test_no_label_overlap
    AssertionError: labels overlap
FAILED tests/test_corpus_sweep.py::test_corpus_map[examples/topologies/fan.mmd]
FAILED tests/test_layout_invariants.py::test_thick_bundle_row_pitch[rnaseq.mmd] - x
"""
    entries = br.parse_fail_list(log)
    assert entries == [
        {
            "invariant": "test_symfan_pairs_share_y",
            "fixture": "examples/topologies/fan.mmd",
            "reason": "AssertionError: fan pair off by 3px",
        },
        {
            "invariant": "test_no_label_overlap",
            "fixture": "examples/topologies/fan.mmd",
            "reason": "AssertionError: labels overlap",
        },
        {
            "invariant": "test_thick_bundle_row_pitch",
            "fixture": "rnaseq.mmd",
            "reason": "x",
        },
    ]


def test_corpus_map_fixture_resolves_from_repo_root():
    br = _load_build_review()
    resolve, fixtures_dir = br.make_resolve_fixture(_REPO_ROOT)
    path = resolve("tests/fixtures/da_pipeline.mmd")
    assert path.is_relative_to(fixtures_dir)


def test_known_failures_come_from_the_corpus_registry():
    br = _load_build_review()
    known = br.collect_known_failures(_REPO_ROOT)
    assert {
        "invariant": "test_bypass_v_has_horizontal_segment",
        "fixture": "examples/topologies/sectionless_skip_over_two_markers.mmd",
    } in [{k: e[k] for k in ("invariant", "fixture")} for e in known]
    assert all(e["reason"] for e in known)
