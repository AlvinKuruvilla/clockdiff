from __future__ import annotations

import os
from collections.abc import Iterator, Sequence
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
    started: list[str] = []

    def start(command: Sequence[str], **options: Any) -> str:
        created = docker_api.create_container("alpine:3", list(command), **options)
        started.append(created["Id"])
        docker_api.start(created["Id"])
        return str(created["Id"])

    yield start
    for container_id in started:
        docker_api.remove_container(container_id, force=True)
