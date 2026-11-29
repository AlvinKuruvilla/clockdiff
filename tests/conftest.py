from __future__ import annotations

import os
import subprocess
import uuid
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, Protocol

import docker
import docker.errors
import pytest


@pytest.fixture
def corpus() -> Path:
    """Return the validation corpus directory, skipping the test without it.

    Read from `CLOCKDIFF_CORPUS`, defaulting to
    `~/Dev/oss/precogly/tmp/clockdiff/corpus`. The corpus lives outside this
    repository, so CI never has it.
    """
    path = Path(
        os.environ.get(
            "CLOCKDIFF_CORPUS",
            Path.home() / "Dev/oss/precogly/tmp/clockdiff/corpus",
        )
    )
    if not path.is_dir():
        pytest.skip(f"corpus not present at {path}")
    return path


@pytest.fixture
def docker_api() -> docker.APIClient:
    """Return a low-level client, skipping the test when no daemon answers."""
    try:
        client = docker.from_env()
        client.ping()
    except docker.errors.DockerException as err:
        pytest.skip(f"no Docker daemon: {err}")
    return client.api


class StartContainer(Protocol):
    def __call__(self, command: Sequence[str], **options: Any) -> str: ...


@pytest.fixture
def start_container(docker_api: docker.APIClient) -> Iterator[StartContainer]:
    """Yield a function that runs a command in a new alpine container.

    `options` go to `APIClient.create_container`: labels, tty, healthcheck.
    It returns the container's ID once the container is running. Every
    container it started is removed on teardown.
    """
    # create_container does not pull, unlike `docker run` and compose, so a
    # machine that has never pulled alpine (a fresh CI runner) fails with
    # "No such image".
    if not docker_api.images(name="alpine:3"):
        docker_api.pull("alpine", tag="3")
    started: list[str] = []

    def start(command: Sequence[str], **options: Any) -> str:
        created = docker_api.create_container("alpine:3", list(command), **options)
        started.append(created["Id"])
        docker_api.start(created["Id"])
        return str(created["Id"])

    yield start
    for container_id in started:
        docker_api.remove_container(container_id, force=True)


@pytest.fixture
def write_stack(
    docker_api: docker.APIClient, tmp_path: Path
) -> Iterator[Callable[[str], str]]:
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
