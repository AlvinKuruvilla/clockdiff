"""Load a compose project the way `docker compose` itself loads it.

The model comes from `docker compose config --format json`, which is compose's
own loader with discovery, override merging, `${VAR}` interpolation, `extends`,
`include` and profiles already applied.
Only the fields clockdiff reads are modelled; the rest of the output is
ignored.
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, ValidationError


class ComposeError(Exception):
    """The compose project could not be loaded."""


# Go durations
#
# Compose serializes every duration with Go's time.Duration.String(): "1m30s",
# "1.5s", "250ms", "100µs". parse_go_duration is a port of time.ParseDuration
# as of the go1.27.4 toolchain, src/time/format.go, which accepts
#
#     [-+]?([0-9]*(\.[0-9]*)?[a-z]+)+
#
# plus a bare "0". The unit table is Go's, and the error messages follow Go's
# wording without its `time: ` prefix.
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


GoDuration = Annotated[timedelta, BeforeValidator(parse_go_duration)]


class Healthcheck(BaseModel):
    """A service's `healthcheck` block after compose has normalized it."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    # Compose rewrites the string form of `test` to ["CMD-SHELL", ...], so
    # this is always a list when present.
    test: list[str] | None = None
    interval: GoDuration | None = None
    timeout: GoDuration | None = None
    start_period: GoDuration | None = None
    start_interval: GoDuration | None = None
    retries: int | None = None
    disable: bool = False

    @property
    def active(self) -> bool:
        """Whether Docker will run this healthcheck at all.

        Compose turns `disable: true` into a flag but passes `test: ["NONE"]`
        through unchanged, and Docker treats both as having no healthcheck.
        """
        return not self.disable and self.test != ["NONE"]


class Service(BaseModel):
    """One service, holding only the fields clockdiff reads."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    healthcheck: Healthcheck | None = None


class Project(BaseModel):
    """A loaded compose project."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    name: str
    services: dict[str, Service]


def load_project(files: Sequence[Path] = (), *, cwd: Path) -> Project:
    """Load the project compose would run from `cwd`.

    With no `files`, compose discovers its own from `cwd`, honouring
    `COMPOSE_FILE` and merging a `compose.override.yml` beside the file it
    finds. Naming files suppresses both, exactly as `docker compose -f` does.

    Needs the Docker CLI but not a running daemon.
    """
    argv = ["docker", "compose"]
    for file in files:
        argv += ["-f", str(file)]
    # Without --no-env-resolution compose reads every `env_file` off disk, so a
    # missing .env fails the load. The flag is safe because nothing here reads
    # `environment`.
    argv += ["config", "--format", "json", "--no-env-resolution"]

    try:
        result = subprocess.run(
            argv, cwd=cwd, capture_output=True, text=True, check=False
        )
    except FileNotFoundError as err:
        raise ComposeError(
            "docker is not on PATH. clockdiff reads compose files through "
            "`docker compose config`, so it needs the Docker CLI installed "
            "(a running daemon is not needed for `check`)."
        ) from err

    if result.returncode != 0:
        raise ComposeError(result.stderr.strip() or "docker compose config failed")

    try:
        return Project.model_validate_json(result.stdout)
    except ValidationError as err:
        raise ComposeError(
            f"`docker compose config` ({_compose_version()}) produced output "
            f"clockdiff cannot read:\n{err}"
        ) from err


def _compose_version() -> str:
    # Only asked for on the error path: a shape mismatch is most likely a
    # compose release that serializes a field differently.
    result = subprocess.run(
        ["docker", "compose", "version", "--short"],
        capture_output=True,
        text=True,
        check=False,
    )
    return f"compose {result.stdout.strip() or 'version unknown'}"
