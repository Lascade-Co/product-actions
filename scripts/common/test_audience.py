"""The temporary move uses local report days, including the handover."""
from datetime import timedelta

import pytest

import audience
import ip_editions
import workflow

DAY = timedelta(days=1)


def test_silenced_reports_have_only_cherian_on_pt():
    digests = workflow.load_config()["digests"]
    for report in audience.REPORTS - {"install_paid"}:
        assert digests[report]["recipients"]["pt"] == [audience.MOVE], report
    assert ip_editions.get_edition("pt").recipient == audience.MOVE


@pytest.mark.parametrize("report", sorted(audience.REPORTS))
def test_every_report_day_reaches_cherian(report):
    team = ["team@example.test"]
    day = audience.START - 2 * DAY
    while day <= audience.HANDOVER + DAY:
        pt = audience.recipients(report, "pt", day, [audience.MOVE])
        ist = audience.recipients(report, "ist", day.isoformat(), team)
        assert audience.silenced(report, "pt", day.isoformat()) == (not pt)
        assert not audience.silenced(report, "ist", day)
        if day == audience.HANDOVER:
            # The last IST cutoff leaves 13.5 hours for PT to cover.
            assert pt == [audience.MOVE] and ist == [*team, audience.MOVE]
        elif audience.START <= day < audience.HANDOVER:
            assert pt == [] and ist == [*team, audience.MOVE]
        else:
            assert pt == [audience.MOVE] and ist == team
        assert team == ["team@example.test"]
        day += DAY


def test_other_reports_are_unchanged():
    day = audience.START
    assert not audience.silenced("other", "pt", day)
    assert audience.recipients("other", "pt", day, [audience.MOVE]) == [audience.MOVE]
    assert audience.recipients("other", "ist", day, ["team@example.test"]) == ["team@example.test"]


def test_ta_web_revenue_has_only_cherian_in_both_handover_editions():
    report = "ta_web_revenue"
    default = workflow.load_config()["digests"][report]["recipients"]
    for day, editions in (("2027-01-03", {"ist"}), ("2027-01-04", {"pt", "ist"}), ("2027-01-05", {"pt"})):
        for edition in ("pt", "ist"):
            expected = ["cherian@lascade.com"] if edition in editions else []
            assert audience.recipients(report, edition, day, default[edition]) == expected
