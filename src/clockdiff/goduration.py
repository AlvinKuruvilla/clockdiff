r"""Read durations in Go's `time.Duration` string format.

Compose serializes every duration with Go's `time.Duration.String()`: "1m30s",
"1.5s", "250ms", "100µs". `parse_go_duration` is a port of `time.ParseDuration`
as of the go1.27.4 toolchain (`src/time/format.go`), which accepts

    [-+]?([0-9]*(\.[0-9]*)?[a-z]+)+

plus a bare "0". The unit table is Go's, and the error messages follow Go's
wording without its `time: ` prefix.
"""

from __future__ import annotations

from datetime import timedelta

_NANOSECONDS_PER_UNIT = {
    "ns": 1,
    "us": 1_000,
    "µs": 1_000,  # U+00B5 micro sign, which String() emits
    "μs": 1_000,  # U+03BC Greek mu, which ParseDuration also accepts
    "ms": 1_000_000,
    "s": 1_000_000_000,
    "m": 60_000_000_000,
    "h": 3_600_000_000_000,
}
_MAX_NANOSECONDS = 2**63 - 1


def _leading_digits(s: str) -> tuple[str, str]:
    i = 0
    while i < len(s) and "0" <= s[i] <= "9":
        i += 1
    return s[:i], s[i:]


def parse_go_duration(text: object) -> timedelta:
    """Parse a duration written in Go's `time.Duration` format.

    Go computes a fractional part in float64; this computes it exactly, which
    can differ from Go by a nanosecond on long fractional values. The result is
    then truncated to the microsecond, `timedelta`'s resolution. Neither loses
    anything Docker would accept: the daemon refuses any nonzero healthcheck
    duration under 1ms.
    """
    if not isinstance(text, str):
        raise ValueError(f"expected a Go duration string, got {text!r}")

    orig = text
    s = text
    negative = False
    if s and s[0] in "+-":
        negative = s[0] == "-"
        s = s[1:]

    if s == "0":
        return timedelta(0)
    if not s:
        raise ValueError(f"invalid duration {orig!r}")

    total = 0
    while s:
        if not (s[0] == "." or "0" <= s[0] <= "9"):
            raise ValueError(f"invalid duration {orig!r}")

        whole, s = _leading_digits(s)
        fraction = ""
        if s.startswith("."):
            fraction, s = _leading_digits(s[1:])
        if not whole and not fraction:
            # No digits on either side of the point, as in ".s".
            raise ValueError(f"invalid duration {orig!r}")

        # The unit runs until the next number starts.
        i = 0
        while i < len(s) and not (s[i] == "." or "0" <= s[i] <= "9"):
            i += 1
        if i == 0:
            raise ValueError(f"missing unit in duration {orig!r}")
        unit_name, s = s[:i], s[i:]
        unit = _NANOSECONDS_PER_UNIT.get(unit_name)
        if unit is None:
            raise ValueError(f"unknown unit {unit_name!r} in duration {orig!r}")

        total += int(whole or "0") * unit
        if fraction:
            total += int(fraction) * unit // 10 ** len(fraction)

    # Go's range is int64, which reaches one further below zero than above.
    if total > _MAX_NANOSECONDS + (1 if negative else 0):
        raise ValueError(f"invalid duration {orig!r}")

    microseconds = total // 1_000
    return timedelta(microseconds=-microseconds if negative else microseconds)
