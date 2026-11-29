"""The observed startup of one `docker compose up`, service by service.

Every timestamp is the host's wall clock, timezone-aware, taken when the
observation arrived. Daemon timestamps are not used: on Docker Desktop the VM
clock drifts from the host's, so mixing the two corrupts every subtraction. No
monotonic reading is kept either. The run file stores these same wall-clock
moments, so the live report and anything reading the run file compute the
same durations from the same numbers.

An unobserved moment is `None`, and so is any duration with an unobserved end.
A service that never went healthy and one that went healthy instantly must not
both read as zero.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum


class Condition(StrEnum):
    """A compose `depends_on` condition."""

    HEALTHY = "service_healthy"
    STARTED = "service_started"
    COMPLETED = "service_completed_successfully"


@dataclass(frozen=True)
class Dependency:
    """One `depends_on` edge: wait for `service` to satisfy `condition`."""

    service: str

    # A plain string so a condition this version does not know survives
    # parsing. It then never reads as met, which leaves the gate unknown
    # rather than computed from the other edges alone.
    condition: str


def parse_depends_on(label: str) -> list[Dependency]:
    """Parse compose's `com.docker.compose.depends_on` container label.

    The label looks like

        seed:service_completed_successfully:false,cache:service_healthy:false

    The third field is restart-on-change and is not used. Entries without a
    condition are skipped.
    """
    dependencies: list[Dependency] = []
    for entry in label.split(",") if label else []:
        parts = entry.split(":")
        if len(parts) >= 2:
            dependencies.append(Dependency(service=parts[0], condition=parts[1]))
    return dependencies


class Outcome(StrEnum):
    """How far a service got.

    Every derived question (did it crash, is it still going, is there anything
    to measure) resolves to this one value, so the answers cannot contradict
    each other the way independent booleans can. The values are written into
    run files: renaming one breaks every reader.
    """

    PENDING = "pending"
    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"
    CRASHED = "crashed"
    COMPLETED = "completed"

    # No healthcheck, but seen listening on a port it declares.
    ACCEPTING = "accepting"

    # Started, and declares neither a healthcheck nor a port. Compose treats
    # service_started as satisfied the instant it starts, so starting is all
    # the readiness there is to have.
    NO_READINESS = "no-readiness"


def _measured(start: datetime | None, end: datetime | None) -> timedelta | None:
    if start is None or end is None:
        return None
    return end - start


@dataclass
class Service:
    """One compose service's startup, filled in as events arrive."""

    name: str

    # A gated service is created early and held, so created -> start is what
    # it spent waiting on its dependencies.
    created: datetime | None = None
    start: datetime | None = None

    # Set only if the run was still watching when the die event arrived.
    exited: datetime | None = None

    # When clockdiff's own run of the healthcheck command first passed, which
    # is when the service actually became ready.
    predicate_true: datetime | None = None

    declared_healthy: datetime | None = None

    # When the daemon gave up, after `retries` failures.
    declared_unhealthy: datetime | None = None

    # When a port the container declares first appeared as LISTEN in its own
    # /proc/net/tcp.
    accepting: datetime | None = None

    # Kept to fetch logs after the run for anything that crashed.
    container_id: str = ""

    # The container was not running when the run ended, whether or not its
    # die event was seen.
    finished: bool = False

    # Meaningful only once `finished` is set.
    exit_code: int = 0

    # The tail of a crashed container's output.
    crash_log: list[str] = field(default_factory=list)

    # What the container declares, known once it is inspected. Neither means
    # "observed": a container that crashes declares both and delivers neither,
    # and only the declaration says whether an outcome is still owed.
    has_healthcheck: bool = False
    expects_port: bool = False

    # Set between the container starting and its prober reporting. Without it
    # a service that has only just started looks finished, because
    # has_healthcheck is not known yet and reads False.
    probe_pending: bool = False

    # None until the container's labels are seen; an empty list is a service
    # with no dependencies.
    depends_on: list[Dependency] | None = None

    def set_depends_on(self, dependencies: list[Dependency]) -> None:
        """Record the service's edges, keeping the first set.

        depends_on is baked into a container's labels at creation, so a
        restart re-emits start with the same edges.
        """
        if self.depends_on is None:
            self.depends_on = dependencies

    @property
    def gap(self) -> timedelta | None:
        """Dead time between the service becoming ready and Docker noticing."""
        return _measured(self.predicate_true, self.declared_healthy)

    @property
    def boot(self) -> timedelta | None:
        """How long the service took to actually become ready."""
        return _measured(self.start, self.predicate_true)

    @property
    def ran(self) -> timedelta | None:
        """How long the container was up before it exited."""
        return _measured(self.start, self.exited)

    @property
    def serving(self) -> timedelta | None:
        """How long the service took to start accepting connections."""
        return _measured(self.start, self.accepting)

    @property
    def outcome(self) -> Outcome:
        """Classify the service.

        A container declaring a healthcheck has three terminal states
        (healthy, unhealthy, dead) and stays pending until one of them, which
        is what lets a run finish on events rather than on a timer.
        """
        # A non-zero exit outranks anything the service managed first. A zero
        # exit is a one-shot doing its job, possibly one that something waits
        # on with service_completed_successfully.
        if self.finished:
            return Outcome.CRASHED if self.exit_code != 0 else Outcome.COMPLETED
        if self.declared_unhealthy is not None:
            return Outcome.UNHEALTHY
        if self.declared_healthy is not None:
            return Outcome.HEALTHY
        if self.start is None or self.probe_pending or self.has_healthcheck:
            return Outcome.PENDING

        # A container that exposes a port is asserting it will listen on one,
        # so that assertion is owed an answer the same way a healthcheck is.
        if self.expects_port and self.accepting is None:
            return Outcome.PENDING
        if self.accepting is not None:
            return Outcome.ACCEPTING
        return Outcome.NO_READINESS


