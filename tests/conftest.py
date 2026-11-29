from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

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
def running_container() -> Iterator[tuple[docker.APIClient, str]]:
    """Start an idle alpine container and yield an API client and its ID.

    Skips the test when no daemon answers. The container is killed on
    teardown, and `remove=True` deletes it once killed.
    """
    try:
        client = docker.from_env()
        client.ping()
    except docker.errors.DockerException as err:
        pytest.skip(f"no Docker daemon: {err}")
    container = client.containers.run(
        "alpine:3", ["sleep", "300"], detach=True, remove=True
    )
    # The stubs type `id` as optional; a container the daemon just started
    # always has one.
    assert container.id is not None
    try:
        yield client.api, container.id
    finally:
        container.kill()
