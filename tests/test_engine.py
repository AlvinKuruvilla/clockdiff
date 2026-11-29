from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta

import docker
import pytest

from clockdiff.engine import (
    connect,
    declared_ports,
    exec_output,
    probe_argv,
    shares_network_namespace,
    wait_accepting,
    wait_ready,
)

StartContainer = Callable[[Sequence[str]], str]

# Containers below become ready after this long, so a track that reports
# sooner answered from something other than the container's real state.
DELAY = timedelta(seconds=1)

# Generous: CI runners are slow to exec. Only a hang or a missed success
# should get near it.
SLACK = timedelta(seconds=3)


def stop_after(seconds: float) -> threading.Event:
    stop = threading.Event()
    timer = threading.Timer(seconds, stop.set)
    timer.daemon = True
    timer.start()
    return stop


def test_failed_exec_keeps_the_table_it_printed(
    docker_api: docker.APIClient, start_container: StartContainer
) -> None:
    # The socket read on a kernel without IPv6: cat prints /proc/net/tcp, then
    # fails on the missing tcp6 and exits 1. Docker Desktop's kernel has IPv6
    # and a per-container sysctl does not remove /proc/net/tcp6, so a missing
    # path stands in for it.
    #
    # Raising on the exit code would lose a complete table. Folding stderr
    # into stdout would put cat's error line in the table, where the parser
    # reads it as a socket row instead of rejecting it.
    container_id = start_container(["sleep", "300"])

    got = exec_output(docker_api, container_id, ["cat", "/proc/net/tcp", "/missing"])

    assert got.exit_code == 1
    assert got.stdout.startswith(b"  sl ")
    assert b"/missing" not in got.stdout
    assert b"/missing" in got.stderr


@pytest.mark.parametrize(
    ("test", "want"),
    [
        (["CMD", "pg_isready", "-U", "app"], ["pg_isready", "-U", "app"]),
        # Exec'd unwrapped, the whole shell line is one binary name; the
        # daemon refuses it, so the service never reads as ready.
        (["CMD-SHELL", "curl -f localhost"], ["/bin/sh", "-c", "curl -f localhost"]),
        # Disables a healthcheck inherited from the image. Probing it would
        # run a binary called NONE.
        (["NONE"], None),
        (["SOMETHING-NEW", "x"], None),
        (None, None),
    ],
)
def test_probe_argv(test: list[str] | None, want: list[str] | None) -> None:
    assert probe_argv(test) == want


@pytest.mark.parametrize(
    ("exposed", "want"),
    [
        # What the daemon sends for an image with no EXPOSE and no ports.
        (None, set()),
        # A socket table read over /proc/net/tcp can never show a UDP
        # listener, so keeping one would make the service look like it never
        # became ready.
        ({"53/udp": {}}, set()),
        ({"53/tcp": {}, "53/udp": {}, "6379/tcp": {}}, {53, 6379}),
    ],
)
def test_declared_ports(exposed: dict[str, object] | None, want: set[int]) -> None:
    assert declared_ports(exposed) == want


def test_shares_network_namespace_reads_the_daemons_spelling() -> None:
    # Compose writes `service:db`; the daemon stores `container:<id>`, and
    # inspect returns the daemon's form. Checking for compose's spelling
    # would never match.
    assert shares_network_namespace("container:77bb5f97565d")
    assert not shares_network_namespace("bridge")


def test_wait_ready_reports_when_the_probe_first_passes(
    docker_api: docker.APIClient, start_container: StartContainer
) -> None:
    # Counting a probe that ran as one that passed reports ready on the first
    # tick, a second before the file exists.
    before = datetime.now(UTC)
    container_id = start_container(["sh", "-c", "sleep 1; touch /up; sleep 300"])

    at = wait_ready(docker_api, container_id, ["test", "-e", "/up"], stop_after(10))

    assert at is not None
    assert DELAY <= at - before < DELAY + SLACK


def test_wait_ready_abandons_a_hung_probe(
    docker_api: docker.APIClient, start_container: StartContainer
) -> None:
    # A probe that never exits, as pg_isready does against a socket that never
    # answers. An attached exec holds the thread until the probe exits, which
    # here is 300 s: the client's request timeout does not cut it short.
    container_id = start_container(["sleep", "300"])

    began = time.monotonic()
    at = wait_ready(docker_api, container_id, ["sleep", "300"], stop_after(0.5))

    assert at is None
    assert time.monotonic() - began < SLACK.total_seconds()


def test_wait_accepting_waits_for_a_declared_port(
    docker_api: docker.APIClient, start_container: StartContainer
) -> None:
    # busybox nc binds ::, so the listener is only in /proc/net/tcp6.
    before = datetime.now(UTC)
    container_id = start_container(["sh", "-c", "sleep 1; nc -lk -p 8000"])

    at = wait_accepting(docker_api, container_id, {8000}, stop_after(10))

    assert at is not None
    assert DELAY <= at - before < DELAY + SLACK


def test_wait_accepting_ignores_undeclared_ports(
    docker_api: docker.APIClient, start_container: StartContainer
) -> None:
    # Taking any listener would credit a service with readiness as soon as it
    # binds an admin or metrics port, before the port it serves on.
    container_id = start_container(["nc", "-lk", "-p", "9090"])

    at = wait_accepting(docker_api, container_id, {8000}, stop_after(1.5))

    assert at is None


def test_connect_pools_a_connection_per_polling_thread(
    start_container: StartContainer, caplog: pytest.LogCaptureFixture
) -> None:
    # Two polling threads per service. A pool sized to the service count
    # alone overflows, so urllib3 warns on stderr for each connection it
    # discards.
    services = 4
    api = connect(services)
    container_id = start_container(["sleep", "300"])

    def poll() -> None:
        for _ in range(10):
            exec_output(api, container_id, ["cat", "/proc/net/tcp"])

    threads = [threading.Thread(target=poll) for _ in range(2 * services)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not [r for r in caplog.records if "pool is full" in r.getMessage()]
