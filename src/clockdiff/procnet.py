"""Read listening TCP ports out of a Linux socket table.

The text is what `cat /proc/net/tcp /proc/net/tcp6` prints inside a container:
one table per file, each with its own header line. A row looks like

    0: 00000000:18EB 00000000:0000 0A 00000000:00000000 ...
       local         remote        state

with the port in hex after the last colon of the local address, and the state
as a hex code, `0A` being LISTEN. The address itself is not decoded, since
nothing here reads it.
"""

from __future__ import annotations

_LISTEN = "0A"


def listening_ports(text: str) -> set[int]:
    """Return the local ports in LISTEN state across every table in `text`.

    Raises ValueError on a row that is not a socket table row, so output that
    is not a socket table fails instead of reading as no listeners.
    """
    ports = set()
    for line in text.splitlines():
        fields = line.split()
        if not fields or fields[0] == "sl":
            continue
        if len(fields) < 4 or not fields[0].endswith(":"):
            raise ValueError(f"not a /proc/net/tcp row: {line!r}")
        if fields[3] == _LISTEN:
            _, _, port = fields[1].rpartition(":")
            ports.add(int(port, 16))
    return ports
