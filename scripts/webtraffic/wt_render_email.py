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
    h = model["headline"]
    window = _range(model["window_start"], model["window_end"])
    stats = [
        (num(h["visitors"]["now"]), "Visitors", f"{window} · {pct(h['visitors']['change'])} w/w"),
        (num(h["sessions"]["now"]), "Sessions", f"{window} · {pct(h['sessions']['change'])} w/w"),
    ]
    if model["guard"]["fired"]:
        stats.append(("—", "Pageviews", "not a safe read today"))
    else:
        stats.append((num(h["pageviews"]["now"]), "Pageviews",
                      f"{window} · {pct(h['pageviews']['change'])} w/w"))
    return stats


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
                   summary,
                   f"Last complete day {last} · UTC days · {model['host']}"),
        E.section_open(), E.cell(""), E.section_close(),
        E.section_open(),
        E.cell(verdict_block(model)),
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
