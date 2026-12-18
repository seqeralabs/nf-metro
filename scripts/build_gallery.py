#!/usr/bin/env python3
"""Build the docs gallery: render .mmd examples to SVG and generate gallery/index.md.

Usage:
    python scripts/build_gallery.py
    python scripts/build_gallery.py --debug   # include debug overlay
    python scripts/build_gallery.py --changed-list FILE   # incremental rebuild

In ``--changed-list`` mode, FILE holds newline-separated repo-relative paths of
the source ``.mmd`` files that changed; the renders directory is expected to be
pre-seeded with the base SVGs/manifest/metrics, and only entries whose source
appears in FILE are re-rendered. Every other entry reuses its base SVG. Only
safe when no rendering code changed.
"""

from __future__ import annotations

import importlib
import json
import re
import sys
from pathlib import Path
from typing import Literal

import yaml

# Add project root to path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root / "src"))
sys.path.insert(0, str(project_root / "tests"))

from layout_metrics import compute_metrics  # noqa: E402

from nf_metro.api import prepare_graph, resolve_theme  # noqa: E402
from nf_metro.edits import apply_hand_edits  # noqa: E402
from nf_metro.render.font_embed import apply_font_portability  # noqa: E402
from nf_metro.render.svg import build_render_plan, emit_render_plan  # noqa: E402
from nf_metro.text_metrics import metrics_face_for_portability  # noqa: E402

DEBUG_RENDERS = "--debug" in sys.argv


def _parse_changed_list(argv: list[str]) -> set[Path] | None:
    """Parse ``--changed-list FILE`` into a set of resolved source ``.mmd`` paths.

    Returns ``None`` when the flag is absent, selecting a full-corpus render.
    When present, FILE holds newline-separated repo-relative paths of the source
    files that changed; only entries rendered from those sources are re-rendered
    and every other entry reuses its pre-seeded base SVG. The caller MUST
    guarantee no rendering code changed before enabling this, since an engine
    change can alter any render and reused base SVGs would mask it.
    """
    if "--changed-list" not in argv:
        return None
    list_path = Path(argv[argv.index("--changed-list") + 1])
    return {
        (project_root / line.strip()).resolve()
        for line in list_path.read_text().splitlines()
        if line.strip()
    }


ONLY_CHANGED = _parse_changed_list(sys.argv)


# Every map source an entry in gallery.yaml or a per-directory section renders.
# render_unlisted_fixtures() renders whatever is left over.
_claimed_sources: set[Path] = set()


def _skip_render(mmd_path: Path) -> bool:
    """True when an incremental build can reuse *mmd_path*'s pre-seeded base SVG.

    Every section asks this of each map it owns, so the call also claims the
    map for that section.
    """
    _claimed_sources.add(mmd_path.resolve())
    return ONLY_CHANGED is not None and mmd_path.resolve() not in ONLY_CHANGED


EXAMPLES_DIR = project_root / "examples"
NEXTFLOW_FIXTURES_DIR = project_root / "tests" / "fixtures" / "nextflow"
SNAKEMAKE_FIXTURES_DIR = project_root / "tests" / "fixtures" / "snakemake"
TEST_FIXTURES_DIR = project_root / "tests" / "fixtures"
GUIDE_DIR = project_root / "examples" / "guide"
# Markdown content lives in the repo-root docs/ dir (the Astro site in website/
# loads it via a symlink: website/src/content/docs -> ../../docs).
RENDERS_DIR = project_root / "docs" / "assets" / "renders"
# JSON manifests consumed by Astro content collections (git-ignored, generated).
CONTENT_DIR = project_root / "website" / "src" / "content"

# Base-absolute URL prefix used in gallery entry descriptions.
SITE_BASE = "/nf-metro/"

# Gallery, pipeline, and render-diff config loaded from scripts/gallery.yaml.
_config = yaml.safe_load((Path(__file__).parent / "gallery.yaml").read_text())

GALLERY_ENTRIES: list[tuple[str, Path, str]] = [
    (entry["id"], project_root / entry["source_dir"], entry["description"])
    for entry in _config["gallery"]
]

# Per-stem category label, sourced from the explicit category field in gallery.yaml.
_GALLERY_CATEGORIES: dict[str, str] = {
    entry["id"]: entry["category"] for entry in _config["gallery"]
}

