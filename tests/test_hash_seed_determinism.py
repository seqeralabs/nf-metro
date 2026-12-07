"""Identical input must settle and render identically across hash seeds."""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from pathlib import Path

import pytest
from hash_seed_oracle import (
    _freeze_settled_graph,
    observation_differences,
    observe_paths_across_hash_seeds,
)

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.parser.model import MetroGraph
from nf_metro.render import svg as svg_module
from nf_metro.render.raster import svg_to_png
from nf_metro.render.svg import render_svg

ROOT = Path(__file__).resolve().parents[1]
REGRESSIONS = ROOT / "tests" / "fixtures" / "hash_seed_determinism"

FROZEN_SOURCE_SHA256 = {
    "seed_15.mmd": "c0f514bcd7109a8c5b83e8aa1b8964feee5f759b0ffaef0b0d66c0b7f716b49b",
    "seed_41.mmd": "aa7240e9a8bca5309a8435c06eeb3a1fdde4fc5f63a0647866a14a5ac9680a1b",
    "seed_72.mmd": "2aa378b381e1af863cfe82b6b1f492cf28a3899650787430ec00f597138dcc35",
    "seed_77.mmd": "600d869e312cd7afd4f7ccee8cc533f1a81c47f69f4e393d48059c2655fe8397",
}

REPRESENTATIVE_CORPUS = (
    "examples/rnaseq_auto.mmd",
    "examples/variant_calling.mmd",
    "examples/topologies/convergence_fold_diamond.mmd",
    "examples/topologies/fan_in_merge.mmd",
    "examples/topologies/lr_to_tb_top_two_lines.mmd",
    "examples/topologies/packed_cell_cellmate_bypass.mmd",
    "examples/topologies/u_turn_fold.mmd",
    "examples/topologies/wide_fan_out.mmd",
    # Two of the `alt` line's phantom pass-through targets tie on earliest
    # layer; the layout must pick the same one under every hash seed, so this
    # map settles and renders identically here.
    "tests/data/off_track_phantom_tiebreak.mmd",
)


def _assert_identical(paths: tuple[Path, ...]) -> None:
    observations = observe_paths_across_hash_seeds(paths)
    differences = observation_differences(observations)
    assert not differences, json.dumps(differences, indent=2, sort_keys=True)


def test_settled_graph_snapshot_includes_semantic_route_state() -> None:
    field_names = {
        name for name, _value in _freeze_settled_graph(MetroGraph()).values.entries
    }
    assert {"route_topology", "route_resolution", "layout_provenance"} <= field_names
    assert (
        not {
            "_station_lines_cache",
            "_edges_from_cache",
            "_edges_to_cache",
            "_junction_ids_cache",
        }
        & field_names
    )


@pytest.mark.parametrize("name", sorted(FROZEN_SOURCE_SHA256))
def test_frozen_regression_source_bytes(name: str) -> None:
    assert (
        hashlib.sha256((REGRESSIONS / name).read_bytes()).hexdigest()
        == (FROZEN_SOURCE_SHA256[name])
    )


