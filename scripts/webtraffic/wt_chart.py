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

HEIGHT = 96          # px, the plot area of one chart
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


def mark_offset(value, top: int) -> int:
    """Pixels from the top of the plot area to the top of a mark.

    Clamped so a mark at the very top or bottom stays inside the chart instead
    of adding to its height, which would bend the columns' scale.
    """
    if value is None:
        return None
    y = HEIGHT - round(HEIGHT * value / top)
    return max(0, min(HEIGHT - MARK, y))


def column(value, mark, bar_top: int, mark_top: int) -> list[tuple[str, int]]:
    """One column, top to bottom, as (kind, pixels) segments that sum to HEIGHT.

    kinds: 'gap' empty, 'mark' the Search Console mark, 'bar' the fill. The
    mark is cut out of whatever it crosses rather than stacked on top of it,
    so a mark can never make a column look taller than its value.
    """
    bar = bar_height(value, bar_top)
    offset = mark_offset(mark, mark_top)
    segments = []
    for y in range(HEIGHT):
        kind = ("mark" if offset is not None and offset <= y < offset + MARK
                else "bar" if y >= HEIGHT - bar else "gap")
        if segments and segments[-1][0] == kind:
            segments[-1] = (kind, segments[-1][1] + 1)
        else:
            segments.append((kind, 1))
    return [(k, n) for k, n in segments if n > 0]


def series(days, rows: dict, key: str) -> list:
    """Line up one field against the chart's days; a missing day is None."""
    return [(rows.get(d) or {}).get(key) for d in days]
