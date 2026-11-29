from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from clockdiff.main import app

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
