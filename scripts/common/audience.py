"""Cherian's temporary change of edition, keyed by each edition's local report day."""
from datetime import date

import dates

MOVE = "cherian@lascade.com"
REPORTS = {
    "revenue", "ta_web_revenue", "reviews", "survey_marine", "survey_measure", "survey_geo",
    "conversion", "container_credits", "install_paid",
}
START, END = date(2026, 12, 20), date(2027, 1, 4)
# Jan 4 PT stays live: its cutoff covers the hours after the last IST report.
HANDOVER = END


def silenced(report, edition, keyed_date) -> bool:
    """Cherian is the only PT recipient of these reports."""
    if report not in REPORTS or edition != "pt":
        return False
    day = dates._date(keyed_date)
    return START <= day <= END and day != HANDOVER


def recipients(report, edition, keyed_date, default) -> list[str]:
    if silenced(report, edition, keyed_date):
        return [address for address in default if address != MOVE]
    if (report in REPORTS and edition == "ist" and START <= dates._date(keyed_date) <= END
            and MOVE not in default):
        return [*default, MOVE]
    return list(default)
