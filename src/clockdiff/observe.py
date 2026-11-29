"""Bring a compose stack up and record when each service became ready.

`observe` runs `docker compose up -d` and watches the daemon's event stream
while it does. Every observation is funnelled through one queue into one loop,
which is the only code that writes to the `Run`:

```text
  event reader ----(stamped event)----+
                                      |
  compose thread --(exit, output)-----+--> queue --> loop --> Run
                                      |
  prober, per container --(result)----+
       |-- wait_ready      (healthcheck, own thread)
       '-- wait_accepting  (socket table, own thread)
```

The loop ends when every service has an outcome (`Run.settled`), when compose
fails, or at the deadline. Then a stop event ends the probers within one poll
and the event stream is closed.

# Which events count

The stream is filtered by the daemon to this project's containers and to the
four actions read here. Unfiltered, each probe's own exec adds three events
(`exec_create`, `exec_start`, `exec_die`) per container per 50 ms tick.

No `since` is passed. The daemon has subscribed by the time `events()`
returns (0 of 40 create events missed, Engine 29.9.3), so nothing has to be
replayed. That is a departure from the Go version, whose client returned
before the request was made and so asked for the last second again.

Events for a container this run never saw created or started are still
dropped. When compose recreates a changed service, the old container's `die`
arrives after the new one's `create`, under the same service label. Taken, it
would mark the new container as exited before it started.

# Trade-offs

Timestamps are taken in the reader thread as each event is decoded, not when
the loop gets to it. That is closer to "when the observation arrived", but the
Go version stamped in its loop, so a differential run against it can differ by
the time an event spends in the queue.
"""

from __future__ import annotations

import queue
import subprocess
import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import docker
import docker.errors

from clockdiff.engine import (
    PROJECT_LABEL,
    SERVICE_LABEL,
    already_running,
    declared_ports,
    last_lines,
    probe_argv,
    resolve_exits,
    shares_network_namespace,
    wait_accepting,
    wait_ready,
)
from clockdiff.model import Run, parse_depends_on

_DEPENDS_ON_LABEL = "com.docker.compose.depends_on"

# The daemon matches `health_status` against both `health_status: healthy`
# and `health_status: unhealthy`.
_ACTIONS = ["create", "start", "die", "health_status"]


class ObserveError(Exception):
    """A run that ended before the stack settled.

    `run` holds everything measured up to that point. A container that fails
    to start makes compose exit non-zero, but what was measured before it is
    still true and still worth printing.
    """

    def __init__(self, message: str, run: Run) -> None:
        super().__init__(message)
        self.run = run


# What the threads put on the queue for the loop.


@dataclass(frozen=True)
class _Event:
    at: datetime
    raw: dict[str, Any]


@dataclass(frozen=True)
class _EventsEnded:
    pass


@dataclass(frozen=True)
class _ComposeDone:
    returncode: int
    output: str


@dataclass(frozen=True)
class _ProbeResult:
    service: str
    has_healthcheck: bool = False
    expects_port: bool = False
    predicate_true: datetime | None = None
    accepting: datetime | None = None


_Item = _Event | _EventsEnded | _ComposeDone | _ProbeResult


