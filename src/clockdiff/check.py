"""Report what can be decided about a compose project from the file alone."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from clockdiff.compose import Project


@dataclass(frozen=True)
class Finding:
    """A service whose `start_interval` Docker never applies.

    Its `start_period` is absent or 0s, so there is no start period for the
    tight interval to run in.
    """

    service: str
    start_interval: timedelta

    # Distinguishes `start_period: 0s` from an absent key. Both are inert;
    # they differ only in the fix.
    start_period_set: bool


def find_inert_start_intervals(project: Project) -> list[Finding]:
    """Return, by name, the services whose `start_interval` Docker ignores.

    `start_interval` only sets the probe rate inside the start period. With
    `start_period` absent or 0s there is no start period, so probes run at the
    full `interval` from the first one.
    """
    findings: list[Finding] = []
    for name in sorted(project.services):
        health = project.services[name].healthcheck
        if health is None or not health.active:
            continue
        if health.start_interval is None or health.start_interval == timedelta(0):
            continue
        if health.start_period is not None and health.start_period > timedelta(0):
            continue
        findings.append(
            Finding(
                service=name,
                start_interval=health.start_interval,
                start_period_set=health.start_period is not None,
            )
        )
    return findings


@dataclass(frozen=True)
class Summary:
    """Service counts for the closing line of a `check` report.

    Only a service with a healthcheck Docker will run has a declared-healthy
    moment that can arrive late, so `healthchecked` bounds what a measured run
    could find.
    """

    services: int
    healthchecked: int


def summarize(project: Project) -> Summary:
    """Count services with a healthcheck Docker will run.

    A service with no declared-healthy moment has no gap to measure.
    """
    return Summary(
        services=len(project.services),
        healthchecked=sum(
            1
            for service in project.services.values()
            if service.healthcheck is not None and service.healthcheck.active
        ),
    )
