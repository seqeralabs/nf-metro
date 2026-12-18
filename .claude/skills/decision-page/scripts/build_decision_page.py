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
import tempfile
from pathlib import Path
from string import Template
from typing import Any

if sys.version_info < (3, 10):
    sys.exit(
        "build_decision_page.py needs Python >= 3.10; macOS system python3 is too"
        " old. Use the project env: source ~/.local/bin/mm-activate nf-metro"
    )

TEMPLATE = Path(__file__).with_name("page_template.html")
sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "scripts"))

from compare_viewer import CSS as VIEWER_CSS  # noqa: E402
from compare_viewer import JS as VIEWER_JS  # noqa: E402
from compare_viewer import View, image_size, viewer  # noqa: E402

ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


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


def require_text(obj: dict[str, Any], key: str, where: str) -> str:
    text = str(require(obj, key, where)).strip()
    if not text:
        raise SpecError(f"{where}: field '{key}' must not be empty")
    return text


class ImageStore:
    """Copies renders into ``img/`` once each, under unique file names."""

    def __init__(self, spec_dir: Path, img_dir: Path) -> None:
        self.spec_dir = spec_dir
        self.img_dir = img_dir
        self.by_source: dict[Path, str] = {}
        self.sizes: dict[str, tuple[float, float] | None] = {}
        self.taken: set[str] = set()

    def add(self, ref: str, where: str) -> str:
        src = Path(ref).expanduser()
        if not src.is_absolute():
            src = self.spec_dir / src
        src = src.resolve()
        if src in self.by_source:
            return self.by_source[src]
        stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", src.stem) or "img"
        name = f"{stem}{src.suffix.lower()}"
        n = 2
        while name in self.taken:
            name = f"{stem}_{n}{src.suffix.lower()}"
            n += 1
        try:
            shutil.copyfile(src, self.img_dir / name)
        except FileNotFoundError:
            raise SpecError(f"{where}: image not found: {src}") from None
        self.taken.add(name)
        self.by_source[src] = name
        self.sizes[name] = image_size(src)
        return name


def option_tags(opt: dict[str, Any]) -> str:
    tags = [("recommended", opt.get("recommended")), ("as on main", opt.get("is_main"))]
    return "".join(f" <small>({tag})</small>" for tag, on in tags if on)


def parse_options(options: object, where: str) -> dict[str, dict[str, Any]]:
    if not isinstance(options, list):
        raise SpecError(f"{where}: 'options' must be a list")
    by_label: dict[str, dict[str, Any]] = {}
    for j, opt in enumerate(options, 1):
        owhere = f"{where} option {j}"
        if not isinstance(opt, dict):
            raise SpecError(f"{owhere}: must be a JSON object")
        label = require_text(opt, "label", owhere)
        if label in by_label:
            raise SpecError(f"{owhere}: duplicate option label '{label}'")
        require_text(opt, "means", owhere)
        by_label[label] = opt
    if sum(bool(o.get("is_main")) for o in by_label.values()) > 1:
        raise SpecError(f"{where}: at most one option may set is_main")
    return by_label


def resolve_view(
    view: object, where: str, options: dict[str, dict[str, Any]]
) -> tuple[str, str, str]:
    """Return the view's key, its tab markup and its caption text."""
    if not isinstance(view, dict):
        raise SpecError(f"{where}: must be a JSON object")
    if view.get("main"):
        if any(o.get("is_main") for o in options.values()):
            raise SpecError(
                f"{where}: an option already sets is_main; show main through"
                " that option's view instead of a main view"
            )
        return "main", "Main", "Main"
    if not options:
        if "option" in view:
            raise SpecError(f"{where}: a settled entry has no options; use 'label'")
        label = require_text(view, "label", where)
        return f"l:{label}", inline(label), label
    label = str(require(view, "option", where))
    if label not in options:
        raise SpecError(
            f"{where}: option '{label}' is not one of this decision's option"
            f" labels {sorted(options)}"
        )
    opt = options[label]
    caption = label + (" (as on main)" if opt.get("is_main") else "")
    return f"o:{label}", inline(label) + option_tags(opt), caption


