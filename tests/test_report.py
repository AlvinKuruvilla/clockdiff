from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta

from clockdiff.check import Finding, Summary
from clockdiff.model import Condition, Dependency, Run
from clockdiff.report import write_check, write_profile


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


START = datetime(2026, 8, 10, 9, 0, 0, tzinfo=UTC)


def profile(run: Run) -> str:
    out = io.StringIO()
    write_profile(out, run)
    return out.getvalue()


def test_profile_names_every_service_it_could_not_measure() -> None:
    # A stack that is already up produces no events, so the run comes back
    # empty. Printing nothing would read as a stack with no startup cost.
    run = Run(project="precogly", t0=START, already_running=["db", "backend"])

    got = profile(run)

    assert "db       already running, not measured" in got
    assert "backend  already running, not measured" in got
    assert "docker compose -p precogly down" in got


def test_profile_flags_partial_runs() -> None:
    # A service compose left alone must not be confused with one that started
    # instantly, and a measured one must not be listed as skipped.
    run = Run(project="precogly", t0=START, already_running=["backend", "db"])
    run.service("backend").start = START

    got = profile(run)

    assert "backend  already running" not in got
    assert "db       already running, not measured" in got


def test_blocked_is_reported_even_when_its_length_is_unknown() -> None:
    # A container compose starts rather than creates emits no create event,
    # so how long it was held is unknown. Dropping the row would read as a
    # service that waited for nothing.
    run = Run(project="demo", t0=START)
    db = run.service("db")
    db.start = db.declared_healthy = START
    api = run.service("api")
    api.start = START
    api.set_depends_on([Dependency("db", Condition.HEALTHY)])

    assert "blocked on db, for how long is unknown" in profile(run)


def test_durations_round_half_away_from_zero() -> None:
    # Go's Duration.Round, which the Go version printed with. Python's round()
    # rounds a half to even and would print 4.9s for the first gap. The second
    # gap is negative: Docker's probe passed 5 ms before clockdiff's.
    run = Run(project="demo", t0=START)
    slow = run.service("slow")
    slow.start = START
    slow.predicate_true = START + timedelta(milliseconds=100)
    slow.declared_healthy = START + timedelta(milliseconds=5005)
    early = run.service("early")
    early.start = START
    early.predicate_true = START + timedelta(milliseconds=4925)
    early.declared_healthy = START + timedelta(milliseconds=4920)

    got = profile(run)

    assert "slow   ready 100ms, declared healthy 5.01s, 4.91s dead" in got
    assert "early  ready 4.93s, declared healthy 4.92s, -10ms dead" in got
