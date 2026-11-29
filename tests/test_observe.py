from __future__ import annotations

import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path

import docker
import pytest

from clockdiff.model import Outcome, Run
from clockdiff.observe import ObserveError, observe

WriteStack = Callable[[str], str]


@pytest.fixture
def write_stack(docker_api: docker.APIClient, tmp_path: Path) -> Iterator[WriteStack]:
    """Yield a function that writes a compose file and returns its project.

    The project name is set with top-level `name:`, so it is unique per test
    and is the name compose itself reports. Writing again replaces the file,
    for tests that change a service between two runs. Torn down after the
    test.
    """
    project = f"clockdiff-test-{uuid.uuid4().hex[:8]}"

    def write(services: str) -> str:
        (tmp_path / "compose.yml").write_text(f"name: {project}\n{services}")
        return project

    yield write
    subprocess.run(
        ["docker", "compose", "-p", project, "down", "-t", "0"],
        cwd=tmp_path,
        capture_output=True,
        check=False,
    )


def run_stack(
    api: docker.APIClient, cwd: Path, project: str, timeout: float = 60
) -> Run:
    return observe(api, [], project, cwd=cwd, timeout=timeout)


def test_observe_measures_each_kind_of_service(
    docker_api: docker.APIClient, write_stack: WriteStack, tmp_path: Path
) -> None:
    # One service per outcome the loop has to reach on its own. A wrong
    # health action string, or a probe result that never lands, leaves its
    # service pending and the run times out instead of settling.
    project = write_stack(
        """
services:
  db:
    image: alpine:3
    command: ["sh", "-c", "sleep 1; touch /ok; sleep 300"]
    healthcheck: {test: ["CMD", "test", "-e", "/ok"], interval: 2s}
  web:
    image: alpine:3
    command: ["sh", "-c", "sleep 1; nc -lk -p 8000"]
    expose: ["8000"]
    depends_on: {db: {condition: service_healthy}}
  crasher:
    image: alpine:3
    command: ["sh", "-c", "sleep 1; echo it broke >&2; exit 3"]
"""
    )

    run = run_stack(docker_api, tmp_path, project)

    db, web, crasher = (run.services[n] for n in ("db", "web", "crasher"))
    assert run.all_started
    assert db.outcome is Outcome.HEALTHY
    # Ready after its one-second sleep, declared at the 2 s probe.
    assert db.boot is not None and db.boot >= timedelta(seconds=1)
    assert db.gap is not None and db.gap > timedelta(0)
    assert web.outcome is Outcome.ACCEPTING
    assert run.blocked("web") is not None
    # Dies a second after compose has returned, so only the container's own
    # state, read after the loop, carries the log.
    assert crasher.outcome is Outcome.CRASHED
    assert (crasher.exit_code, crasher.crash_log) == (3, ["it broke"])


def test_recreated_service_keeps_its_new_containers_record(
    docker_api: docker.APIClient, write_stack: WriteStack, tmp_path: Path
) -> None:
    # Changing a service makes compose replace its container, and the old
    # container's die arrives after the new one's create, under the same
    # service label. Taken, it marks the new container as exited.
    services = """
services:
  web:
    image: alpine:3
    command: ["sleep", "{seconds}"]
  cache:
    image: alpine:3
    command: ["sleep", "300"]
"""
    project = write_stack(services.replace("{seconds}", "300"))
    run_stack(docker_api, tmp_path, project)
    write_stack(services.replace("{seconds}", "301"))

    run = run_stack(docker_api, tmp_path, project)

    assert run.services["web"].outcome is Outcome.NO_READINESS
    assert run.already_running == ["cache", "web"]
    assert "cache" not in run.services


def test_compose_failure_returns_the_run_so_far(
    docker_api: docker.APIClient, write_stack: WriteStack, tmp_path: Path
) -> None:
    project = write_stack(
        """
services:
  web:
    image: alpine:3
    command: ["sleep", "300"]
  broken:
    image: clockdiff-test-no-such-image:never
    pull_policy: never
"""
    )

    with pytest.raises(ObserveError, match="exited 1") as raised:
        run_stack(docker_api, tmp_path, project)

    assert raised.value.run.project == project


def test_unsettled_stack_stops_at_the_deadline(
    docker_api: docker.APIClient, write_stack: WriteStack, tmp_path: Path
) -> None:
    # A healthcheck that never passes keeps the service pending. The loop has
    # to give up at the deadline, and the event reader and prober threads
    # with it: left running, every run would leave a probe polling a
    # container the process no longer watches.
    baseline = threading.active_count()
    project = write_stack(
        """
services:
  db:
    image: alpine:3
    command: ["sleep", "300"]
    healthcheck: {test: ["CMD", "false"], interval: 1s, retries: 100}
"""
    )

    began = time.monotonic()
    with pytest.raises(ObserveError, match="had not settled") as raised:
        run_stack(docker_api, tmp_path, project, timeout=4)

    assert time.monotonic() - began < 6
    assert raised.value.run.services["db"].outcome is Outcome.PENDING
    # Each thread ends within one 50 ms poll of the stop.
    for _ in range(20):
        if threading.active_count() <= baseline:
            break
        time.sleep(0.05)
    assert threading.active_count() <= baseline