# Per-stem source dir, so a pipeline entry can point at a gallery id whose .mmd
# lives outside examples/ (e.g. examples/showcase/) rather than assuming every
# pipeline's source sits directly in EXAMPLES_DIR.
_GALLERY_SOURCE_DIRS: dict[str, Path] = {
    entry["id"]: project_root / entry["source_dir"] for entry in _config["gallery"]
}

# Ordered list of nf-core pipeline examples.
PIPELINE_ENTRIES: list[tuple[str, str, str, str]] = [
    (entry["id"], entry["title"], entry["repo_url"], entry["description"])
    for entry in _config["pipelines"]
]

# The render-diff-only corpus. The section is required in gallery.yaml; the keys
# below it are not.
_RENDER_ONLY = _config["render_only"]

_TEXT_TO_PATHS_STEMS = frozenset(_RENDER_ONLY.get("text_to_paths") or ())
if not _TEXT_TO_PATHS_STEMS <= set(_RENDER_ONLY["test_fixtures"]):
    raise ValueError(
        "render_only.text_to_paths names stems missing from render_only.test_fixtures, "
        "which nothing would render: "
        f"{sorted(_TEXT_TO_PATHS_STEMS - set(_RENDER_ONLY['test_fixtures']))}"
    )


def _resolve_guard(qualified_name: str) -> type[BaseException]:
    """The exception class an ``expected_aborts`` value names.

    Module-qualified, because a bare class name matches any same-named class
    from anywhere and cannot be resolved to the one that was meant.
    """
    module_name, _, class_name = qualified_name.rpartition(".")
    if not module_name:
        raise ValueError(
            f"expected_aborts needs a module-qualified guard, got {qualified_name!r}"
        )
    guard = getattr(importlib.import_module(module_name), class_name)
    if not (isinstance(guard, type) and issubclass(guard, BaseException)):
        raise TypeError(f"expected_aborts entry {qualified_name!r} is not a guard")
    return guard


# Registered render-diff stems whose render aborts, mapped to the guard that
# raises. A stem here produces no render-diff entry, so the annotation is what
# distinguishes a known reproducer from a regression in the build log.
EXPECTED_ABORTS: dict[str, type[BaseException]] = {
    stem: _resolve_guard(name)
    for stem, name in (_RENDER_ONLY.get("expected_aborts") or {}).items()
}


def _render_only_stems() -> list[str]:
    """The ``test_fixtures`` stems, checked for a flattened-name collision.

    Each stem renders to ``<basename>.svg``, so two stems from different
    subdirectories sharing a basename would land on one SVG and one manifest
    key, and the second would silently replace the first.
    """
    stems: list[str] = _RENDER_ONLY["test_fixtures"]
    by_name: dict[str, str] = {}
    for stem in stems:
        name = Path(stem).name
        if by_name.setdefault(name, stem) != stem:
            raise ValueError(
                f"render-only stems {by_name[name]!r} and {stem!r} both render to "
                f"{name}.svg; give one a distinct basename"
            )
    return stems


# Manifest mapping SVG filename -> section for the render diff page.
# Populated by each render function, written to RENDERS_DIR/manifest.json.
_manifest: dict[str, str] = {}

# Layout-quality scorecard per SVG filename, written to RENDERS_DIR/metrics.json
# and reported as per-render deltas in the render-diff page. Advisory only.
_metrics: dict[str, dict[str, float | None]] = {}

# Render parameters per SVG filename, written to RENDERS_DIR/sources.json so the
# render-diff can replay a map the PR adds against the base code
# (scripts/render_added_on_base.py).
_sources: dict[str, dict[str, str | bool]] = {}

_SVG_DIMS_RE = re.compile(r'<svg[^>]*\bwidth="([\d.]+)"[^>]*\bheight="([\d.]+)"')


def _seed_from_base() -> None:
    """Load the pre-seeded base manifest/metrics in an incremental build so reused
    entries keep their section grouping and layout scorecard in the written JSON."""
    for name, target in (("manifest.json", _manifest), ("metrics.json", _metrics)):
        path = RENDERS_DIR / name
        if path.exists():
            target.update(json.loads(path.read_text()))


def _record_metrics(graph, plan, svg_name: str, svg_str: str) -> None:
    """Compute the layout-quality scorecard for a freshly rendered graph.

    Computed alongside the render so the scores reflect the same engine version
    that drew the SVG. A failure here never aborts a render.
    """
    match = _SVG_DIMS_RE.search(svg_str)
    canvas = (float(match.group(1)), float(match.group(2))) if match else None
    try:
        _metrics[svg_name] = compute_metrics(graph, plan=plan, canvas=canvas)
    except Exception as e:  # noqa: BLE001 - metrics are advisory, never fatal
        print(f"    metrics FAIL for {svg_name}: {e}")


