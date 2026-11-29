from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from clockdiff import main
from clockdiff.main import app
from clockdiff.runfile import loads

FIXTURES = Path(__file__).parent / "fixtures"


def test_check_exit_codes_gate_a_hook() -> None:
    # A pre-commit hook passes on 0. If findings exited 0 the hook would go
    # green on exactly the files it exists to stop; if a load error exited 1
    # it would read as a finding rather than as a broken invocation.
    runner = CliRunner()

    def status(*args: str) -> int:
        return runner.invoke(app, ["check", *args]).exit_code

    assert status(str(FIXTURES / "tuned.yml")) == 1
    assert status(str(FIXTURES / "clean.yml")) == 0
    assert status(str(FIXTURES / "missing.yml")) == 2
    assert status("a.yml", "-f", "b.yml") == 2


def test_record_refuses_bad_usage_before_starting_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Run where there is no compose file: an option checked after loading the
    # project would fail on the load instead, with a message about compose.
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()

    # A run costs however long the stack takes to settle, so a run file that
    # cannot be written has to fail before it, not after.
    unwritable = tmp_path / "no-such-dir" / "run.json"
    result = runner.invoke(app, ["record", "-o", str(unwritable)])
    assert result.exit_code == 2
    assert "cannot write" in result.stderr

    # Go's duration syntax, as the Go flag took it. A bare number has no unit.
    result = runner.invoke(app, ["record", "--timeout", "120"])
    assert result.exit_code == 2
    assert "missing unit" in result.stderr


def test_interrupted_record_leaves_the_previous_run_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ctrl-C mid-run. Writing straight to the output path would have emptied
    # the last good run before the new one existed.
    monkeypatch.chdir(tmp_path)
    previous = (FIXTURES / "run_go_storefront.json").read_text()
    (tmp_path / "clockdiff.json").write_text(previous)

    def interrupted(*args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(main, "_observe", interrupted)
    CliRunner().invoke(app, ["record"])

    assert (tmp_path / "clockdiff.json").read_text() == previous
    assert sorted(p.name for p in tmp_path.iterdir()) == ["clockdiff.json"]


def test_record_keeps_what_it_measured_when_the_run_fails(
    write_stack: Callable[[str], str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A service that cannot start makes compose exit non-zero. The services
    # measured up to then are still worth keeping.
    write_stack(
        """
services:
  web:
    image: alpine:3
    command: ["sleep", "300"]
  broken:
    image: clockdiff-test-no-such-image:never
    pull_policy: never
    depends_on: [web]
"""
    )
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(app, ["record"])

    assert result.exit_code == 2
    assert "docker compose up -d exited" in result.stderr
    doc = loads((tmp_path / "clockdiff.json").read_text())
    assert [s.name for s in doc.services] == ["web"]


def test_report_reads_what_record_wrote_and_keeps_the_run_before(
    write_stack: Callable[[str], str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A second record must not destroy the first: comparing two runs is what
    # a profiler is for.
    project = write_stack(
        """
services:
  web:
    image: alpine:3
    command: ["sleep", "300"]
"""
    )
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()

    assert runner.invoke(app, ["record"]).exit_code == 0
    first = (tmp_path / "clockdiff.json").read_text()
    # Left up, the second record would find web already running and measure
    # nothing.
    subprocess.run(["docker", "compose", "-p", project, "down", "-t", "0"], check=True)
    assert runner.invoke(app, ["record"]).exit_code == 0

    assert (tmp_path / "clockdiff.json.old").read_text() == first
    result = runner.invoke(app, ["report"])
    assert result.exit_code == 0
    assert "web  nothing to measure readiness by" in result.stdout


def test_report_says_what_is_wrong_with_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()

    # The default file, before anything was recorded.
    result = runner.invoke(app, ["report"])
    assert result.exit_code == 2
    assert "clockdiff record" in result.stderr

    newer = tmp_path / "newer.json"
    newer.write_text('{"version": 2}')
    result = runner.invoke(app, ["report", str(newer)])
    assert result.exit_code == 2
    assert "format version 2" in result.stderr


def test_diff_compares_the_previous_run_with_the_latest_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The files record leaves behind: the run before in clockdiff.json.old,
    # the latest in clockdiff.json. Swapped, every change has its sign
    # flipped and the fix reads as a regression.
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()

    result = runner.invoke(app, ["diff"])
    assert result.exit_code == 2
    assert "clockdiff.json.old once it has recorded twice" in result.stderr

    for side, name in (("before", "clockdiff.json.old"), ("after", "clockdiff.json")):
        (tmp_path / name).write_text(
            (FIXTURES / f"run_precogly_{side}.json").read_text()
        )
    result = runner.invoke(app, ["diff"])
    assert result.exit_code == 0
    assert "before  clockdiff.json.old" in result.stdout
    assert "-4.78s" in result.stdout
