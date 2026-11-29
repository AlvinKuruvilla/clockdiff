from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from clockdiff.compose import ComposeError, load_project

FIXTURES = Path(__file__).parent / "fixtures"


def test_durations_survive_compose_serialization() -> None:
    # Goes through the real `docker compose config` rather than feeding the
    # parser strings, so a compose release that changes how it writes
    # durations fails here instead of in every user's `check`.
    project = load_project([FIXTURES / "healthchecks.yml"], cwd=FIXTURES)
    health = project.services["durations"].healthcheck
    assert health is not None

    assert health.interval == timedelta(seconds=90)  # emitted as "1m30s"
    assert health.timeout == timedelta(seconds=1.5)
    assert health.start_period == timedelta(0)  # present, distinct from absent
    assert health.start_interval == timedelta(milliseconds=250)


def test_none_test_is_inactive_like_disable() -> None:
    # Compose turns `disable: true` into a flag but passes `test: ["NONE"]`
    # through, so checking only the flag treats NONE as a live healthcheck.
    # The Go version did exactly that.
    project = load_project([FIXTURES / "healthchecks.yml"], cwd=FIXTURES)

    def active(name: str) -> bool:
        health = project.services[name].healthcheck
        assert health is not None
        return health.active

    assert active("durations")
    assert not active("none")
    assert not active("disabled")


def test_corpus_loads_and_every_failure_is_composes() -> None:
    corpus = Path(
        os.environ.get(
            "CLOCKDIFF_CORPUS",
            Path.home() / "Dev/oss/precogly/tmp/clockdiff/corpus",
        )
    )
    if not corpus.is_dir():
        pytest.skip(f"corpus not present at {corpus}")

    loaded = 0
    ours: dict[str, str] = {}
    for path in sorted(corpus.iterdir()):
        try:
            load_project([path], cwd=corpus)
        except ComposeError as err:
            # A file compose itself rejects is the corpus's problem. A file
            # compose accepts and the model rejects is a field typed too
            # strictly for real data.
            if isinstance(err.__cause__, ValidationError):
                ours[path.name] = str(err.__cause__)
            continue
        loaded += 1

    assert not ours, ours
    # A loading regression shrinks the population `check` runs over, which
    # presents as the check going quiet rather than as a failure. 188 of 254
    # loaded when this was written (2026-11-29), the same 188 as the Go loader.
    assert loaded >= 185
