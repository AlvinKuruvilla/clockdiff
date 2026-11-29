from __future__ import annotations

from pathlib import Path

from clockdiff.procnet import listening_ports

FIXTURES = Path(__file__).parent / "fixtures"


def test_listening_ports_from_a_real_container() -> None:
    # `cat /proc/net/tcp /proc/net/tcp6` inside redis:7 while `redis-cli
    # monitor` held a connection open. Two tables, two header lines, a
    # listener on 6379 in each, and an established client socket on local
    # port 57794 that is not listening.
    text = (FIXTURES / "proc_net_tcp_redis.txt").read_text()

    assert listening_ports(text) == {6379}
