"""Every registered corpus check, one test per map (see ``corpus_sweep.py``)."""

from __future__ import annotations

from pathlib import Path

import pytest
from corpus_sweep import corpus_maps, load_check_modules, map_id, run_checks

load_check_modules()


@pytest.mark.parametrize("path", corpus_maps(), ids=map_id)
def test_corpus_map(path: Path, request: pytest.FixtureRequest) -> None:
    run_checks(path, request.config.getoption("corpus_check"))
