"""The render diff compares drawings, not the engine's names for hidden nodes.

Ports, junctions and bypass helpers carry engine-internal ids that a debug
render prints beside their markers and every render writes into
``data-route-id``.  Renaming them draws nothing new, so the render diff
(``scripts/build_render_diff.py``) must not count it as a change.  A marker
that moves, or a port on another side, is a change.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from nf_metro.api import RenderConfig, render_string

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from build_render_diff import _comparable_bytes  # noqa: E402

MAP = ROOT / "examples" / "guide" / "05_file_icons.mmd"
SYNTHETIC_ID = re.compile(r"\b\w*__(?:entry|exit)_\w+|__(?:junction|merge|bypass)_\w+")


def _debug_svg() -> str:
    return render_string(
        MAP.read_text(),
        config=RenderConfig(debug=True),
        source_dir=str(MAP.parent),
    )


def _renamed(svg: str) -> str:
    return SYNTHETIC_ID.sub(lambda m: f"{m.group(0)}_renamed", svg)


def _comparable(tmp_path: Path, name: str, svg: str) -> bytes:
    path = tmp_path / name
    path.write_text(svg)
    return _comparable_bytes(path)


def test_renaming_every_synthetic_id_is_not_a_change(tmp_path: Path) -> None:
    svg = _debug_svg()
    assert re.search(r"__junction_|__bypass_", svg)
    assert _comparable(tmp_path, "a.svg", svg) == _comparable(
        tmp_path, "b.svg", _renamed(svg)
    )


def test_no_synthetic_id_survives_the_mask(tmp_path: Path) -> None:
    masked = _comparable(tmp_path, "a.svg", _debug_svg()).decode()
    assert SYNTHETIC_ID.search(masked) is None


def test_a_port_changing_side_is_a_change(tmp_path: Path) -> None:
    svg = _debug_svg()
    moved = re.sub(r"(__exit_right[^<\s]*) \(right\)", r"\1 (bottom)", svg, count=1)
    assert moved != svg
    assert _comparable(tmp_path, "a.svg", svg) != _comparable(tmp_path, "b.svg", moved)


def test_a_moved_marker_is_a_change(tmp_path: Path) -> None:
    svg = _debug_svg()
    match = re.search(r'<text x="([0-9.]+)"[^>]*rgba[^>]*>__', svg)
    assert match is not None
    moved = svg.replace(match.group(0), match.group(0).replace(match.group(1), "1.5"))
    assert _comparable(tmp_path, "a.svg", svg) != _comparable(tmp_path, "b.svg", moved)


def test_debug_label_fills_are_the_renderer_debug_colours() -> None:
    from build_render_diff import DEBUG_LABEL_FILLS

    from nf_metro.render import constants

    assert set(DEBUG_LABEL_FILLS) == {
        constants.DEBUG_ENTRY_PORT_COLOR,
        constants.DEBUG_EXIT_PORT_COLOR,
        constants.DEBUG_HIDDEN_STATION_COLOR,
    }


def test_a_caption_change_is_a_change(tmp_path: Path) -> None:
    source = MAP.read_text()

    def captioned(text: str) -> str:
        return render_string(
            f"%%metro caption: {text}\n" + source,
            config=RenderConfig(debug=True),
            source_dir=str(MAP.parent),
        )

    assert _comparable(tmp_path, "a.svg", captioned("Panel (left)")) != _comparable(
        tmp_path, "b.svg", captioned("Figure (left)")
    )
