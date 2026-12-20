"""Check the signed dollar scale all the way to the rendered chart cells."""
import re
from datetime import date

import pytest

import email_shell as E
from pnl_charts import build_marketing_net_chart_data
from pnl_email_chart import chart_block, chart_text
from pnl_money import Unavailable
from test_pnl_charts import benchmark, live


def slices(html):
    columns = re.findall(r'valign="(?:bottom|top)".*?</table></td>', html, re.S)
    return [[(int(h), colour) for h, colour in re.findall(
        r'height="(\d+)" bgcolor="([^"]+)"', column
    )] for column in columns]


def test_same_complete_days_on_one_scale_across_zero():
    today = date(2026, 8, 3)
    revenue, spend = live(today)
    reference = benchmark()
    # Daily nets 3, 7 become -4, 7 here and -2, 10 in March. The cumulative
    # pairs (-4, 3) and (-2, 8) set a scale of 8 px per dollar, $0 at y=64.
    spend["Meta Ads"][today.replace(day=1)] += 7
    reference["days"]["2026-03-01"]["spend"]["Meta Ads"] += 5
    reference["days"]["2026-03-02"]["revenue"]["Play Store"] += 3
    data = build_marketing_net_chart_data(today, revenue, spend, reference)
    html = chart_block(data)
    for rendered in (html, chart_text(data)):
        assert "Cumulative net through Aug 2" in rendered
        assert "Aug 2026 ($3)" in rendered
        assert "Mar 2026 through day 2 ($8)" in rendered
    # The line from y=80 to y=0 meets at y=40 alongside the bars.
    # Including more March days or the current month's projection would
    # shrink both series and the rendered pixel heights would change.
    assert slices(html) == [
        [(64, E.BG), (32, E.INK)], [(40, E.BG), (42, E.GREEN), (14, E.BG)],
        [(40, E.BG), (24, E.INK), (32, E.BG)], [(42, E.GREEN), (54, E.BG)],
    ]
    assert 'class="bar-fill-dm"' in html
    assert 'class="bar-track-dm"' in html


@pytest.mark.parametrize("first, first_column", [
    (-1, [(64, E.BG), (8, E.INK), (24, E.BG)]),
    (0, [(96, E.BG)]),
    (3, [(40, E.BG), (24, E.INK), (32, E.BG)]),
])
def test_steep_line_cannot_erase_a_loss_or_gain(first, first_column):
    today = date(2026, 8, 3)
    revenue, spend = live(today)
    reference = benchmark()
    # From daily nets 3 and 7, make the first day vary and the second
    # cumulative net stay at -4. March goes from -2 to +8 in every case.
    spend["Meta Ads"][today.replace(day=1)] += 3 - first
    spend["Meta Ads"][today.replace(day=2)] += 11 + first
    reference["days"]["2026-03-01"]["spend"]["Meta Ads"] += 5
    reference["days"]["2026-03-02"]["revenue"]["Play Store"] += 3
    data = build_marketing_net_chart_data(today, revenue, spend, reference)
    html = chart_block(data)
    # All four cells share $0 at y=64 and 8 px per dollar. The first
    # stroke covers y=40..81, enough to erase either bar if superimposed.
    assert html.count('<td width="25%"') == 4
    assert slices(html) == [
        first_column, [(40, E.BG), (42, E.GREEN), (14, E.BG)],
        [(64, E.BG), (32, E.INK)], [(42, E.GREEN), (54, E.BG)],
    ]


def test_negative_first_day_has_zero_at_the_top_and_march_at_the_bottom():
    today = date(2026, 8, 2)
    revenue, spend = live(today)
    reference = benchmark()
    spend["Meta Ads"][today.replace(day=1)] += 7
    reference["days"]["2026-03-01"]["spend"]["Meta Ads"] += 11
    data = build_marketing_net_chart_data(today, revenue, spend, reference)
    # -4 reaches halfway down, and the entire -8 stroke fits below it.
    assert slices(chart_block(data)) == [
        [(48, E.INK), (48, E.BG)], [(94, E.BG), (2, E.GREEN)],
    ]


@pytest.mark.parametrize("exclusions, endpoint, note", [
    ((), 10, ""),
    (("Web (Stripe)",), 0, "Both periods exclude Web (Stripe)."),
    (("Web (Stripe)", "Apple Search Ads"), 6,
     "Both periods exclude Apple Search Ads and Web (Stripe)."),
])
def test_chart_discloses_exclusions_beside_the_endpoints(exclusions, endpoint, note):
    today = date(2026, 8, 3)
    data = build_marketing_net_chart_data(today, *live(today), benchmark(*exclusions))
    for rendered in (chart_block(data), chart_text(data)):
        assert f"Aug 2026 (${endpoint})" in rendered
        march = f"Mar 2026 through day 2 (${endpoint})"
        assert march in rendered
        if note:
            assert f"{march}. {note}" in rendered
        else:
            assert "Both periods exclude" not in rendered


def test_no_complete_series_explains_the_gap_in_both_parts():
    today = date(2026, 8, 4)
    revenue, spend = live(today)
    spend["Meta Ads"] = Unavailable("private response")
    data = build_marketing_net_chart_data(today, revenue, spend, benchmark())
    assert not slices(chart_block(data))
    for rendered in (chart_block(data), chart_text(data)):
        assert "Chart unavailable" in rendered
        assert "Meta Ads: source unavailable" in rendered
        assert "private response" not in rendered