def _path_id(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


@pytest.mark.parametrize(
    "path",
    tuple(REGRESSIONS / name for name in sorted(FROZEN_SOURCE_SHA256))
    + tuple(ROOT / relative_path for relative_path in REPRESENTATIVE_CORPUS),
    ids=_path_id,
)
def test_regressions_and_representative_corpus_are_hash_seed_deterministic(
    path: Path,
) -> None:
    _assert_identical((path,))


EXPECTED_DEFECT_CLASSES = {
    # seed_15: l0 and l2 share one channel, and __junction_s7__exit_left's l2
    # branch pivots off the fork corner its siblings share.
    "seed_15.mmd": (
        "collinear distinct lines",
        "merge fan-out branches split off one fork corner",
    ),
    # seed_41 aborts in the convergence plan (a merge approach emitted with the
    # opposite handedness to the one planned), before any routing guard runs.
    "seed_41.mmd": (),
    # seed_77: two distinct lines run collinear on one shared track and a
    # peel-off bundle braids into its port. Both come from the lane allocation
    # per shared track versus packing, and the gap-slot order.
    "seed_77.mmd": (
        "collinear distinct lines",
        "peel-off bundle braids into port",
    ),
}

EXPECTED_EXCEPTION_SHA256 = {
    "seed_15.mmd": "e9fc7616c106d558cb3820c769cdf81c337935f6845e3d6e48370211708e0b47",
    "seed_41.mmd": "a1a1f25858060fbdcbcd3f5fdd048370b3adb4a64641daeaf38a5dd7ad62cf9b",
    "seed_77.mmd": "93a05ec3b7948b3b3d5da1a1854594dee491482e0ff474567a111a9e65cacdf4",
}


RENDERING_SEEDS = frozenset({"seed_72.mmd"})


def _defect_classes(message: str) -> tuple[str, ...]:
    """The bracketed defect classes a routing-guard abort message enumerates."""
    return tuple(re.findall(r"^\s*\[([^]]+)\]", message, re.MULTILINE))


@pytest.mark.parametrize("name", sorted(FROZEN_SOURCE_SHA256))
def test_seed_render_outcomes_are_stable_across_hash_seeds(name: str) -> None:
    """Each seed's abort names exactly the defect classes frozen for it.

    The classes are frozen by name as well as inside the message digest: a
    digest alone accepts a newly *added* defect as just another expected value,
    which is how a gained defect can ride along invisibly. Naming them makes any
    change to the set legible in the diff and any addition a named failure.
    """
    observations = observe_paths_across_hash_seeds((REGRESSIONS / name,))

    for by_path in observations.values():
        assert list(by_path) == [_path_id(REGRESSIONS / name)]
        observation = by_path[_path_id(REGRESSIONS / name)]
        if name in RENDERING_SEEDS:
            assert observation["outcome"] == "success"
            assert observation["exception"] is None
            continue

        assert observation["outcome"] == "exception"
        exception = observation["exception"]
        assert exception is not None
        assert _defect_classes(exception["message"]) == EXPECTED_DEFECT_CLASSES[name], (
            name
        )
        contract = {
            "phase": exception["phase"],
            "qualified_class": exception["qualified_class"],
            "message": exception["message"],
        }
        digest = hashlib.sha256(
            json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        assert digest == EXPECTED_EXCEPTION_SHA256[name]


def _pinned_resvg_version() -> str:
    """The resvg-py version pyproject pins, which the frozen PNG hash assumes."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    pinned = {
        requirement.removeprefix("resvg-py==")
        for group in pyproject["project"]["optional-dependencies"].values()
        for requirement in group
        if requirement.startswith("resvg-py==")
    }
    assert len(pinned) == 1, f"resvg-py is pinned to several versions: {pinned}"
    return pinned.pop()


def test_seed_72_png_is_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rendered PNG is byte-stable across platforms.

    ``svg_to_png`` skips system fonts and draws only the bundled Inter files,
    so the same bytes come out of macOS arm64, Linux aarch64, and Linux x86_64.
    """
    import resvg_py

    assert resvg_py.__version__ == _pinned_resvg_version()

    # The attribution watermark is rasterised into the PNG, so the lock pins its
    # text rather than letting the hash track the package version.
    monkeypatch.setattr(svg_module, "_version_string", lambda: "v1.1.0+dev")

    path = REGRESSIONS / "seed_72.mmd"
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    # Mirrors what `nf-metro render -o x.png` forces, so the lock tracks the
    # bytes a user actually gets.
    svg = render_svg(
        graph,
        resolve_theme(graph),
        chrome_css=False,
        font_portability="embed",
    )
    png = svg_to_png(svg, scale=2.0)

    assert hashlib.sha256(png).hexdigest() == (
        "b70bb74d1235c7a559d8122ffff675cf21929dea0b0e8172c7d31fd2ea2e2f6a"
    )


SET_ORDER_TIES = ROOT / "tests" / "data" / "hash_seed_determinism"


def test_set_order_ties_settle_and_render_across_hash_seeds() -> None:
    """Ties a set's iteration order could break resolve the same in every run.

    Seeds 1 and 3 iterate these maps' tied sets in a different order from seed
    0, so a tie broken by set order shows up as a difference against seed 0.
    """
    paths = tuple(sorted(SET_ORDER_TIES.glob("*.mmd")))
    assert {path.stem for path in paths} == {
        "fan_boundary_drift_report",
        "label_strike_lever_geometry",
        "label_strike_lever_state",
        "sole_layer_entry_exit_snap",
    }
    observations = observe_paths_across_hash_seeds(paths, ("0", "1", "3"))
    differences = observation_differences(observations)
    assert not differences, json.dumps(differences, indent=2, sort_keys=True)


def test_same_destination_topologies_render_and_plan_across_hash_seeds() -> None:
    paths = tuple(
        ROOT / "examples" / "topologies" / f"{stem}.mmd"
        for stem in (
            "same_destination_short_overlap",
            "same_destination_vertical_convergence",
        )
    )
    observations = observe_paths_across_hash_seeds(paths)

    for by_path in observations.values():
        for observation in by_path.values():
            assert observation["outcome"] == "success"
            assert observation["render_plan_sha256"] is not None
            assert observation["svg_sha256"] is not None
            assert observation["findings"] == []
    differences = observation_differences(observations)
    assert not differences, json.dumps(differences, indent=2, sort_keys=True)
