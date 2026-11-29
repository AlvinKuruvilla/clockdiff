"""Render clockdiff's results for a terminal."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import TextIO

from clockdiff.check import Finding, Summary
from clockdiff.goduration import format_go_duration
from clockdiff.model import Outcome, Run, Service


def write_check(
    out: TextIO, header: str, findings: Sequence[Finding], summary: Summary
) -> None:
    """Render a static pass over one compose project."""
    out.write(f"{header}\n\n")
    if findings:
        _write_findings(out, findings)
    else:
        out.write("no inert start_intervals\n\n")
    out.write(_undecided(summary) + "\n")


def _write_findings(out: TextIO, findings: Sequence[Finding]) -> None:
    # Service names set the column, and the explanation hangs under the message
    # rather than under the name, so the two lines read as one entry.
    width = max(len(finding.service) for finding in findings)
    hang = " " * (2 + width + 3)

    for finding in findings:
        cause = (
            "start_period is 0s"
            if finding.start_period_set
            else "start_period is absent"
        )
        interval = format_go_duration(finding.start_interval)
        out.write(
            f"  {finding.service:<{width}}   start_interval: {interval} has no effect\n"
        )
        out.write(f"{hang}{cause}, so probes never enter the tight interval.\n\n")

    out.write(f"{_count(len(findings), 'inert start_interval')} found\n\n")


def _undecided(summary: Summary) -> str:
    # Names what a static pass could not settle. An interval that reads as
    # tuned is invisible here and can still be wasting seconds.
    services = _count(summary.services, "service")
    if summary.healthchecked == 0:
        return (
            f"{services}, none with a healthcheck. "
            "Nothing here can show a quantization gap."
        )

    subject = (
        "that probe interval wastes"
        if summary.healthchecked == 1
        else "those probe intervals waste"
    )
    return (
        f"{services}, {summary.healthchecked} with a healthcheck. "
        f"Whether {subject} time is not\n"
        "statically decidable — it needs a measured run."
    )


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def write_summary(out: TextIO, run: Run, written: Path, previous: Path | None) -> None:
    """Say what `record` captured and where it went, in two lines.

    The full report is `clockdiff report`'s job. Recording stays brief, as a
    profiler's record step does, so the file is the one place the run is read
    from.
    """
    settled = _last_moment(run)
    took = "" if settled is None else f" in {_short(settled - run.t0)}"
    skipped = [name for name in run.already_running if name not in run.services]
    unmeasured = (
        f", {_count(len(skipped), 'service')} already running and not measured"
        if skipped
        else ""
    )
    out.write(
        f"recorded {run.project}: {_count(len(run.services), 'service')}"
        f"{took}{unmeasured}\n"
    )
    moved = f" (the previous run is now {previous})" if previous else ""
    out.write(f"wrote {written}{moved}; read it with: clockdiff report {written}\n")


def _last_moment(run: Run) -> datetime | None:
    moments = [
        moment
        for service in run.services.values()
        for moment in (
            service.created,
            service.start,
            service.predicate_true,
            service.declared_healthy,
            service.declared_unhealthy,
            service.accepting,
            service.exited,
        )
        if moment is not None
    ]
    return max(moments, default=None)


def write_profile(out: TextIO, run: Run) -> None:
    """Render a measured run: when each service was actually ready, when
    Docker noticed, and the dead time between the two.

    There is no stack-wide total. Services start in parallel, so summing their
    gaps would describe a startup nobody experienced.
    """
    # Unmeasured services get a row too, so they set the column as well.
    width = max(
        (len(name) for name in [*run.services, *run.already_running]), default=0
    )

    for name in sorted(run.services):
        service = run.services[name]
        out.write(f"  {name:<{width}}  {_describe(run, service)}\n")
        # A crash makes the rest of the row unreliable, so say why underneath
        # it rather than leaving the reader to go and run `compose logs`.
        for line in service.crash_log:
            out.write(f"  {'':<{width}}    {line}\n")

    _write_unmeasured(out, run, width)


def _write_unmeasured(out: TextIO, run: Run, width: int) -> None:
    # Compose leaves an already-running service alone and the daemon reports
    # nothing about it, so it has no row of its own. Omitting it would let a
    # reader take a partial profile for a complete one, and a stack that was
    # entirely up already would print nothing at all.
    skipped = [name for name in run.already_running if name not in run.services]
    if not skipped:
        return
    for name in skipped:
        out.write(f"  {name:<{width}}  already running, not measured\n")
    those = "that service" if len(skipped) == 1 else "those services"
    out.write(
        "\nCompose leaves a running container alone, so it reports nothing "
        f"about it.\nTo measure {those}: docker compose -p {run.project} down\n"
    )


def _describe(run: Run, service: Service) -> str:
    # One service's row: what it waited for, then what became of it.
    parts = []

    # The wait a gated service inherited is the point of recording the graph:
    # dead time does not stay on the service that caused it.
    if service.depends_on:
        waited_for = ", ".join(sorted(d.service for d in service.depends_on))
        blocked = run.blocked(service.name)
        if blocked is not None:
            parts.append(f"blocked {_short(blocked)} on {waited_for}")
        else:
            # A container compose starts rather than creates emits no create
            # event, so how long it was held is unknown. Saying nothing would
            # read as a service that waited for nothing.
            parts.append(f"blocked on {waited_for}, for how long is unknown")

    match service.outcome:
        case Outcome.CRASHED:
            parts.append(f"exited code {service.exit_code}{_after(service.ran)}")
        case Outcome.COMPLETED:
            parts.append(f"completed{_after(service.ran)}")
        case Outcome.HEALTHY:
            parts.append(_healthy(service))
        case Outcome.UNHEALTHY:
            unhealthy = _since_start(service, service.declared_unhealthy)
            parts.append(f"declared unhealthy{_after(unhealthy)}")
        case Outcome.ACCEPTING:
            parts.append(f"accepting connections {_short(service.serving)}")
        case Outcome.PENDING:
            parts.append("still starting when the run ended")
        case Outcome.NO_READINESS:
            # A blocked row already says everything known about a service
            # with nothing of its own to report.
            if not parts:
                parts.append("nothing to measure readiness by")
    return ", ".join(parts)


def _healthy(service: Service) -> str:
    # The dead time needs both ends. A probe that never succeeded leaves only
    # the daemon's own moment.
    declared = _short(_since_start(service, service.declared_healthy))
    if service.gap is None:
        return f"declared healthy {declared}"
    line = (
        f"ready {_short(service.boot)}, declared healthy {declared}, "
        f"{_short(service.gap)} dead"
    )
    # The port is the denominator: 4.9s dead means little without knowing the
    # whole startup it came out of.
    if service.serving is not None:
        line += f", accepting {_short(service.serving)}"
    return line


def _since_start(service: Service, moment: datetime | None) -> timedelta | None:
    if service.start is None or moment is None:
        return None
    return moment - service.start


def _after(duration: timedelta | None) -> str:
    # The die event can arrive after the run stops watching, in which case
    # the crash is known but its timing is not.
    return "" if duration is None else f" after {_short(duration)}"


# The measurement is worth tens of milliseconds at best (the probe interval
# plus exec overhead), so printing finer would imply precision that is not
# there. Copied from the Go version.
_DISPLAY_RESOLUTION = timedelta(milliseconds=10)


def _short(duration: timedelta | None) -> str:
    """Round to 10 ms and write it as Go's `Duration.String()` would.

    Rounds half away from zero, as Go's `Duration.Round` does. A gap can be
    negative, when Docker's probe passed before clockdiff's.
    """
    if duration is None:
        return "unknown"
    step = _DISPLAY_RESOLUTION // timedelta(microseconds=1)
    micros = duration // timedelta(microseconds=1)
    whole, rest = divmod(abs(micros), step)
    rounded = (whole + (2 * rest >= step)) * step
    return format_go_duration(
        timedelta(microseconds=-rounded if micros < 0 else rounded)
    )
