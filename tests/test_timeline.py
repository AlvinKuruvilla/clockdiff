from __future__ import annotations

import itertools
from datetime import timedelta

import pytest
from rich.style import Style

from clockdiff.lanes import Lane, Span, SpanKind
from clockdiff.model import Service
from clockdiff.timeline import (
    COLOURS,
    MIN_SPAN,
    Window,
    clamp,
    full,
    pan_by,
    render_lane,
    tick_label,
    ticks,
    zoom_about,
)


def ms(n: float) -> timedelta:
    return timedelta(milliseconds=n)


# The storefront fixture's extent: one service probes until 31.2s while the
# rest settle by 10s.
RUN = ms(31_200)


def lane(*spans: Span) -> Lane:
    return Lane(Service("api"), spans, dead=None, ready_at=None, own=None)


# The window arithmetic. These are the cases the React viewer's tests named
# as wrong or nearly wrong while it was written: an anchor sliding out from
# under the cursor, a pan into an edge silently shrinking the window, and a
# run whose events all landed on T0 dividing by zero.


def test_full_covers_the_run_and_gives_an_empty_run_an_axis() -> None:
    assert full(RUN) == Window(timedelta(0), RUN)
    assert full(timedelta(0)).span == MIN_SPAN


def test_zoom_keeps_the_anchor_inside_and_stops_at_the_minimum_span() -> None:
    window = full(RUN)
    for _ in range(12):
        window = zoom_about(window, ms(4900), 0.6, RUN)
    assert window.start <= ms(4900) <= window.end
    assert window.span < ms(100)

    for _ in range(200):
        window = zoom_about(window, ms(4900), 0.5, RUN)
    assert window.span >= MIN_SPAN


def test_zooming_out_lands_on_the_full_run_rather_than_past_it() -> None:
    window = zoom_about(full(RUN), ms(4900), 0.05, RUN)
    for _ in range(40):
        window = zoom_about(window, ms(4900), 1.6, RUN)
    assert window == full(RUN)


def test_zooming_in_against_an_edge_holds_it() -> None:
    assert zoom_about(full(RUN), timedelta(0), 0.1, RUN).start == timedelta(0)
    assert zoom_about(full(RUN), RUN, 0.1, RUN).end == RUN


@pytest.mark.parametrize(("anchor", "delta"), [(timedelta(0), -10), (RUN, 10)])
def test_a_pan_into_an_edge_keeps_its_span(anchor: timedelta, delta: int) -> None:
    window = zoom_about(full(RUN), anchor, 0.1, RUN)
    panned = pan_by(window, timedelta(seconds=delta), RUN)
    assert panned.span == window.span
    assert panned.start >= timedelta(0) and panned.end <= RUN


def test_clamp_trims_a_wide_window_and_widens_an_inverted_one() -> None:
    assert clamp(Window(ms(-5_000), RUN + ms(5_000)), RUN) == full(RUN)
    inverted = clamp(Window(ms(900), ms(100)), RUN)
    assert inverted.end > inverted.start


# Drawing. A cell is 1/8 resolved, so these pin where an edge lands and what
# fills either side of it.


def test_an_edge_lands_in_the_eighth_that_holds_it() -> None:
    # 10 cells over 2s, so 200ms a cell and 25ms an eighth. The edge at
    # 1050ms is a quarter of the way into cell 5: two eighths of boot, then
    # dead. A cell off by one, or rounding to whole cells, moves it.
    drawn = render_lane(
        lane(
            Span(SpanKind.BOOT, ms(0), ms(1050)),
            Span(SpanKind.DEAD, ms(1050), ms(2000)),
        ),
        Window(ms(0), ms(2000)),
        width=10,
        axis_end=ms(2000),
    )

    assert drawn.plain == "█████▎████"
    assert drawn.spans[5].style == Style(
        color=COLOURS[SpanKind.BOOT], bgcolor=COLOURS[SpanKind.DEAD]
    )