def observe(
    api: docker.APIClient,
    files: Sequence[Path],
    project: str,
    *,
    cwd: Path,
    timeout: float,
) -> Run:
    """Run `docker compose up -d` and return what each service did.

    `project` is the name compose itself gives the project, from
    `compose.Project.name`. Passing anything else as `-p` brings up a second
    copy of the stack. With no `files`, compose discovers its own from `cwd`,
    including the override file it merges, which naming one file would
    suppress.

    Raises `ObserveError`, carrying the partial run, when compose fails, when
    the daemon's event stream ends, or when the stack has not settled after
    `timeout` seconds.
    """
    deadline = time.monotonic() + timeout
    run = Run(project=project, t0=datetime.now(UTC))

    # Asked before compose runs: afterwards there is no way to tell a service
    # compose left alone from one that never existed.
    run.already_running = already_running(api, project)

    items: queue.Queue[_Item] = queue.Queue()
    stop = threading.Event()

    events = api.events(
        decode=True,
        filters={
            "type": "container",
            "label": f"{PROJECT_LABEL}={project}",
            "event": _ACTIONS,
        },
    )
    _spawn(_read_events, events, items)

    argv = ["docker", "compose"]
    for file in files:
        argv += ["-f", str(file)]
    argv += ["-p", project, "up", "-d"]
    compose = subprocess.Popen(
        argv,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    _spawn(_wait_compose, compose, items)

    # Container IDs this run has seen created or started.
    ours: set[str] = set()

    try:
        while not run.settled():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ObserveError(
                    f"the stack had not settled after {timeout:g}s; "
                    "raise --timeout if it is still starting",
                    run,
                )
            try:
                item = items.get(timeout=remaining)
            except queue.Empty:
                continue

            match item:
                case _Event(at, raw):
                    _apply_event(api, run, ours, at, raw, stop, items)
                case _ProbeResult():
                    service = run.service(item.service)
                    service.probe_pending = False
                    service.has_healthcheck = item.has_healthcheck
                    service.expects_port = item.expects_port
                    service.predicate_true = item.predicate_true
                    service.accepting = item.accepting
                case _ComposeDone(returncode, output) if returncode != 0:
                    resolve_exits(api, run)
                    # The output is compose's whole progress log; only its
                    # tail says anything about the failure.
                    tail = "\n".join(last_lines(output, 3))
                    raise ObserveError(
                        f"docker compose up -d exited {returncode}:\n{tail}", run
                    )
                case _ComposeDone():
                    run.all_started = True
                case _EventsEnded():
                    raise ObserveError(
                        "the Docker daemon closed its event stream mid-run", run
                    )
    finally:
        stop.set()
        events.close()
        if compose.poll() is None:
            compose.kill()

    resolve_exits(api, run)
    return run


def _apply_event(
    api: docker.APIClient,
    run: Run,
    ours: set[str],
    at: datetime,
    raw: dict[str, Any],
    stop: threading.Event,
    items: queue.Queue[_Item],
) -> None:
    action = raw.get("Action", "")
    actor = raw.get("Actor") or {}
    container_id = actor.get("ID", "")
    attributes = actor.get("Attributes") or {}
    name = attributes.get(SERVICE_LABEL, "")
    if not name:
        return

    seen = action in ("create", "start")
    if not seen and container_id not in ours:
        return
    ours.add(container_id)

    service = run.service(name)
    match action:
        case "create":
            service.created = at
            service.container_id = container_id
        case "start":
            service.start = at
            service.probe_pending = True
            label = attributes.get(_DEPENDS_ON_LABEL, "")
            service.set_depends_on(parse_depends_on(label))
            _spawn(_probe_service, api, container_id, name, stop, items)
        case "health_status: healthy":
            service.declared_healthy = at
        case "health_status: unhealthy":
            service.declared_unhealthy = at
        case "die":
            service.exited = at
            service.finished = True
            try:
                service.exit_code = int(attributes.get("exitCode", "0"))
            except ValueError:
                service.exit_code = 0


def _spawn(target: Any, *args: Any) -> None:
    # Daemon threads: a request stuck in a dead daemon must not keep the
    # process alive after the loop has given up on it.
    threading.Thread(target=target, args=args, daemon=True).start()


def _read_events(events: Iterable[dict[str, Any]], items: queue.Queue[_Item]) -> None:
    # The stamp is taken here, as the event is decoded, so time spent queued
    # behind other items does not land on it. docker-py ends the iteration
    # without raising both on `close()` and on a dropped connection.
    for raw in events:
        items.put(_Event(datetime.now(UTC), raw))
    items.put(_EventsEnded())


def _wait_compose(compose: subprocess.Popen[str], items: queue.Queue[_Item]) -> None:
    output, _ = compose.communicate()
    items.put(_ComposeDone(compose.returncode, output or ""))


def _probe_service(
    api: docker.APIClient,
    container_id: str,
    name: str,
    stop: threading.Event,
    items: queue.Queue[_Item],
) -> None:
    """Measure one container's readiness from the moment it started.

    Always puts exactly one result. The loop counts the run settled only once
    every started container has reported, so staying silent on a failure path
    would hold the run until its deadline.
    """
    result = _ProbeResult(name)
    try:
        result = _measure(api, container_id, name, stop)
    finally:
        items.put(result)


def _measure(
    api: docker.APIClient, container_id: str, name: str, stop: threading.Event
) -> _ProbeResult:
    try:
        inspected = api.inspect_container(container_id)
    except docker.errors.APIError:
        return _ProbeResult(name)
    config = inspected.get("Config") or {}

    argv = probe_argv((config.get("Healthcheck") or {}).get("Test"))

    # A container sharing another's network namespace reads that container's
    # socket table as its own, so a listener there is a neighbour's.
    network_mode = (inspected.get("HostConfig") or {}).get("NetworkMode", "")
    ports = (
        set()
        if shares_network_namespace(network_mode)
        else declared_ports(config.get("ExposedPorts"))
    )

    # Both tracks run against the same container from the same moment, and
    # neither's answer depends on the other's.
    predicate_true: datetime | None = None
    accepting: datetime | None = None

    def ready() -> None:
        nonlocal predicate_true
        assert argv is not None
        predicate_true = wait_ready(api, container_id, argv, stop)

    def listening() -> None:
        nonlocal accepting
        accepting = wait_accepting(api, container_id, ports, stop)

    tracks = []
    if argv is not None:
        tracks.append(threading.Thread(target=ready, daemon=True))
    if ports:
        tracks.append(threading.Thread(target=listening, daemon=True))
    for track in tracks:
        track.start()
    for track in tracks:
        track.join()

    return _ProbeResult(
        name,
        has_healthcheck=argv is not None,
        expects_port=bool(ports),
        predicate_true=predicate_true,
        accepting=accepting,
    )
