"""Calls into the Docker Engine that clockdiff makes while measuring `up`.

Every function takes the low-level `docker.APIClient` and a container ID, not a
`docker.models.containers.Container`. The ID is what the event stream delivers,
and building a `Container` costs an inspect call, which the 50 ms polling loops
would otherwise pay on every tick.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import NamedTuple

import docker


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

    The call blocks until the command exits, bounded only by the client's
    request timeout. That suits a command that returns as soon as it has read
    a file. A healthcheck probe can hang, so it does not use this.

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
