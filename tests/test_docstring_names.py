"""Prose in the layout package names only private identifiers that exist."""

from __future__ import annotations

import io
import re
import tokenize
from pathlib import Path

import nf_metro

PACKAGE = Path(nf_metro.__file__).parent
_PRIVATE_REF = re.compile(
    r"``(_[a-z]\w*)``|:(?:func|class|meth|attr|data):`~?(?:[\w.]+\.)?(_[a-z]\w*)`"
)


def _tokens(path: Path) -> list[tokenize.TokenInfo]:
    return list(tokenize.generate_tokens(io.StringIO(path.read_text()).readline))


def test_layout_prose_names_no_missing_private_identifier() -> None:
    code_names: set[str] = set()
    prose: list[tuple[Path, int, str]] = []
    for path in sorted(PACKAGE.rglob("*.py")):
        in_layout = "layout" in path.relative_to(PACKAGE).parts
        for token in _tokens(path):
            if token.type == tokenize.NAME:
                code_names.add(token.string)
            elif in_layout and token.type in (tokenize.STRING, tokenize.COMMENT):
                prose.append((path, token.start[0], token.string))
    missing = sorted(
        f"{path.relative_to(PACKAGE)}:{line}: {name}"
        for path, line, text in prose
        for match in _PRIVATE_REF.finditer(text)
        if (name := match.group(1) or match.group(2)) not in code_names
    )
    assert not missing, "\n".join(missing)
