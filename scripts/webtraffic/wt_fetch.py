"""UTC-day PostHog facts for the daily website traffic brief.

Every bound is anchored to the report date, never to ``today()``: two builds of
the same report date must return the same numbers, or the CI-against-local
comparison at gate 2 is meaningless.

Three rules this module exists to keep:

* **Visitors are never summed and never subtracted.** A person can return on
  several days and can hold both an excluded session and a legitimate one, so
  every window's visitor count is its own ``uniq`` over that window.
* **The exclusion happens here, in SQL**, so the model only ever sees net
  numbers; its removals are reported split by reason and by channel.
* **Nothing private is logged.** Errors carry one safe reason word; query text,
  response bodies and figures never reach a log.
"""
from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import os
import re
import signal
import time

import requests

from wt_model import classify  # kept: test_the_sql_and_the_classifier_agree holds content_case to it

HOST = os.environ.get("POSTHOG_HOST", "https://us.posthog.com")
QUERY_LIMIT = 50000
DAYS = 77                 # 11 whole weeks: the guard needs 8 same-weekdays back,
                          # the verdict band needs weeks 0-9 to form 8 prior changes
BASELINE_WEEKS = 10
FIRST_SEEN_LOOKBACK = 180  # "first seen" means not seen in this many days before

# Exclusion thresholds. A session is dropped when EITHER holds.
BURST_PAGEVIEWS = 20      # no referrer, above this, and a first-seen id
HARD_CAP_PAGEVIEWS = 100  # this many in one session, whatever the referrer