# Every map that does not reach the render corpus, so the build can report a
# count and exit nonzero. A silently dropped map shrinks the render-diff surface
# without shrinking the manifest's credibility, which is how a whole class of
# breakage stayed invisible while this script still exited 0.
_dropped: list[str] = []


def _drop(what: str, why: str) -> None:
    _dropped.append(f"{what}: {why}")


def report_dropped() -> int:
    """Print the dropped-map summary and return the process exit status."""
    if not _dropped:
        return 0
    print(f"\n{len(_dropped)} map(s) did not reach the render corpus:")
    for line in _dropped:
        print(f"  {line}")
    return 1


def render_mmd(
    mmd_path: Path,
    svg_path: Path,
    *,
    debug: bool = DEBUG_RENDERS,
    self_color_scheme: bool = True,
    input_format: str | None = None,
    font_portability: Literal["embed", "paths"] | None = None,
) -> str:
    """Parse, layout, and render a .mmd file to SVG; write it and return it.

    Goes through :func:`nf_metro.api.prepare_graph`/:func:`~nf_metro.api.render_graph`
    so this script resolves the option cascade the same way the CLI does.

    ``self_color_scheme`` is forwarded to the renderer: pages that inline the SVG
    (gallery, pipelines) pass False so the map inherits the page's color-scheme
    and follows the light/dark toggle. The embedded data manifest carries no
    visual content, so it is disabled for every render here: the gallery is the
    visual-regression surface and the render diff compares these SVGs
    byte-for-byte.
    """
    text = mmd_path.read_text()
    graph = prepare_graph(
        text,
        input_format=input_format,
        source_dir=str(mmd_path.resolve().parent),
    )
    graph.embed_manifest = False
    theme = resolve_theme(graph)
    plan = build_render_plan(
        graph,
        theme,
        debug=debug,
        metrics_face=metrics_face_for_portability(font_portability),
        inactive_line_ids=graph.default_inactive_line_ids(),
    )
    plan, _ = apply_hand_edits(plan, None, graph.hand_edits)
    svg_str = apply_font_portability(
        emit_render_plan(plan, self_color_scheme=self_color_scheme),
        font_portability,
    )
    svg_path.write_text(svg_str)
    _record_metrics(graph, plan, svg_path.name, svg_str)
    if mmd_path.resolve().is_relative_to(project_root):
        _sources[svg_path.name] = {
            "src": mmd_path.resolve().relative_to(project_root).as_posix(),
            "debug": debug,
            "self_color_scheme": self_color_scheme,
            "input_format": input_format,
            "font_portability": font_portability,
        }
    return svg_str


def _render_registered_stem(
    stem: str,
    mmd_path: Path,
    svg_path: Path,
    *,
    font_portability: Literal["embed", "paths"] | None = None,
) -> bool:
    """Render one stem named in gallery.yaml, reporting what happened.

    Returns True when an SVG was written, which is what earns the stem a
    render-diff manifest entry. A stem in :data:`EXPECTED_ABORTS` reports the
    guard it trips rather than a failure, and reports its annotation as stale
    if it starts rendering.
    """
    expected_abort = EXPECTED_ABORTS.get(stem)
    try:
        render_mmd(mmd_path, svg_path, font_portability=font_portability)
    except Exception as e:
        if expected_abort is not None and isinstance(e, expected_abort):
            print(
                f"  {stem}: ABORTS ({expected_abort.__name__}) - registered "
                f"reproducer, no render-diff entry"
            )
        else:
            print(f"  {stem}: FAIL - {e}")
            _drop(stem, str(e))
        return False
    if expected_abort:
        print(
            f"  {stem}: OK - renders now; drop its expected_aborts entry in "
            f"scripts/gallery.yaml"
        )
    else:
        print(f"  {stem}: OK")
    return True


def clean_name(stem: str) -> str:
    """Convert filename stem to a display-friendly heading."""
    return stem.replace("_", " ").title()


def metro_src(stem: str, source_dir: Path) -> str:
    """Repo-relative path to a committed ``.mmd``, for a ``<Metro src=…>`` tag.

    The gallery and pipelines pages render each example live through the
    ``<Metro>`` component, which reads the source itself, so the page only names
    the file rather than importing it.
    """
    return (source_dir.relative_to(project_root) / f"{stem}.mmd").as_posix()


