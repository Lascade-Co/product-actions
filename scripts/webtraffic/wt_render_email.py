"""HTML and plain text for the daily website traffic brief.

Built only from the shared components in ``scripts/common/email_shell.py``, so
the email matches every other Lascade report and inherits its dark-mode and
client fixes. No bespoke CSS.

Order is deliberate: the verdict and the warning come before any number, so a
glance answers "is traffic growing" and "can I trust today's pageviews".
"""
from __future__ import annotations

import datetime as dt

import email_shell as E
import wt_chart as K
import wt_model as M

VERDICT_WORDS = {"growing": "Growing", "falling": "Falling",
                 "flat": "Flat", "unknown": "Not enough history"}
VERDICT_COLOUR = {"growing": E.GREEN, "falling": E.RED,
                  "flat": E.MUTED, "unknown": E.MUTED}


def pct(value, places: int = 1) -> str:
    if value is None:
        return "n/a"
    return f"{value * 100:+.{places}f}%"


def num(value) -> str:
    return "n/a" if value is None else f"{value:,.0f}"


def _range(start: dt.date, end: dt.date) -> str:
    same_month = start.month == end.month
    return (f"{start.day}-{end.strftime('%-d %b')}" if same_month
            else f"{start.strftime('%-d %b')} - {end.strftime('%-d %b')}")


def _delta(row) -> str:
    return f"{num(row['now'])} ({pct(row.get('change'))})"


def headline_stats(model) -> list[tuple]:
    """Stat cards as (value, label, colour).

    The third slot is a CSS colour, not text. Passing the date range and the
    change into it produced `color:7-13 Dec · +4.4% w/w;`, an invalid
    declaration every client discards, so those figures never appeared in the
    HTML at all. The change now lives in the label, where it is rendered, and
    the date range sits once above the grid rather than three times inside it.
    """
    h = model["headline"]
    stats = [
        (num(h["visitors"]["now"]), f"Visitors · {pct(h['visitors']['change'], 0)}", E.INK),
        (num(h["sessions"]["now"]), f"Sessions · {pct(h['sessions']['change'], 0)}", E.INK),
    ]
    if model["guard"]["fired"]:
        stats.append(("—", "Pageviews · see note", E.MUTED))
    else:
        stats.append((num(h["pageviews"]["now"]),
                      f"Pageviews · {pct(h['pageviews']['change'], 0)}", E.INK))
    return stats


# --- the two charts -------------------------------------------------------------
#
# Table cells only, never a picture: delivery.py has no attachment path, and the
# house chart helpers are explicitly "no images, survives dark mode".
#
# Each day is its own nested table inside one outer cell, because sibling cells
# in a single row share that row's height (CSS 2.2 table height algorithm), so
# thirty cells of different heights would all come out the same. Every segment
# carries an integer `height` attribute AND a matching inline height AND an
# exact mso line-height, which is what classic Outlook needs to honour it.

BAR = E.INK          # near-black, as the reference has: 4.0:1 against the green,
MARK = E.GREEN       # so a mark reads whether it falls on a bar or above one
DARK_BAR = "#e0ddd8"  # what bar-fill-dm paints; the dark-mode contrast test reads it
DARK_TRACK = "#1a1a18"  # what bar-track-dm paints
PART = "#9a9a97"     # a day still being counted, drawn apart from the finished ones
TRACK = E.BG         # the page colour: empty space should read as empty


