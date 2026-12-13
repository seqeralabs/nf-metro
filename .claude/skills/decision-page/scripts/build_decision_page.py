#!/usr/bin/env python3
"""Build a maintainer decision page from a JSON spec.

Usage:

    python build_decision_page.py SPEC.json OUT_DIR

Writes ``OUT_DIR/index.html`` and copies every referenced render into
``OUT_DIR/img/``. Relative image paths in the spec resolve against the spec
file's directory. Prints JSON on stdout whose ``files`` list is the
``publish_files`` argument as is: ``{"as": <served path>, "path": <absolute
path on disk>}`` per file.

Spec text is HTML-escaped. Inside it, `backticks` become code and **double
stars** become bold; nothing else is interpreted.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any

TEMPLATE = Path(__file__).with_name("page_template.html")
ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
BEFORE_CAPTION = "Before (main)"
AFTER_CAPTION = "After"


class SpecError(ValueError):
    pass


def inline(text: str) -> str:
    out = html.escape(text, quote=True)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", out)


def paragraphs(text: str, cls: str = "") -> str:
    attr = f' class="{cls}"' if cls else ""
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]
    return "".join(f"<p{attr}>{inline(b)}</p>" for b in blocks)


def attr(text: str) -> str:
    return html.escape(text, quote=True)


def require(obj: dict[str, Any], key: str, where: str) -> object:
    if key not in obj:
        raise SpecError(f"{where}: missing required field '{key}'")
    return obj[key]


class ImageStore:
    """Copies renders into ``img/`` once each, under unique file names."""

    def __init__(self, spec_dir: Path, img_dir: Path) -> None:
        self.spec_dir = spec_dir
        self.img_dir = img_dir
        self.by_source: dict[Path, str] = {}
        self.taken: set[str] = set()

    def add(self, ref: str, where: str) -> str:
        src = Path(ref).expanduser()
        if not src.is_absolute():
            src = self.spec_dir / src
        src = src.resolve()
        if not src.is_file():
            raise SpecError(f"{where}: image not found: {src}")
        if src in self.by_source:
            return self.by_source[src]
        stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", src.stem) or "img"
        name = f"{stem}{src.suffix.lower()}"
        n = 2
        while name in self.taken:
            name = f"{stem}_{n}{src.suffix.lower()}"
            n += 1
        self.taken.add(name)
        self.by_source[src] = name
        shutil.copyfile(src, self.img_dir / name)
        return name


def figure(name: str | None, caption: str, heading: str) -> str:
    cap = f"<figcaption>{attr(caption)}</figcaption>"
    if name is None:
        return f'<figure><div class="none">No render: aborts</div>{cap}</figure>'
    alt = attr(f"{heading}: {caption}")
    img = f'<img loading="lazy" src="img/{attr(name)}" alt="{alt}">'
    return f"<figure>{img}{cap}</figure>"


def render_pair(pair: dict[str, Any], where: str, store: ImageStore) -> str:
    heading = str(require(pair, "heading", where))
    before = store.add(str(require(pair, "before", where)), where)
    after_ref = require(pair, "after", where)
    after = None if after_ref is None else store.add(str(after_ref), where)
    note = paragraphs(str(pair.get("note", "")))
    tabs = (
        '<div class="tabs">'
        f'<button type="button" data-s="b" aria-pressed="true">{BEFORE_CAPTION}'
        "</button>"
        f'<button type="button" data-s="a" aria-pressed="false">{AFTER_CAPTION}'
        "</button>"
        '<button type="button" data-s="both" aria-pressed="false">Side by side'
        "</button>"
        '<span class="hint">Click the map to flip</span></div>'
    )
    stage = (
        '<div class="stage" tabindex="0" role="button"'
        ' aria-label="Flip between before and after">'
        f"{figure(before, BEFORE_CAPTION, heading)}"
        f"{figure(after, AFTER_CAPTION, heading)}</div>"
    )
    return (
        f'<div class="pair"><h3>{inline(heading)}</h3>{note}'
        f'<div class="flip" data-side="b">{tabs}{stage}</div></div>'
    )


def render_options(options: list[dict[str, Any]], where: str) -> str:
    cards = []
    seen: set[str] = set()
    for j, opt in enumerate(options, 1):
        owhere = f"{where} option {j}"
        label = str(require(opt, "label", owhere))
        if label in seen:
            raise SpecError(f"{owhere}: duplicate option label '{label}'")
        seen.add(label)
        rec = " <small>(recommended)</small>" if opt.get("recommended") else ""
        cards.append(
            f'<div class="opt"><button type="button" aria-pressed="false"'
            f' data-o="{attr(label)}">{inline(label)}{rec}</button>'
            f"{paragraphs(str(require(opt, 'means', owhere)))}</div>"
        )
    return f'<div class="opts">{"".join(cards)}</div>'


def render_decision(d: dict[str, Any], i: int, store: ImageStore) -> str:
    where = f"decision {i}"
    did = str(require(d, "id", where))
    if not ID_RE.match(did):
        raise SpecError(f"{where}: id '{did}' must match {ID_RE.pattern}")
    where = f"decision '{did}'"
    options = d.get("options") or []
    label = str(d.get("label") or ("" if options else "Settled"))
    nav_label = label or did
    num = "" if not options and label == "Settled" else inline(label)
    vote = (
        f'<div class="vote" data-id="{did}">'
        f"{render_options(options, where) if options else ''}"
        f'<label for="c-{did}">Comment for Claude (optional)</label>'
        f'<textarea id="c-{did}" placeholder="Optional"></textarea>'
        f'<div class="status" id="s-{did}"></div></div>'
    )
    look = str(d.get("look", "")).strip()
    look_html = f'<p class="look"><b>What to look at:</b> {inline(look)}</p>'
    pairs = d.get("pairs") or []
    body = "".join(
        render_pair(p, f"{where} pair {k}", store) for k, p in enumerate(pairs, 1)
    )
    return (
        f'<section id="{did}" data-label="{attr(nav_label)}">'
        f'<div class="num">{num}</div><div>'
        f"<h2>{inline(str(require(d, 'title', where)))}</h2>"
        f"{paragraphs(str(d.get('context', '')))}{vote}"
        f"{look_html if look else ''}{body}</div></section>"
    )


def build(spec: dict[str, Any], spec_dir: Path, out_dir: Path) -> list[Path]:
    title = str(require(spec, "title", "spec"))
    decisions = require(spec, "decisions", "spec")
    if not isinstance(decisions, list) or not decisions:
        raise SpecError("spec: 'decisions' must be a non-empty list")
    ids = [str(d.get("id")) for d in decisions]
    dupes = sorted({x for x in ids if ids.count(x) > 1})
    if dupes:
        raise SpecError(f"spec: duplicate decision ids {dupes}")

    img_dir = out_dir / "img"
    img_dir.mkdir(parents=True, exist_ok=True)
    store = ImageStore(spec_dir, img_dir)
    sections = "\n".join(
        render_decision(d, i, store) for i, d in enumerate(decisions, 1)
    )
    description = spec.get("description") or (
        f"{title}: maintainer decision page with whole before and after map "
        "renders to flip between, one option and comment saved per decision."
    )
    slots = {
        "TITLE": attr(title),
        "DESCRIPTION": attr(str(description)),
        "INTRO": paragraphs(str(spec.get("intro", "")), "lead"),
        "SECTIONS": sections,
    }
    page = re.sub(
        r"\{\{([A-Z]+)\}\}", lambda m: slots[m.group(1)], TEMPLATE.read_text()
    )
    index = out_dir / "index.html"
    index.write_text(page)
    return [index, *(img_dir / n for n in sorted(store.taken))]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("spec", type=Path, help="decision spec JSON")
    ap.add_argument("out_dir", type=Path, help="output directory")
    args = ap.parse_args(argv)
    spec_path = args.spec.expanduser().resolve()
    out_dir = args.out_dir.expanduser().resolve()
    try:
        spec = json.loads(spec_path.read_text())
        files = build(spec, spec_path.parent, out_dir)
    except (OSError, json.JSONDecodeError, SpecError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    listing = {
        "title": spec["title"],
        "out_dir": str(out_dir),
        "files": [
            {"as": f.relative_to(out_dir).as_posix(), "path": str(f)} for f in files
        ],
    }
    print(json.dumps(listing, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
