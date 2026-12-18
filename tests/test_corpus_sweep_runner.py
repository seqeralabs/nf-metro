"""The corpus sweep reports every failing check and holds known failures strict."""

from __future__ import annotations

from pathlib import Path

import corpus_sweep
import pytest
from corpus_sweep import corpus_check, per_map_cache, run_checks

MAP_A = Path(__file__).resolve().parent / "fixtures" / "da_pipeline.mmd"
MAP_B = Path(__file__).resolve().parent.parent / "examples" / "simple_pipeline.mmd"


@pytest.fixture(autouse=True)
def isolated_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(corpus_sweep, "REGISTRY", {})
    monkeypatch.setattr(corpus_sweep, "_CACHES", [])


def _failure_text(path: Path, selected: list[str] | None = None) -> str:
    with pytest.raises(pytest.fail.Exception) as info:
        run_checks(path, selected)
    return str(info.value)


def test_every_failing_check_is_reported_and_passing_ones_are_not() -> None:
    @corpus_check([MAP_A])
    def first(path: Path) -> None:
        raise AssertionError("first broke")

    @corpus_check([MAP_A])
    def second(path: Path) -> None:
        raise ValueError("second crashed")

    @corpus_check([MAP_A])
    def third(path: Path) -> None:
        pass

    text = _failure_text(MAP_A)
    assert "2 corpus check(s) failed" in text
    assert "first broke" in text and "ValueError: second crashed" in text
    assert "third" not in text


def test_a_check_runs_only_on_its_own_maps() -> None:
    seen: list[Path] = []

    @corpus_check([MAP_A])
    def only_a(path: Path) -> None:
        seen.append(path)

    run_checks(MAP_B)
    assert seen == []
    run_checks(MAP_A)
    assert seen == [MAP_A]


def _known(path: Path, **kwargs: object) -> object:
    return pytest.param(path, marks=pytest.mark.xfail(**kwargs))


def test_a_known_failure_must_keep_failing() -> None:
    @corpus_check([_known(MAP_A, reason="tracked defect", strict=True)])
    def fixed(path: Path) -> None:
        pass

    assert "listed as a known failure (tracked defect) but passed" in _failure_text(
        MAP_A
    )


def test_an_xfail_param_is_a_known_failure_with_its_exception_type() -> None:
    @corpus_check([_known(MAP_A, raises=KeyError, strict=True)])
    def wrong_error(path: Path) -> None:
        raise ValueError("not the listed error")

    assert "known failure expects" in _failure_text(MAP_A)


def test_a_check_skipping_itself_is_not_a_failure() -> None:
    @corpus_check([MAP_A])
    def inapplicable(path: Path) -> None:
        pytest.skip("no fan here")

    run_checks(MAP_A)


def test_selection_runs_only_matching_checks() -> None:
    @corpus_check([MAP_A])
    def kept(path: Path) -> None:
        raise AssertionError("kept fired")

    @corpus_check([MAP_A])
    def dropped(path: Path) -> None:
        raise AssertionError("dropped fired")

    text = _failure_text(MAP_A, ["kept"])
    assert "dropped fired" not in text and "kept fired" in text
    text = _failure_text(MAP_A, ["test_corpus_sweep_runner and (kept or dropped)"])
    assert "dropped fired" in text and "kept fired" in text


def test_a_selection_matching_no_check_skips_the_map() -> None:
    @corpus_check([MAP_A])
    def kept(path: Path) -> None:
        raise AssertionError("kept fired")

    with pytest.raises(pytest.skip.Exception):
        run_checks(MAP_A, ["kept and dropped"])


@pytest.mark.parametrize(
    "mark",
    [
        pytest.mark.xfail(True, reason="conditional", strict=True),
        pytest.mark.xfail(reason="lenient", strict=False),
        pytest.mark.skipif(True, reason="conditional"),
    ],
    ids=["conditional-xfail", "lenient-xfail", "skipif"],
)
def test_a_mark_the_sweep_cannot_honour_is_refused(mark: pytest.MarkDecorator) -> None:
    with pytest.raises(TypeError):

        @corpus_check([pytest.param(MAP_A, marks=mark)])
        def marked(path: Path) -> None:
            pass


def test_an_inline_xfail_is_a_failure_not_a_pass() -> None:
    @corpus_check([MAP_A])
    def lenient(path: Path) -> None:
        pytest.xfail("looks broken")

    assert "list the map as an xfail param" in _failure_text(MAP_A)


def test_per_map_caches_are_cleared_between_maps() -> None:
    calls: list[Path] = []

    @per_map_cache
    def expensive(path: Path) -> list[Path]:
        calls.append(path)
        return [path]

    @corpus_check([MAP_A])
    def uses_twice(path: Path) -> None:
        expensive(path).append(path)
        assert expensive(path) == [path]

    run_checks(MAP_A)
    run_checks(MAP_A)
    assert calls == [MAP_A, MAP_A]


def test_calls_binding_the_same_arguments_share_a_cache_entry() -> None:
    calls: list[int | None] = []

    @per_map_cache
    def width(path: Path, columns: int | None = None) -> int | None:
        calls.append(columns)
        return columns

    width(MAP_A)
    width(MAP_A, None)
    width(MAP_A, columns=None)
    width(MAP_A, 15)
    assert calls == [None, 15]


def test_keyword_arguments_key_a_cache_entry_in_any_order() -> None:
    calls: list[dict[str, object]] = []

    @per_map_cache
    def laid_out(path: Path, **options: object) -> None:
        calls.append(options)

    laid_out(MAP_A, validate=True, center_ports=False)
    laid_out(MAP_A, center_ports=False, validate=True)
    laid_out(MAP_A)
    assert calls == [{"validate": True, "center_ports": False}, {}]
