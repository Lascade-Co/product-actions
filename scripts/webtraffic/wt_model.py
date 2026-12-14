"""Pure facts and approved sentences for the daily website traffic brief.

No I/O, no logging, no figures in any message. Every threshold here is frozen:
it was chosen once, from a stated window, and the test suite pins both the value
and the cases it must separate. Nothing in this module reads the clock.

Two separate rules act on the numbers and must not be confused.

``exclude``-ing unattributed high-volume traffic happens upstream, in the query:
by the time a row reaches this module its sessions, pageviews and visitors are
already net. The **measurement guard** in this module then runs on those net
numbers, so it catches breakage or junk the exclusion does not know about. A
guard that fired on what the exclusion had just removed would warn every day the
exclusion did its job.

Visitor counts are never summed across days and never subtracted: one person can
hold both an excluded session and a legitimate one, and can return on several
days. Window-level visitor counts arrive already de-duplicated per window.
"""
from __future__ import annotations

from datetime import date, timedelta
import re
from statistics import stdev

WINDOW = 7

# --- frozen thresholds --------------------------------------------------------
# Divergence: |pageview change| + |visitor change|, in points, when the two move
# in opposite directions. Chosen from MarineRadar 2-13 Dec 2026 to sit above the
# quiet-day maximum (9 Dec vs 2 Dec: 20.7) and below both real detections
# (12 Dec: 27.2, 13 Dec: 40.0). Same-data calibration; the separate false-alarm
# measurement runs on an earlier period and is reported, not tuned against.
DIVERGENCE_MARGIN = 0.25
# Floor and ceiling: pages per session outside the trailing same-weekday range,
# by this fraction of the bound it crosses. Symmetric on purpose - see
# ``range_leg``. Measured over 17 Aug - 15 Sep 2026, a period with no known junk
# source: 0 fires in 30 checkable days on either bound, on raw and on net.
FLOOR_MARGIN = 0.10
CEILING_MARGIN = 0.10
FLOOR_WEEKS = 8
# Verdict band: sample standard deviation of this many PRIOR weekly changes,
# never including the change being judged, with a floor of +/-3%.
BAND_WEEKS = 8
BAND_FLOOR = 0.03
# A page must clear both to appear as a mover.
MOVER_MIN_VISITORS = 20
MOVER_MIN_CHANGE = 0.25
MOVER_LIMIT = 5

CHANNEL_ORDER = ("Organic Search", "AI", "Direct", "Referral", "Organic Social",
                 "Paid Search", "Organic Shopping", "Email")

ACTIONS = {
    "act_seo": "Ask Jishnu what changed in search.",
    "act_pages": "Look at the pages that moved.",
    "act_none": "Keep watching this.",
}


def _date(value):
    return value if isinstance(value, date) else date.fromisoformat(value)


def _change(now, before):
    """Fractional change, or None when there is no usable base."""
    if not before:
        return None
    return (now - before) / before


# --- windows ------------------------------------------------------------------

def _sum_window(daily, end, length=WINDOW):
    """Sum the additive fields over ``length`` days ending on ``end`` inclusive.

    Missing days count as zero. ``visitors`` is deliberately absent: summing
    daily uniques overcounts a window.
    """
    start = end - timedelta(days=length - 1)
    fields = ("sessions", "pageviews", "organic_sessions",
              "excluded_sessions", "excluded_pageviews", "bot_pageviews")
    totals = dict.fromkeys(fields, 0)
    for row in daily:
        if start <= _date(row["day"]) <= end:
            for field in fields:
                totals[field] += int(row.get(field, 0))
    return totals


def _day(daily, wanted):
    for row in daily:
        if _date(row["day"]) == wanted:
            return row
    return None


# --- verdict ------------------------------------------------------------------

def flat_band(weekly_changes):
    """Half-width of the flat band from PRIOR weekly changes, or None.

    ``weekly_changes`` holds the completed weekly percentage changes before the
    one being judged, newest last. BAND_WEEKS of them are needed, which in turn
    needs BAND_WEEKS + 1 completed baseline weeks of traffic.
    """
    usable = [c for c in weekly_changes if c is not None][-BAND_WEEKS:]
    if len(usable) < BAND_WEEKS:
        return None
    return max(BAND_FLOOR, stdev(usable))


def verdict(change, band):
    """growing / flat / falling, or unknown when history or base is missing."""
    if change is None or band is None:
        return "unknown"
    if change > band:
        return "growing"
    if change < -band:
        return "falling"
    return "flat"


# --- measurement guard ---------------------------------------------------------

