"""Shared inputs and SVG lookups for the theme tests."""

from __future__ import annotations

import re
import textwrap
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path

from nf_metro.render.style import Theme

ROOT = Path(__file__).resolve().parents[1]
RNASEQ = ROOT / "examples" / "rnaseq_sections.mmd"
SVG_NS = "{http://www.w3.org/2000/svg}"

MMD = textwrap.dedent("""\
    %%metro line: main | Main | #ff0000
    %%metro line: alt | Alt | #0000ff
    graph LR
        a -->|main,alt| b
        b -->|main| c
        b -->|alt| d
""")


def unbound(theme: Theme) -> Theme:
    """*theme* without the per-map line colour context ``resolve_theme`` adds."""
    return replace(theme, pinned_line_colors=())


def uncoloured(text: str) -> str:
    """*text* with the colour field removed from every ``%%metro line:``."""
    return re.sub(
        r"^(%%metro line:[^|\n]*\|[^|\n]*?)"
        r"[ \t]*\|[ \t]*#[0-9a-fA-F]{3,8}[ \t]*(?=\||$)",
        r"\1",
        text,
        flags=re.MULTILINE,
    )


def write(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(body))
    return path


def classed(root: ET.Element, tag: str, cls: str) -> list[ET.Element]:
    """Every *tag* element carrying class *cls*."""
    return [
        el
        for el in root.iter(f"{SVG_NS}{tag}")
        if cls in (el.get("class") or "").split()
    ]


def station_glyphs(root: ET.Element, tag: str = "rect") -> dict[str, ET.Element]:
    return {
        el.get("data-station-id"): el for el in classed(root, tag, "nf-metro-station")
    }
