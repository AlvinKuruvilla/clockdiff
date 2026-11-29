from __future__ import annotations

from pathlib import Path

import pytest

from clockdiff.procnet import listening_ports

FIXTURES = Path(__file__).parent / "fixtures"


def test_listening_ports_from_a_real_container() -> None:
    # `cat /proc/net/tcp /proc/net/tcp6` inside redis:7 while `redis-cli
    # monitor` held a connection open. Two tables, two header lines, a
    # listener on 6379 in each, and an established client socket on local
    # port 57794 that is not listening.
    text = (FIXTURES / "proc_net_tcp_redis.txt").read_text()

    assert listening_ports(text) == {6379}


def test_cat_error_line_is_not_a_socket_row() -> None:
    # busybox cat's message for a missing file, captured from alpine:3. Its
    # first field ends in a colon and it has more than four fields, which
    # once passed as a row in a non-LISTEN state, so a read that produced
    # only this line came back as no listeners instead of failing.
    line = "cat: can't open '/proc/net/tcp6': No such file or directory\n"

    with pytest.raises(ValueError, match="not a /proc/net/tcp row"):
        listening_ports(line)