def render_pair(
    pair: object, where: str, store: ImageStore, options: dict[str, dict[str, Any]]
) -> tuple[str, set[str]]:
    """Return the pair's markup and the option labels it has a view for."""
    if not isinstance(pair, dict):
        raise SpecError(f"{where}: must be a JSON object")
    heading = require_text(pair, "heading", where)
    views = require(pair, "views", where)
    if not isinstance(views, list) or len(views) < 2:
        raise SpecError(f"{where}: 'views' must be a list of at least 2 views")
    rank = {f"o:{label}": i for i, label in enumerate(options)}
    resolved = []
    for k, view in enumerate(views, 1):
        vwhere = f"{where} view {k}"
        key, tab, caption = resolve_view(view, vwhere, options)
        if any(key == r[2] for r in resolved):
            raise SpecError(f"{vwhere}: a second view of '{caption}'")
        resolved.append((rank.get(key, len(options)), k, key, tab, caption, view))
    views_out, keys = [], []
    for _, k, key, tab, caption, view in sorted(resolved, key=lambda r: r[:2]):
        vwhere = f"{where} view {k}"
        keys.append(key)
        ref = require(view, "image", vwhere)
        note = str(view.get("note", ""))
        cap = attr(caption) + (f" <span>{inline(note)}</span>" if note else "")
        if ref is None:
            body, size = None, None
        else:
            name = store.add(str(ref), vwhere)
            alt = attr(f"{heading}: {caption}")
            body = f'<img loading="lazy" src="img/{attr(name)}" alt="{alt}">'
            size = store.sizes[name]
        views_out.append(
            View(key, tab, cap, body, size, "No render: this map fails to draw")
        )
    markup = (
        f'<div class="pair"><h3>{inline(heading)}</h3>'
        f"{paragraphs(str(pair.get('note', '')))}"
        f"{viewer(views_out, label=heading)}</div>"
    )
    return markup, {key[2:] for key in keys if key.startswith("o:")}


def render_options(
    options: dict[str, dict[str, Any]], shown: set[str], did: str
) -> str:
    cards = []
    for label, opt in options.items():
        show = (
            f'<button type="button" class="show" data-show="{attr(label)}">'
            "Show on all maps</button>"
            if label in shown
            else ""
        )
        cards.append(
            f'<div class="opt"><button type="button" role="radio"'
            f' aria-checked="false" data-o="{attr(label)}">'
            f"{inline(label)}{option_tags(opt)}</button>"
            f"{paragraphs(str(opt['means']))}{show}</div>"
        )
    return (
        f'<div class="opts" role="radiogroup" aria-labelledby="v-{did}">'
        f"{''.join(cards)}</div>"
    )


def render_why(why: object, options: dict[str, dict[str, Any]], where: str) -> str:
    recommended = [label for label, o in options.items() if o.get("recommended")]
    if len(recommended) > 1:
        raise SpecError(f"{where}: at most one option may be recommended")
    if not recommended:
        if why is not None:
            raise SpecError(f"{where}: 'why' given but no option is recommended")
        return ""
    if not isinstance(why, dict):
        raise SpecError(f"{where}: a recommended option needs a 'why' object")
    reasons = why.get("reasons")
    if (
        not isinstance(reasons, list)
        or not reasons
        or not all(str(r).strip() for r in reasons)
    ):
        raise SpecError(f"{where}: 'why.reasons' needs at least one non-empty reason")
    rec = recommended[0]
    items = "".join(f"<li>{inline(str(r))}</li>" for r in reasons)
    out = f"<h4>Why we recommend &quot;{inline(rec)}&quot;</h4><ul>{items}</ul>"
    caveat = str(why.get("caveat") or "").strip()
    if caveat:
        out += f"<p><b>The honest caveat:</b> {inline(caveat)}</p>"
    other_if = re.sub(r"^if\s+", "", str(why.get("pick_other_if") or "").strip())
    others = [label for label in options if label != rec]
    if other_if and others:
        names = " or ".join(f"&quot;{inline(o)}&quot;" for o in others)
        out += f"<p><b>Pick {names} if</b> {inline(other_if)}</p>"
    return f'<div class="why">{out}</div>'


def decision_id(d: object, i: int) -> str:
    where = f"decision {i}"
    if not isinstance(d, dict):
        raise SpecError(f"{where}: must be a JSON object")
    did = str(require(d, "id", where))
    if not ID_RE.match(did):
        raise SpecError(f"{where}: id '{did}' must match {ID_RE.pattern}")
    return did


