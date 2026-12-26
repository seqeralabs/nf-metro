"""A map whose restacked trunk corners chain within the reach renders strict."""

from __future__ import annotations

import warnings
from pathlib import Path

from nf_metro.api import render_string

MAP = Path(__file__).parent / "data" / "trunk_corner_groups" / "f8402303.mmd"

BASE_RADIUS = 10.0
REACH = 8.0


def test_chained_trunk_corners_render_strict() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        render_string(MAP.read_text(), source_dir=str(MAP.parent))
