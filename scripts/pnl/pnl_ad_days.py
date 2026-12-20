"""Inclusive coverage for an aggregate of account-local ad days."""

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pnl_money import Unavailable


def spend_window(report_day, now, zones):
    """Return the closed query end and the estimated Google/Meta cutoff."""
    if now is None:
        return report_day, report_day
    closed = closed_through(report_day, now, zones)
    if isinstance(closed, Unavailable):
        return closed, closed
    # Google targets hourly cost refreshes (support.google.com/google-ads/answer/2544985).
    # Allow three hours after the last local midnight on both platforms.
    # This is a reporting policy. Elapsed time alone never verifies spend.
    ready = closed_through(closed, now.astimezone(timezone.utc) - timedelta(hours=3), zones)
    if isinstance(ready, Unavailable):
        return closed, Unavailable("no published ad days for one or more accounts")
    return closed, ready


class DailyAdSpend(dict):
    """Retain all active accounts' spend, including on sparse trailing days."""

    def __init__(self, amounts, account_days):
        super().__init__(amounts)
        # A later row bounds a quiet gap. An idle account has no such
        # evidence, so its trailing zeros remain estimates for the full span.
        through = published_through(max(amounts), account_days)
        self.verified_through = None if isinstance(through, Unavailable) else through
        self.estimated_from = None
        if self.verified_through is None:
            self.estimated_from = min(amounts)
        elif through < max(amounts):
            self.estimated_from = through + timedelta(days=1)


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