def _segment(kind: str, pixels: int) -> str:
    """One horizontal slice of a column.

    Written tersely on purpose: a chart is a few hundred of these, and Gmail
    clips the message around 102 KB and hides everything past the cut. Both the
    bgcolor attribute and the CSS colour stay — Outlook reads the first, newer
    clients the second — but every space the HTML does not need is gone.
    """
    colour = {"bar": BAR, "mark": MARK, "part": PART, "gap": TRACK}[kind]
    # Dark mode turns the track near-black (#1a1a18). A near-black bar on it is
    # about 1.1:1, so the chart vanishes in exactly the client Cherian reads at
    # 6 am; the fill is flipped to light there instead.
    dm = {"bar": "bar-fill-dm", "part": "bar-part-dm", "gap": "bar-track-dm"}.get(kind)
    track = f' class="{dm}"' if dm else ""
    return (f'<tr><td height="{pixels}" bgcolor="{colour}"{track}'
            f' style="height:{pixels}px;background:{colour};font-size:1px;'
            f'line-height:{pixels}px;mso-line-height-rule:exactly">&nbsp;</td></tr>')


def _column(segments) -> str:
    width = f"{100 / K.DAYS:.4g}%"
    inner = "".join(_segment(kind, pixels) for kind, pixels in segments)
    return (f'<td width="{width}" valign="bottom" style="padding:0 1px">'
            '<table role="presentation" cellspacing="0" cellpadding="0" border="0"'
            f' width="100%" style="table-layout:fixed">{inner}</table></td>')


def _axis_row(left: str, right: str, right_colour: str, pad_top: int) -> str:
    """One line of scale: the columns' side on the left, Google's on the right."""
    def cell(align, text, colour):
        return (f'<td align="{align}" style="font-family:{E.FONT_BODY}; font-size:11px; '
                f'color:{colour}; padding-top:{pad_top}px; padding-bottom:0;" '
                f'class="bar-label-dm">{text}</td>')
    return ('<table role="presentation" cellspacing="0" cellpadding="0" border="0" '
            'width="100%" style="width:100%; table-layout:fixed;"><tr>'
            + cell("left", left, "#777777")
            + cell("right", right, right_colour) + '</tr></table>')


def _value_row(index: int, total: int, text: str) -> str:
    """The latest complete day's own number, sitting over its own column.

    Two cells, the first as wide as every column up to and including that day,
    with the number right-aligned inside it: that lands it at the right edge of
    the column it belongs to without the text overflowing a fixed-width cell.
    """
    left = (index + 1) / total * 100
    return ('<table role="presentation" cellspacing="0" cellpadding="0" border="0" '
            'width="100%" style="width:100%; table-layout:fixed;"><tr>'
            f'<td width="{left:.4g}%" align="right" style="font-family:{E.FONT_BODY}; '
            f'font-size:13px; font-weight:700; color:{E.INK}; padding:0 1px 3px 0; '
            f'white-space:nowrap;" class="heading-dm">{text}</td>'
            f'<td width="{100 - left:.4g}%" style="font-size:1px;">&nbsp;</td>'
            '</tr></table>')


def _line_cell(span) -> str:
    """One column of the line panel: a single cell holding one block.

    The bar columns need a nested table because Outlook shares a row's height
    across its cells, so each stacked slice must be its own row. The line panel
    has nothing stacked — just one stroke at one height — so it is a cell with
    top padding and a block inside, about a quarter of the bytes. That matters:
    the charts are more than half this email, and Gmail hides everything past
    roughly 102 KB.
    """
    width = f"{100 / K.DAYS:.4g}%"
    inner = ""
    if span is not None:
        lo, hi = span
        tall = max(K.MARK, hi - lo)
        inner = (f'<div style="height:{tall}px;background:{MARK};font-size:1px;'
                 f'line-height:{tall}px;mso-line-height-rule:exactly">&nbsp;</div>')
        pad = f"{lo}px 1px 0 1px"
    else:
        pad = "0 1px"
    return (f'<td width="{width}" valign="top" height="{K.LINE}"'
            f' style="height:{K.LINE}px;padding:{pad}">{inner}</td>')


def _panel(cells) -> str:
    return ('<table role="presentation" cellspacing="0" cellpadding="0" border="0" '
            'width="100%" style="width:100%; table-layout:fixed;"><tr>'
            + "".join(cells) + '</tr></table>')


