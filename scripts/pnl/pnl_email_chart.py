"""Email chart from the same complete days as the cumulative Telegram PNG."""
from __future__ import annotations

import chart_cells as K
import email_shell as E
from pnl_money import format_usd, to_decimal

# At least two strips for each bar plus one gutter, even at month end.
# Capping the number of nested tables keeps the email below Gmail's limit.
MAX_STRIPS = 90


def _segment(kind: str, pixels: int) -> str:
    # Webtraffic's exact-height table cells and shell dark-mode hooks. Outlook
    # needs both the attribute and line height, even on a one-pixel slice.
    # Transparent gaps show the plot's background. Repeating that colour
    # and its dark-mode class on every gap adds over 12 KiB to a full email.
    attrs = background = ""
    if kind != "gap":
        colour = E.GREEN if kind == "mark" else E.INK
        attrs = f' bgcolor="{colour}"'
        if kind == "bar":
            attrs += ' class="bar-fill-dm"'
        background = f"background:{colour};"
    return (f'<tr><td height="{pixels}"{attrs} style="{background}height:{pixels}px;'
            f'line-height:{pixels}px;mso-line-height-rule:exactly">&nbsp;</td></tr>')


def _strip(segments, width: str) -> str:
    inner = "".join(_segment(kind, pixels) for kind, pixels in segments)
    return (
        f'<td width="{width}" valign="bottom">'
        '<table role="presentation" cellspacing="0" cellpadding="0" border="0"'
        f' width="100%" style="table-layout:fixed;font-size:1px">{inner}</table></td>'
    )


def _strokes(bars, marks, strips, top, bottom):
    """Sample the line between day centres, sharing a midpoint at every join."""
    centre = (strips - 1) // 2
    samples = [marks[0]] * centre
    for left, right in zip(marks, marks[1:]):
        samples.extend(left + (right - left) * i / strips for i in range(strips))
    samples.extend([marks[-1]] * (strips - centre))
    spans = K.line_spans(samples, top, bottom=bottom)

    # A flat stroke can still cover a tiny bar entirely. In that case both
    # first strips cover the full bar, so we can uncover one pixel on the
    # first strip at the end away from the incoming line and keep both joins.
    zero = K.baseline(top, bottom)
    for day, value in enumerate(bars):
        if not value:
            continue
        height = K.bar_height(value, top, bottom=bottom)
        start, end = (zero - height, zero) if value > 0 else (zero, zero + height)
        i = day * strips
        if all(lo <= start and end <= hi for lo, hi in spans[i:i + strips - 1]):
            lo, hi = spans[i]
            if i == 0 or spans[i - 1][0] < end - 1:
                spans[i] = (lo, end - 1)
            else:
                spans[i] = (start + 1, hi)
    return spans


def _plot(data: dict) -> str:
    current = data["current_cumulative"]
    days = sorted(current)
    # The PNG also plots a projection and the rest of the benchmark month.
    # Neither belongs in the email or in the calculation of its shared scale.
    bars = [current[day] for day in days]
    marks = [data["benchmark_cumulative"][day] for day in days]
    top, bottom = K.shared_scale(bars, marks)
    strips = MAX_STRIPS // len(days)
    spans = _strokes(bars, marks, strips, top, bottom)
    width = f"{100 / len(spans):.4g}%"
    columns = []
    for i, span in enumerate(spans):
        day, offset = divmod(i, strips)
        # The gutter separates bars only. The stroke continues through it.
        value = None if offset == strips - 1 else bars[day]
        columns.append(_strip(K.column(value, span, top, bottom=bottom), width))
    return (
        E.small(format_usd(to_decimal(top)))
        + E.section_open() + '<tr class="bar-track-dm">' + "".join(columns) + "</tr>" + E.section_close()
        + E.small(format_usd(to_decimal(bottom)))
    )


def _caption(data: dict, *, plain=False) -> str:
    last = max(data["current_cumulative"])
    current = f'{data["current_label"]} ({format_usd(data["current_cumulative"][last])})'
    benchmark = (f'{data["benchmark_label"]} through day {last} '
                 f'({format_usd(data["benchmark_cumulative"][last])})')
    caption = (f"{current} vs {benchmark}" if plain
               else f"Columns show {current}. The green line shows {benchmark}")
    if data["exclusions"]:
        return f'{caption}. Both periods exclude {" and ".join(data["exclusions"])}.'
    return caption if plain else caption + "."


def chart_text(data: dict) -> str:
    if data["warning"]:
        return f'Chart unavailable. {data["warning"]}'
    return f'Cumulative net through {data["through_label"]}\n{_caption(data, plain=True)}'


def chart_block(data: dict) -> str:
    """Rows for an email shell section, including the chart's own cutoff."""
    if data["warning"]:
        return E.cell(E.callout("warning", "Chart unavailable", data["warning"]))
    return (
        E.cell(E.h3(f'Cumulative net through {data["through_label"]}'))
        + E.cell(_plot(data), pad="6px 40px 0 40px")
        + E.cell(E.small(_caption(data)), pad="6px 40px 0 40px")
    )
