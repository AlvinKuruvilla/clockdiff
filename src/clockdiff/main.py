"""Command-line entry point for clockdiff."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from typing import Annotated

import docker.errors
import typer
from pydantic import ValidationError

from clockdiff.check import find_inert_start_intervals, summarize
from clockdiff.compose import ComposeError, load_project
from clockdiff.engine import connect
from clockdiff.goduration import parse_go_duration
from clockdiff.lanes import profile
from clockdiff.model import Run
from clockdiff.observe import ObserveError, observe
from clockdiff.report import write_check, write_diff, write_profile, write_summary
from clockdiff.runfile import FORMAT_VERSION, dumps, loads, to_run
from clockdiff.viewer import ReportApp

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


# Compose file arguments, shared so `check` and `record` parse them identically.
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


# The file `record` writes and `report` reads when neither is told otherwise,
# in the working directory, as `perf record` writes perf.data.
DEFAULT_RUN_FILE = Path("clockdiff.json")


@app.command()
def record(
    paths: _Paths = None,
    files: _Files = None,
    output: Annotated[
        Path,
        typer.Option(
            "-o",
            "--output",
            help="Where to write the run. An existing file there moves to .old.",
        ),
    ] = DEFAULT_RUN_FILE,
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
) -> None:
    """Start the stack and record where its startup went.

    Each service's own healthcheck is run out-of-band from the moment its
    container starts, so readiness is known independently of when Docker gets
    round to noticing it. The difference is dead time. Read the run with
    `clockdiff report`.
    """
    named = _named_files(paths, files)
    try:
        deadline = parse_go_duration(timeout)
    except ValueError as err:
        raise typer.BadParameter(str(err), param_hint="'--timeout'") from err

    # A run costs however long the stack takes to settle and cannot be
    # repeated exactly, so it is always written, and the place it goes is
    # claimed before anything starts: a directory that cannot be written
    # fails now, not after the wait. The run lands in this staging file and
    # is renamed over `output` only once complete, so an interrupted run
    # leaves the previous file whole.
    try:
        handle, name = tempfile.mkstemp(
            dir=output.absolute().parent, prefix=f".{output.name}.", suffix=".tmp"
        )
    except OSError as err:
        typer.echo(f"clockdiff: cannot write {output}: {err.strerror}", err=True)
        raise typer.Exit(EXIT_ERROR) from err
    os.close(handle)
    staging = Path(name)

    try:
        run, failure = _observe(named, project_name, deadline.total_seconds())
        staging.write_text(dumps(run))
        previous = output.with_name(f"{output.name}.old")
        kept = output.exists()
        if kept:
            output.replace(previous)
        staging.replace(output)
    finally:
        staging.unlink(missing_ok=True)

    write_summary(sys.stdout, run, output, previous if kept else None)
    if failure is not None:
        typer.echo(f"clockdiff: {failure}", err=True)
        raise typer.Exit(EXIT_ERROR)


def _observe(
    named: list[Path], project_name: str | None, timeout: float
) -> tuple[Run, ObserveError | None]:
    # A run can fail and still have measured most of the stack, so a failure
    # comes back beside the run instead of replacing it.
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

    try:
        run = observe(
            api, named, project_name or project.name, cwd=Path.cwd(), timeout=timeout
        )
    except ObserveError as err:
        return err.run, err
    return run, None


@app.command()
def report(
    run_file: Annotated[
        Path, typer.Argument(metavar="RUN.JSON", help="A file `record` wrote.")
    ] = DEFAULT_RUN_FILE,
    stdio: Annotated[
        bool,
        typer.Option("--stdio", help="Print the text report even on a terminal."),
    ] = False,
) -> None:
    """Show where a recorded run's startup went.

    On a terminal this opens an interactive view: the lanes on a zoomable
    timeline, services ranked by cost, and one service's edges and moments.
    Piped, or with --stdio, it prints the text report.
    """
    run = _load(run_file, "Record a run first with `clockdiff record`.")
    # A TUI written into a pipe is escape codes, not a report.
    if stdio or not _interactive():
        write_profile(sys.stdout, run)
        return
    ReportApp(profile(run)).run()


@app.command()
def diff(
    before: Annotated[
        Path, typer.Argument(metavar="BEFORE.JSON", help="The run to compare from.")
    ] = Path(f"{DEFAULT_RUN_FILE}.old"),
    after: Annotated[
        Path, typer.Argument(metavar="AFTER.JSON", help="The run to compare to.")
    ] = DEFAULT_RUN_FILE,
) -> None:
    """Compare two recorded runs, service by service.

    With no files, compares the run `record` moved aside to clockdiff.json.old
    with the latest, clockdiff.json, as `perf diff` compares perf.data.old with
    perf.data.
    """
    hint = (
        "`clockdiff record` keeps the previous run as clockdiff.json.old once "
        "it has recorded twice."
    )
    write_diff(
        sys.stdout, _load(before, hint), _load(after, hint), str(before), str(after)
    )


def _load(run_file: Path, hint: str) -> Run:
    """Read a run file, or exit 2 saying what is wrong with it.

    `hint` is the sentence appended to the error when the file cannot be read.
    """
    try:
        text = run_file.read_text()
    except OSError as err:
        typer.echo(
            f"clockdiff: cannot read {run_file}: {err.strerror}. {hint}",
            err=True,
        )
        raise typer.Exit(EXIT_ERROR) from err
    try:
        return to_run(loads(text))
    except ValidationError as err:
        typer.echo(f"clockdiff: {_unreadable(run_file, err)}", err=True)
        raise typer.Exit(EXIT_ERROR) from err


def _interactive() -> bool:
    return sys.stdout.isatty()


def _unreadable(run_file: Path, err: ValidationError) -> str:
    # A version mismatch is the one failure with a known remedy, so it is
    # named; anything else is pydantic's own account of the first problem.
    for problem in err.errors():
        if problem["loc"] == ("version",):
            return (
                f"{run_file} is run file format version {problem['input']!r}, "
                f"and this clockdiff reads version {FORMAT_VERSION}."
            )
    first = err.errors()[0]
    where = ".".join(str(part) for part in first["loc"]) or "the top level"
    return f"{run_file} is not a run file. At {where}: {first['msg']}."
