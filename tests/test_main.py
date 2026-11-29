from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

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


def test_up_refuses_bad_usage_before_starting_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Run where there is no compose file: an option checked after loading the
    # project would fail on the load instead, with a message about compose.
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()

    # A run costs however long the stack takes to settle, so an export path
    # that cannot be written has to fail before it, not after.
    unwritable = tmp_path / "no-such-dir" / "run.json"
    result = runner.invoke(app, ["up", "--export-json", str(unwritable)])
    assert result.exit_code == 2
    assert "cannot write" in result.stderr

    # Go's duration syntax, as the Go flag took it. A bare number has no unit.
    result = runner.invoke(app, ["up", "--timeout", "120"])
    assert result.exit_code == 2
    assert "missing unit" in result.stderr


def test_up_prints_what_it_measured_before_failing(
    write_stack: Callable[[str], str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A service that cannot start makes compose exit non-zero. The services
    # measured up to then are still worth printing.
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

    result = CliRunner().invoke(app, ["up"])

    assert result.exit_code == 2
    assert "web" in result.stdout
    assert "docker compose up -d exited" in result.stderr


def test_up_json_writes_a_run_file(
    write_stack: Callable[[str], str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Off a terminal the output is the plain run file, which jq and
    # `runfile.loads` read.
    project = write_stack(
        """
services:
  web:
    image: alpine:3
    command: ["sleep", "300"]
"""
    )
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(app, ["up", "--json"])

    assert result.exit_code == 0
    doc = loads(result.stdout)
    assert doc.project == project
    assert [(s.name, s.outcome) for s in doc.services] == [("web", "no-readiness")]
