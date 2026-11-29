"""The run file: a `Run` on disk, as `run.json` format version 1.

The run file is the contract between measuring a stack and looking at the
measurement, so whatever reads it can be replaced without touching what
writes it. Version 1 is the format the Go version wrote, and this module
writes exactly that:

1. What are the field names? camelCase, in the order the Go `Document` and
   `Service` structs declared them, so a Python run file diffs cleanly
   against a Go one.
2. How is an unobserved moment written? It is left out, never `null`, so the
   file has one spelling of "unobserved" and a reader has one case to check.
   A reader that tests only for absence would otherwise take a `null` for a
   moment and plot it at the epoch, as the deleted React viewer did.
3. What else is left out when empty? `alreadyRunning`, `crashLog` and
   `dependsOn`, as Go's `omitempty` did. `exitCode` is written only once the
   container has stopped: a running service would otherwise report a
   confident zero.
4. Are durations stored? No. Every timestamp is absolute and unrounded, and a
   reader computes the differences. The text report rounds to 10 ms; a viewer
   that zooms needs what was recorded.
5. What precision? Microseconds, which is all a Python `datetime` holds. Go
   wrote nanoseconds; reading such a file truncates them.
6. When does the version change? When a field changes meaning or disappears.
   Adding one does not need it.

Reading accepts what Go wrote that this module never writes: timestamps with
a local UTC offset, and `"services": null` for a run with no services.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator
from pydantic.alias_generators import to_camel

from clockdiff import model
from clockdiff.model import Run

FORMAT_VERSION: Literal[1] = 1


class _Wire(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, validate_by_name=True, frozen=True, extra="ignore"
    )


class Dependency(_Wire):
    """One `depends_on` edge, so a reader can redraw the graph without the
    compose file the run came from."""

    service: str
    condition: str


class ServiceRecord(_Wire):
    """One service's timeline. A moment that was never observed is None."""

    name: str

    # A plain string so a reader survives an outcome added after it was
    # written.
    outcome: str

    created: datetime | None = None
    started: datetime | None = None
    predicate_true: datetime | None = None
    declared_healthy: datetime | None = None
    declared_unhealthy: datetime | None = None
    accepting: datetime | None = None
    exited: datetime | None = None

    has_healthcheck: bool
    expects_port: bool

    exit_code: int | None = None
    crash_log: list[str] | None = None
    depends_on: list[Dependency] | None = None


class Document(_Wire):
    """A whole run as the file holds it."""

    version: Literal[1]
    project: str
    started_at: datetime
    services: list[ServiceRecord]
    already_running: list[str] | None = None

    @field_validator("services", mode="before")
    @classmethod
    def _null_services(cls, value: object) -> object:
        # Go marshals a nil slice as null, which a run with no services has.
        return [] if value is None else value


def document(run: Run) -> Document:
    """Convert a run to its file form, services sorted by name.

    Sorted so two run files of the same stack diff line for line.
    """
    return Document(
        version=FORMAT_VERSION,
        project=run.project,
        started_at=run.t0,
        services=[
            ServiceRecord(
                name=service.name,
                outcome=service.outcome.value,
                created=service.created,
                started=service.start,
                predicate_true=service.predicate_true,
                declared_healthy=service.declared_healthy,
                declared_unhealthy=service.declared_unhealthy,
                accepting=service.accepting,
                exited=service.exited,
                has_healthcheck=service.has_healthcheck,
                expects_port=service.expects_port,
                exit_code=service.exit_code if service.finished else None,
                crash_log=service.crash_log or None,
                depends_on=[
                    Dependency(service=edge.service, condition=edge.condition)
                    for edge in service.depends_on or []
                ]
                or None,
            )
            for service in sorted(run.services.values(), key=lambda s: s.name)
        ],
        already_running=run.already_running or None,
    )


def dumps(run: Run) -> str:
    """Return the run file's text, ending in a newline as Go's encoder did."""
    return (
        document(run).model_dump_json(by_alias=True, exclude_none=True, indent=2) + "\n"
    )


def loads(text: str) -> Document:
    """Parse a run file written by this module or by the Go version.

    Raises `pydantic.ValidationError` when the text is not a version 1 run
    file.
    """
    return Document.model_validate_json(text)


def to_run(doc: Document) -> Run:
    """Rebuild the measured run from its file form.

    Every duration a report prints is computed from the `Run`, so reading a
    file back through this gives the same report the run printed live.

    One input to `Service.outcome` is not stored: `probe_pending`, set while
    a prober has yet to report. The stored outcome recovers it exactly. The
    flag can only turn an outcome into `pending`, and only once `finished`,
    `declared_unhealthy` and `declared_healthy` have been ruled out, so
    setting it where the file says `pending` and clearing it elsewhere
    reproduces every outcome the writer computed.
    """
    run = Run(
        project=doc.project,
        t0=doc.started_at,
        already_running=list(doc.already_running or []),
        # The file is written once the run is over, whatever ended it.
        all_started=True,
    )
    for record in doc.services:
        service = run.service(record.name)
        service.created = record.created
        service.start = record.started
        service.predicate_true = record.predicate_true
        service.declared_healthy = record.declared_healthy
        service.declared_unhealthy = record.declared_unhealthy
        service.accepting = record.accepting
        service.exited = record.exited
        service.has_healthcheck = record.has_healthcheck
        service.expects_port = record.expects_port
        service.finished = record.exit_code is not None
        service.exit_code = record.exit_code or 0
        service.crash_log = list(record.crash_log or [])
        service.probe_pending = record.outcome == model.Outcome.PENDING
        service.set_depends_on(
            [
                model.Dependency(service=edge.service, condition=edge.condition)
                for edge in record.depends_on or []
            ]
        )
    return run
