"""Meta Ads month-to-date spend from the Graph API.

Only the accounts named in ``account_ids`` count. Every account must answer
before we can compare their aggregate with the benchmark.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Callable, Optional

import requests

from pnl_ad_days import closed_through, published_through
from pnl_fx import RateTable, convert_all
from pnl_money import Amount, SourceValue, Unavailable, to_decimal

API_VERSION = "v26.0"
_BASE = f"https://graph.facebook.com/{API_VERSION}"
_TIMEOUT = 120


def _account_zone(token: str, account_id: str) -> str:
    response = requests.get(
        f"{_BASE}/act_{account_id}",
        params={"fields": "timezone_name", "access_token": token},
        timeout=_TIMEOUT,
    )
    response.raise_for_status()
    return response.json()["timezone_name"]


def _insights(token: str, account_id: str, start: date, end: date) -> list:
    response = requests.get(
        f"{_BASE}/act_{account_id}/insights",
        params={
            "fields": "spend,account_currency",
            "level": "account",
            "time_range": json.dumps({"since": start.isoformat(), "until": end.isoformat()}),
            "access_token": token,
        },
        timeout=_TIMEOUT,
    )
    response.raise_for_status()
    return response.json().get("data", [])


def _daily_insights(token: str, account_id: str, start: date, end: date) -> list:
    url = f"{_BASE}/act_{account_id}/insights"
    params = {
        "fields": "spend,account_currency,date_start",
        "level": "account",
        "time_increment": 1,
        "limit": 500,
        "time_range": json.dumps({"since": start.isoformat(), "until": end.isoformat()}),
        "access_token": token,
    }
    rows = []
    while url:
        response = requests.get(url, params=params, timeout=_TIMEOUT)
        response.raise_for_status()
        payload = response.json()
        rows.extend(payload.get("data", []))
        url = payload.get("paging", {}).get("next")
        params = None
    return rows


def fetch_meta_ads(
    creds: dict,
    today: date,
    table: RateTable,
    insights: Optional[Callable[[str, str, date, date], list]] = None,
) -> SourceValue:
    insights = insights or _insights
    accounts = [str(a).replace("act_", "") for a in creds.get("account_ids", [])]
    if not accounts:
        return Unavailable("Meta Ads: no account ids configured")

    start, end = today.replace(day=1), today
    by_currency: dict = {}
    failures = []
    for account_id in accounts:
        try:
            for row in insights(creds["token"], account_id, start, end):
                spend = to_decimal(row.get("spend", "0"))
                code = row.get("account_currency", "USD")
                by_currency[code] = by_currency.get(code, Decimal("0")) + spend
        except Exception as exc:
            failures.append(f"{account_id} ({type(exc).__name__})")

    if failures:
        # Any account failing refuses the whole source, matching Google Ads and
        # the all-or-nothing currency rule. Summing the accounts that answered
        # would understate spend, and understated spend overstates the net —
        # the one error a reader cannot see.
        return Unavailable(f"Meta Ads: account(s) failed — {', '.join(failures)}")

    total, blocked = convert_all(by_currency, table)
    if total is None:
        return Unavailable(f"Meta Ads: no USD rate for {', '.join(blocked)}")
    return Amount(total)


def fetch_meta_ads_daily(
    creds: dict,
    today: date,
    table: RateTable,
    insights: Optional[Callable[[str, str, date, date], list]] = None,
    *,
    now: datetime | None = None,
):
    """Spend through the last published day common to all configured accounts."""
    insights = insights or _daily_insights
    accounts = [str(value).replace("act_", "") for value in creds.get("account_ids", [])]
    if not accounts:
        return Unavailable("Meta Ads: no account ids configured")

    if now is not None:
        try:
            zones = [_account_zone(creds["token"], account) for account in accounts]
        except Exception:
            return Unavailable("ad account timezone unavailable")
        today = closed_through(today, now, zones)
        if isinstance(today, Unavailable):
            return today
    start = today.replace(day=1)
    by_day = {}
    account_days = []
    failures = []
    for account_id in accounts:
        days = set()
        account_days.append(days)
        try:
            for row in insights(creds["token"], account_id, start, today):
                day_text = row.get("date_start")
                if not day_text:
                    return Unavailable(
                        f"Meta Ads: account {account_id} returned no date_start"
                    )
                current = date.fromisoformat(day_text)
                if row.get("spend") is None or not start <= current <= today:
                    return Unavailable("incomplete daily spend")
                code = row.get("account_currency", "USD")
                bucket = by_day.setdefault(current, {})
                bucket[code] = bucket.get(code, Decimal("0")) + to_decimal(row["spend"])
                days.add(current)
        except Exception as exc:
            failures.append(f"{account_id} ({type(exc).__name__})")
    if failures:
        return Unavailable(f"Meta Ads: account(s) failed — {', '.join(failures)}")

    today = published_through(today, account_days)
    if isinstance(today, Unavailable):
        return today
    dates = [
        start + timedelta(days=index)
        for index in range((today - start).days + 1)
    ]
    result = {}
    blocked_codes = set()
    for current in dates:
        total, blocked = convert_all(by_day.get(current, {}), table)
        if total is None:
            blocked_codes.update(blocked)
        else:
            result[current] = total
    if blocked_codes:
        return Unavailable(
            f"Meta Ads: no USD rate for {', '.join(sorted(blocked_codes))}"
        )
    return result
