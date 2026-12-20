"""Inclusive coverage for an aggregate of account-local ad days."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pnl_money import Unavailable


def closed_through(report_day: date, now: datetime, zones: list[str]) -> date | Unavailable:
    # March has one total per source and day. Even an idle account must have
    # closed that day before we compare the source against the whole total.
    try:
        last = min(now.astimezone(ZoneInfo(zone)).date() for zone in zones) - timedelta(days=1)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return Unavailable("ad account timezone unavailable")
    if last < report_day.replace(day=1):
        return Unavailable("no closed ad days yet")
    return min(report_day, last)


def published_through(closed: date, account_days: list[set[date]]) -> date | Unavailable:
    """Only backfill gaps bounded by a dated spend row for that account.

    An explicit zero counts. An empty response could mean an idle account or
    delayed publication, so it cannot support a source-wide comparison.
    """
    if not account_days or not all(account_days):
        return Unavailable("no published ad days for one or more accounts")
    return min(closed, min(max(days) for days in account_days))
