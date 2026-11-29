"""Command-line entry point for clockdiff."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated

import typer

from clockdiff.check import find_inert_start_intervals, summarize
from clockdiff.compose import ComposeError, load_project
from clockdiff.report import write_check

# Exit statuses
#
# 1 is a verdict, not a failure: findings exit 1 so `check` can gate a
# pre-commit hook. Anything that stops the command from reaching a verdict,
# from bad usage to a file compose rejects, exits 2, which is also what typer
# uses for usage errors.
EXIT_FINDINGS = 1
EXIT_ERROR = 2

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    # A ComposeError is a message for the user, not a crash; the rich
    # traceback would bury compose's own explanation of what is wrong.
    pretty_exceptions_enable=False,
)


@app.callback()
def _root() -> None:
    """Profile where `docker compose up` spends its time."""
    # Present so `check` stays a subcommand: with a single command and no
    # callback, typer promotes it to the root and `clockdiff check` stops
    # parsing.


@app.command()
def check(
    paths: Annotated[
        list[Path] | None,
        typer.Argument(metavar="COMPOSE.YML", show_default=False),
    ] = None,
    files: Annotated[
        list[Path] | None,
        typer.Option(
            "-f",
            "--file",
            help=(
                "Compose file, repeatable; later files override earlier. "
                "Default: the files compose would discover."
            ),
            show_default=False,
        ),
    ] = None,
) -> None:
    """Report static defects in a compose file, without running it.

    Only one defect is statically decidable: a start_interval that cannot take
    effect. Everything else clockdiff reports needs a measured run.
    """
    # Positional paths are accepted alongside -f because `clockdiff check
    # compose.yml` is the first thing a new user types. Giving both is refused
    # rather than merged: the two would have to be ordered against each other,
    # because merge order decides which file wins.
    if paths and files:
        raise typer.BadParameter(
            "pass compose files either as arguments or with -f, not both",
            param_hint="'-f'",
        )
    named = files or paths or []

    try:
        project = load_project(named, cwd=Path.cwd())
    except ComposeError as err:
        typer.echo(f"clockdiff: {err}", err=True)
        raise typer.Exit(EXIT_ERROR) from err

    findings = find_inert_start_intervals(project)

    # compose does not report which files it discovered, so with none named
    # the header names the project instead.
    header = ", ".join(str(file) for file in named) if named else project.name
    write_check(sys.stdout, header, findings, summarize(project))

    if findings:
        raise typer.Exit(EXIT_FINDINGS)
