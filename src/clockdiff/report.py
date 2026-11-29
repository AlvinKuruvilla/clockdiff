"""Render clockdiff's results for a terminal."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TextIO

from clockdiff.check import Finding, Summary
from clockdiff.goduration import format_go_duration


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
