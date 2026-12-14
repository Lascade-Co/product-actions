"""Search Console facts for the daily website traffic brief.

Four things this module gets right that are easy to get wrong:

* **Search Console days are Pacific calendar days**, not the UTC days the
  PostHog side uses. The two sections are therefore labelled with their own
  date ranges and never described as "yesterday".
* **The latest finalised date is discovered, never assumed.** The lag is
  usually 4-5 days but it moves, and a hard-coded offset silently reports a
  short week.
* **Aggregates are fetched on their own**, not summed from the paginated query
  and page rows, because a detailed result set can omit rows.
* **A `sc-domain:` property covers every host on the domain**, so its totals are
  wider than the single host PostHog is filtered to. That is why reconciliation
  is an investigation threshold, not a pass/fail test.

A failure here degrades the section and raises a signal; it never stops the
email, and it never blocks on a credential the job may not have.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import urllib.error
import urllib.parse
import urllib.request

TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://searchconsole.googleapis.com/webmasters/v3/"
WINDOW = 7
LOOKBACK = 40          # the latest finalised day, plus 30 days of marks for the chart
MOVER_LIMIT = 5
MOVER_MIN_CLICKS = 10
ROW_LIMIT = 1000


class GscError(Exception):
    """A safe reason word. Never carries a query, a URL or a credential."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def credentials() -> tuple[str, str, str]:
    """Client id, client secret and refresh token, from the environment.

    Falls back to this Mac's own `seo` CLI store for a local preview, which
    keeps the refresh token in the keychain rather than in a file on disk.
    """
    env = (os.environ.get("WEBTRAFFIC_GSC_CLIENT_ID", "").strip(),
           os.environ.get("WEBTRAFFIC_GSC_CLIENT_SECRET", "").strip(),
           os.environ.get("WEBTRAFFIC_GSC_REFRESH_TOKEN", "").strip())
    if all(env):
        return env
    try:
        with open(os.path.expanduser("~/.config/seo/oauth-client.json")) as handle:
            client = json.load(handle)
        token = subprocess.run(
            ["security", "find-generic-password", "-s", "seo",
             "-a", "google:cherian@lascade.com:refresh", "-w"],
            capture_output=True, text=True, timeout=20).stdout.strip()
        if client.get("clientId") and client.get("clientSecret") and token:
            return client["clientId"], client["clientSecret"], token
    except Exception:
        pass
    raise GscError("gsc-credentials-missing")


def access_token() -> str:
    client_id, client_secret, refresh = credentials()
    body = urllib.parse.urlencode({
        "client_id": client_id, "client_secret": client_secret,
        "refresh_token": refresh, "grant_type": "refresh_token"}).encode()
    try:
        with urllib.request.urlopen(
                urllib.request.Request(TOKEN_URL, data=body), timeout=30) as response:
            return json.load(response)["access_token"]
    except urllib.error.HTTPError as error:
        raise GscError("gsc-refresh-rejected" if error.code in (400, 401)
                       else f"gsc-token-http-{error.code}") from None
    except Exception:
        raise GscError("gsc-token-unavailable") from None


def _query(token: str, prop: str, payload: dict) -> list[dict]:
    request = urllib.request.Request(
        API + "sites/" + urllib.parse.quote(prop, safe="") + "/searchAnalytics/query",
        data=json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response).get("rows", []) or []
    except urllib.error.HTTPError as error:
        raise GscError("gsc-property-denied" if error.code == 403
                       else "gsc-property-missing" if error.code == 404
                       else f"gsc-http-{error.code}") from None
    except Exception:
        raise GscError("gsc-unavailable") from None


def by_day(token: str, prop: str, report_date: dt.date) -> list[dict]:
    """Every finalised Pacific day in the lookback, with its clicks and impressions.

    One request serves two purposes: finding the newest finalised day, which is
    discovered rather than assumed, and the daily marks the chart draws. Google
    omits a date it has no data for, so the caller joins on the date itself and
    leaves a missing day blank.
    """
    rows = _query(token, prop, {
        "startDate": (report_date - dt.timedelta(days=LOOKBACK)).isoformat(),
        "endDate": report_date.isoformat(),
        "dimensions": ["date"], "rowLimit": LOOKBACK + 5})
    days = sorted(({"day": dt.date.fromisoformat(r["keys"][0]),
                    "clicks": int(r.get("clicks") or 0),
                    "impressions": int(r.get("impressions") or 0)} for r in rows),
                  key=lambda r: r["day"])
    if not days:
        raise GscError("gsc-no-data")
    return days


def latest_final_date(token: str, prop: str, report_date: dt.date) -> dt.date:
    """The newest Pacific day Search Console has finalised, found by asking."""
    return by_day(token, prop, report_date)[-1]["day"]


def _totals(token: str, prop: str, start: dt.date, end: dt.date) -> dict:
    """Aggregates in their own request, so no paginated row set can skew them."""
    rows = _query(token, prop, {"startDate": start.isoformat(), "endDate": end.isoformat(),
                                "dimensions": [], "rowLimit": 1})
    if not rows:
        return {"clicks": 0, "impressions": 0, "ctr": 0.0, "position": 0.0}
    row = rows[0]
    return {"clicks": int(row.get("clicks", 0)), "impressions": int(row.get("impressions", 0)),
            "ctr": float(row.get("ctr", 0.0)), "position": float(row.get("position", 0.0))}


def _movers(token: str, prop: str, dimension: str, current: tuple, previous: tuple) -> list[dict]:
    def clicks(window):
        rows = _query(token, prop, {
            "startDate": window[0].isoformat(), "endDate": window[1].isoformat(),
            "dimensions": [dimension], "rowLimit": ROW_LIMIT})
        return {r["keys"][0]: int(r.get("clicks", 0)) for r in rows}

    now, before = clicks(current), clicks(previous)
    rows = []
    for name in set(now) | set(before):
        delta = now.get(name, 0) - before.get(name, 0)
        if abs(delta) >= MOVER_MIN_CLICKS:
            rows.append({"name": name, "now": now.get(name, 0),
                         "before": before.get(name, 0), "delta": delta})
    rows.sort(key=lambda r: r["delta"], reverse=True)
    return rows[:MOVER_LIMIT] + rows[-MOVER_LIMIT:] if len(rows) > MOVER_LIMIT * 2 else rows


def fetch(site: dict, report_date: dt.date) -> dict:
    """The Search Console block, or a disclosed reason it is unavailable."""
    prop = site.get("gsc_property")
    if not prop:
        return {"state": "missing", "reason": "not-configured"}
    try:
        token = access_token()
        days = by_day(token, prop, report_date)     # one request, reused below
        end = days[-1]["day"]
        start = end - dt.timedelta(days=WINDOW - 1)
        previous_end = start - dt.timedelta(days=1)
        previous_start = previous_end - dt.timedelta(days=WINDOW - 1)
        return {
            "state": "ready", "property": prop,
            "start": start, "end": end, "daily": days,
            "previous_start": previous_start, "previous_end": previous_end,
            "current": _totals(token, prop, start, end),
            "previous": _totals(token, prop, previous_start, previous_end),
            "query_movers": _movers(token, prop, "query",
                                    (start, end), (previous_start, previous_end)),
            "page_movers": _movers(token, prop, "page",
                                   (start, end), (previous_start, previous_end)),
        }
    except GscError as error:
        return {"state": "degraded", "reason": error.reason}
