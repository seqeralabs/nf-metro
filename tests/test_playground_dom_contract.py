import re
from pathlib import Path

ROOT = Path(__file__).parents[1]
APP_PATH = ROOT / "website/public/playground/app.js"
PAGE_PATH = ROOT / "website/src/pages/playground.astro"


def _block(source: str, name: str) -> str:
    match = re.search(rf"const {name} = \[(.*?)\];", source, re.DOTALL)
    assert match is not None
    return match.group(1)


def _required_element_ids(source: str) -> set[str]:
    direct_ids = set(re.findall(r'\bel\("([^"]+)"\)', source)) - {"btn-theme"}
    directive_ids = set(
        re.findall(r'\["([^"]+)",', _block(source, "DIRECTIVE_CONTROLS"))
    )
    snippet_match = re.search(r"const SNIPPETS = \{(.*?)\n\};", source, re.DOTALL)
    assert snippet_match is not None
    snippet_ids = set(
        re.findall(r'^\s*"([^"]+)":', snippet_match.group(1), re.MULTILINE)
    )
    return direct_ids | directive_ids | snippet_ids


def _playground_markup() -> str:
    match = re.search(
        r"<!-- playground:begin -->(.*?)<!-- playground:end -->",
        PAGE_PATH.read_text(),
        re.DOTALL,
    )
    assert match is not None, "the e2e harness generator needs these markers"
    return match.group(1)


def test_playground_markup_provides_required_elements() -> None:
    required_ids = _required_element_ids(APP_PATH.read_text())
    markup_ids = set(re.findall(r'\bid="([^"]+)"', _playground_markup()))

    assert required_ids <= markup_ids, (
        f"playground.astro lacks required element IDs: "
        f"{sorted(required_ids - markup_ids)}"
    )


def test_playground_markup_ids_are_unique() -> None:
    ids = re.findall(r'\bid="([^"]+)"', _playground_markup())
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    assert not duplicates, f"duplicate element IDs: {duplicates}"


def test_playground_markup_uses_only_the_base_expression() -> None:
    """The harness generator rewrites `${base}` paths and nothing else."""
    expressions = re.findall(r"=\{(`[^`]*`|[^}]*)\}", _playground_markup())
    assert all(e.startswith("`${base}") for e in expressions), expressions


def test_playground_styles_live_in_the_shared_stylesheet() -> None:
    page = PAGE_PATH.read_text()
    assert "<style" not in page
    assert 'asset("style.css")' in page