class FetchError(Exception):
    """A safe reason word the CLI may log without exposing private data."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def check_deadline(deadline: dt.datetime | None) -> float:
    if deadline is None:
        return 60.0
    left = (deadline - dt.datetime.now(dt.timezone.utc)).total_seconds()
    if left <= 0:
        raise FetchError("deadline-passed")
    return left


@contextmanager
def absolute_deadline(deadline: dt.datetime | None):
    """Hard stop, so a stalled socket cannot eat the send window."""
    if deadline is None:
        yield
        return
    def ring(_signum, _frame):
        raise FetchError("deadline-passed")
    previous = signal.signal(signal.SIGALRM, ring)
    signal.setitimer(signal.ITIMER_REAL, max(1.0, check_deadline(deadline)))
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def rejected_reason(response) -> str:
    try:
        body = response.json()
        detail = str(body.get("detail", "")).lower()
        code = re.sub(r"[^a-z_]", "", str(body.get("code", "")).lower())[:40]
    except Exception:
        detail, code = "", ""
    if response.status_code == 401:
        return "posthog-key-invalid"
    if response.status_code == 403 and "scope" in detail:
        return "posthog-scope-missing"
    if response.status_code == 403 and any(w in detail for w in ("project", "team", "organization")):
        return "posthog-project-denied"
    return f"posthog-rejected-{response.status_code}" + (f"-{code}" if code else "")


def make_runner(key: str, project: str, retries: int = 4, poll_s: float = 4,
                max_wait_s: float = 900, deadline: dt.datetime | None = None):
    """Return run(sql) -> row dictionaries for one project, with bounded polling."""
    url = f"{HOST}/api/projects/{project}/query/"
    headers = {"Authorization": f"Bearer {key}"}

    def pause(seconds):
        time.sleep(min(seconds, check_deadline(deadline)))
        check_deadline(deadline)

    def response_data(response):
        if response.status_code >= 500 or response.status_code == 429:
            raise requests.RequestException()
        if response.status_code not in (200, 202):
            raise FetchError(rejected_reason(response))
        body = response.json()
        if not isinstance(body, dict):
            raise FetchError("posthog-invalid-response")
        status = body.get("query_status") or {}
        if not isinstance(status, dict):
            raise FetchError("posthog-invalid-response")
        if status.get("error"):
            raise FetchError("posthog-query-error")
        result = body if response.status_code == 200 and "results" in body else None
        if status.get("complete") and result is None:
            result = status.get("results")
            if not isinstance(result, dict):
                raise FetchError("posthog-invalid-response")
        return status, result

    def once(sql):
        response = requests.post(
            url, json={"query": {"kind": "HogQLQuery", "query": sql}, "refresh": "force_async"},
            headers=headers, timeout=min(60, check_deadline(deadline)))
        check_deadline(deadline)
        status, result = response_data(response)
        query_id = status.get("id")
        started = time.monotonic()
        while result is None:
            if not query_id or time.monotonic() - started >= max_wait_s:
                raise requests.RequestException()
            pause(poll_s)
            response = requests.get(f"{url}{query_id}/", headers=headers,
                                    timeout=min(60, check_deadline(deadline)))
            check_deadline(deadline)
            status, result = response_data(response)
        columns, values = result["columns"], result["results"]
        if (not isinstance(columns, list) or not all(isinstance(c, str) for c in columns)
                or not isinstance(values, list)
                or any(not isinstance(row, list) or len(row) != len(columns) for row in values)):
            raise FetchError("posthog-invalid-response")
        if len(values) >= QUERY_LIMIT or result.get("hasMore"):
            raise FetchError("posthog-truncated")
        return [dict(zip(columns, row)) for row in values]

    def run(sql):
        with absolute_deadline(deadline):
            for attempt in range(retries):
                check_deadline(deadline)
                try:
                    return once(sql)
                except requests.RequestException:
                    pass  # The exception can hold a private URL or response body.
                except (ValueError, KeyError, TypeError):
                    raise FetchError("posthog-invalid-response") from None
                if attempt + 1 < retries:
                    pause(min(60, 5 * 2 ** attempt))
            raise FetchError("posthog-unavailable") from None

    return run


# --- SQL -----------------------------------------------------------------------

def _utc(day: dt.date) -> str:
    return f"toDateTime('{day.isoformat()} 00:00:00', 'UTC')"


def bounds(report_date: dt.date, days: int = None,
           partial_day: dt.date = None) -> dict:
    """Every boundary this report uses, fixed by the report date alone.

    ``days`` lengthens only the daily series, for the backtest; every window
    the email itself uses is unchanged, so a longer pull cannot alter a
    reported figure.

    ``partial_day`` draws one more column for a day still being counted. It
    moves the cutoff and the start of the daily series, and nothing else: the
    verdict, the 7-day windows and the guard keep reading complete days only,
    so a part-day can never move a number the email judges by.
    """
    days = days or DAYS
    last = report_date - dt.timedelta(days=1)
    series_end = partial_day or last
    return {
        "last": last,
        "partial": partial_day,
        "cutoff": (partial_day + dt.timedelta(days=1)) if partial_day else report_date,
        "series_start": series_end - dt.timedelta(days=days - 1),
        "current_start": last - dt.timedelta(days=6),
        "previous_start": last - dt.timedelta(days=13),
        "previous_end": last - dt.timedelta(days=7),
        "first_seen_start": last - dt.timedelta(days=days - 1 + FIRST_SEEN_LOOKBACK),
    }


def _base(host: str, b: dict) -> str:
    """Sessions in range, each flagged with why it would be excluded.

    ``burst`` and ``cap`` are kept apart so removals can be reported by reason;
    a session can satisfy both. "First seen" is judged only against sessions
    before the cutoff, so re-running the same report date gives the same answer.
    """
    return f"""