def build_gallery_manifest() -> None:
    """Emit website/src/content/gallery.json for the Astro content collection.

    Each entry carries the metadata the dynamic route needs: id, title, src
    (repo-relative path for ``<Metro>``), description, and category label.
    The file is git-ignored and regenerated by this script before every build.
    """
    CONTENT_DIR.mkdir(parents=True, exist_ok=True)
    entries: list[dict] = []
    for stem, source_dir, description in GALLERY_ENTRIES:
        mmd_path = source_dir / f"{stem}.mmd"
        if not mmd_path.exists():
            _drop(stem, f"registered in gallery.yaml but {mmd_path} is absent")
            continue
        entries.append(
            {
                "id": stem,
                "order": len(entries),
                "title": clean_name(stem),
                "src": metro_src(stem, source_dir),
                "description": description,
                "category": _GALLERY_CATEGORIES[stem],
            }
        )
    out = CONTENT_DIR / "gallery.json"
    out.write_text(json.dumps(entries, indent=2) + "\n")
    print(f"Gallery manifest written to {out} ({len(entries)} entries)")


def build_pipelines_manifest() -> None:
    """Emit website/src/content/pipelines.json for the Astro content collection."""
    CONTENT_DIR.mkdir(parents=True, exist_ok=True)
    entries: list[dict] = []
    for stem, display_name, repo_url, description in PIPELINE_ENTRIES:
        source_dir = _GALLERY_SOURCE_DIRS.get(stem, EXAMPLES_DIR)
        mmd_path = source_dir / f"{stem}.mmd"
        if not mmd_path.exists():
            _drop(stem, f"registered in gallery.yaml but {mmd_path} is absent")
            continue
        entries.append(
            {
                "id": stem,
                "title": display_name,
                "src": metro_src(stem, source_dir),
                "repo_url": repo_url,
                "description": description,
            }
        )
    out = CONTENT_DIR / "pipelines.json"
    out.write_text(json.dumps(entries, indent=2) + "\n")
    print(f"Pipelines manifest written to {out} ({len(entries)} entries)")


def render_guide_examples() -> None:
    """Render guide examples to docs/assets/renders/ for the CI render-diff.

    The docs render these live from source through the ``<Metro>`` component;
    these SVGs exist only so the render-diff and the layout-metrics scorecard
    cover the guide's examples. Pages never reference them.
    """
    RENDERS_DIR.mkdir(parents=True, exist_ok=True)
    section = "Guide Examples"
    print("Guide examples:")

    for mmd_path in sorted(GUIDE_DIR.glob("*.mmd")):
        svg_path = RENDERS_DIR / f"{mmd_path.stem}.svg"
        if _skip_render(mmd_path):
            _manifest[svg_path.name] = section
            continue
        try:
            render_mmd(mmd_path, svg_path)
            _manifest[svg_path.name] = section
            print(f"  {mmd_path.stem}: OK")
        except Exception as e:
            print(f"  {mmd_path.stem}: FAIL - {e}")
            _drop(mmd_path.stem, str(e))

    for stem in _config["render_only"]["guide_examples"]:
        mmd_path = EXAMPLES_DIR / f"{stem}.mmd"
        if not mmd_path.exists():
            _drop(str(stem), f"registered for render but {mmd_path} is absent")
            continue
        svg_path = RENDERS_DIR / f"{stem}.svg"
        if _skip_render(mmd_path):
            _manifest[svg_path.name] = section
            continue
        if _render_registered_stem(stem, mmd_path, svg_path):
            _manifest[svg_path.name] = section

    debug_src = EXAMPLES_DIR / "rnaseq_auto.mmd"
    debug_svg = RENDERS_DIR / "rnaseq_auto_debug.svg"
    if debug_src.exists() and _skip_render(debug_src):
        _manifest[debug_svg.name] = section
    elif debug_src.exists():
        try:
            render_mmd(debug_src, debug_svg, debug=True)
            _manifest[debug_svg.name] = section
            print("  rnaseq_auto_debug: OK")
        except Exception as e:
            print(f"  rnaseq_auto_debug: FAIL - {e}")
    print()


