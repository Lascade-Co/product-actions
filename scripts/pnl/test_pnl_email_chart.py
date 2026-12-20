"""Check the signed dollar scale all the way to the rendered chart cells."""
import re
from datetime import date

import pytest

import email_shell as E
from pnl_charts import build_marketing_net_chart_data
from pnl_email_chart import chart_block, chart_text
from pnl_money import Unavailable
from test_pnl_charts import benchmark, live


def chart_pixels(html):
    """Expand each unpadded table strip into its 96 pixel rows."""
    strips = re.findall(r'<td width="[\d.]+%" valign="bottom">(.*?)</table></td>', html, re.S)
    columns = []
    for strip in strips:
        column = []
        for height, colour in re.findall(r'<td height="(\d+)"(?: bgcolor="([^"]+)")?', strip):
            column.extend([colour or E.BG] * int(height))
        assert len(column) == 96
        assert E.GREEN in column
        columns.append(column)
    assert columns
    for left, right in zip(columns, columns[1:]):
        assert any(a == b == E.GREEN for a, b in zip(left, right))
    return columns


def ink_rows(columns):
    return {row for column in columns for row, colour in enumerate(column) if colour == E.INK}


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
    # March runs from y=80 to y=0. Including more March days or the
    # projection would shrink both series and move those endpoints.
    columns = chart_pixels(html)
    middle = len(columns) // 2
    assert columns[0].index(E.GREEN) == 80
    assert columns[-1].index(E.GREEN) == 0
    assert ink_rows(columns[:middle]) == set(range(64, 96))
    assert ink_rows(columns[middle:]) == set(range(40, 64))
    assert 'class="bar-fill-dm"' in html
    assert 'class="bar-track-dm"' in html


@pytest.mark.parametrize("first, first_rows", [
    (-1, range(64, 72)),
    (0, range(0)),
    (3, range(40, 64)),
])
def test_steep_line_cannot_erase_a_loss_or_gain(first, first_rows):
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
    assert list(data["current_cumulative"].values()) == [first, -4]
    assert list(data["benchmark_cumulative"].values())[:2] == [-2, 8]
    columns = chart_pixels(html)
    middle = len(columns) // 2
    # Both days share $0 at y=64 and 8 px per dollar. At least one strip
    # must show the first bar at its entire height, even during a crossing.
    assert ink_rows(columns[:middle]) == set(first_rows)
    assert any(ink_rows([col]) == set(first_rows) for col in columns[:middle])
    assert ink_rows(columns[middle:]) == set(range(64, 96))


def test_flat_benchmark_cannot_hide_a_minimum_height_bar():
    today = date(2026, 8, 31)
    data = build_marketing_net_chart_data(today, *live(today), benchmark())
    # On the $1,830 scale the first two days ($3, $10) round to the same
    # bottom two pixels for both series. Keep ink and a continuous stroke.
    columns = chart_pixels(chart_block(data))
    strips = len(columns) // 30
    assert ink_rows(columns[:strips]) == {95}
    assert ink_rows(columns[strips:2 * strips]) == {95}


def test_negative_first_day_has_zero_at_the_top_and_march_at_the_bottom():
    today = date(2026, 8, 2)
    revenue, spend = live(today)
    reference = benchmark()
    spend["Meta Ads"][today.replace(day=1)] += 7
    reference["days"]["2026-03-01"]["spend"]["Meta Ads"] += 11
    data = build_marketing_net_chart_data(today, revenue, spend, reference)
    # -4 reaches halfway down, and the entire -8 stroke fits below it.
    columns = chart_pixels(chart_block(data))
    assert ink_rows(columns) == set(range(48))
    assert all(column[94:] == [E.GREEN, E.GREEN] for column in columns)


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
    assert 'class="bar-fill-dm"' not in chart_block(data)
    for rendered in (chart_block(data), chart_text(data)):
        assert "Chart unavailable" in rendered
        assert "Meta Ads: source unavailable" in rendered
        assert "private response" not in rendered