WITH firsts AS (
    SELECT distinct_id AS did, min($start_timestamp) AS first_seen
    FROM sessions
    WHERE $start_timestamp >= {_utc(b['first_seen_start'])}
      AND $start_timestamp < {_utc(b['cutoff'])}
    GROUP BY distinct_id
),
s AS (
    SELECT toDate(toTimeZone(sessions.$start_timestamp, 'UTC')) AS d,
           sessions.distinct_id AS did,
           sessions.$pageview_count AS pv,
           ifNull(toString(sessions.$channel_type), 'Unknown') AS channel,
           ifNull(toString(sessions.$entry_pathname), '/') AS path,
           ifNull(toString(sessions.$entry_referring_domain), '') AS ref,
           (sessions.$entry_referring_domain = '$direct'
                AND sessions.$pageview_count > {BURST_PAGEVIEWS}
                AND f.first_seen = sessions.$start_timestamp) AS burst,
           (sessions.$pageview_count > {HARD_CAP_PAGEVIEWS}) AS cap
    FROM sessions
    LEFT JOIN firsts AS f ON f.did = sessions.distinct_id
    WHERE sessions.$start_timestamp >= {_utc(b['series_start'])}
      AND sessions.$start_timestamp < {_utc(b['cutoff'])}
      AND sessions.$pageview_count > 0
      AND sessions.$entry_hostname = '{host}'
)""".strip()


def _window_case(b: dict) -> str:
    """0 = the 7 days ending on the last complete day, 1 = the 7 before, else -1."""
    return (f"multiIf(d >= toDate('{b['current_start']}'), 0,"
            f" d >= toDate('{b['previous_start']}') AND d <= toDate('{b['previous_end']}'), 1, -1)")


def query_sql(host: str, report_date: dt.date, days: int = None,
              partial_day: dt.date = None, content_types=None) -> dict[str, str]:
    b = bounds(report_date, days)
    base, window = _base(host, b), _window_case(b)
    # Only the daily series reaches into the day still being counted. Every
    # other query keeps the complete-days cutoff, so no reported window, verdict
    # or guard reading can pick up a part-day.
    base_daily = _base(host, bounds(report_date, days, partial_day)) if partial_day else base
    ex = "(burst OR cap)"
    return {
        # Per-day series. Visitors are a per-day uniq and are never added up.
        "daily": f"""{base_daily}
SELECT d,
       countIf(NOT {ex}) AS sessions,
       sumIf(pv, NOT {ex}) AS pageviews,
       uniqIf(did, NOT {ex}) AS visitors,
       countIf(NOT {ex} AND channel = 'Organic Search') AS organic_sessions,
       uniqIf(did, NOT {ex} AND channel = 'Organic Search') AS organic_visitors,
       uniqIf(did, NOT {ex} AND channel = 'Direct') AS direct_visitors,
       uniqIf(did, NOT {ex} AND channel = 'Referral') AS referral_visitors,
       uniqIf(did, NOT {ex} AND channel = 'AI') AS ai_visitors,
       countIf({ex}) AS excluded_sessions,
       sumIf(pv, {ex}) AS excluded_pageviews
FROM s GROUP BY d ORDER BY d LIMIT {QUERY_LIMIT}""",

        # Window-level uniques, computed per window rather than summed from days.
        "windows": f"""{base}
SELECT uniqIf(did, NOT {ex} AND {window} = 0) AS visitors_current,
       uniqIf(did, NOT {ex} AND {window} = 1) AS visitors_previous,
       uniqIf(did, NOT {ex} AND {window} = 0 AND channel = 'Organic Search')
           AS organic_current,
       uniqIf(did, NOT {ex} AND {window} = 1 AND channel = 'Organic Search')
           AS organic_previous
FROM s LIMIT 1""",

        # Ten whole weeks of organic visitors, week 0 ending on the last complete day.
        "weekly_organic": f"""{base}
SELECT intDiv(dateDiff('day', d, toDate('{b['last']}')), 7) AS week_index,
       uniqIf(did, NOT {ex} AND channel = 'Organic Search') AS visitors
FROM s
WHERE intDiv(dateDiff('day', d, toDate('{b['last']}')), 7) < {BASELINE_WEEKS}
GROUP BY week_index ORDER BY week_index LIMIT 100""",

        "channels": f"""{base}
SELECT channel, {window} AS win,
       count() AS sessions, uniq(did) AS visitors, sum(pv) AS pageviews
FROM s WHERE NOT {ex} AND {window} >= 0
GROUP BY channel, win ORDER BY visitors DESC LIMIT 500""",

        # Grouped by content type in SQL, so uniq counts a person once per type.
        "content": f"""{base}