@dataclass
class Run:
    """One observed `docker compose up`."""

    project: str
    t0: datetime
    services: dict[str, Service] = field(default_factory=dict)

    # Services already up before the run began. Compose leaves a running
    # container alone and Docker emits no events for it, so these have no
    # measurements. Listing them separates "no startup cost" from "not
    # observed".
    already_running: list[str] = field(default_factory=list)

    # Set when `compose up -d` returns. Until then a gated service has not
    # been created and is absent from `services`.
    all_started: bool = False

    def service(self, name: str) -> Service:
        """Return the named service's record, creating it on first mention.

        Nothing orders which event for a service arrives first, so no caller
        can assume the record exists.
        """
        if name not in self.services:
            self.services[name] = Service(name)
        return self.services[name]

    def dependencies_met(self, name: str) -> datetime | None:
        """When the last of a service's dependencies met its condition.

        This is the earliest moment compose could have started it. None when
        the service has no dependencies, or when any one of them was never
        seen to meet its condition: a maximum over the rest would read as a
        fast start.
        """
        service = self.services.get(name)
        if service is None or not service.depends_on:
            return None

        # All conditions must hold at once, so the service waits for
        # whichever is met last.
        latest: datetime | None = None
        for dependency in service.depends_on:
            met = self.condition_met(dependency)
            if met is None:
                return None
            if latest is None or met > latest:
                latest = met
        return latest

    def condition_met(self, dependency: Dependency) -> datetime | None:
        """When `dependency`'s condition was satisfied, or None if never seen.

        `service_healthy` is met when the healthcheck is declared passing,
        which is where dead time accrues, not when the service was actually
        ready. `service_started` is met the instant the container starts,
        whether or not anything inside it is listening.
        """
        service = self.services.get(dependency.service)
        if service is None:
            return None
        if dependency.condition == Condition.HEALTHY:
            return service.declared_healthy
        if dependency.condition == Condition.STARTED:
            return service.start
        if dependency.condition == Condition.COMPLETED:
            return service.exited
        return None

    def blocked(self, name: str) -> timedelta | None:
        """How long a gated service sat created but not started."""
        service = self.services.get(name)
        if service is None or self.dependencies_met(name) is None:
            return None
        return _measured(service.created, service.start)

    def settled(self) -> bool:
        """Whether every service has reached an outcome."""
        return self.all_started and all(
            service.outcome is not Outcome.PENDING for service in self.services.values()
        )
