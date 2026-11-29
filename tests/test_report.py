from __future__ import annotations

import io
from datetime import timedelta

from clockdiff.check import Finding, Summary
from clockdiff.report import write_check


def render(findings: list[Finding], summary: Summary) -> str:
    out = io.StringIO()
    write_check(out, "compose.yml", findings, summary)
    return out.getvalue()


def test_clean_report_is_never_silent() -> None:
    # Printing nothing for a clean file is the behaviour that made `check`
    # look broken on the stack it was written for.
    got = render([], Summary(services=4, healthchecked=1))

    assert "compose.yml" in got
    assert "no inert start_intervals" in got
    assert "4 services, 1 with a healthcheck" in got
    assert "needs a measured run" in got


def test_absent_and_zero_start_period_read_differently() -> None:
    # They are fixed differently: one key is missing, the other is present
    # and useless.
    got = render(
        [
            Finding("cache", timedelta(milliseconds=250), start_period_set=False),
            Finding("postgres", timedelta(milliseconds=250), start_period_set=True),
        ],
        Summary(services=2, healthchecked=2),
    )

    assert "start_interval: 250ms has no effect" in got
    assert "start_period is absent" in got
    assert "start_period is 0s" in got
    assert "2 inert start_intervals found" in got


def test_no_healthcheck_says_no_gap_is_possible() -> None:
    # A different claim from "not statically decidable": with no healthcheck
    # there is no declared-healthy moment to be late.
    got = render([], Summary(services=4, healthchecked=0))

    assert "4 services, none with a healthcheck" in got
    assert "Nothing here can show a quantization gap" in got
