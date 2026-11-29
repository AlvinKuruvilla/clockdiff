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

import re

_LISTEN = "0A"

# The kernel prints the local address as `%08X:%04X` in /proc/net/tcp and as
# four `%08X` words then `:%04X` in /proc/net/tcp6. Checking that format is
# what rejects text shaped like a row by accident: `cat: can't open '/x': No
# such file or directory` has a first field ending in a colon and more than
# four fields, and only its second field gives it away.
_LOCAL_ADDRESS = re.compile(r"(?:[0-9A-F]{8}|[0-9A-F]{32}):([0-9A-F]{4})")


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
        local = _LOCAL_ADDRESS.fullmatch(fields[1]) if len(fields) >= 4 else None
        if local is None or not fields[0].endswith(":"):
            raise ValueError(f"not a /proc/net/tcp row: {line!r}")
        if fields[3] == _LISTEN:
            ports.add(int(local.group(1), 16))
    return ports
