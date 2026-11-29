"""Smoke tests for clockdiff."""

from __future__ import annotations

import clockdiff


def test_version_is_set() -> None:
    assert clockdiff.__version__


def test_main_runs() -> None:
    from clockdiff.main import main

    assert main([]) == 0