def divergence_leg(day_row, week_ago_row):
    """Fire when pageviews and visitors move in opposite directions far enough.

    Returns (fired, detail) where detail carries both changes and the gap in
    points, so the caller can show its working.
    """
    if not day_row or not week_ago_row:
        return False, None
    pageviews = _change(int(day_row["pageviews"]), int(week_ago_row["pageviews"]))
    visitors = _change(int(day_row["visitors"]), int(week_ago_row["visitors"]))
    if pageviews is None or visitors is None:
        return False, None
    detail = {"pageviews": pageviews, "visitors": visitors,
              "gap": abs(pageviews) + abs(visitors), "margin": DIVERGENCE_MARGIN}
    opposite = (pageviews > 0) != (visitors > 0) and pageviews != 0 and visitors != 0
    return bool(opposite and detail["gap"] >= DIVERGENCE_MARGIN), detail


def pages_per_session(row):
    """Pageviews divided by SESSIONS, not visitors.

    Every calibration figure for the floor leg is per session (11 Dec 2.02,
    13 Dec 1.70); dividing by visitors silently shifts the whole series and the
    fitted limit with it.
    """
    if not row or not int(row["sessions"]):
        return None
    return int(row["pageviews"]) / int(row["sessions"])


def range_leg(daily, last_day):
    """Fire when pages per session leaves the trailing same-weekday range.

    Two bounds, because the two directions catch different things and a
    one-sided rule is half a rule:

    * **Below the minimum** - pageviews stopped being counted, or a source that
      was inflating them went away.
    * **Above the maximum** - a source arrived that the exclusion does not know
      about. The divergence leg cannot see an arrival at all: junk sessions
      carry fresh ids, so pageviews and visitors rise *together* and the
      opposite-signs test never trips, whatever the margin. Measured on the
      16 Sep 2026 arrival, the divergence leg stayed quiet on days 1-4 with gaps
      of 28.9, 66.4, 93.0 and 79.7 points; the ceiling caught it from day 2.

    Needs FLOOR_WEEKS earlier values of the same weekday; with fewer, the leg is
    skipped and the caller discloses that it could not be checked.
    """
    current = pages_per_session(_day(daily, last_day))
    if current is None:
        return False, None
    earlier = []
    for week in range(1, FLOOR_WEEKS + 1):
        value = pages_per_session(_day(daily, last_day - timedelta(days=7 * week)))
        if value is not None:
            earlier.append(value)
    if len(earlier) < FLOOR_WEEKS:
        return False, {"state": "not-enough-history", "have": len(earlier),
                       "need": FLOOR_WEEKS, "current": current}
    low = min(earlier) * (1 - FLOOR_MARGIN)
    high = max(earlier) * (1 + CEILING_MARGIN)
    detail = {"state": "checked", "current": current, "minimum": min(earlier),
              "maximum": max(earlier), "low": low, "high": high,
              "weeks": len(earlier), "side": None}
    if current < low:
        detail["side"] = "below"
    elif current > high:
        detail["side"] = "above"
    return detail["side"] is not None, detail


def measurement_guard(daily, last_day):
    """Either leg fires the warning. Runs on net numbers, after the exclusion."""
    divergence, divergence_detail = divergence_leg(
        _day(daily, last_day), _day(daily, last_day - timedelta(days=7)))
    ranged, range_detail = range_leg(daily, last_day)
    return {"fired": bool(divergence or ranged),
            "divergence": {"fired": divergence, "detail": divergence_detail},
            "range": {"fired": ranged, "detail": range_detail}}


# --- paths ----------------------------------------------------------------------

LOCALE = re.compile(r"^[a-z]{2}(-[a-z]{2})?$")


def segments(path: str) -> list[str]:
    """Path segments with any leading locale prefix removed.

    `/ar/vessel/x` and `/vessel/x` are the same kind of page, and those
    prefixes carry real traffic.
    """
    parts = [p for p in (path or "").split("/") if p]
    if parts and LOCALE.match(parts[0].lower()):
        parts = parts[1:]
    return parts


def classify(path: str, content_types: dict[str, list[str]]) -> str:
    """The content type for a landing path, else 'Home' or 'Other'.

    'Other' is always shown rather than dropped, so a new section of the site
    cannot go missing from the email.
    """
    parts = segments(path)
    if not parts:
        return "Home"
    for name, prefixes in (content_types or {}).items():
        if any(parts[0] == p.strip("/") for p in prefixes):
            return name
    return "Other"


def is_entity_detail(path: str, roots) -> bool:
    """True for one ship's or one port's own page, not the listings above it.

    Their traffic tracks real-world interest in that ship or port rather than
    anything the site did, so a move is not a signal anyone can act on. This is
    the same exclusion the SEO report has applied to these pages since
    11 Nov 2026.
    """
    parts = segments(path)
    return len(parts) > 1 and parts[0] in set(roots or ())


# --- movers ---------------------------------------------------------------------