def chart(series, days, label_left: str, label_right: str,
          partial=None) -> str:
    """One chart: the line's own panel on top, then the columns, then the dates.

    The line is a panel of its own rather than a stroke over the columns. Drawn
    across them it read as a stacked segment of each bar — a different chart
    saying something that is not true, since listings and people do not add up.
    Separated, it is a line graph above a bar chart, each with its own scale
    and its own zero, sharing only the days underneath.
    """
    marks = series["marks_end"] is not None
    out = ""
    if marks:
        spans = K.line_spans(series["marks"], series["marks_top"], K.LINE)
        out += _axis_row("", f'{num(series["marks_top"])} in Google', E.GREEN, 0)
        out += _panel(_line_cell(None if day == partial else span)
                      for day, span in zip(days, spans))
        out += _axis_row("", "0", E.GREEN, 1)

    out += _axis_row(num(series["top"]), "", "#777777", 10 if marks else 0)

    # The last complete day, called out over its own column: it is the figure
    # the reader is looking for, and a bar alone cannot carry a number.
    complete = [i for i, day in enumerate(days) if day != partial]
    if complete:
        i = complete[-1]
        value = series["values"][i]
        if value is not None:
            out += _value_row(i, len(days),
                              f"{_day_label(days[i])}: {num(value)}")

    out += _panel(_column(K.column(value, None, series["top"],
                                   partial=(day == partial)))
                  for day, value in zip(days, series["values"]))
    out += _axis_row("0", "", "#777777", 3)
    out += _axis_row(label_left, label_right, "#777777", 1)
    return out


def _day_label(day: dt.date) -> str:
    return day.strftime("%-d %b")


def chart_block(model) -> str:
    """Both charts, each under its own sentence, with one caption for the pair.

    Everything goes through E.cell: h3() and p() return bare elements, not table
    rows, so emitted straight into a section table a browser hoists them out and
    both sentences land above both charts.
    """
    charts, organic, h = model["charts"], model["organic"], model["headline"]
    days = charts["days"]
    partial = charts.get("partial")
    left = _day_label(days[0])
    right = (f"{_day_label(days[-1])} so far" if partial == days[-1]
             else _day_label(days[-1]))

    # The sentence IS the headline, as in the reference: the number and its
    # direction are the first thing read, not a label above them.
    parts = [
        E.cell(E.h2(M.sentence("Search visitors", organic["visitors"],
                               organic["change"], organic["verdict"])),
               pad="20px 40px 0 40px"),
    ]
    if model.get("yesterday"):
        day = _day_label(model["yesterday"]["day"])
        split = " · ".join(f"{label} {value:,}"
                           for label, value in model["yesterday"]["parts"])
        parts.append(E.cell(E.small(f"{day}: {split}. A few named sources, not a "
                                    "total — someone can arrive two ways in a day."),
                            pad="6px 40px 0 40px"))
    parts += [
        E.cell(chart(charts["search"], days, left, right, partial),
               pad="10px 40px 0 40px"),
        E.cell(E.h2(M.sentence("All visitors", h["visitors"]["now"],
                               h["visitors"]["change"])),
               pad="28px 40px 0 40px"),
        E.cell(chart(charts["everyone"], days, left, right, partial),
               pad="10px 40px 0 40px"),
        E.cell(E.small(_chart_caption(model)), pad="10px 40px 0 40px"),
    ]
    return "".join(parts)



