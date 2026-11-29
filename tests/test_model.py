from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from clockdiff.model import (
    Condition,
    Dependency,
    Run,
    Service,
    parse_depends_on,
)

T0 = datetime(2026, 8, 10, 15, 49, 9, tzinfo=UTC)


def run_of(*services: Service, all_started: bool = True) -> Run:
    run = Run(project="test", t0=T0, all_started=all_started)
    for service in services:
        run.services[service.name] = service
    return run


def test_unresolved_healthcheck_holds_the_run_until_the_container_exits() -> None:
    # A crashing container fails every probe, so "our probe succeeded" is
    # false for it forever. Ending the run on that basis stops waiting for the
    # one service that is failing, so the crash goes unreported. Completion
    # keys off what the container declares.
    backend = Service("backend", start=T0, has_healthcheck=True)
    run = run_of(backend)
    assert not run.settled()

    backend.finished = True
    backend.exit_code = 1
    assert run.settled()


@pytest.mark.parametrize(
    ("service", "settled"),
    [
        (Service("s", start=T0, has_healthcheck=True, declared_healthy=T0), True),
        (Service("s", start=T0, has_healthcheck=True, declared_unhealthy=T0), True),
        (Service("s", start=T0, has_healthcheck=True, finished=True), True),
        (Service("s", start=T0, has_healthcheck=True), False),
        (Service("s", start=T0), True),
        # Started but not yet inspected: has_healthcheck is not known, so it
        # reads False and would otherwise look finished.
        (Service("s", start=T0, probe_pending=True), False),
        # Created and held behind a dependency, so it has not started.
        (Service("s"), False),
    ],
    ids=[
        "healthy",
        "unhealthy",
        "exited",
        "still probing",
        "no healthcheck, started",
        "not yet inspected",
        "created, not started",
    ],
)
def test_settled_by_outcome(service: Service, settled: bool) -> None:
    assert run_of(service).settled() is settled


def test_not_settled_before_compose_returns() -> None:
    # Until `compose up -d` returns, a gated service has not been created and
    # is absent from the map, so the services present can all be finished
    # while the run is not.
    db = Service("db", has_healthcheck=True, declared_healthy=T0)
    assert not run_of(db, all_started=False).settled()


def test_dependencies_met_is_the_slowest_dependency() -> None:
    app = Service("app")
    app.set_depends_on(
        [
            Dependency("fast", Condition.HEALTHY),
            Dependency("slow", Condition.HEALTHY),
        ]
    )
    run = run_of(
        Service("fast", declared_healthy=T0 + timedelta(seconds=1)),
        Service("slow", declared_healthy=T0 + timedelta(seconds=5)),
        app,
    )

    assert run.dependencies_met("app") == T0 + timedelta(seconds=5)


def test_dependencies_met_is_unknown_when_a_condition_was_never_seen() -> None:
    # A maximum over the conditions that were seen would read as a fast start.
    # `cache` is met, so that maximum exists here and must not be returned.
    app = Service("app")
    app.set_depends_on(
        [
            Dependency("cache", Condition.HEALTHY),
            Dependency("seed", Condition.COMPLETED),
        ]
    )
    run = run_of(Service("cache", declared_healthy=T0), Service("seed"), app)

    assert run.dependencies_met("app") is None


def test_parse_depends_on_label() -> None:
    # The format is compose's container label. Its entry order follows
    # neither the compose file nor the alphabet.
    label = "seed:service_completed_successfully:false,cache:service_healthy:false"
    assert parse_depends_on(label) == [
        Dependency("seed", Condition.COMPLETED),
        Dependency("cache", Condition.HEALTHY),
    ]
    assert parse_depends_on("") == []
    assert parse_depends_on("cache") == []


def test_depends_on_is_set_once() -> None:
    # depends_on is baked into a container's labels at creation, so a restart
    # re-emits start with the same edges. The first set is authoritative.
    app = Service("app")
    app.set_depends_on([Dependency("cache", Condition.HEALTHY)])
    app.set_depends_on([])

    assert app.depends_on == [Dependency("cache", Condition.HEALTHY)]
