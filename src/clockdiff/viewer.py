"""The interactive report: a run's lanes, its cost ranking, and one service up close.

`clockdiff report` opens this on a terminal. It reads a run file and never
talks to Docker, so a run recorded on one machine can be read on another. The
screen, top to bottom, drawn here in ASCII (the real one uses block glyphs):

```text
  storefront - started 09:14:31 - 9 services - unmeasured: mailhog   header
  +-- timeline ---------------------------------------------------+
  |            |0s         |5s         |10s        |15s           |  ruler
  | api        ..=================###======                       |  one row
  |                                                               |  per lane,
  | cache      ..####===                                          |  a gap between
  +---------------------------------------------------------------+
  = boot  # dead  . create  ...                                      legend
  +-- cost ----------------------++-- inspector ------------------+
  | service  ready at  own  dead || api  healthy                  |
  | api      9.99s   2.84s 1.97s || waited on, binding first ...  |
  +------------------------------++-------------------------------+
```

The table and the timeline share one selection: a row and its lane are the
same service seen twice. The table ranks by inclusive cost (`ready at`), so
the service on the hook for the wall clock is the first row whether or not it
did any of the work itself.

`depends_on` edges are listed in the inspector, not drawn. Lines drawn
between rows of cells would cover the spans they connect. The list puts the
binding edge first: the dependency met last before the service started,
which is the one that was actually holding it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import ClassVar

from rich.console import Group, RenderableType
from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal
from textual.geometry import Size
from textual.reactive import reactive
from textual.widget import Widget
from textual.widgets import DataTable, Footer, Static

from clockdiff.lanes import MEANING, Lane, Profile, SpanKind, dead_time_reason
from clockdiff.report import short
from clockdiff.timeline import (
    COLOURS,
    Window,
    full,
    pan_by,
    render_lane,
    render_ruler,
    zoom_about,
)

# Each key press zooms by this factor, and a pan moves this share of the
# window. Arbitrary: about the step a mouse wheel takes in a browser timeline.
_ZOOM_STEP = 0.7
_PAN_SHARE = 0.25


@dataclass(frozen=True)
class Edge:
    """One `depends_on` edge, seen from one of its two ends."""

    # The service at the other end.
    other: str
    condition: str
    # When the condition was met, and when the waiting service started, as
    # offsets. Either is None when it was never observed.
    met: timedelta | None
    started: timedelta | None

    @property
    def slack(self) -> timedelta | None:
        """How long the waiting service started after the condition was met.

        The smallest slack marks the binding edge. A long one means that
        dependency was ready well before the service could start, so it was
        never what held it.
        """
        if self.met is None or self.started is None:
            return None
        return self.started - self.met


def waited_on(profile: Profile, name: str) -> list[Edge]:
    """The edges `name` waited on, binding first, unmet last."""
    run = profile.run
    service = run.services[name]
    edges = [
        Edge(
            other=dependency.service,
            condition=dependency.condition,
            met=_offset(profile, run.condition_met(dependency)),
            started=_offset(profile, service.start),
        )
        for dependency in service.depends_on or []
    ]
    return sorted(edges, key=_binding_first)


def held_up(profile: Profile, name: str) -> list[Edge]:
    """The edges from services that waited on `name`, binding first."""
    run = profile.run
    edges = [
        Edge(
            other=other.name,
            condition=dependency.condition,
            met=_offset(profile, run.condition_met(dependency)),
            started=_offset(profile, other.start),
        )
        for other in run.services.values()
        for dependency in other.depends_on or []
        if dependency.service == name
    ]
    return sorted(edges, key=_binding_first)


def _binding_first(edge: Edge) -> tuple[bool, timedelta, str]:
    slack = edge.slack
    return (slack is None, slack if slack is not None else timedelta(0), edge.other)


def _offset(profile: Profile, moment: datetime | None) -> timedelta | None:
    return None if moment is None else moment - profile.run.t0


class Timeline(Widget):
    """The ruler and one row per lane, over a zoomable window."""

    DEFAULT_CSS = """
    Timeline {
        height: auto;
        padding: 0 1;
    }
    """

    window: reactive[Window] = reactive(Window(timedelta(0), timedelta(1)))
    selected: reactive[str | None] = reactive(None)

    def __init__(self, profile: Profile) -> None:
        super().__init__()
        self.profile = profile
        self.name_width = max((len(lane.name) for lane in profile.lanes), default=0) + 2
        self.set_reactive(Timeline.window, full(profile.duration))

    # Rows, top down: the ruler, then each lane followed by a blank row. The
    # blank keeps adjacent lanes from reading as one thick bar where their
    # colours meet. The last lane needs none.
    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        return max(1, 2 * len(self.profile.lanes))

    def lane_at(self, y: int) -> int | None:
        """The index of the lane drawn on row `y`, or None for the ruler or a gap."""
        index, gap = divmod(y - 1, 2)
        if y < 1 or gap or index >= len(self.profile.lanes):
            return None
        return index

    @property
    def track(self) -> int:
        """Cells available to the time axis, right of the names."""
        return max(1, self.content_size.width - self.name_width)

    def render(self) -> RenderableType:
        related = _related(self.profile, self.selected)
        rows: list[Text] = [
            Text(" " * self.name_width) + render_ruler(self.window, self.track)
        ]
        for lane in self.profile.lanes:
            if lane.name == self.selected:
                style = Style(bold=True, reverse=True)
            elif lane.name in related:
                style = Style(bold=True)
            else:
                style = Style(dim=self.selected is not None)
            # The name's style goes on a span of its own. Given as the base
            # style instead, `+` would carry it across the whole lane.
            row = Text.assemble((f"{lane.name:<{self.name_width - 1}}", style), " ")
            row.append_text(
                render_lane(lane, self.window, self.track, self.profile.duration)
            )
            if len(rows) > 1:
                rows.append(Text())
            rows.append(row)
        return Group(*rows)

    def at_column(self, x: int) -> timedelta:
        """The moment under a column of the widget, clamped to the window."""
        cell = min(max(x - self.name_width, 0), self.track)
        return self.window.start + self.window.span * (cell / self.track)

    def zoom(self, factor: float, anchor: timedelta | None = None) -> None:
        if anchor is None:
            anchor = self.window.start + self.window.span / 2
        self.window = zoom_about(self.window, anchor, factor, self.profile.duration)

    def pan(self, share: float) -> None:
        self.window = pan_by(
            self.window, self.window.span * share, self.profile.duration
        )

    def reset(self) -> None:
        self.window = full(self.profile.duration)

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self.zoom(_ZOOM_STEP, self.at_column(event.x))

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        self.zoom(1 / _ZOOM_STEP, self.at_column(event.x))

    def on_click(self, event: events.Click) -> None:
        index = self.lane_at(event.y)
        if index is not None:
            app = self.app
            assert isinstance(app, ReportApp)
            app.select(self.profile.lanes[index].name)


def _related(profile: Profile, name: str | None) -> set[str]:
    if name is None:
        return set()
    return {edge.other for edge in waited_on(profile, name)} | {
        edge.other for edge in held_up(profile, name)
    }


def legend() -> Text:
    """One swatch per span kind, in the order a startup goes."""
    text = Text()
    for kind in SpanKind:
        glyph = "░" if kind is SpanKind.PROBING else "█"
        text.append(f"{glyph} ", Style(color=COLOURS[kind]))
        text.append(f"{kind.value}  ", Style(dim=True))
    return text


def inspect(profile: Profile, lane: Lane) -> RenderableType:
    """Everything known about one service: costs, moments, edges, crash."""
    service = lane.service
    lines = [
        Text.assemble((lane.name, "bold"), "  ", lane.outcome.value),
        Text(
            f"ready at {_cost(lane.ready_at)} · own {_cost(lane.own)} · "
            f"dead {_cost(lane.dead)}"
        ),
    ]
    reason = dead_time_reason(lane)
    if reason is not None:
        lines.append(Text(f"no dead time: {reason}", style="dim"))

    # The lane's bars in words, one per span: what each colour on this row
    # means, read from the row the reader has selected. A timeline has no
    # hover in a terminal, so selection stands in for it.
    lines.append(Text("\nits bars, left to right", style="bold"))
    if not lane.spans:
        lines.append(Text("  nothing observed", style="dim"))
    for span in lane.spans:
        end = "still going" if span.end is None else short(span.end)
        took = "" if span.end is None else f" ({short(span.end - span.start)})"
        glyph = "░" if span.kind is SpanKind.PROBING else "█"
        lines.append(
            Text.assemble(
                "  ",
                (glyph, Style(color=COLOURS[span.kind])),
                (f" {span.kind.value}", "bold"),
                f" {short(span.start)} → {end}{took}: ",
                (MEANING[span.kind], "dim"),
            )
        )

    waits = waited_on(profile, lane.name)
    if waits:
        lines.append(Text("\nwaited on, binding first", style="bold"))
        lines.extend(_edge_line(edge, "started") for edge in waits)
    holds = held_up(profile, lane.name)
    if holds:
        lines.append(Text("\nheld up, binding first", style="bold"))
        lines.extend(_edge_line(edge, "which started") for edge in holds)

    if service.crash_log:
        lines.append(Text(f"\nexited code {service.exit_code}", style="bold"))
        lines.extend(Text(f"  {line}") for line in service.crash_log)
    return Group(*lines)


def _cost(duration: timedelta | None) -> str:
    # A dash, not "unknown": nothing is missing from the run. The reason line
    # under it says why this service has no figure.
    return "—" if duration is None else short(duration)


def _edge_line(edge: Edge, started: str) -> Text:
    if edge.met is None:
        return Text(f"  {edge.other} ({edge.condition}): never met", style="dim")
    return Text(
        f"  {edge.other} ({edge.condition}): met {short(edge.met)}, "
        f"{started} {short(edge.slack)} later"
    )


# Columns of the cost table, by the key that sorts it.
_COSTS: dict[str, tuple[str, str]] = {
    "r": ("ready at", "ready_at"),
    "o": ("own", "own"),
    "d": ("dead", "dead"),
}


class ReportApp(App[None]):
    """The interactive report for one run file."""

    TITLE = "clockdiff report"
    CSS = """
    #header { height: 1; padding: 0 1; }
    #legend { height: 1; padding: 0 1; }
    #below { height: 1fr; }
    #costs { width: 1fr; }
    #inspector { width: 1fr; padding: 0 1; overflow-y: auto; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("plus,equals_sign", "zoom(True)", "zoom in", key_display="+"),
        Binding("minus", "zoom(False)", "zoom out", key_display="-"),
        Binding("left", "pan(-1)", "earlier", priority=True),
        Binding("right", "pan(1)", "later", priority=True),
        Binding("0", "reset", "whole run"),
        Binding("r", "sort('r')", "by ready at"),
        Binding("o", "sort('o')", "by own"),
        Binding("d", "sort('d')", "by dead"),
        Binding("q", "quit", "quit"),
    ]

    def __init__(self, profile: Profile) -> None:
        super().__init__()
        self.profile = profile
        self.sort_by = "r"
        self.selected: str | None = None

    def compose(self) -> ComposeResult:
        run = self.profile.run
        skipped = [n for n in run.already_running if n not in run.services]
        header = (
            f"{run.project} · started {run.t0.astimezone():%Y-%m-%d %H:%M:%S} · "
            f"{len(self.profile.lanes)} services"
        )
        if skipped:
            header += f" · unmeasured: {', '.join(skipped)}"
        yield Static(header, id="header")
        yield Timeline(self.profile)
        yield Static(legend(), id="legend")
        with Horizontal(id="below"):
            table: DataTable[str] = DataTable(id="costs", cursor_type="row")
            table.add_columns("service", "ready at", "own", "dead", "outcome")
            yield table
            yield Static(id="inspector")
        yield Footer()

    def on_mount(self) -> None:
        self._fill_table()
        if self.profile.lanes:
            self.select(self.ranked()[0].name)
        self.query_one(DataTable).focus()

    def ranked(self) -> list[Lane]:
        """Lanes by the sort column, largest first, unmeasured last.

        Unmeasured sorts last rather than as zero: "never became ready" is
        not "became ready instantly".
        """
        attribute = _COSTS[self.sort_by][1]

        def key(lane: Lane) -> tuple[bool, timedelta, str]:
            value: timedelta | None = getattr(lane, attribute)
            return (value is None, -(value or timedelta(0)), lane.name)

        return sorted(self.profile.lanes, key=key)

    def _fill_table(self) -> None:
        table: DataTable[str] = self.query_one(DataTable)
        table.clear()
        for lane in self.ranked():
            table.add_row(
                lane.name,
                _cost(lane.ready_at),
                _cost(lane.own),
                _cost(lane.dead),
                lane.outcome.value,
                key=lane.name,
            )

    def select(self, name: str) -> None:
        """Make `name` the selected service in every pane."""
        if name == self.selected:
            return
        self.selected = name
        self.query_one(Timeline).selected = name
        lane = next(lane for lane in self.profile.lanes if lane.name == name)
        self.query_one("#inspector", Static).update(inspect(self.profile, lane))
        table: DataTable[str] = self.query_one(DataTable)
        row = table.get_row_index(name)
        if table.cursor_row != row:
            table.move_cursor(row=row)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.row_key.value is not None:
            self.select(event.row_key.value)

    def action_zoom(self, zoom_in: bool) -> None:
        # A key has no pointer to zoom about. The middle of the window is
        # often empty, past everything that settled early, so the selected
        # service's lane is the anchor instead.
        timeline = self.query_one(Timeline)
        timeline.zoom(_ZOOM_STEP if zoom_in else 1 / _ZOOM_STEP, self._anchor())

    def _anchor(self) -> timedelta | None:
        lane = next((x for x in self.profile.lanes if x.name == self.selected), None)
        if lane is None or not lane.spans:
            return None
        first = lane.spans[0].start
        end = lane.spans[-1].end
        last = self.profile.duration if end is None else end
        return first + (last - first) / 2

    def action_pan(self, direction: int) -> None:
        self.query_one(Timeline).pan(direction * _PAN_SHARE)

    def action_reset(self) -> None:
        self.query_one(Timeline).reset()

    def action_sort(self, column: str) -> None:
        self.sort_by = column
        selected = self.selected
        self._fill_table()
        # Refilling moved the cursor to the top; put it back on the service.
        self.selected = None
        if selected is not None:
            self.select(selected)
