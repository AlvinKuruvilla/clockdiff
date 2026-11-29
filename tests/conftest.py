from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture
def corpus() -> Path:
    """Return the validation corpus directory, skipping the test without it.

    Read from `CLOCKDIFF_CORPUS`, defaulting to
    `~/Dev/oss/precogly/tmp/clockdiff/corpus`. The corpus lives outside this
    repository, so CI never has it.
    """
    path = Path(
        os.environ.get(
            "CLOCKDIFF_CORPUS",
            Path.home() / "Dev/oss/precogly/tmp/clockdiff/corpus",
        )
    )
    if not path.is_dir():
        pytest.skip(f"corpus not present at {path}")
    return path
