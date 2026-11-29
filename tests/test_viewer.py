from __future__ import annotations

import asyncio
import io
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from rich.console import Console, Group, RenderableType
from rich.text import Text
from textual.pilot import Pilot
from textual.widgets import DataTable, Static
from typer.testing import CliRunner

from clockdiff import main
from clockdiff.lanes import Profile, profile
from clockdiff.main import app
from clockdiff.model import Run
from clockdiff.runfile import loads, to_run
from clockdiff.timeline import full
from clockdiff.viewer import ReportApp, Timeline, waited_on

FIXTURE = Path(__file__).parent / "fixtures" / "run_go_storefront.json"

START = datetime(2026, 8, 10, 9, 0, 0, tzinfo=UTC)


def storefront() -> Profile:
    return profile(to_run(loads(FIXTURE.read_text())))


def drive(steps: Callable[[ReportApp, Pilot[None]], Awaitable[None]]) -> None:
    # No pytest-asyncio: one event loop per test is all these need.
    async def run() -> None:
        report = ReportApp(storefront())
        async with report.run_test(size=(130, 34)) as pilot:
            await pilot.pause()
            await steps(report, pilot)

    asyncio.run(run())


def plain(renderable: RenderableType) -> str:
    console = Console(record=True, width=200, file=io.StringIO())
    console.print(renderable)
    return console.export_text()


def rows(report: ReportApp) -> list[str]:
    table: DataTable[str] = report.query_one(DataTable)
    return [str(table.get_row_at(i)[0]) for i in range(table.row_count)]


def test_the_table_ranks_by_cost_largest_first() -> None:
    async def steps(report: ReportApp, pilot: Pilot[None]) -> None:
        assert rows(report)[:2] == ["api", "worker"]
        assert rows(report)[-4:] == ["docs", "metrics", "reports", "search"]
        await pilot.press("d")
        assert rows(report)[:2] == ["postgres", "cache"]

    drive(steps)


def test_a_measured_zero_ranks_above_no_figure() -> None:
    # Dead time is clamped to zero when Docker's probe passed before
    # clockdiff's. That is a measurement; a service with no healthcheck has
    # none. Sorted as zero, the two would tie and fall back to name order.
    run = Run(project="demo", t0=START)
    early = run.service("early")
    early.start, early.has_healthcheck = START, True
    early.predicate_true = START + timedelta(milliseconds=4925)
    early.declared_healthy = START + timedelta(milliseconds=4920)
    run.service("aardvark").start = START
    report = ReportApp(profile(run))
    report.sort_by = "d"

    assert [lane.name for lane in report.ranked()] == ["early", "aardvark"]


def test_moving_through_the_table_moves_every_pane() -> None:
    # A row and its lane are the same service. Out of step, the inspector
    # would explain one service beside another's highlighted lane.
    async def steps(report: ReportApp, pilot: Pilot[None]) -> None:
        await pilot.press("down", "down", "down")
        assert report.selected == "postgres"
        assert report.query_one(Timeline).selected == "postgres"
        content = report.query_one("#inspector", Static).content
        assert isinstance(content, Group)
        text = plain(content)
        assert "held up, binding first" in text
        assert "migrations (service_healthy): met 5.31s" in text

    drive(steps)


def test_clicking_a_lane_selects_it() -> None:
    async def steps(report: ReportApp, pilot: Pilot[None]) -> None:
        timeline = report.query_one(Timeline)
        # Row 0 is the ruler, then each lane and a blank row: search, the
        # eighth lane by name, is on row 15, and row 14 is the gap above it.
        await pilot.click(Timeline, offset=(3, 14))
        assert report.selected == "api"
        await pilot.click(Timeline, offset=(3, 15))
        assert report.selected == "search"
        assert rows(report)[report.query_one(DataTable).cursor_row] == "search"
        assert timeline.selected == "search"

    drive(steps)


def test_the_selection_highlight_stays_on_the_name() -> None:
    # Text(style=...) + other makes the left side's style the base of the
    # whole row, which once painted the selected lane's spans over in reverse.
    async def steps(report: ReportApp, pilot: Pilot[None]) -> None:
        assert report.selected == "api"
        drawn = report.query_one(Timeline).render()
        assert isinstance(drawn, Group)
        # Row 0 is the ruler, and api is the first lane by name.
        selected = drawn.renderables[1]
        assert isinstance(selected, Text)
        assert str(selected.style) == ""
        # The gap after it, so adjacent lanes do not merge into one bar.
        gap = drawn.renderables[2]
        assert isinstance(gap, Text) and gap.plain == ""

    drive(steps)


def test_zoom_keys_close_in_on_the_selected_service_and_0_restores() -> None:
    # Zooming about the middle of the window lands on 15.6s, past everything
    # but the one service that probed until 31.2s.
    async def steps(report: ReportApp, pilot: Pilot[None]) -> None:
        timeline = report.query_one(Timeline)
        await pilot.press("plus", "plus", "plus")
        api = next(lane for lane in report.profile.lanes if lane.name == "api")
        assert timeline.window.span < report.profile.duration / 2
        assert timeline.window.start <= api.spans[-1].start <= timeline.window.end
        await pilot.press("0")
        assert timeline.window == full(report.profile.duration)

    drive(steps)


def test_the_binding_edge_is_listed_first() -> None:
    # api waited on three services. migrations was met last, 30ms before api
    # started, so it is the one that was holding api; postgres and cache had
    # been met seconds earlier.
    edges = waited_on(storefront(), "api")

    assert [edge.other for edge in edges] == ["migrations", "postgres", "cache"]
    assert edges[0].slack == timedelta(milliseconds=30)


def test_report_opens_the_view_only_on_a_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Piped output, or --stdio, is the text report: a TUI written into a pipe
    # is escape codes, not a report.
    opened: list[bool] = []
    monkeypatch.setattr(ReportApp, "run", lambda self: opened.append(True))
    # CliRunner swaps sys.stdout for its own stream, which is never a
    # terminal, so the check itself is replaced.
    monkeypatch.setattr(main, "_interactive", lambda: True)

    runner = CliRunner()
    stdio = runner.invoke(app, ["report", str(FIXTURE), "--stdio"])
    assert stdio.exit_code == 0
    assert "postgres" in stdio.stdout
    assert opened == []

    assert runner.invoke(app, ["report", str(FIXTURE)]).exit_code == 0
    assert opened == [True]


def test_the_inspector_says_what_each_bar_on_the_row_means() -> None:
    # The legend names a colour but not what it means, so "dead" told the
    # reader nothing. The selected row's bars are spelled out instead.
    async def steps(report: ReportApp, pilot: Pilot[None]) -> None:
        await pilot.press("down", "down", "down")
        assert report.selected == "postgres"
        content = report.query_one("#inspector", Static).content
        assert isinstance(content, Group)
        text = plain(content)
        # Times print at the text report's 10ms resolution: 412ms is 410ms.
        assert "boot 210ms → 410ms (200ms): starting up" in text
        assert "dead 410ms → 5.31s (4.9s): ready, but Docker had not run" in text

    drive(steps)
