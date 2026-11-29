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

from clockdiff.goduration import parse_go_duration


class ComposeError(Exception):
    """The compose project could not be loaded."""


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
    """The output of `docker compose config`, reduced to name and services."""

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