def _chart_caption(model) -> str:
    """Says what each mark is and what the columns do not add up to."""
    marks_end = model["charts"]["search"]["marks_end"]
    charts = model["charts"]
    partial = charts.get("partial")
    line = (f"Columns: people a day, over {len(charts['days'])} days. Someone who "
            "returns on another day is counted on each, so the columns do not add "
            "up to the 7-day figures above, which count each person once.")
    line += (" The number at the top left is the tallest day on that scale, and "
             "the bold one is the latest complete day, over its own column.")
    if partial and partial == charts["days"][-1]:
        line += (f" The last column, {_day_label(partial)}, is grey because that "
                 "day is still being counted: it is short by the hours it has not "
                 "had yet, it is left out of the scale, and every figure and "
                 "verdict above it uses complete days only.")
    if marks_end:
        gsc = model["gsc"]
        totals = ""
        if gsc.get("state") == "ready" and gsc["impressions"]["now"] is not None:
            totals = (f', {gsc["impressions"]["now"]:,.0f} in the 7 days to '
                      f'{_day_label(gsc["end"])} against '
                      f'{gsc["impressions"]["before"]:,.0f} the 7 days before')
        line += (f" The green line above the columns: how often the pages were listed in Google{totals}. "
                 f"They stop at {_day_label(marks_end)} because Google finalises "
                 "late — that is the lag, not a fall. Google counts Pacific days "
                 "across the whole domain and the columns count UTC days on this "
                 "host across every search engine, so the two are near "
                 "neighbours, not one measurement.")
    return line


def verdict_block(model) -> str:
    organic, guard = model["organic"], model["guard"]
    verdict = organic["verdict"]
    body = (f"Organic search visitors: {num(organic['visitors'])} over "
            f"{_range(model['window_start'], model['window_end'])}, "
            f"{pct(organic['change'])} against the 7 days before.")
    if organic["band"] is not None:
        body += (f" Anything inside ±{organic['band'] * 100:.1f}% counts as flat for this "
                 f"site, from the spread of its own 8 previous weekly changes.")
    else:
        body += " Fewer than 9 complete weeks of history, so no verdict is given yet."
    kind = {"growing": "positive", "falling": "critical"}.get(verdict, "note")
    parts = [E.callout(kind, VERDICT_WORDS[verdict], body)]
    if guard["fired"]:
        parts.append(E.callout("warning", "Pageviews are not a safe read today",
                               _guard_reason(guard)))
    return "".join(parts)


def _guard_reason(guard) -> str:
    """States what was measured. Never names a cause: the same legs fire on
    real traffic spikes, where blaming tracking would be false."""
    reasons = []
    if guard["divergence"]["fired"]:
        d = guard["divergence"]["detail"]
        reasons.append(f"pageviews moved {pct(d['pageviews'])} while visitors moved "
                       f"{pct(d['visitors'])} against the same weekday a week ago")
    if guard["range"]["fired"]:
        r = guard["range"]["detail"]
        side = "below" if r["side"] == "below" else "above"
        bound = r["minimum"] if r["side"] == "below" else r["maximum"]
        reasons.append(f"pages per session was {r['current']:.2f}, {side} the "
                       f"{bound:.2f} {'low' if side == 'below' else 'high'} point of the "
                       f"last 8 same weekdays")
    return ("Visitors and sessions are unaffected and still carry the verdict. "
            + "On the last complete day, " + "; and ".join(reasons) + ".")


def breakdown_table(rows, heading: str, label: str) -> str:
    if not rows:
        return ""
    body = [[r["name"], num(r["now"]), pct(r["change"], 0)] for r in rows]
    return (E.h3(heading)
            + E.table([label, "Visitors", "w/w"], body, aligns=["left", "right", "right"]))


def movers_block(model) -> str:
    movers = model["movers"]
    if not movers["risers"] and not movers["fallers"]:
        return E.h3("Pages that moved") + E.p(
            "No landing page gained or lost enough visitors this week to be worth naming.")
    rows = [[r["path"], num(r["before"]), num(r["now"]), f"{r['delta']:+,}"]
            for r in movers["risers"] + movers["fallers"]]
    return (E.h3("Pages that moved")
            + E.table(["Landing page", "Week before", "This week", "Change"], rows,
                      aligns=["left", "right", "right", "right"])
            + E.small("Pages clearing both 20 visitors and 25% change, 7 days against the 7 before."))