def render_decision(d: dict[str, Any], did: str, store: ImageStore) -> str:
    where = f"decision '{did}'"
    options = parse_options(d.get("options") or [], where)
    why_html = render_why(d.get("why"), options, where)
    settled = not options
    title = require_text(d, "title", where)
    label = str(d.get("label") or ("Settled" if settled else ""))
    num = inline(label)
    nav_label = (
        f"Settled: {title[:40].rstrip()}{'…' if len(title) > 40 else ''}"
        if settled and not d.get("label")
        else label or did
    )
    what = require_text(d, "what", where)
    shown: set[str] = set()
    bodies = []
    for k, pair in enumerate(d.get("pairs") or [], 1):
        markup, labels = render_pair(pair, f"{where} pair {k}", store, options)
        bodies.append(markup)
        shown |= labels
    opts_html = render_options(options, shown, did) if options else ""
    vote = (
        f'<div class="vote"><h3 id="v-{did}">Your ruling</h3>'
        f"{opts_html}{why_html}"
        f'<label for="c-{did}">Comment for Claude (optional; a comment with no'
        " choice reads as a question)</label>"
        f'<textarea id="c-{did}" placeholder="Optional"></textarea>'
        f'<div class="status" id="s-{did}" role="status"></div></div>'
    )
    look = str(d.get("look", "")).strip()
    look_html = (
        f'<p class="look"><b>What to look at:</b> {inline(look)}</p>' if look else ""
    )
    body = "".join(bodies)
    return (
        f'<section id="dec-{did}" data-id="{did}" data-label="{attr(nav_label)}">'
        f'<div class="num">{num}</div><div>'
        f"<h2>{inline(title)}</h2>"
        f'<p class="what">{inline(what)}</p>'
        f"{paragraphs(str(d.get('context', '')))}"
        f"{look_html}{body}{vote}</div></section>"
    )


def build(spec: object, spec_dir: Path, out_dir: Path) -> list[Path]:
    if not isinstance(spec, dict):
        raise SpecError("spec: top level must be a JSON object")
    title = str(require(spec, "title", "spec"))
    decisions = require(spec, "decisions", "spec")
    if not isinstance(decisions, list) or not decisions:
        raise SpecError("spec: 'decisions' must be a non-empty list")
    ids = [decision_id(d, i) for i, d in enumerate(decisions, 1)]
    dupes = sorted({x for x in ids if ids.count(x) > 1})
    if dupes:
        raise SpecError(f"spec: duplicate decision ids {dupes}")

    img_dir = out_dir / "img"
    img_dir.mkdir(parents=True)
    store = ImageStore(spec_dir, img_dir)
    sections = "\n".join(
        render_decision(d, did, store) for d, did in zip(decisions, ids, strict=True)
    )
    description = spec.get("description") or (
        f"{title}: maintainer decision page with a whole map render for each "
        "option to flip between, one choice and comment saved per decision."
    )
    slots = {
        "TITLE": attr(title),
        "DESCRIPTION": attr(str(description)),
        "INTRO": paragraphs(require_text(spec, "intro", "spec"), "lead"),
        "SECTIONS": sections,
        "VIEWER_CSS": VIEWER_CSS,
        "VIEWER_JS": VIEWER_JS,
    }
    page = Template(TEMPLATE.read_text(encoding="utf-8")).substitute(slots)
    index = out_dir / "index.html"
    index.write_text(page, encoding="utf-8")
    return [index, *(img_dir / n for n in sorted(store.taken))]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("spec", type=Path, help="decision spec JSON")
    ap.add_argument("out_dir", type=Path, help="output directory")
    args = ap.parse_args(argv)
    spec_path = args.spec.expanduser().resolve()
    out_dir = args.out_dir.expanduser().resolve()
    if out_dir.exists() and any(out_dir.iterdir()):
        print(
            f"error: {out_dir} is not empty; build into a new directory",
            file=sys.stderr,
        )
        return 1
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".decision-page-", dir=out_dir.parent))
    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        built = build(spec, spec_path.parent, stage)
        if out_dir.exists():
            out_dir.rmdir()
        stage.rename(out_dir)
    except (OSError, json.JSONDecodeError, SpecError) as exc:
        shutil.rmtree(stage, ignore_errors=True)
        print(f"error: {exc}", file=sys.stderr)
        return 1
    files = [out_dir / f.relative_to(stage) for f in built]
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
