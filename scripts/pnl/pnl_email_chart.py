"""Email chart from the same complete days as the cumulative Telegram PNG."""
from __future__ import annotations

import chart_cells as K
import email_shell as E
from pnl_money import format_usd, to_decimal


def _segment(kind: str, pixels: int) -> str:
    # Webtraffic's exact-height table cells and shell dark-mode hooks. Outlook
    # needs both the attribute and line height, even on a one-pixel slice.
    colour, dm = {
        "bar": (E.INK, ' class="bar-fill-dm"'),
        "gap": (E.BG, ' class="bar-track-dm"'),
        "mark": (E.GREEN, ""),
    }[kind]
    return (f'<tr><td height="{pixels}" bgcolor="{colour}"{dm}'
            f' style="height:{pixels}px;background:{colour};font-size:1px;'
            f'line-height:{pixels}px;mso-line-height-rule:exactly">&nbsp;</td></tr>')


def _strip(segments, width: str, align: str) -> str:
    inner = "".join(_segment(kind, pixels) for kind, pixels in segments)
    return (
        f'<td width="{width}" valign="{align}" style="padding:0 1px">'
        '<table role="presentation" cellspacing="0" cellpadding="0" border="0"'
        f' width="100%" style="table-layout:fixed">{inner}</table></td>'
    )


def _plot(data: dict) -> str:
    current = data["current_cumulative"]
    days = sorted(current)
    # The PNG also plots a projection and the rest of the benchmark month.
    # Neither belongs in the email or in the calculation of its shared scale.
    bars = [current[day] for day in days]
    marks = [data["benchmark_cumulative"][day] for day in days]
    top, bottom = K.shared_scale(bars, marks)
    spans = K.line_spans(marks, top, bottom=bottom)
    # Give each series half the day's width on the same vertical scale.
    # A steep benchmark stroke can otherwise hide a whole gain or loss.
    width = f"{50 / len(days):.4g}%"
    columns = []
    for value, span in zip(bars, spans):
        columns.append(_strip(K.column(value, None, top, bottom=bottom), width, "bottom"))
        columns.append(_strip(K.column(None, span, top, bottom=bottom), width, "top"))
    return (
        E.small(format_usd(to_decimal(top)))
        + E.section_open() + "<tr>" + "".join(columns) + "</tr>" + E.section_close()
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
