"""Run the playground's `%%metro line:` field tests under Node's test runner."""

import shutil
import subprocess
from pathlib import Path

import pytest

SPEC = Path(__file__).parents[1] / "website/playground-tests/line-fields.test.mjs"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_playground_line_field_parsing() -> None:
    result = subprocess.run(
        ["node", "--test", str(SPEC)], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stdout + result.stderr
