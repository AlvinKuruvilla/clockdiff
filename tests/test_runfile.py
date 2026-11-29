from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from clockdiff.model import Condition, Dependency, Run
from clockdiff.runfile import FORMAT_VERSION, dumps, loads

FIXTURES = Path(__file__).parent / "fixtures"

START = datetime(2026, 8, 10, 9, 0, 0, tzinfo=UTC)


def at(ms: int) -> datetime:
    return START + timedelta(milliseconds=ms)


def test_run_file_round_trips() -> None:
    run = Run(project="demo", t0=START, already_running=["cache"])
    db = run.service("db")
    db.created, db.start = at(100), at(300)
    db.predicate_true, db.declared_healthy = at(400), at(5300)
    db.has_healthcheck = True
    api = run.service("api")
    api.start = at(6000)
    api.set_depends_on([Dependency("db", Condition.HEALTHY)])
    # A one-shot that exited cleanly. Its zero is a recorded exit code.
    # Dropping it as empty would make the record look like a container still
    # running.
    seed = run.service("seed")
    seed.start, seed.exited, seed.finished = at(50), at(90), True

    doc = loads(dumps(run))

    assert doc.version == FORMAT_VERSION
    assert doc.started_at == START
    assert doc.already_running == ["cache"]
    # Sorted, so a run file diffs against another run of the same stack.
    assert [s.name for s in doc.services] == ["api", "db", "seed"]
    api_record, db_record, seed_record = doc.services
    # Outcome names are part of the format: a reader switches on them.
    assert (api_record.outcome, db_record.outcome) == ("no-readiness", "healthy")
    assert api_record.depends_on is not None
    assert [(d.service, d.condition) for d in api_record.depends_on] == [
        ("db", "service_healthy")
    ]
    assert seed_record.exit_code == 0


def test_unobserved_moments_are_absent_not_null() -> None:
    # One spelling of "unobserved". A reader that tests only for absence
    # takes a null for a moment and plots it at the epoch, as the React
    # viewer did.
    run = Run(project="demo", t0=START)
    run.service("api").start = at(0)

    text = dumps(run)
    (service,) = json.loads(text)["services"]

    assert "null" not in text
    assert set(service) == {
        "name",
        "outcome",
        "started",
        "hasHealthcheck",
        "expectsPort",
    }


def test_timestamps_keep_their_microseconds() -> None:
    # The text report rounds to 10 ms. A viewer that zooms needs what was
    # recorded.
    run = Run(project="demo", t0=START.replace(microsecond=123456))

    assert '"startedAt": "2026-08-10T09:00:00.123456Z"' in dumps(run)


def test_reads_a_go_run_file_with_a_utc_offset() -> None:
    # The Go version stamped with local time, and with nanoseconds where the
    # clock had them. Written by Go's report.WriteJSON under TZ=Asia/Kolkata.
    doc = loads((FIXTURES / "run_go_offset.json").read_text())

    (api,) = doc.services
    assert api.started is not None
    assert api.started - doc.started_at == timedelta(microseconds=1234)


def test_reads_a_go_run_file_with_no_services() -> None:
    # Go marshals a nil slice as null, which a run with no services has.
    doc = loads((FIXTURES / "run_go_empty.json").read_text())

    assert doc.services == []
