"""The temporary move uses local report days, including the Jan 4 handover."""
from datetime import date, timedelta

import pytest

import audience


@pytest.mark.parametrize("report", [
    "revenue", "reviews", "survey_marine", "survey_measure", "survey_geo",
    "conversion", "container_credits", "install_paid",
])
def test_every_report_day_reaches_cherian(report):
    team = ["team@example.test"]
    cherian = "cherian@lascade.com"
    day = date(2026, 12, 18)
    while day <= date(2027, 1, 5):
        pt = audience.recipients(report, "pt", day, [cherian])
        ist = audience.recipients(report, "ist", day.isoformat(), team)
        assert audience.silenced(report, "pt", day.isoformat()) == (not pt)
        assert not audience.silenced(report, "ist", day)
        if day == date(2027, 1, 4):
            # The last IST cutoff leaves 13.5 hours for PT to cover.
            assert pt == [cherian] and ist == [*team, cherian]
        elif date(2026, 12, 20) <= day <= date(2027, 1, 3):
            assert pt == [] and ist == [*team, cherian]
        else:
            assert pt == [cherian] and ist == team
        assert team == ["team@example.test"]
        day += timedelta(days=1)


def test_other_reports_are_unchanged():
    day = "2026-12-24"
    assert not audience.silenced("other", "pt", day)
    assert audience.recipients("other", "pt", day, [audience.MOVE]) == [audience.MOVE]
    assert audience.recipients("other", "ist", day, ["team@example.test"]) == ["team@example.test"]
