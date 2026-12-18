"""The shared comparison viewer behind the render-diff and decision pages."""

from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from compare_viewer import View, image_size, svg_size, viewer  # noqa: E402


def _png(path: Path, w: int, h: int) -> Path:
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)
    chunk = b"IHDR" + ihdr
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", len(ihdr))
        + chunk
        + struct.pack(">I", zlib.crc32(chunk))
    )
    return path


def test_svg_size_prefers_the_viewbox_over_width_and_height():
    svg = '<svg xmlns="x" width="10" height="20" viewBox="0 0 300.5 150">'
    assert svg_size(svg) == (300.5, 150)
    assert svg_size('<svg width="40px" height="30">') == (40, 30)
    assert svg_size("<svg>") is None


def test_image_size_reads_png_headers_and_svg_files(tmp_path):
    assert image_size(_png(tmp_path / "a.png", 3972, 1752)) == (3972, 1752)
    svg = tmp_path / "b.svg"
    svg.write_text('<svg viewBox="0 0 640 480"></svg>')
    assert image_size(svg) == (640, 480)
    jpg = tmp_path / "c.jpg"
    jpg.write_bytes(b"\xff\xd8")
    assert image_size(jpg) is None


def test_difference_is_offered_only_with_two_drawn_renders():
    drawn = View("a", "A", "A", "<img>", (10, 10))
    missing = View("b", "B", "B", None, missing="Aborts: <boom>")
    one_drawn = viewer([drawn, missing], label="m")
    assert 'data-v="both"' in one_drawn
    assert 'data-v="diff"' not in one_drawn
    assert "Aborts: &lt;boom&gt;" in one_drawn
    two_drawn = viewer([drawn, View("c", "C", "C", "<img>")], label="m")
    assert 'data-v="diff"' in two_drawn
    assert 'data-w="10" data-h="10"' in two_drawn


def test_a_single_view_has_zoom_but_no_view_tabs():
    page = viewer([View("a", "A", "A", "<img>")], label="m")
    assert 'role="radiogroup"' not in page
    assert 'data-z="2"' in page


def test_duplicate_view_keys_are_rejected():
    v = View("a", "A", "A", "<img>")
    with pytest.raises(ValueError):
        viewer([v, v], label="m")