def movers(current, previous, skip=None):
    """Risers and fallers by landing page, each clearing both floors."""
    rows = []
    for path in set(current) | set(previous):
        if skip is not None and skip(path):
            continue
        now, before = int(current.get(path, 0)), int(previous.get(path, 0))
        delta = now - before
        change = _change(now, before)
        if abs(delta) < MOVER_MIN_VISITORS:
            continue
        if change is None or abs(change) < MOVER_MIN_CHANGE:
            continue
        rows.append({"path": path, "now": now, "before": before,
                     "delta": delta, "change": change})
    rows.sort(key=lambda row: row["delta"], reverse=True)
    risers = [row for row in rows if row["delta"] > 0][:MOVER_LIMIT]
    fallers = [row for row in rows if row["delta"] < 0][-MOVER_LIMIT:]
    fallers.reverse()
    return {"risers": risers, "fallers": fallers}


# --- breakdowns -------------------------------------------------------------------

def breakdown(current, previous, order=None, metric="visitors"):
    """Rows for a named split, largest first, with each row's weekly change."""
    names = list(order) if order else []
    names += sorted((set(current) | set(previous)) - set(names))
    seen, rows = set(), []
    for name in names:
        if name in seen or (name not in current and name not in previous):
            continue
        seen.add(name)
        now = int((current.get(name) or {}).get(metric, 0))
        before = int((previous.get(name) or {}).get(metric, 0))
        if not now and not before:
            continue
        rows.append({"name": name, "now": now, "before": before,
                     "change": _change(now, before)})
    rows.sort(key=lambda row: row["now"], reverse=True)
    return rows


# --- approved sentences ------------------------------------------------------------

def approved_statements(model):
    """Only true facts, pre-written here. The AI step may reorder, never invent."""
    statements = []

    def fact(identifier, text, action):
        statements.append({"id": identifier, "kind": "fact", "text": text, "actions": [action]})

    organic = model["organic"]
    words = {"growing": "Organic search visitors are growing.",
             "falling": "Organic search visitors are falling.",
             "flat": "Organic search visitors are flat.",
             "unknown": "There is not enough history to call organic search yet."}
    fact(f'organic_{organic["verdict"]}', words[organic["verdict"]],
         "act_seo" if organic["verdict"] == "falling" else "act_none")
    if model["guard"]["fired"]:
        # States only what was observed. An earlier draft said counting "changed"
        # and told Cherian to ask Rohit about tracking: on 22-23 Nov 2026 the same
        # legs fired on the tail of a real visitor spike, where that would have
        # been false.
        fact("guard", "Pageviews and visitors moved in different directions, so "
                      "pageviews are not a safe read today.", "act_none")
    if model["movers"]["fallers"]:
        fact("pages_fell", "Some pages lost a lot of visitors this week.", "act_pages")
    if model["movers"]["risers"]:
        fact("pages_rose", "Some pages gained a lot of visitors this week.", "act_pages")
    gsc = model["gsc"]
    if gsc and gsc["state"] == "ready":
        position = gsc["position"]["change"]
        if position is not None and position < -0.2:
            fact("rank_up", "The average position in Google improved.", "act_none")
        elif position is not None and position > 0.2:
            fact("rank_down", "The average position in Google got worse.", "act_seo")
    elif gsc and gsc["state"] != "ready":
        fact("gsc_missing", "Search Console data was not available for this email.",
             "act_none")
    allowed = {action for statement in statements for action in statement["actions"]}
    statements.extend({"id": key, "kind": "action", "text": text}
                      for key, text in ACTIONS.items() if key in allowed)
    return statements


def subject(site_name, organic, guard, test_number=None):
    """One organic metric drives the subject: unique organic-search visitors a day."""
    prefix = f"[Test {test_number}] " if test_number is not None else ""
    warning = "⚠ " if guard["fired"] else ""
    daily = organic["visitors_per_day"]
    change = organic["change"]
    if change is None:
        move = "no base"
    else:
        move = f'{"+" if change > 0 else ""}{round(change * 100):.0f}% w/w'
    return (f'{prefix}{warning}{site_name} · organic visitors '
            f'{daily:,.0f}/day · {move}')


# --- assembly ------------------------------------------------------------------

def _organic(facts, daily, last_day):
    """The one organic metric: unique organic-search visitors, 7d vs prior 7d."""
    windows = facts["windows"]["organic_visitors"]
    now, before = int(windows["current"]), int(windows["previous"])
    change = _change(now, before)
    band = flat_band(facts.get("weekly_organic_changes") or [])
    return {"visitors": now, "previous": before, "change": change,
            "visitors_per_day": now / WINDOW, "band": band,
            "verdict": verdict(change, band),
            "sessions": _sum_window(daily, last_day)["organic_sessions"]}