SELECT {content_case(content_types)} AS content_type,
       {window} AS win, uniq(did) AS visitors,
       uniqIf(did, channel = 'Organic Search') AS organic_visitors
FROM s WHERE NOT {ex} AND {window} >= 0
GROUP BY content_type, win ORDER BY visitors DESC LIMIT {QUERY_LIMIT}""",

        # Landing pages big enough to be a mover in either window.
        "movers": f"""{base}
SELECT path,
       uniqIf(did, {window} = 0) AS visitors_current,
       uniqIf(did, {window} = 1) AS visitors_previous
FROM s WHERE NOT {ex} AND {window} >= 0
GROUP BY path
HAVING visitors_current >= 10 OR visitors_previous >= 10
ORDER BY greatest(visitors_current, visitors_previous) DESC LIMIT 5000""",

        # What the exclusion removed this week, by reason and by channel, with the
        # overlap kept visible: "both" is not a third reason, it is the same session.
        "excluded": f"""{base}
SELECT channel,
       countIf(burst AND NOT cap) AS burst_only,
       countIf(cap AND NOT burst) AS cap_only,
       countIf(burst AND cap) AS both,
       sumIf(pv, {ex}) AS pageviews
FROM s WHERE {ex} AND {window} = 0
GROUP BY channel ORDER BY pageviews DESC LIMIT 100""",
    }


# The locale prefixes the path classifier strips, as a SQL pattern. Kept beside
# wt_model.LOCALE and held to it by test_the_locale_patterns_match.
SQL_LOCALE = "^[a-z]{2}(-[a-z]{2})?$"


def content_case(content_types) -> str:
    """SQL mapping a landing path to its content type, mirroring ``classify``.

    The grouping has to happen in SQL. Grouping by path segment and adding the
    groups up in Python counted one person once per path they landed on, so
    anybody who opened two vessel pages in a week became two Vessels visitors -
    on a ship-tracking site that is the normal case, not the edge one.

    Only the first segment after an optional locale decides the type, exactly as
    ``classify`` does; ``test_the_sql_and_the_classifier_agree`` holds them
    together over the registry's own prefixes.
    """
    seg = "splitByChar('/', path)"
    head = f"if(match({seg}[2], '{SQL_LOCALE}'), {seg}[3], {seg}[2])"
    arms = []
    for name, prefixes in (content_types or {}).items():
        heads = sorted({p.strip("/") for p in prefixes if p.strip("/")})
        if not heads:
            continue
        joined = ", ".join("'" + h.replace("'", "''") + "'" for h in heads)
        arms.append(f"WHEN hd IN ({joined}) THEN '{name}'")
    body = " ".join(["CASE WHEN hd = '' THEN 'Home'"] + arms + ["ELSE 'Other' END"])
    return f"({body})".replace("hd", head)


def bot_sql(host: str, report_date: dt.date) -> str:
    """Bot share, from events: the sessions table carries no properties map.

    Honest but minor, and the email must not present it as the bot story: it
    flagged 1-2% of MarineRadar pageviews throughout a three-month junk run and
    did not move when that run stopped.
    """
    b = bounds(report_date)
    return f"""
SELECT toDate(toTimeZone(timestamp, 'UTC')) AS d,
       countIf(isLikelyBot(properties.$raw_user_agent)) AS bot_pageviews
FROM events
WHERE event = '$pageview'
  AND timestamp >= {_utc(b['series_start'])}
  AND timestamp < {_utc(b['cutoff'])}
  AND properties.$host = '{host}'
