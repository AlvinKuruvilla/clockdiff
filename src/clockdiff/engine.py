"""Calls into the Docker Engine that clockdiff makes while measuring `up`.

Every function takes the low-level `docker.APIClient` and a container ID, not a
`docker.models.containers.Container`. The ID is what the event stream delivers,
and building a `Container` costs an inspect call, which the 50 ms polling loops
would otherwise pay on every tick.

The two readiness tracks, `wait_ready` and `wait_accepting`, each block until
they succeed or are told to stop, so each runs on its own thread. A
`threading.Event` stands in for Go's context. docker-py is synchronous, so
there is no await point to cancel at. Every wait in the loops therefore goes
through `Event.wait`, so setting the event ends them within one poll.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, NamedTuple

import docker
import docker.errors

from clockdiff.model import Run
from clockdiff.procnet import listening_ports

# How often each readiness track polls, copied from the Go version, whose
# numbers the port has to reproduce. Resolution is this plus the cost of an
# exec. Every poll spawns a process inside a container that is still booting,
# so tightening it buys accuracy at the cost of interference.
_TICK = 0.050

# How often a running probe's exec is checked for having exited, copied from
# the Go version. It bounds how late a probe's success is seen, on top of
# `_TICK`.
_EXEC_POLL = 0.005

# Both files: a listener bound to :: appears only in the second.
_SOCKET_TABLE_ARGV = ("cat", "/proc/net/tcp", "/proc/net/tcp6")


def connect(services: int) -> docker.APIClient:
    """Connect to the daemon the environment names, sized for `services`.

    Reads `DOCKER_HOST`, `DOCKER_CERT_PATH` and `DOCKER_TLS_VERIFY`, as the
    Docker CLI does.

    The connection pool is sized to how many requests a run has in flight at
    once:

    1. Each service runs `wait_ready` and `wait_accepting` on threads of their
       own, and each holds a connection for the length of one request.
    2. The event stream holds one for the whole run.
    3. The event loop's own calls, such as inspect on a start event, need one.

    docker-py's default of 10 covers four services. Past that, urllib3 opens
    a connection outside the pool for each extra request and logs "Connection
    pool is full" when it discards it. With no logging configured that
    warning lands on stderr mid-run: 11 of them over 80 reads from 8 threads
    sharing a pool of 2. A larger pool costs nothing until it is used, since
    urllib3 opens connections on demand.
    """
    return docker.from_env(max_pool_size=2 * services + 2).api


class ExecOutput(NamedTuple):
    """What a command run inside a container exited with and printed."""

    exit_code: int
    stdout: bytes
    stderr: bytes


def exec_output(
    api: docker.APIClient, container_id: str, argv: Sequence[str]
) -> ExecOutput:
    """Run `argv` in the container, wait for it to exit, and return its output.

    A non-zero exit is returned, not raised: `cat /proc/net/tcp
    /proc/net/tcp6` on a kernel without IPv6 exits 1 after printing a complete
    IPv4 table, so only the caller can judge whether that output is enough.

    The call blocks until the command exits, with no bound: the client's
    request timeout does not apply to the attached stream, and an attached
    `sleep 300` held the call for the full 300 s. That suits a command that
    returns as soon as it has read a file. A healthcheck probe can hang, so it
    does not use this.

    Raises `docker.errors.APIError` when the container is not running or does
    not exist.
    """
    created = api.exec_create(container_id, list(argv))
    # Without a TTY the daemon multiplexes stdout and stderr down one
    # connection; demux splits them. A stream that wrote nothing comes back
    # as None rather than b"".
    stdout, stderr = api.exec_start(created["Id"], demux=True)
    # The exec has exited by the time exec_start returns, since the daemon
    # closes the attached stream only when the process ends.
    exit_code = api.exec_inspect(created["Id"])["ExitCode"]
    return ExecOutput(exit_code, stdout or b"", stderr or b"")


def probe_argv(test: Sequence[str] | None) -> list[str] | None:
    """Convert a container's healthcheck `Test` into an exec argv.

    Returns None when there is nothing to probe: no healthcheck, `["NONE"]`,
    which disables one inherited from the image, or a form other than `CMD`
    and `CMD-SHELL`, which would otherwise be exec'd as a binary name.
    """
    if not test:
        return None
    match test[0]:
        case "CMD":
            return list(test[1:])
        case "CMD-SHELL":
            return ["/bin/sh", "-c", *test[1:]]
        case _:
            return None


def declared_ports(exposed: Mapping[str, Any] | None) -> set[int]:
    """Return the TCP ports in an inspect's `Config.ExposedPorts`.

    These are the ports a container says it will serve, from EXPOSE in its
    image and `ports`/`expose` in the compose file, and they bound what counts
    as accepting. Waiting for any listener at all would take the first socket
    the process opens, which for a service that binds an admin or metrics port
    during startup is earlier than it is usable.

    UDP ports are dropped: /proc/net/tcp never shows a UDP listener, so a
    service waiting on one would look like it never became ready.

    The daemon writes `ExposedPorts` as null when nothing is exposed, and keys
    it by `"<port>/<proto>"`.
    """
    ports = set()
    for key in exposed or {}:
        port, _, proto = key.partition("/")
        if proto == "tcp":
            ports.add(int(port))
    return ports


def shares_network_namespace(network_mode: str) -> bool:
    """Report whether `HostConfig.NetworkMode` borrows another container's.

    Compose's `network_mode: service:x` reaches the daemon as
    `container:<id>`. Such a container's /proc/net/tcp is the other
    container's, so a listener found there would be credited to the wrong
    service, and usually earlier than the truth.
    """
    return network_mode.startswith("container:")


def wait_ready(
    api: docker.APIClient,
    container_id: str,
    argv: Sequence[str],
    stop: threading.Event,
) -> datetime | None:
    """Run the container's healthcheck until it first passes, and say when.

    Docker's own probe cannot answer this: its first one does not fire until
    a full interval after start, which is the delay being measured.

    Returns None when `stop` is set first, or when an exec call fails. The
    daemon refuses exec into a container that has exited (409), and refuses
    to start a probe whose binary is missing (400). Neither will start
    succeeding on a later tick.
    """
    for _ in _ticks(stop):
        try:
            passed = _probe_once(api, container_id, argv, stop)
        except docker.errors.APIError:
            return None
        if passed is None:
            return None
        if passed:
            return datetime.now(UTC)
    return None


def _probe_once(
    api: docker.APIClient,
    container_id: str,
    argv: Sequence[str],
    stop: threading.Event,
) -> bool | None:
    """Run `argv` once and report whether it exited 0, or None if stopped.

    The exec is started detached and polled, not attached as `exec_output`
    does. An attached exec blocks until the process exits, which for a hung
    healthcheck is never: `pg_isready` against a socket that never answers
    would hold the thread past `stop` for good. An abandoned probe is left
    running in the container.

    A detached start returns once the process is running: 300 of 300
    inspects straight after it showed `Running` true (Engine 29.9.3). So
    `Running` false here means it has exited, not that it has yet to start.
    """
    created = api.exec_create(container_id, list(argv))
    api.exec_start(created["Id"], detach=True)
    while True:
        state = api.exec_inspect(created["Id"])
        if not state["Running"]:
            return bool(state["ExitCode"] == 0)
        if stop.wait(_EXEC_POLL):
            return None


def wait_accepting(
    api: docker.APIClient,
    container_id: str,
    ports: set[int],
    stop: threading.Event,
) -> datetime | None:
    """Poll the socket table until one of `ports` is listening, and say when.

    Returns None only when `stop` is set. A failed read is retried on the
    next tick: the container may not be ready to exec into yet. One that has
    died, or has no `cat` (distroless images), keeps failing until stopped.

    The exit code of the read is ignored. On a kernel without IPv6 there is no
    /proc/net/tcp6, so cat exits 1 having printed the IPv4 table, which is a
    complete answer for that container.
    """
    for _ in _ticks(stop):
        try:
            read = exec_output(api, container_id, _SOCKET_TABLE_ARGV)
            listening = listening_ports(read.stdout.decode())
        except (docker.errors.APIError, ValueError):
            continue
        if listening & ports:
            return datetime.now(UTC)
    return None


def _ticks(stop: threading.Event) -> Iterator[None]:
    """Yield every `_TICK` seconds until `stop` is set, the way a Go ticker does.

    The first tick comes one period after the call, not immediately. Ticks
    stay on a fixed grid from the start, and when a poll overruns, the next
    one fires at once and the rest of the missed ticks are dropped, since
    Go's ticker channel buffers one. A plain sleep between polls would add
    the cost of every exec to the period, and the port would measure later
    than the Go version on the same stack.
    """
    start = time.monotonic()
    tick = 0
    while True:
        tick += 1
        due = start + tick * _TICK
        now = time.monotonic()
        if due < now:
            tick = int((now - start) // _TICK)
            due = start + tick * _TICK
        if stop.wait(max(0.0, due - time.monotonic())):
            return
        yield


# How much of a dead container's output to keep. A stack trace's last line is
# usually the whole answer, but a shell script's is not, so a little context
# comes with it. Copied from the Go version.
_CRASH_LOG_LINES = 3

# How many lines of log to ask the daemon for before picking a stream. Copied
# from the Go version. The daemon counts it across both streams even when only
# one is requested, so a stderr line older than the last 10 lines overall is
# not seen.
_LOG_TAIL = 10

# The labels compose puts on every container it creates.
_PROJECT_LABEL = "com.docker.compose.project"
_SERVICE_LABEL = "com.docker.compose.service"


def already_running(api: docker.APIClient, project: str) -> list[str]:
    """List the project's services that have a running container, sorted.

    Ask before the stack is launched: afterwards nothing tells them apart.
    Compose leaves a running container alone, and the daemon emits no events
    for a container nobody touched, so an untouched service looks the same as
    one that started instantly and cost nothing.

    The daemon does all the filtering. Label filters are ANDed, and the bare
    service-label key matches only containers that carry it. A paused
    container is left out, but it never matters: `compose up` refuses to
    start one, so the run fails before anything is measured.

    A refused request returns an empty list: it costs the report a caveat,
    not a measurement.
    """
    try:
        containers = api.containers(
            filters={
                "label": [f"{_PROJECT_LABEL}={project}", _SERVICE_LABEL],
                "status": "running",
            }
        )
    except docker.errors.APIError:
        return []
    # Replicas from `scale` share a service name.
    return sorted({c["Labels"][_SERVICE_LABEL] for c in containers})


def resolve_exits(api: docker.APIClient, run: Run) -> None:
    """Record which of the run's containers were dead when it ended, and why.

    A service can die after the event loop stops watching: precogly's backend
    starts, fails an import, and exits a second after compose has returned.
    So the die event is a timestamp when it arrives, not the record of whether
    the container survived. The container's own state is.

    Call it after the event loop, not inside it. Every timestamp in a `Run` is
    taken when its event arrives, so an HTTP round trip in the loop would skew
    whatever landed next.
    """
    for service in run.services.values():
        if not service.container_id:
            continue
        try:
            inspected = api.inspect_container(service.container_id)
        except docker.errors.APIError:
            continue

        # A run cut short by a compose failure can end before a prober has
        # reported, leaving has_healthcheck unset on a container that has
        # one. The inspect is already in hand.
        healthcheck = (inspected.get("Config") or {}).get("Healthcheck")
        if healthcheck:
            service.has_healthcheck = probe_argv(healthcheck.get("Test")) is not None

        state = inspected.get("State")
        if not state or state["Running"]:
            continue
        service.finished = True
        service.exit_code = state["ExitCode"]
        if service.exit_code != 0:
            reason = explain(state)
            service.crash_log = (
                [reason] if reason else tail_logs(api, service.container_id)
            )


def explain(state: Mapping[str, Any]) -> str | None:
    """Return the daemon's own reason a container died, if it recorded one.

    A container dies in one of three ways, and the daemon records a reason
    for two:

    1. The runtime never started the process. `State.Error` carries the OCI
       message, and there are no logs, because nothing ran.
    2. The kernel killed it for exceeding its memory limit. `OOMKilled` is
       set, and the process rarely gets to say anything.
    3. The process ran and exited non-zero. The daemon knows only the code,
       so this returns None and the container's own output is the record.
    """
    if state.get("Error"):
        return str(state["Error"])
    if state.get("OOMKilled"):
        return "killed for exceeding its memory limit"
    return None


def tail_logs(api: docker.APIClient, container_id: str) -> list[str]:
    """Return the last few lines a container wrote, preferring stderr.

    docker-py's `logs` merges the two streams, so each is asked for on its
    own. Two filtered requests pick the same lines as Go's one request split
    by `stdcopy`, since the daemon applies the tail before filtering. A TTY
    container writes everything to stdout, which the fallback covers; Go's
    `stdcopy` fails on a TTY stream and returned nothing.

    `attach(logs=True, demux=True)` would split the streams in one call, but
    it takes no tail, and on a container that restarts between the inspect
    and the attach, it reads the live stream until the container next exits.
    """
    for stream in ("stderr", "stdout"):
        try:
            raw = api.logs(
                container_id,
                stdout=stream == "stdout",
                stderr=stream == "stderr",
                tail=_LOG_TAIL,
            )
        except docker.errors.APIError:
            return []
        lines = last_lines(raw.decode(errors="replace"), _CRASH_LOG_LINES)
        if lines:
            return lines
    return []


def last_lines(text: str, n: int) -> list[str]:
    """Return the final `n` non-blank lines of `text`, without trailing CR.

    A TTY container's output ends its lines with CRLF.
    """
    kept = [line.rstrip("\r") for line in text.split("\n") if line.strip()]
    return kept[-n:]