def _headline(facts, daily, last_day):
    current = _sum_window(daily, last_day)
    previous = _sum_window(daily, last_day - timedelta(days=WINDOW))
    visitors = facts["windows"]["visitors"]
    rows = {"visitors": {"now": int(visitors["current"]), "before": int(visitors["previous"])},
            "sessions": {"now": current["sessions"], "before": previous["sessions"]},
            "pageviews": {"now": current["pageviews"], "before": previous["pageviews"]}}
    for row in rows.values():
        row["change"] = _change(row["now"], row["before"])
    now_ppv = rows["pageviews"]["now"] / rows["sessions"]["now"] if rows["sessions"]["now"] else None
    was_ppv = (rows["pageviews"]["before"] / rows["sessions"]["before"]
               if rows["sessions"]["before"] else None)
    rows["pages_per_session"] = {
        "now": now_ppv, "before": was_ppv,
        "change": _change(now_ppv, was_ppv) if now_ppv is not None and was_ppv else None}
    yesterday = _day(daily, last_day) or {}
    week_ago = _day(daily, last_day - timedelta(days=7)) or {}
    rows["yesterday"] = {
        field: {"now": int(yesterday.get(field, 0)), "before": int(week_ago.get(field, 0)),
                "change": _change(int(yesterday.get(field, 0)), int(week_ago.get(field, 0)))}
        for field in ("visitors", "sessions", "pageviews")}
    rows["excluded"] = {
        "sessions": current["excluded_sessions"],
        "previous_sessions": previous["excluded_sessions"],
        "pageviews": current["excluded_pageviews"],
        "share": (current["excluded_pageviews"]
                  / (current["pageviews"] + current["excluded_pageviews"])
                  if current["pageviews"] + current["excluded_pageviews"] else None),
        "change": _change(current["excluded_sessions"], previous["excluded_sessions"]),
        "by_reason": facts.get("excluded_by_reason") or {},
        "by_channel": facts.get("excluded_by_channel") or {}}
    rows["bot"] = {
        "pageviews": current["bot_pageviews"],
        "share": (current["bot_pageviews"] / current["pageviews"]
                  if current["pageviews"] else None)}
    return rows


def _gsc(raw):
    """Search Console block, or a disclosed reason it is missing."""
    if not raw:
        return {"state": "missing", "reason": "not-configured"}
    if raw.get("state") and raw["state"] != "ready":
        return {"state": raw["state"], "reason": raw.get("reason", "unavailable")}
    current, previous = raw["current"], raw["previous"]
    block = {"state": "ready", "start": _date(raw["start"]), "end": _date(raw["end"]),
             "previous_start": _date(raw["previous_start"]),
             "previous_end": _date(raw["previous_end"])}
    for field in ("clicks", "impressions", "ctr", "position"):
        now, before = current.get(field), previous.get(field)
        block[field] = {"now": now, "before": before,
                        "change": (now - before) if field == "position"
                        else _change(now, before)}
    block["query_movers"] = raw.get("query_movers") or []
    block["page_movers"] = raw.get("page_movers") or []
    return block


def build_model(report_date, *, site, facts, test_number=None):
    """Assemble the brief. Pure: no clock, no network, no logging, no figures logged.

    ``site`` is the registry entry; ``facts`` is whatever wt_fetch collected, with
    sessions, pageviews and visitors already net of the exclusion.
    """
    report_date = _date(report_date)
    last_day = report_date - timedelta(days=1)
    daily = [{**row, "day": _date(row["day"])} for row in facts["daily"]]
    headline = _headline(facts, daily, last_day)
    organic = _organic(facts, daily, last_day)
    guard = measurement_guard(daily, last_day)
    model = {
        "site": site["key"], "site_name": site["name"], "host": site["host"],
        "report_date": report_date, "last_day": last_day,
        "window_start": last_day - timedelta(days=WINDOW - 1), "window_end": last_day,
        "headline": headline, "organic": organic, "guard": guard,
        "channels": breakdown(facts["channels"]["current"], facts["channels"]["previous"],
                              order=CHANNEL_ORDER),
        # Only for a site whose page types the registry names. Without them the
        # split collapses to Home against Other, which tells nobody anything.
        "content": (breakdown((facts.get("content") or {}).get("current") or {},
                              (facts.get("content") or {}).get("previous") or {})
                    if site.get("content_types") else []),
        "movers": movers((facts.get("movers") or {}).get("current") or {},
                         (facts.get("movers") or {}).get("previous") or {},
                         skip=lambda p: is_entity_detail(p, site.get("entity_roots"))),
        "gsc": _gsc(facts.get("gsc")),
    }
    model["statements"] = approved_statements(model)
    model["subject"] = subject(site["name"], organic, guard, test_number)
    return model
