r"""Read and write durations in Go's `time.Duration` string format.

Compose serializes every duration with Go's `time.Duration.String()`: "1m30s",
"1.5s", "250ms", "100µs". `parse_go_duration` is a port of `time.ParseDuration`
and `format_go_duration` of `Duration.String()`, both as of the go1.27.4
toolchain (`src/time/format.go` and `src/time/time.go`). ParseDuration accepts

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


def format_go_duration(duration: timedelta) -> str:
    """Write a duration the way Go's `time.Duration.String()` does.

    Under a second it picks the largest unit that keeps the number at least 1
    ("250ms", "1.5ms"); from a second up it writes hours, minutes and seconds,
    omitting leading zero units ("1m30s", "2h0m5s"). Trailing fractional zeros
    are dropped.
    """
    nanoseconds = (
        duration.days * 86_400 + duration.seconds
    ) * 1_000_000_000 + duration.microseconds * 1_000
    sign = "-" if nanoseconds < 0 else ""
    magnitude = abs(nanoseconds)

    def split(value: int, digits: int) -> tuple[int, str]:
        whole, rest = divmod(value, 10**digits)
        fraction = f"{rest:0{digits}d}".rstrip("0") if digits else ""
        return whole, f".{fraction}" if fraction else ""

    if magnitude == 0:
        return "0s"
    if magnitude < 1_000_000_000:
        if magnitude < 1_000:
            unit, digits = "ns", 0
        elif magnitude < 1_000_000:
            unit, digits = "µs", 3
        else:
            unit, digits = "ms", 6
        whole, fraction = split(magnitude, digits)
        return f"{sign}{whole}{fraction}{unit}"

    seconds, fraction = split(magnitude, 9)
    text = f"{seconds % 60}{fraction}s"
    minutes = seconds // 60
    if minutes:
        text = f"{minutes % 60}m{text}"
        if hours := minutes // 60:
            text = f"{hours}h{text}"
    return sign + text
