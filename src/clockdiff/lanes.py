"""Turn a measured run into lanes: what a timeline draws and a cost table ranks.

A lane is one service's startup as a row of consecutive spans, each an offset
from the run's start. This is the `storefront` fixture's `api`, gated on
`postgres`, `migrations` and `cache`:

```text
  0.11s                       7.15s       8.02s        9.99s
  |----------- wait -----------|-- boot ---|--- dead ---|
  created                     started     probe passes declared healthy
```

Two of the span kinds are what a reader is looking for, and they are not the
same kind of claim. `dead` is waste: the service was ready and nothing knew. A
`wait` is correct by construction: the service was gated and the gate had not
cleared. Keeping them separate is what stops a total of "lost" time adding the
two together.

Costs are borrowed from a call-graph profiler. `ready_at` is inclusive: from
the start of the run to the moment the service counted as ready to anything
waiting on it, so it carries everything it waited on. `own` is exclusive:
from its own start to that moment. Sorting by `ready_at` answers which service
is on the hook for the wall clock, which no per-service duration can. In the
diagram, `api`'s probe first passes at 8.02s and it is declared healthy at
9.99s, so `ready_at` is 9.99s, `own` is 2.84s and `dead` is 1.97s.

This is a port of the React viewer's `viewer/src/lib/run.ts`, readable at
commit `098b7d6`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from clockdiff.model import Outcome, Run, Service


class SpanKind(StrEnum):
    """What a service was doing over one span, in the order a startup goes."""

    # Created, not yet started, and nothing gating it: Docker's own latency.
    CREATE = "create"
    # Created and held by `depends_on` until its gates cleared.
    WAIT = "wait"
    # Started and working towards ready.
    BOOT = "boot"
    # Ready, and nothing had noticed yet. The only recoverable kind.
    DEAD = "dead"
    # Healthchecked and never passed. Looks like dead time and is not: there
    # was no moment of readiness to be late about.
    PROBING = "probing"
    # Running with no readiness signal, or past the one it had.
    RAN = "ran"
    # Exited on its own, successfully.
    DONE = "done"
    # Exited non-zero.
    CRASHED = "crashed"


# What each kind of span means, in the words the interactive report shows
# beside it. A colour's name alone ("dead") does not say what happened.
MEANING: dict[SpanKind, str] = {
    SpanKind.CREATE: "created, with nothing holding it: Docker's own start latency",
    SpanKind.WAIT: "held by depends_on until what it waits on met its condition",
    SpanKind.BOOT: "starting up, until its healthcheck passed or its port accepted",
    SpanKind.DEAD: (
        "ready, but Docker had not run its next healthcheck yet; "
        "start_period with a short start_interval recovers this"
    ),
    SpanKind.PROBING: (
        "healthchecked and never passed, so no time here was recoverable"
    ),
    SpanKind.RAN: "running, with nothing further to measure",
    SpanKind.DONE: "ran and exited cleanly",
    SpanKind.CRASHED: "ran and exited non-zero",
}


@dataclass(frozen=True)
class Span:
    """One stretch of a lane, as offsets from the run's start.

    `end` is None when the run ended without the span closing. A pending lane
    has no right edge and must not be drawn with a made-up one.
    """

    kind: SpanKind
    start: timedelta
    end: timedelta | None


@dataclass(frozen=True)
class Lane:
    """One service's row: its spans and what its startup cost."""

    service: Service
    spans: tuple[Span, ...]

    # Recoverable time: its probe had passed, and its healthcheck was not yet
    # declared passing. None, not zero, for a service that never passed or
    # has no healthcheck; those have a different problem.
    dead: timedelta | None

    # Inclusive cost: from the run's start to declared healthy, accepting, or
    # exited cleanly, whichever is its readiness signal. None if it never got
    # there, a crash included.
    ready_at: timedelta | None

    # Exclusive cost: from its own start to the same moment.
    own: timedelta | None

    @property
    def name(self) -> str:
        return self.service.name

    @property
    def outcome(self) -> Outcome:
        return self.service.outcome


@dataclass(frozen=True)
class Profile:
    """A run's lanes, sorted by name, and the extent of its time axis."""

    run: Run
    lanes: tuple[Lane, ...]

    # The last observed moment, as an offset. The axis ends here, and a
    # pending lane runs to it without claiming it ended there.
    duration: timedelta


def profile(run: Run) -> Profile:
    """Build the lanes for every measured service in `run`.

    Services in `run.already_running` get no lane: nothing about them was
    observed.
    """
    lanes = tuple(_lane(run, run.services[name]) for name in sorted(run.services))
    ends = [
        span.end if span.end is not None else span.start
        for lane in lanes
        for span in lane.spans
    ]
    return Profile(run=run, lanes=lanes, duration=max(ends, default=timedelta(0)))


