"""Draw lanes as rows of terminal cells, over a window of the time axis.

A terminal row is a few hundred cells at most, and a run's interesting moments
are milliseconds apart, so a span edge rarely falls on a cell boundary.
Each cell is therefore split into eighths with the left-block characters
`▏▎▍▌▋▊▉█`. The glyph paints the left part of the cell in its foreground
colour and leaves the rest to the background colour, so one cell shows two
spans meeting anywhere along it:

```text
  cell:  |        |
  ▍      fg=boot  bg=dead       3/8 boot, 5/8 dead
  ▍      reverse, fg=dead       3/8 empty, 5/8 dead
```

The second form covers a span that starts partway into a cell with nothing
before it. With `reverse`, the glyph's left part takes the terminal's own
background, so empty time stays empty without knowing what colour that is.

# Trade-offs

- **Two spans per cell**: a cell holding three spans keeps the first and the
  one covering most of the rest, so a span shorter than a cell can vanish
  between two others. Zooming in brings it back.
- **Eighths, not exact**: an edge lands within 1/16 of a cell of its true
  position, about 6 ms on a 31 s run 300 cells wide.

The window arithmetic is a port of the React viewer's `viewport.ts`, readable
at commit `098b7d6`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from rich.style import Style
from rich.text import Text

from clockdiff.lanes import Lane, Span, SpanKind
from clockdiff.report import short

# Below this the axis is all rounding error and the labels stop meaning
# anything. Copied from the React viewer.
MIN_SPAN = timedelta(milliseconds=1)

# The React viewer's dark palette, converted from oklch. Dead time and a
# crash are the two saturated colours; everything else is muted so neither
# has to compete. Probing is drawn as a shade rather than solid, so it reads
# as different from dead time without relying on hue: it is time that could
# not have been saved.
COLOURS: dict[SpanKind, str] = {
    SpanKind.CREATE: "#313335",
    SpanKind.WAIT: "#3a4f65",
    SpanKind.BOOT: "#798898",
    SpanKind.DEAD: "#e28400",
    SpanKind.PROBING: "#714946",
    SpanKind.RAN: "#557c62",
    SpanKind.DONE: "#3a3d42",
    SpanKind.CRASHED: "#c92f33",
}

# Index n paints the left n eighths of a cell.
_EIGHTHS = " ▏▎▍▌▋▊▉█"


@dataclass(frozen=True)
class Window:
    """The visible part of the time axis, as offsets from the run's start."""

    start: timedelta
    end: timedelta

    @property
    def span(self) -> timedelta:
        return self.end - self.start


def full(duration: timedelta) -> Window:
    """The whole run, given an axis even when every moment landed on T0."""
    return Window(timedelta(0), max(MIN_SPAN, duration))


def clamp(window: Window, duration: timedelta) -> Window:
    """Pull a window back inside the run and up to the minimum span.

    A window pushed past an edge slides back rather than shrinking, so
    zooming out near an edge widens the far side.
    """
    limit = max(MIN_SPAN, duration)
    start, end = window.start, window.end
    if end - start < MIN_SPAN:
        centre = start + (end - start) / 2
        start, end = centre - MIN_SPAN / 2, centre + MIN_SPAN / 2
    span = min(end - start, limit)
    if start < timedelta(0):
        start, end = timedelta(0), span
    if end > limit:
        start, end = limit - span, limit
    return Window(max(timedelta(0), start), min(limit, end))


def zoom_about(
    window: Window, anchor: timedelta, factor: float, duration: timedelta
) -> Window:
    """Scale the window by `factor` around `anchor`, which stays put.

    A factor below 1 zooms in.
    """
    return clamp(
        Window(
            anchor - (anchor - window.start) * factor,
            anchor + (window.end - anchor) * factor,
        ),
        duration,
    )


def pan_by(window: Window, delta: timedelta, duration: timedelta) -> Window:
    """Slide the window by `delta` without changing its span."""
    return clamp(Window(window.start + delta, window.end + delta), duration)


def render_lane(lane: Lane, window: Window, width: int, axis_end: timedelta) -> Text:
    """Draw one lane across `width` cells.

    A span still open when the run ended is drawn to `axis_end`, the last
    moment anything was observed, and no further.
    """
    origin = window.start.total_seconds()
    per_cell = window.span.total_seconds() / width
    bounds = [
        (
            span.kind,
            span.start.total_seconds(),
            (span.end if span.end is not None else axis_end).total_seconds(),
        )
        for span in lane.spans
    ]

    def span_at(t: float) -> Span | None:
        for span, (_, start, end) in zip(lane.spans, bounds, strict=True):
            if start <= t < end:
                return span
        return None

    def kind_at(t: float) -> SpanKind | None:
        span = span_at(t)
        return None if span is None else span.kind

    cells: list[tuple[str, Style]] = []
    # The span filling each cell completely, or None at an edge or a gap.
    # Labels are written only over these, so an edge keeps its eighth block.
    filled: list[Span | None] = []
    for cell in range(width):
        left = origin + cell * per_cell
        # Sampled at the middle of each eighth.
        eighths = [kind_at(left + (n + 0.5) / 8 * per_cell) for n in range(8)]
        cells.append(_cell(eighths))
        first, last = span_at(left + per_cell / 16), span_at(left + per_cell * 15 / 16)
        filled.append(first if first is not None and first is last else None)

    _label(cells, filled)
    text = Text(no_wrap=True, overflow="crop")
    for glyph, style in cells:
        text.append(glyph, style)
    return text


