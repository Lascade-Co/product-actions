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