def gsc_block(model) -> str:
    gsc = model["gsc"]
    if gsc["state"] != "ready":
        return (E.h3("Google Search Console")
                + E.p("Search Console data was not available for this email, so this section "
                      "is empty. Everything above comes from PostHog and is unaffected.")
                + E.small(f"Reason recorded: {gsc['reason']}."))
    window = _range(gsc["start"], gsc["end"])
    rows = [
        ["Clicks", num(gsc["clicks"]["now"]), num(gsc["clicks"]["before"]), pct(gsc["clicks"]["change"], 0)],
        ["Impressions", num(gsc["impressions"]["now"]), num(gsc["impressions"]["before"]),
         pct(gsc["impressions"]["change"], 0)],
        ["CTR", f"{gsc['ctr']['now'] * 100:.2f}%", f"{gsc['ctr']['before'] * 100:.2f}%",
         pct(gsc["ctr"]["change"], 0)],
        ["Average position", f"{gsc['position']['now']:.1f}", f"{gsc['position']['before']:.1f}",
         f"{gsc['position']['change']:+.1f}"],
    ]
    out = [E.h3("Google Search Console"),
           E.p(f"The 7 days Google has finalised, {window}. Search Console counts Pacific days "
               f"and lags a few days, so this is not yesterday and does not line up with the "
               f"numbers above."),
           E.table(["", window, "7 days before", "Change"], rows,
                   aligns=["left", "right", "right", "right"])]
    for title, movers, label in (("Searches that moved", gsc["query_movers"], "Search"),
                                 ("Pages that moved in Google", gsc["page_movers"], "Page")):
        if movers:
            out.append(E.h3(title))
            out.append(E.table([label, "Clicks before", "Clicks now", "Change"],
                               [[m["name"], num(m["before"]), num(m["now"]), f"{m['delta']:+,}"]
                                for m in movers],
                               aligns=["left", "right", "right", "right"]))
    return "".join(out)


def measurement_block(model) -> str:
    excluded = model["headline"]["excluded"]
    bot = model["headline"]["bot"]
    if not excluded["sessions"] and not excluded["previous_sessions"]:
        return ""
    share = f"{excluded['share'] * 100:.1f}%" if excluded["share"] is not None else "n/a"
    reasons = ", ".join(f"{name} {count:,}" for name, count
                        in (model["headline"]["excluded"].get("by_reason") or {}).items() if count)
    channels = ", ".join(f"{name} {v['sessions']:,}" for name, v
                         in sorted((excluded.get("by_channel") or {}).items(),
                                   key=lambda kv: -kv[1]["sessions"])[:4])
    return (E.h3("Traffic left out of the numbers above")
            + E.table(["", "This week", "w/w"],
                      [["Sessions removed", num(excluded["sessions"]), pct(excluded["change"], 0)],
                       ["Share of all pageviews", share, ""]],
                      aligns=["left", "right", "right"])
            + E.small(f"Sessions with no referrer, more than 20 pageviews and an id seen for the "
                      f"first time, plus any session over 100 pageviews whatever its referrer. "
                      f"By reason: {reasons or 'none'}. By channel: {channels or 'none'}. "
                      f"PostHog's own bot flag caught {num(bot['pageviews'])} pageviews separately, "
                      f"about {(bot['share'] or 0) * 100:.1f}% — it has missed this kind of "
                      f"traffic before, so it is shown but not relied on."))