def _label(cells: list[tuple[str, Style]], filled: list[Span | None]) -> None:
    """Write each span's kind, and its duration if it fits, inside its bar.

    As Chrome DevTools' flame chart does, the label starts at the bar's
    visible left edge, after one cell of padding, so labels line up down a
    column. A label too long for the bar loses its duration, then itself:
    "dead 4.77s", then "dead", then nothing. A cropped "de…" names nothing.
    White text on every span colour: each scores under 180 on the YIQ
    brightness Perfetto uses to choose between black and white.
    """
    cell = 0
    while cell < len(filled):
        span = filled[cell]
        run = cell
        while run < len(filled) and span is not None and filled[run] is span:
            run += 1
        if span is None:
            cell += 1
            continue
        room = run - cell - 2
        duration = None if span.end is None else short(span.end - span.start)
        for label in (f"{span.kind.value} {duration}", span.kind.value):
            if duration is None and label != span.kind.value:
                continue
            if len(label) <= room:
                style = Style(color="#ffffff", bgcolor=COLOURS[span.kind], bold=True)
                for offset, char in enumerate(label):
                    cells[cell + 1 + offset] = (char, style)
                break
        cell = run


def _cell(eighths: list[SpanKind | None]) -> tuple[str, Style]:
    first = eighths[0]
    split = next((n for n, kind in enumerate(eighths) if kind != first), 8)
    if split == 8:
        if first is None:
            return " ", Style()
        if first is SpanKind.PROBING:
            return "░", Style(color=COLOURS[first])
        return "█", Style(color=COLOURS[first])

    rest = eighths[split:]
    second = max(set(rest), key=lambda kind: (rest.count(kind), kind is not None))
    if first is None:
        assert second is not None
        return _EIGHTHS[split], Style(color=COLOURS[second], reverse=True)
    if second is None:
        return _EIGHTHS[split], Style(color=COLOURS[first])
    return _EIGHTHS[split], Style(color=COLOURS[first], bgcolor=COLOURS[second])


@dataclass(frozen=True)
class Tick:
    """A labelled mark on the ruler."""

    at: timedelta
    column: int
    label: str


# Steps that read as round durations. Powers of ten alone would offer 1s then
# 10s with nothing between, so the 2 and 5 multiples are included, and the
# minute-scale steps are the ones a person says out loud. Copied from the
# React viewer.
_STEPS_MS = [
    1, 2, 5, 10, 25, 50, 100, 250, 500,
    1_000, 2_000, 5_000, 10_000, 15_000, 30_000,
    60_000, 120_000, 300_000, 600_000, 900_000, 1_800_000, 3_600_000,
]  # fmt: skip


def ticks(window: Window, width: int, min_gap: int = 12) -> list[Tick]:
    """Ticks across the window, at least `min_gap` cells apart.

    The gap keeps labels from colliding however far out the axis is zoomed;
    12 cells fits the longest label, "59m30s", with room either side.
    """
    wanted = max(1, width // min_gap)
    span_ms = window.span / timedelta(milliseconds=1)
    step_ms = next((s for s in _STEPS_MS if span_ms / s <= wanted), _STEPS_MS[-1])
    step = timedelta(milliseconds=step_ms)

    out = []
    at = step * -(-window.start // step)  # the first multiple of step >= start
    while at <= window.end:
        column = round((at - window.start) / window.span * width)
        out.append(Tick(at, min(column, width - 1), tick_label(at)))
        at += step
    return out


def render_ruler(window: Window, width: int) -> Text:
    """The tick labels as one row, each starting at its tick's column."""
    row = [" "] * width
    for tick in ticks(window, width):
        label = f"▏{tick.label}"
        if tick.column + len(label) <= width:
            row[tick.column : tick.column + len(label)] = label
    return Text("".join(row), style="dim", no_wrap=True)


def tick_label(at: timedelta) -> str:
    """Write a tick's offset as a person reads a round duration.

    "1m", not Go's "1m0s", and "1.5s", not "1.500s". Only the ruler uses
    this: its values are round steps, while measured durations go through
    the report's Go-style formatter so the two views print the same numbers.
    """
    ms = at / timedelta(milliseconds=1)
    if ms == 0:
        return "0s"
    if ms < 1_000:
        return f"{round(ms)}ms"
    seconds = ms / 1_000
    if seconds < 60:
        return f"{seconds:.3f}".rstrip("0").rstrip(".") + "s"
    minutes, rest = divmod(round(seconds), 60)
    return f"{minutes}m" if rest == 0 else f"{minutes}m{rest}s"