def _lane(run: Run, service: Service) -> Lane:
    def offset(moment: datetime | None) -> timedelta | None:
        return None if moment is None else moment - run.t0

    created = offset(service.created)
    started = offset(service.start)
    predicate_true = offset(service.predicate_true)
    declared_healthy = offset(service.declared_healthy)
    declared_unhealthy = offset(service.declared_unhealthy)
    accepting = offset(service.accepting)
    exited = offset(service.exited)

    spans: list[Span] = []

    # The gap from created to started is a wait only when something was
    # holding the service. Ungated, it is Docker's own create-to-start
    # latency, and drawing it as a wait would invent an edge the compose file
    # does not have.
    if created is not None and started is not None and started > created:
        kind = SpanKind.WAIT if service.depends_on else SpanKind.CREATE
        spans.append(Span(kind, created, started))

    if started is not None:
        if predicate_true is not None:
            spans.append(Span(SpanKind.BOOT, started, predicate_true))
            # The finding: its probe passed at `predicate_true`, and nothing
            # acted on it until `declared_healthy`.
            if declared_healthy is not None and declared_healthy > predicate_true:
                spans.append(Span(SpanKind.DEAD, predicate_true, declared_healthy))
        elif declared_unhealthy is not None:
            spans.append(Span(SpanKind.PROBING, started, declared_unhealthy))
        elif accepting is not None:
            spans.append(Span(SpanKind.BOOT, started, accepting))
            spans.append(Span(SpanKind.RAN, accepting, exited))
        elif exited is not None:
            # A one-shot and a crash both just stop, and the lane has to tell
            # them apart: a stack whose migrations died looks healthy from
            # every other angle.
            kind = (
                SpanKind.CRASHED
                if service.outcome is Outcome.CRASHED
                else SpanKind.DONE
            )
            spans.append(Span(kind, started, exited))
        else:
            # Nothing ever resolved. Left open on purpose.
            spans.append(Span(SpanKind.RAN, started, None))

    # A service declared healthy or unhealthy keeps running, and one that
    # later exits stops. The lane continues from its last known moment.
    settled = declared_healthy if declared_healthy is not None else declared_unhealthy
    if settled is not None and exited is not None and exited > settled:
        spans.append(Span(SpanKind.DONE, settled, exited))

    # Clamped at zero: Docker's own probe can pass a few milliseconds before
    # clockdiff's, and nothing is recoverable from that.
    dead = (
        max(timedelta(0), declared_healthy - predicate_true)
        if predicate_true is not None and declared_healthy is not None
        else None
    )

    # An exit is a one-shot's readiness only when it succeeded. The React
    # viewer took any exit, which ranked a crash as if it had done its job.
    completed = exited if service.outcome is Outcome.COMPLETED else None
    ready_at = next(
        (m for m in (declared_healthy, accepting, completed) if m is not None), None
    )
    own = (
        max(timedelta(0), ready_at - started)
        if ready_at is not None and started is not None
        else None
    )

    return Lane(service, tuple(spans), dead=dead, ready_at=ready_at, own=own)


def dead_time_reason(lane: Lane) -> str | None:
    """Say why a lane has no dead-time figure, or None if it has one.

    Each outcome without a figure gets its own reason. A service with no
    healthcheck has no figure because nothing declared it ready, not because
    it wasted nothing, and the returned text says which.
    """
    if lane.dead is not None:
        return None
    match lane.outcome:
        case Outcome.NO_READINESS:
            return (
                "no healthcheck and no declared port, so nothing ever declared "
                "it ready: there is no moment to be late about"
            )
        case Outcome.ACCEPTING:
            return (
                "no healthcheck: readiness was measured by its port accepting, "
                "which nothing was waiting on"
            )
        case Outcome.UNHEALTHY:
            return (
                "probed until it was declared unhealthy and never passed, so "
                "none of that time was recoverable"
            )
        case Outcome.PENDING:
            return "still starting when the run ended"
        case Outcome.CRASHED:
            return "exited before anything declared it ready"
        case Outcome.COMPLETED:
            return "ran to completion, so there was no readiness to be late about"
        case Outcome.HEALTHY:
            # Declared healthy, but clockdiff's own probe never succeeded:
            # the daemon's moment is known and the real one is not.
            return (
                "declared healthy, but its healthcheck was never seen passing "
                "out of band, so the gap cannot be measured"
            )