def render_html(model, summary: str) -> str:
    last = model["last_day"].strftime("%A %-d %B")
    body = [
        E.masthead(model["site_name"].upper(), "Daily website traffic",
                   "",
                   f"Last complete day {last} · UTC days · {model['host']}"),
        # The two charts come first: at 6 am the picture answers "growing or
        # not" before any table is read. The AI read and the verdict follow it.
        E.section_open(),
        chart_block(model),
        E.section_close(),
        E.section_open(),
        E.cell(E.lead(summary)) if summary else "",
        E.cell(verdict_block(model)),
        E.cell(E.small("Last 7 days against the 7 before, "
                       + _range(model["window_start"], model["window_end"]) + ".")),
        E.cell(E.stat_grid(headline_stats(model))),
        E.cell(breakdown_table(model["channels"], "Where visitors came from", "Channel")),
        E.cell(breakdown_table(model["content"], "What they landed on", "Page type")
               if model["content"] else ""),
        E.cell(movers_block(model)),
        E.cell(gsc_block(model)),
        E.cell(measurement_block(model)),
        E.section_close(),
    ]
    footer = E.footer("Lascade Engineering",
                      ["Built from PostHog sessions and Google Search Console.",
                       f"Report date {model['report_date'].isoformat()} · "
                       f"site {model['site']}"])
    return E.document(f"{model['site_name']} daily website traffic",
                      model["subject"], "".join(body), footer)


def render_text(model, summary: str) -> str:
    h, organic = model["headline"], model["organic"]
    window = _range(model["window_start"], model["window_end"])
    lines = [model["subject"], "=" * len(model["subject"]), "", summary, "",
             # The charts have no text form. Their two sentences carry the same
             # reading, so the plain part is not missing the answer.
             M.sentence("Search visitors", organic["visitors"], organic["change"],
                        organic["verdict"]),
             M.sentence("All visitors", h["visitors"]["now"], h["visitors"]["change"])]
    if model.get("yesterday"):
        lines.append(f'{model["yesterday"]["day"].strftime("%-d %b")}, by where people '
                     "came from: " + " · ".join(f"{label} {value:,}" for label, value
                                                in model["yesterday"]["parts"]) + ".")
    lines += ["",
             f"VERDICT: {VERDICT_WORDS[organic['verdict']].upper()}",
             f"  Organic search visitors {num(organic['visitors'])} over {window}, "
             f"{pct(organic['change'])} w/w."]
    if model["guard"]["fired"]:
        lines += ["", "PAGEVIEWS ARE NOT A SAFE READ TODAY", "  " + _guard_reason(model["guard"])]
    lines += ["", f"LAST 7 DAYS ({window})",
              f"  Visitors   {_delta(h['visitors'])}",
              f"  Sessions   {_delta(h['sessions'])}",
              f"  Pageviews  {'not a safe read' if model['guard']['fired'] else _delta(h['pageviews'])}",
              "", "WHERE VISITORS CAME FROM"]
    lines += [f"  {r['name']:<20} {num(r['now']):>8}  {pct(r['change'], 0)}"
              for r in model["channels"]]
    if model["content"]:
        lines += ["", "WHAT THEY LANDED ON"]
        lines += [f"  {r['name']:<20} {num(r['now']):>8}  {pct(r['change'], 0)}"
                  for r in model["content"]]
    movers = model["movers"]
    lines += ["", "PAGES THAT MOVED"]
    if movers["risers"] or movers["fallers"]:
        lines += [f"  {r['delta']:+6,}  {r['path']}" for r in movers["risers"] + movers["fallers"]]
    else:
        lines.append("  Nothing moved enough to name.")
    gsc = model["gsc"]
    lines += ["", "GOOGLE SEARCH CONSOLE"]
    if gsc["state"] == "ready":
        lines += [f"  {_range(gsc['start'], gsc['end'])} (Pacific days, lags a few days)",
                  f"  Clicks      {num(gsc['clicks']['now'])} ({pct(gsc['clicks']['change'], 0)})",
                  f"  Impressions {num(gsc['impressions']['now'])} "
                  f"({pct(gsc['impressions']['change'], 0)})",
                  f"  Position    {gsc['position']['now']:.1f} "
                  f"({gsc['position']['change']:+.1f})"]
    else:
        lines.append(f"  Not available this morning ({gsc['reason']}).")
    return "\n".join(lines) + "\n"
