from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from clockdiff.check import Finding, find_inert_start_intervals
from clockdiff.compose import ComposeError, load_project

FIXTURES = Path(__file__).parent / "fixtures"


def test_inert_start_intervals_in_tuned_fixture() -> None:
    # The only coverage CI has of the rule, since the corpus is local. It is
    # also the only coverage anywhere of an absent start_period: all 13 corpus
    # findings set `start_period: 0s`.
    project = load_project([FIXTURES / "tuned.yml"], cwd=FIXTURES)

    assert find_inert_start_intervals(project) == [
        Finding("cache", timedelta(milliseconds=250), start_period_set=False),
        Finding("postgres", timedelta(milliseconds=250), start_period_set=True),
    ]
    # Not flagged: `queue` is configured correctly, and `worker` has
    # `test: ["NONE"]`, which the Go version flagged as though it would run.


def test_corpus_inert_start_intervals(corpus: Path) -> None:
    # Known answer from the population scan that preceded this tool: 17
    # services across 254 repos set start_interval, 13 of them inertly, and
    # all 13 sit in one project.
    by_file: dict[str, int] = {}
    for path in sorted(corpus.iterdir()):
        try:
            project = load_project([path], cwd=corpus)
        except ComposeError:
            continue
        if findings := find_inert_start_intervals(project):
            by_file[path.name] = len(findings)

    assert by_file == {"Synapsecom__coolblock-panel.yml": 13}


def test_corpus_correct_start_intervals_are_not_flagged(corpus: Path) -> None:
    # Three services that set both keys correctly. Without this, a check that
    # flagged every start_interval would still fail the total above, but
    # would not say why.
    project = load_project([corpus / "qnimbus__bunq.yml"], cwd=corpus)

    with_start_interval = [
        name
        for name, service in project.services.items()
        if service.healthcheck and service.healthcheck.start_interval is not None
    ]
    assert len(with_start_interval) == 3
    assert find_inert_start_intervals(project) == []
