from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from clockdiff.lanes import Lane, Profile, SpanKind, dead_time_reason, profile
from clockdiff.model import Condition, Dependency, Outcome
from clockdiff.runfile import loads, to_run

# Written by Go's report.WriteJSON for the React viewer's tests, which these
# are translated from. One service of each outcome, and `mailhog` already
# running. A run file rather than hand-built services, so the lanes are built
# from what the format actually carries.
FIXTURE = Path(__file__).parent / "fixtures" / "run_go_storefront.json"


def ms(n: float) -> timedelta:
    return timedelta(milliseconds=n)


@pytest.fixture(scope="module")
def storefront() -> Profile:
    return profile(to_run(loads(FIXTURE.read_text())))


def lane(storefront: Profile, name: str) -> Lane:
    return next(each for each in storefront.lanes if each.name == name)


def kinds(storefront: Profile, name: str) -> list[SpanKind]:
    return [span.kind for span in lane(storefront, name).spans]


def test_dead_time_is_claimed_where_a_healthcheck_passed_late(
    storefront: Profile,
) -> None:
    # Probe passed at 412ms, declared healthy at 5310ms; the 4898ms gap is the
    # dead time the tool reports.
    assert lane(storefront, "postgres").dead == ms(4898)


def test_dead_time_is_not_claimed_without_a_moment_of_readiness(
    storefront: Profile,
) -> None:
    # metrics probed until 31.2s and failed, so none of that was ever
    # recoverable; counting it would outweigh the real finding. docs had no
    # readiness signal at all.
    assert lane(storefront, "metrics").dead is None
    assert lane(storefront, "docs").dead is None
    assert SpanKind.PROBING in kinds(storefront, "metrics")
    assert SpanKind.DEAD not in kinds(storefront, "metrics")


def test_a_wait_needs_something_holding_the_service(storefront: Profile) -> None:
    # postgres has no depends_on, so its created-to-started gap is Docker's
    # own latency. Drawing it as a wait would invent an edge.
    assert SpanKind.WAIT in kinds(storefront, "api")
    assert SpanKind.CREATE in kinds(storefront, "postgres")
    assert SpanKind.WAIT not in kinds(storefront, "postgres")


def test_an_unresolved_lane_is_left_open(storefront: Profile) -> None:
    assert lane(storefront, "reports").outcome is Outcome.PENDING
    assert lane(storefront, "reports").spans[-1].end is None


def test_a_crash_is_told_apart_from_a_clean_exit(storefront: Profile) -> None:
    assert SpanKind.CRASHED in kinds(storefront, "search")
    assert SpanKind.DONE in kinds(storefront, "migrations")
    assert SpanKind.CRASHED not in kinds(storefront, "migrations")


def test_cost_separates_what_a_service_waited_on_from_what_it_did(
    storefront: Profile,
) -> None:
    # Ready at 9.99s having spent 2.84s of its own: the rest was its
    # dependencies, which is the ordering the timeline alone cannot give.
    api = lane(storefront, "api")
    assert (api.ready_at, api.own) == (ms(9990), ms(2840))


def test_a_service_that_never_readied_has_no_cost_rather_than_zero(
    storefront: Profile,
) -> None:
    # Sorting by cost would otherwise put these first or last as though
    # they had been instant. search crashed at 1.89s; the React viewer took
    # that exit as readiness.
    for name in ("reports", "search"):
        assert (lane(storefront, name).ready_at, lane(storefront, name).own) == (
            None,
            None,
        )


def test_every_lane_without_dead_time_says_why(storefront: Profile) -> None:
    assert dead_time_reason(lane(storefront, "postgres")) is None
    reasons = {
        each.name: dead_time_reason(each)
        for each in storefront.lanes
        if each.dead is None
    }
    assert all(reasons.values()), reasons
    # Never probed and probed-and-failed are different situations.
    assert "no healthcheck" in str(reasons["docs"])
    assert "never passed" in str(reasons["metrics"])


@pytest.mark.parametrize(
    ("dependency", "met"),
    [
        # Declared healthy, not when the probe passed at 412ms: it is the
        # later moment that released anything waiting on postgres.
        (Dependency("postgres", Condition.HEALTHY), ms(5310)),
        (Dependency("migrations", Condition.COMPLETED), ms(7120)),
        (Dependency("api", Condition.STARTED), ms(7150)),
        # Never declared healthy, so an edge waiting on it has no moment to
        # start from and must not be drawn from a guess.
        (Dependency("metrics", Condition.HEALTHY), None),
    ],
)
def test_depends_on_conditions_are_met_at_their_own_moment(
    storefront: Profile, dependency: Dependency, met: timedelta | None
) -> None:
    run = storefront.run
    at = run.condition_met(dependency)

    assert (None if at is None else at - run.t0) == met


def test_the_axis_ends_at_the_last_observed_moment(storefront: Profile) -> None:
    assert storefront.duration == ms(31200)


def test_unmeasured_services_get_no_lane(storefront: Profile) -> None:
    assert "mailhog" in storefront.run.already_running
    assert "mailhog" not in [each.name for each in storefront.lanes]
