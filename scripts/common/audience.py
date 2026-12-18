"""Cherian's temporary change of edition, keyed by each edition's local report day."""
from datetime import date

MOVE = "cherian@lascade.com"
REPORTS = {
    "revenue", "reviews", "survey_marine", "survey_measure", "survey_geo",
    "conversion", "container_credits", "install_paid",
}
IST_START, IST_END = date(2026, 12, 20), date(2027, 1, 4)
# Keep Jan 4 PT live too. Its cutoff covers the hours after the last IST report.
PT_START, PT_END = date(2026, 12, 20), date(2027, 1, 3)


def _day(keyed_date):
    return date.fromisoformat(keyed_date) if isinstance(keyed_date, str) else keyed_date


def silenced(report, edition, keyed_date) -> bool:
    """Cherian is the only PT recipient of these reports."""
    return report in REPORTS and edition == "pt" and PT_START <= _day(keyed_date) <= PT_END


def recipients(report, edition, keyed_date, default) -> list[str]:
    if silenced(report, edition, keyed_date):
        return [address for address in default if address != MOVE]
    if report in REPORTS and edition == "ist" and IST_START <= _day(keyed_date) <= IST_END:
        if MOVE not in default:
            return [*default, MOVE]
    return list(default)
