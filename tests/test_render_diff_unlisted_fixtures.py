"""Every committed map reaches the render-diff without a gallery.yaml entry."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def build_gallery():
    pytest.importorskip("yaml")
    spec = importlib.util.spec_from_file_location(
        "build_gallery", ROOT / "scripts" / "build_gallery.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _rel(paths: list[Path]) -> set[str]:
    return {path.relative_to(ROOT).as_posix() for path in paths}


def test_unclaimed_maps_are_all_unlisted_fixtures(build_gallery, monkeypatch):
    monkeypatch.setattr(build_gallery, "_claimed_sources", set())
    unlisted = _rel(build_gallery._unlisted_fixtures())

    excluded = ("tests/fixtures/invalid/", "tests/fixtures/nextflow/")
    expected = {
        path.relative_to(ROOT).as_posix()
        for root in ("examples", "tests/fixtures")
        for path in (ROOT / root).rglob("*.mmd")
    }
    expected = {rel for rel in expected if not rel.startswith(excluded)}

    assert unlisted == expected
    assert any(rel.startswith("examples/topologies/") for rel in unlisted)
    assert any(rel.startswith("tests/fixtures/regressions/") for rel in unlisted)


def test_a_claimed_map_is_not_rendered_twice(build_gallery, monkeypatch):
    claimed = ROOT / "examples" / "rnaseq_sections.mmd"
    monkeypatch.setattr(build_gallery, "_claimed_sources", set())
    monkeypatch.setattr(build_gallery, "ONLY_CHANGED", None)

    assert build_gallery._skip_render(claimed) is False
    assert claimed not in build_gallery._unlisted_fixtures()


def test_unlisted_render_reaches_the_manifest_under_its_path_name(
    build_gallery, monkeypatch, tmp_path
):
    fixture = ROOT / "examples" / "topologies" / "fan_in_merge.mmd"
    monkeypatch.setattr(build_gallery, "RENDERS_DIR", tmp_path)
    monkeypatch.setattr(build_gallery, "ONLY_CHANGED", None)
    monkeypatch.setattr(build_gallery, "_manifest", {})
    monkeypatch.setattr(build_gallery, "_unlisted_fixtures", lambda: [fixture])

    build_gallery.render_unlisted_fixtures()

    name = "examples__topologies__fan_in_merge.svg"
    assert (tmp_path / name).exists()
    assert build_gallery._manifest == {name: "Unlisted Fixtures"}


def test_an_aborting_unlisted_map_gets_no_entry_and_does_not_fail_the_build(
    build_gallery, monkeypatch, tmp_path
):
    fixture = ROOT / "examples" / "topologies" / "fan_in_merge.mmd"
    dropped: list[str] = []

    def abort(*_args, **_kwargs):
        raise RuntimeError("guard")

    monkeypatch.setattr(build_gallery, "RENDERS_DIR", tmp_path)
    monkeypatch.setattr(build_gallery, "ONLY_CHANGED", None)
    monkeypatch.setattr(build_gallery, "_manifest", {})
    monkeypatch.setattr(build_gallery, "_dropped", dropped)
    monkeypatch.setattr(build_gallery, "_unlisted_fixtures", lambda: [fixture])
    monkeypatch.setattr(build_gallery, "render_mmd", abort)

    build_gallery.render_unlisted_fixtures()

    assert build_gallery._manifest == {}
    assert dropped == []