GROUP BY d ORDER BY d LIMIT {QUERY_LIMIT}""".strip()


# --- shaping -------------------------------------------------------------------

def _windowed(rows, key, fields):
    out = {"current": {}, "previous": {}}
    for row in rows:
        where = "current" if int(row["win"]) == 0 else "previous"
        name = key(row)
        bucket = out[where].setdefault(name, dict.fromkeys(fields, 0))
        for field in fields:
            bucket[field] += int(row[field])
    return out


def weekly_changes(rows) -> list[float | None]:
    """The 8 weekly changes BEFORE the one being judged, oldest first.

    Week 0 is the seven days ending on the last complete day. The change being
    judged is week 0 against week 1, so it is deliberately absent here.
    """
    by_index = {int(r["week_index"]): int(r["visitors"]) for r in rows}
    changes = []
    for index in range(8, 0, -1):            # week 8 vs 9 ... week 1 vs 2
        now, before = by_index.get(index), by_index.get(index + 1)
        changes.append((now - before) / before if now is not None and before else None)
    return changes


def fetch_site(site: dict, report_date: dt.date, key: str,
               deadline: dt.datetime | None = None, days: int = None,
               partial_day: dt.date = None) -> dict:
    """Every PostHog fact one site's email needs, already net of the exclusion.

    ``days`` is for the backtest only; it lengthens the daily series and leaves
    every window the email reports untouched. ``partial_day`` pulls one more
    day, still being counted, for the charts' last column only.
    """
    run = make_runner(key, site["posthog_project"], deadline=deadline)
    sql = query_sql(site["host"], report_date, days, partial_day,
                    site.get("content_types"))
    raw = {name: run(text) for name, text in sql.items()}

    try:
        bots = {r["d"]: int(r["bot_pageviews"]) for r in run(bot_sql(site["host"], report_date))}
    except FetchError:
        bots = {}            # A minor line; never worth failing the whole email.

    daily = [{"day": r["d"], "sessions": int(r["sessions"]), "pageviews": int(r["pageviews"]),
              "visitors": int(r["visitors"]), "organic_sessions": int(r["organic_sessions"]),
              "organic_visitors": int(r["organic_visitors"]),
              "direct_visitors": int(r["direct_visitors"]),
              "referral_visitors": int(r["referral_visitors"]),
              "ai_visitors": int(r["ai_visitors"]),
              "excluded_sessions": int(r["excluded_sessions"]),
              "excluded_pageviews": int(r["excluded_pageviews"]),
              "bot_pageviews": bots.get(r["d"], 0)}
             for r in raw["daily"]]

    w = (raw["windows"] or [{}])[0]
    # Already grouped by type in SQL, so uniq counted each person once per type.
    content_rows = raw["content"]

    excluded_by_channel, excluded_by_reason = {}, {"burst only": 0, "hard cap only": 0, "both": 0}
    for r in raw["excluded"]:
        excluded_by_channel[r["channel"]] = {
            "sessions": int(r["burst_only"]) + int(r["cap_only"]) + int(r["both"]),
            "pageviews": int(r["pageviews"])}
        excluded_by_reason["burst only"] += int(r["burst_only"])
        excluded_by_reason["hard cap only"] += int(r["cap_only"])
        excluded_by_reason["both"] += int(r["both"])

    return {
        "daily": daily,
        "partial_day": partial_day,
        "windows": {
            "visitors": {"current": int(w.get("visitors_current", 0)),
                         "previous": int(w.get("visitors_previous", 0))},
            "organic_visitors": {"current": int(w.get("organic_current", 0)),
                                 "previous": int(w.get("organic_previous", 0))}},
        "weekly_organic_changes": weekly_changes(raw["weekly_organic"]),
        "channels": _windowed(raw["channels"], lambda r: r["channel"],
                              ("sessions", "visitors", "pageviews")),
        "content": _windowed(content_rows, lambda r: r["content_type"],
                             ("visitors", "organic_visitors")),
        "movers": {
            "current": {r["path"]: int(r["visitors_current"]) for r in raw["movers"]},
            "previous": {r["path"]: int(r["visitors_previous"]) for r in raw["movers"]}},
        "excluded_by_reason": excluded_by_reason,
        "excluded_by_channel": excluded_by_channel,
    }


def posthog_key() -> str:
    for name in ("WEBTRAFFIC_POSTHOG_API_KEY", "POSTHOG_PERSONAL_API_KEY"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    raise FetchError("posthog-key-missing")