def build_gallery() -> None:
    """Render gallery SVGs to docs/assets/renders/ for the CI render-diff."""
    RENDERS_DIR.mkdir(parents=True, exist_ok=True)

    for stem, source_dir, description in GALLERY_ENTRIES:
        mmd_path = source_dir / f"{stem}.mmd"
        svg_path = RENDERS_DIR / f"{stem}.svg"

        if not mmd_path.exists():
            print(f"  WARNING: {mmd_path} not found, skipping")
            continue

        # The SVG feeds the CI render-diff; pages render live via <Metro>.
        if _skip_render(mmd_path):
            status = "REUSED"
        else:
            try:
                render_mmd(mmd_path, svg_path, self_color_scheme=False)
                status = "OK"
            except Exception as e:
                status = f"FAIL: {e}"
                print(f"  {stem}: {status}")
                _drop(stem, str(e))
                continue

        _manifest[svg_path.name] = _GALLERY_CATEGORIES[stem]
        print(f"  {stem}: {status}")


def _render_conversions(
    sources: dict[str, Path], input_format: str, section: str
) -> None:
    """Render each DAG export in *sources* (output stem -> path) via conversion."""
    for name, path in sources.items():
        svg_path = RENDERS_DIR / f"{name}.svg"
        if _skip_render(path):
            _manifest[svg_path.name] = section
            continue
        try:
            render_mmd(path, svg_path, input_format=input_format)
            _manifest[svg_path.name] = section
            print(f"  {name}: OK")
        except Exception as e:
            print(f"  {name}: FAIL - {e}")
            _drop(name, str(e))


def render_nextflow_examples() -> None:
    """Render Nextflow DAG fixtures and hand-tuned example to docs/assets/renders/."""
    RENDERS_DIR.mkdir(parents=True, exist_ok=True)
    section = "Nextflow Conversions"
    print("Nextflow examples:")

    _render_conversions(
        {
            f"nf_{path.stem}": path
            for path in sorted(NEXTFLOW_FIXTURES_DIR.glob("*.mmd"))
        },
        "nextflow",
        section,
    )

    for entry in _config["render_only"]["nextflow_conversions"]:
        src_path = EXAMPLES_DIR / f"{entry['id']}.mmd"
        if not src_path.exists():
            _drop(str(entry["id"]), f"registered for render but {src_path} is absent")
            continue
        svg_path = RENDERS_DIR / f"{entry['output']}.svg"
        if _skip_render(src_path):
            _manifest[svg_path.name] = section
        else:
            try:
                render_mmd(src_path, svg_path)
                _manifest[svg_path.name] = section
                print(f"  {entry['output']}: OK")
            except Exception as e:
                print(f"  {entry['output']}: FAIL - {e}")

    print()


def render_snakemake_examples() -> None:
    """Render Snakemake rule-graph fixtures to docs/assets/renders/.

    Each workflow's ``--dag`` and mermaid-js exports convert to the same map as
    its DOT ``--rulegraph`` (``tests/test_convert_snakemake.py``), so only the
    rule graph is rendered.
    """
    RENDERS_DIR.mkdir(parents=True, exist_ok=True)
    section = "Snakemake Conversions (experimental)"
    print("Snakemake examples:")

    _render_conversions(
        {
            f"smk_{path.name.removesuffix('.rulegraph.dot')}": path
            for path in sorted(SNAKEMAKE_FIXTURES_DIR.glob("*.rulegraph.dot"))
        },
        "snakemake",
        section,
    )
    print()


def build_pipelines_page() -> None:
    """Render pipeline SVGs to docs/assets/renders/ for the CI render-diff."""
    RENDERS_DIR.mkdir(parents=True, exist_ok=True)
    section = "nf-core Pipelines"
    print("nf-core pipelines:")

    for stem, display_name, repo_url, description in PIPELINE_ENTRIES:
        source_dir = _GALLERY_SOURCE_DIRS.get(stem, EXAMPLES_DIR)
        mmd_path = source_dir / f"{stem}.mmd"
        svg_path = RENDERS_DIR / f"pipeline_{stem}.svg"

        if not mmd_path.exists():
            print(f"  WARNING: {mmd_path} not found, skipping")
            continue

        # The SVG feeds the CI render-diff; pages render live via <Metro>.
        if _skip_render(mmd_path):
            status = "REUSED"
        else:
            try:
                render_mmd(
                    mmd_path, svg_path, debug=DEBUG_RENDERS, self_color_scheme=False
                )
                status = "OK"
            except Exception as e:
                status = f"FAIL: {e}"
                print(f"  {stem}: {status}")
                _drop(stem, str(e))
                continue

        _manifest[svg_path.name] = section
        print(f"  {stem}: {status}")

    print()


