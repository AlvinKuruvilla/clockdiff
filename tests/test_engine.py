from __future__ import annotations

import docker

from clockdiff.engine import exec_output


def test_failed_exec_keeps_the_table_it_printed(
    running_container: tuple[docker.APIClient, str],
) -> None:
    # The socket read on a kernel without IPv6: cat prints /proc/net/tcp, then
    # fails on the missing tcp6 and exits 1. Docker Desktop's kernel has IPv6
    # and a per-container sysctl does not remove /proc/net/tcp6, so a missing
    # path stands in for it.
    #
    # Raising on the exit code would lose a complete table. Folding stderr
    # into stdout would put cat's error line in the table, where the parser
    # reads it as a socket row instead of rejecting it.
    api, container_id = running_container

    got = exec_output(api, container_id, ["cat", "/proc/net/tcp", "/missing"])

    assert got.exit_code == 1
    assert got.stdout.startswith(b"  sl ")
    assert b"/missing" not in got.stdout
    assert b"/missing" in got.stderr
