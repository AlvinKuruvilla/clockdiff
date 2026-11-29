from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from pathlib import Path

from clockdiff.check import Finding, Summary
from clockdiff.model import Condition, Dependency, Run
from clockdiff.report import write_check, write_diff, write_profile
from clockdiff.runfile import loads, to_run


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


FIXTURES = Path(__file__).parent / "fixtures"


def diff(before: Run, after: Run) -> str:
    out = io.StringIO()
    write_diff(out, before, after, "before.json", "after.json")
    return out.getvalue()


def rows(text: str) -> dict[tuple[str, str], list[str]]:
    # Each data row by (section, service): its before, after, change and
    # percent cells, whatever the column widths.
    found: dict[tuple[str, str], list[str]] = {}
    section = ""
    for line in text.splitlines():
        if line in ("dead", "ready at", "own", "blocked"):
            section = line
        elif line.startswith("  "):
            name, *cells = line.split()
            found[(section, name)] = cells
    return found


def test_diff_of_precoglys_healthcheck_fix() -> None:
    # Two real recordings of precogly, before and after db's healthcheck got
    # start_period and start_interval. A change written after-minus-before
    # the wrong way round, or a percentage of the wrong side, shows here.
    before, after = (
        to_run(loads((FIXTURES / f"run_precogly_{side}.json").read_text()))
        for side in ("before", "after")
    )

    found = rows(diff(before, after))

    assert found[("dead", "db")] == ["4.85s", "70ms", "-4.78s", "-98.5%"]
    assert found[("blocked", "backend")] == ["5.78s", "750ms", "-5.03s", "-86.9%"]
    assert found[("own", "backend")] == ["7.68s", "7.8s", "+110ms", "+1.5%"]
    assert "stack settled     13.68s  8.76s  -4.92s  -36.0%" in diff(before, after)


def test_diff_names_outcome_changes_and_never_invents_a_zero() -> None:
    # A service that now crashes is the headline, ahead of any timing. A
    # service missing from one run has no figure there; a change from zero
    # would claim it had been instant.
    before = Run(project="demo", t0=START)
    api = before.service("api")
    api.start, api.has_healthcheck = START, True
    api.predicate_true = START + timedelta(milliseconds=200)
    api.declared_healthy = START + timedelta(seconds=5)

    after = Run(project="demo", t0=START)
    api = after.service("api")
    api.start, api.finished, api.exit_code = START, True, 1
    api.exited = START + timedelta(seconds=1)
    worker = after.service("worker")
    worker.start = START
    worker.accepting = START + timedelta(seconds=2)
    worker.expects_port = True

    text = diff(before, after)

    assert text.index("api: healthy → crashed") < text.index("dead")
    assert "worker: not in this run → accepting" in text
    assert rows(text)[("ready at", "worker")] == ["—", "2s"]


def test_diff_gives_no_percentage_of_a_zero_baseline() -> None:
    # Dead time clamped to zero before, then some after: a percentage of zero
    # is undefined, and computing one would raise.
    def run(dead_ms: int) -> Run:
        r = Run(project="demo", t0=START)
        db = r.service("db")
        db.start, db.has_healthcheck = START, True
        db.predicate_true = START + timedelta(milliseconds=200)
        db.declared_healthy = START + timedelta(milliseconds=200 + dead_ms)
        return r

    assert rows(diff(run(0), run(70)))[("dead", "db")] == ["0s", "70ms", "+70ms"]