def render_test_fixtures() -> None:
    """Render test-only fixtures not duplicated in examples/."""
    RENDERS_DIR.mkdir(parents=True, exist_ok=True)
    section = "Test Fixtures"
    print("Test fixtures:")
    for stem in _render_only_stems():
        mmd_path = TEST_FIXTURES_DIR / f"{stem}.mmd"
        if not mmd_path.exists():
            _drop(str(stem), f"registered for render but {mmd_path} is absent")
            continue
        svg_path = RENDERS_DIR / f"{Path(stem).name}.svg"
        if _skip_render(mmd_path):
            _manifest[svg_path.name] = section
            continue
        portability = "paths" if stem in _TEXT_TO_PATHS_STEMS else None
        if _render_registered_stem(
            stem, mmd_path, svg_path, font_portability=portability
        ):
            _manifest[svg_path.name] = section
    print()


def _unlisted_fixtures() -> list[Path]:
    """Every map source under ``fixture_roots`` that no other section claimed."""
    excluded = [project_root / d for d in _RENDER_ONLY["fixture_excludes"]]
    return [
        path
        for root in _RENDER_ONLY["fixture_roots"]
        for path in sorted((project_root / root).rglob("*.mmd"))
        if path.resolve() not in _claimed_sources
        and not any(path.is_relative_to(d) for d in excluded)
    ]


def render_unlisted_fixtures() -> None:
    """Render every committed map that no gallery.yaml entry names.

    A fixture added beside a fix reaches the render-diff by being committed,
    with no registration step to forget. The SVG is named after the source path
    so it cannot land on a registered map's name. A map that aborts gets no
    entry and does not fail the build: reproducers of open defects live in
    these directories, and one that starts rendering appears in the diff as new.

    Runs after every other section so their claims are complete.
    """
    RENDERS_DIR.mkdir(parents=True, exist_ok=True)
    section = "Unlisted Fixtures"
    print("Unlisted fixtures:")
    for mmd_path in _unlisted_fixtures():
        name = "__".join(mmd_path.relative_to(project_root).with_suffix("").parts)
        svg_path = RENDERS_DIR / f"{name}.svg"
        if _skip_render(mmd_path):
            if svg_path.exists():
                _manifest[svg_path.name] = section
            continue
        svg_path.unlink(missing_ok=True)
        _manifest.pop(svg_path.name, None)
        try:
            render_mmd(mmd_path, svg_path)
        except Exception as e:
            print(f"  {name}: ABORTS ({type(e).__name__}) - no render-diff entry")
            continue
        _manifest[svg_path.name] = section
        print(f"  {name}: OK")
    print()


def write_manifest() -> None:
    """Write render manifest mapping SVG filenames to sections."""
    manifest_path = RENDERS_DIR / "manifest.json"
    manifest_path.write_text(json.dumps(_manifest, indent=2, sort_keys=True) + "\n")
    print(f"Manifest written to {manifest_path} ({len(_manifest)} entries)")


def write_metrics() -> None:
    """Write the per-render layout-quality scorecard for the render-diff page."""
    metrics_path = RENDERS_DIR / "metrics.json"
    metrics_path.write_text(json.dumps(_metrics, indent=2, sort_keys=True) + "\n")
    print(f"Metrics written to {metrics_path} ({len(_metrics)} entries)")


def write_sources() -> None:
    """Write the per-render source and parameters used by the render-diff."""
    sources_path = RENDERS_DIR / "sources.json"
    sources_path.write_text(json.dumps(_sources, indent=2, sort_keys=True) + "\n")
    print(f"Sources written to {sources_path} ({len(_sources)} entries)")


if __name__ == "__main__":
    if ONLY_CHANGED is None:
        # Clean stale renders so removed gallery entries don't persist
        if RENDERS_DIR.exists():
            for old_svg in RENDERS_DIR.glob("*.svg"):
                old_svg.unlink()
    else:
        # Incremental build: keep the pre-seeded base SVGs and carry their
        # section/metrics through into the written JSON.
        _seed_from_base()
    render_guide_examples()
    render_nextflow_examples()
    render_snakemake_examples()
    build_pipelines_page()
    render_test_fixtures()
    build_gallery()
    render_unlisted_fixtures()
    build_gallery_manifest()
    build_pipelines_manifest()
    write_manifest()
    write_metrics()
    write_sources()
    sys.exit(report_dropped())
