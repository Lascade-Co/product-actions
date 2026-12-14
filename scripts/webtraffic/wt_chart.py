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
MARK = 2             # px, the thickness of the line's stroke
LINE = 30            # px, the line panel above the columns. Short on purpose:
                     # anchored at zero, a series that sits near its own maximum
                     # uses only the top of whatever panel it is given, so the
                     # rest is dead space between the line and the bars.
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


def line_spans(marks, top: int, band: int = HEIGHT, thickness: int = MARK):
    """Each column's stroke of the joined line, as (start, end) pixels from the top.

    A column's stroke runs from the midpoint it shares with the column before
    it to the midpoint it shares with the one after, passing through its own
    value. Because neighbours share those midpoints exactly, the strokes meet
    and read as one line rather than as floating dashes — a real line graph,
    still built from table cells, so it survives a mail client that blocks
    images.

    A day with no value breaks the line instead of being interpolated across:
    Search Console simply has not finalised it, and a line drawn through the
    gap would invent a reading for a day nobody measured.
    """
    ys = [mark_offset(m, top, band) for m in marks]
    spans = []
    for i, y in enumerate(ys):
        if y is None:
            spans.append(None)
            continue
        edges = [y]
        for j in (i - 1, i + 1):
            if 0 <= j < len(ys) and ys[j] is not None:
                edges.append((y + ys[j]) // 2)
        lo, hi = min(edges), max(edges) + thickness
        hi = min(hi, band)
        lo = max(0, min(lo, hi - thickness))
        spans.append((lo, hi))
    return spans


def _run(pixels: int, kind: str, segments: list):
    """Append `pixels` of one kind, merging into the previous run of the same kind."""
    if pixels <= 0:
        return
    if segments and segments[-1][0] == kind:
        segments[-1] = (kind, segments[-1][1] + pixels)
    else:
        segments.append((kind, pixels))


def column(value, span, bar_top: int, partial: bool = False) -> list[tuple[str, int]]:
    """One column, top to bottom, as (kind, pixels) segments summing to HEIGHT.

    kinds: 'gap' empty, 'bar' the fill, 'part' a fill for a day still being
    counted, 'mark' the line's stroke, drawn over whatever is beneath it.

    ``span`` is this column's stroke from line_spans, or None where the line
    breaks. The stroke sits in the plot area, on its own scale, so both series
    can be read against the same baseline. That only works because the bars are
    near-black: an earlier blue drew 22 of 29 strokes invisible inside a bar,
    the two colours being almost equally light. Black against the green clears
    4:1, so the line reads whether it crosses a bar or the space above one.
    """
    bar = bar_height(value, bar_top)
    bar_start = HEIGHT - bar
    # A day still being counted carries no stroke. Google has not finalised it,
    # so there is nothing truthful to draw; and the grey of an unfinished column
    # is too close to the green to hold one legibly if there ever were.
    if partial:
        span = None
    fill = "part" if partial else "bar"
    segments: list[tuple[str, int]] = []
    for y in range(HEIGHT):
        if span is not None and span[0] <= y < span[1]:
            kind = "mark"
        elif y >= bar_start:
            kind = fill
        else:
            kind = "gap"
        _run(1, kind, segments)
    return segments


def series(days, rows: dict, key: str) -> list:
    """Line up one field against the chart's days; a missing day is None."""
    return [(rows.get(d) or {}).get(key) for d in days]
