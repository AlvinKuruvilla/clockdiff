"""Command-line entry point for clockdiff."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Annotated, TextIO

import docker.errors
import typer
from rich.console import Console
from rich.json import JSON

from clockdiff.check import find_inert_start_intervals, summarize
from clockdiff.compose import ComposeError, load_project
from clockdiff.engine import connect
from clockdiff.goduration import parse_go_duration
from clockdiff.observe import ObserveError, observe
from clockdiff.report import write_check, write_profile
from clockdiff.runfile import dumps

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


# Compose file arguments, shared so `check` and `up` parse them identically.
_Paths = Annotated[
    list[Path] | None,
    typer.Argument(metavar="COMPOSE.YML", show_default=False),
]
_Files = Annotated[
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
]


def _named_files(paths: list[Path] | None, files: list[Path] | None) -> list[Path]:
    # Positional paths are an alternative to -f, so `clockdiff check
    # compose.yml` works. Passing both is refused rather than merged: merge
    # order decides which file wins, and arguments and -f have no defined
    # order against each other.
    if paths and files:
        raise typer.BadParameter(
            "pass compose files either as arguments or with -f, not both",
            param_hint="'-f'",
        )
    return files or paths or []


@app.command()
def check(paths: _Paths = None, files: _Files = None) -> None:
    """Report static defects in a compose file, without running it.

    Only one defect is statically decidable: a start_interval that cannot take
    effect. Everything else clockdiff reports needs a measured run.
    """
    named = _named_files(paths, files)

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


@app.command()
def up(
    paths: _Paths = None,
    files: _Files = None,
    timeout: Annotated[
        str, typer.Option(help="Give up if the stack has not settled (Go duration).")
    ] = "2m",
    project_name: Annotated[
        str | None,
        typer.Option(
            "-p",
            "--project-name",
            help="Compose project name. Default: the name compose gives it.",
            show_default=False,
        ),
    ] = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Write the run file instead of a report.")
    ] = False,
    export_json: Annotated[
        Path | None,
        typer.Option(
            "--export-json",
            metavar="PATH",
            help="Also write the run file to PATH.",
            show_default=False,
        ),
    ] = None,
) -> None:
    """Start the stack and measure where its startup went.

    Each service's own healthcheck is run out-of-band from the moment its
    container starts, so readiness is known independently of when Docker gets
    round to noticing it. The difference is dead time.
    """
    named = _named_files(paths, files)
    try:
        deadline = parse_go_duration(timeout)
    except ValueError as err:
        raise typer.BadParameter(str(err), param_hint="'--timeout'") from err

    # Exporting is not `--json > run.json`: the report still prints, and a
    # run costs however long the stack takes to settle, so the two cannot be
    # had by running it twice. The file is opened before anything starts: a
    # path that cannot be written fails now, not after the wait.
    export: TextIO | None = None
    if export_json is not None:
        try:
            export = export_json.open("w")
        except OSError as err:
            typer.echo(f"clockdiff: cannot write {export_json}: {err}", err=True)
            raise typer.Exit(EXIT_ERROR) from err

    try:
        project = load_project(named, cwd=Path.cwd())
    except ComposeError as err:
        typer.echo(f"clockdiff: {err}", err=True)
        raise typer.Exit(EXIT_ERROR) from err

    try:
        api = connect(len(project.services))
    except docker.errors.DockerException as err:
        typer.echo(
            f"clockdiff: cannot reach the Docker daemon ({err}). "
            "Is Docker running, and does DOCKER_HOST point at it?",
            err=True,
        )
        raise typer.Exit(EXIT_ERROR) from err

    # A run can fail and still have measured most of the stack, so what it
    # managed is printed before the failure is reported.
    failure: ObserveError | None = None
    try:
        run = observe(
            api,
            named,
            project_name or project.name,
            cwd=Path.cwd(),
            timeout=deadline.total_seconds(),
        )
    except ObserveError as err:
        run, failure = err.run, err

    text = dumps(run)
    if as_json:
        _write_json(text)
    else:
        write_profile(sys.stdout, run)

    if export is not None:
        # Closed explicitly: a write that only fails on flush would otherwise
        # be silent.
        with export:
            export.write(text)

    if failure is not None:
        typer.echo(f"clockdiff: {failure}", err=True)
        raise typer.Exit(EXIT_ERROR)


def _write_json(text: str) -> None:
    # A run file exists to be piped into jq, a file or a viewer, where escape
    # sequences are corruption. Colour is only for a terminal, and rich
    # withholds it under NO_COLOR. soft_wrap keeps each line whole at any
    # terminal width.
    if sys.stdout.isatty() and "NO_COLOR" not in os.environ:
        Console().print(JSON(text), soft_wrap=True)
    else:
        sys.stdout.write(text)