def test_a_span_starting_mid_cell_leaves_the_left_part_empty() -> None:
    # reverse paints the glyph in the terminal's own background, so the
    # empty eighths stay empty without knowing what colour that is.
    drawn = render_lane(
        lane(Span(SpanKind.WAIT, ms(75), ms(200))),
        Window(ms(0), ms(200)),
        width=1,
        axis_end=ms(200),
    )

    assert drawn.plain == "▍"
    assert drawn.spans[0].style == Style(color=COLOURS[SpanKind.WAIT], reverse=True)


def test_an_open_span_stops_at_the_last_observed_moment() -> None:
    # A pending service has no end. Drawing it to the window's edge would
    # claim it was still running at times nobody observed.
    drawn = render_lane(
        lane(Span(SpanKind.RAN, ms(0), None)),
        Window(ms(0), ms(2000)),
        width=10,
        axis_end=ms(1000),
    )

    # An open span is labelled with its kind alone: it has no duration.
    assert drawn.plain == "█ran█     "


def test_a_wide_bar_says_what_it_is_and_how_long() -> None:
    # 40 cells over 4s, 100ms a cell: postgres's two spans from the
    # storefront fixture. Boot fills cells 0-3, too few for its label. The
    # edge at 412ms falls in cell 4 and keeps its eighth block; cell 5 pads;
    # the label starts at cell 6.
    drawn = render_lane(
        lane(
            Span(SpanKind.BOOT, ms(0), ms(412)),
            Span(SpanKind.DEAD, ms(412), ms(4000)),
        ),
        Window(ms(0), ms(4000)),
        width=40,
        axis_end=ms(4000),
    )

    assert drawn.plain == "████▏█dead 3.59s" + "█" * 24
    assert drawn.spans[6].style == Style(
        color="#ffffff", bgcolor=COLOURS[SpanKind.DEAD], bold=True
    )


@pytest.mark.parametrize(
    ("width", "label"),
    [
        # 12 cells, room for 10: "dead 1.2s" fits.
        (12, "dead 1.2s"),
        # 7 cells, room for 5: the duration goes, the kind stays.
        (7, "dead"),
        # 5 cells, room for 3: nothing, rather than a cropped "de…".
        (5, None),
    ],
)
def test_a_label_too_long_for_its_bar_drops_its_duration_then_itself(
    width: int, label: str | None
) -> None:
    drawn = render_lane(
        lane(Span(SpanKind.DEAD, ms(0), ms(1200))),
        Window(ms(0), ms(1200)),
        width=width,
        axis_end=ms(1200),
    )

    if label is None:
        assert set(drawn.plain) == {"█"}
    else:
        assert drawn.plain == "█" + label + "█" * (width - 1 - len(label))


def test_probing_is_shaded_so_it_does_not_read_as_dead_time() -> None:
    drawn = render_lane(
        lane(Span(SpanKind.PROBING, ms(0), ms(1000))),
        Window(ms(0), ms(1000)),
        width=4,
        axis_end=ms(1000),
    )

    assert drawn.plain == "░░░░"


# The ruler.


def test_ticks_are_round_steps_spaced_for_their_labels() -> None:
    marks = ticks(full(RUN), width=90)

    assert [m.label for m in marks] == ["0s", "5s", "10s", "15s", "20s", "25s", "30s"]
    gaps = [b.column - a.column for a, b in itertools.pairwise(marks)]
    assert min(gaps) >= 12


def test_ticks_start_at_the_window_not_the_run() -> None:
    marks = ticks(Window(ms(4_100), ms(4_900)), width=90)

    assert marks[0].at >= ms(4_100)
    assert marks[-1].at <= ms(4_900)


@pytest.mark.parametrize(
    ("at", "label"),
    [(ms(0), "0s"), (ms(250), "250ms"), (ms(1_500), "1.5s"), (ms(60_000), "1m")],
)
def test_tick_labels_read_as_round_durations(at: timedelta, label: str) -> None:
    assert tick_label(at) == label
