"""Pure geometry for the daily columns and the Search Console marks.

No HTML, no colour, no I/O. Everything here is integer pixels, because the
only chart that survives Outlook is one built from table cells with explicit
integer heights: Outlook's table engine shares a row's height across its
cells, so each column has to be its own nested table, and a fractional height
is rounded by the client rather than by us.

The two series are drawn on their own scales and never share an axis. They
count different things (people, and how often a page was listed in Google),
so a shared scale would invite a comparison that means nothing.
"""
from __future__ import annotations

from datetime import date, timedelta

HEIGHT = 96          # px, the plot area of the columns
BAND = 26            # px, the strip above them where the marks live
MARK = 3             # px, the height of one Search Console mark
MIN_BAR = 2          # px, so a small non-zero day is still visible
DAYS = 30


def window(last_day: date, days: int = DAYS) -> list[date]:
    """The chart's days, oldest first, ending on the last complete day.

    Built from dates rather than from whatever rows came back, so a day the
    source simply never reported leaves a gap in the right place instead of
    shifting every column one to the left.
    """
    return [last_day - timedelta(days=i) for i in range(days - 1, -1, -1)]


def scale(values) -> int:
    """The top of the axis: the largest value, or 1 when everything is zero."""
    present = [v for v in values if v is not None]
    return max([*present, 0]) or 1


def bar_height(value, top: int) -> int:
    """Pixels of fill for one column.

    A real but tiny day is floored to MIN_BAR rather than disappearing; a true
    zero stays zero, so an outage still reads as an outage.
    """
    if not value:
        return 0
    return max(MIN_BAR, min(HEIGHT, round(HEIGHT * value / top)))


def mark_offset(value, top: int, band: int = HEIGHT):
    """Pixels from the top of the mark strip to the top of one mark.

    Clamped so a mark at either extreme stays inside the strip instead of
    adding to its height, which would bend the columns below it.
    """
    if value is None:
        return None
    y = band - round(band * value / top)
    return max(0, min(band - MARK, y))


def _run(pixels: int, kind: str, segments: list):
    """Append `pixels` of one kind, merging into the previous run of the same kind."""
    if pixels <= 0:
        return
    if segments and segments[-1][0] == kind:
        segments[-1] = (kind, segments[-1][1] + pixels)
    else:
        segments.append((kind, pixels))


def column(value, mark, bar_top: int, mark_top: int,
           band: int = 0) -> list[tuple[str, int]]:
    """One column, top to bottom, as (kind, pixels) segments.

    kinds: 'gap' empty, 'mark' the Search Console mark, 'bar' the fill. They sum
    to band + HEIGHT.

    The marks sit in their own strip above the columns rather than over them.
    Drawn on top of the bars they were unreadable: the two colours have almost
    the same lightness, so a mark inside a bar neither showed nor stayed out of
    the way, and on live MarineRadar data 22 of 29 marks landed inside one.
    """
    segments: list[tuple[str, int]] = []
    if band:
        offset = mark_offset(mark, mark_top, band)
        if offset is None:
            _run(band, "gap", segments)
        else:
            _run(offset, "gap", segments)
            _run(MARK, "mark", segments)
            _run(band - offset - MARK, "gap", segments)
    bar = bar_height(value, bar_top)
    _run(HEIGHT - bar, "gap", segments)
    _run(bar, "bar", segments)
    return segments


def series(days, rows: dict, key: str) -> list:
    """Line up one field against the chart's days; a missing day is None."""
    return [(rows.get(d) or {}).get(key) for d in days]
