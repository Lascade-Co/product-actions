"""The headline and the March comparison have different availability rules."""

from datetime import date
from decimal import Decimal

import pytest

import email_shell as E
import pnl_email
import pnl_image
import pnl_telegram
from pnl_benchmark import comparison
from pnl_charts import build_marketing_net_chart_data
from pnl_money import Amount, Unavailable, headline
from test_pnl_charts import benchmark, live


def daily_report(today, missing, exclusions):
    revenue, spend = live(today)
    # Give the synthetic live and March series different totals and exercise
    # rounding *per source*. Subtracting before rounding would give $32.
    revenue["App Store"][today.replace(day=1)] += Decimal("0.50")
    revenue["Web (Stripe)"][today] += Decimal("6.50")
    spend["Apple Search Ads"][today] += Decimal("3.49")
    reference = benchmark(*exclusions)
    report = {"month_label": "Aug 1–4", "benchmark_exclusions": exclusions, "warnings": []}
    for key, series in (("revenue", revenue), ("spend", spend)):
        report[key] = {}
        for label, days in series.items():
            if missing in (key, label):
                series[label] = Unavailable("TimeoutError")
                report["warnings"].append(f"{label}: TimeoutError")
                report[key][label] = series[label]
            else:
                report[key][label] = Amount(sum(days.values()))
    report["comparison"] = comparison(report, reference, today)
    return report, build_marketing_net_chart_data(today, revenue, spend, reference)


# Live: (13 + 30 + 27) - (4 + 10 + 8 + 15) = 33.
# March: (12 + 30 + 20) - (4 + 10 + 8 + 12) = 28.
# Excluding Stripe compares 6 with 8. Excluding Apple Ads compares 48 with 40.
@pytest.mark.parametrize("missing, exclusions, net, delta", [
    (None, (), 33, 5),
    ("Meta Ads", (), 41, None),
    ("revenue", (), None, None),
    ("spend", (), None, None),
    (None, ("Web (Stripe)",), 33, -2),
    ("Web (Stripe)", ("Web (Stripe)",), 6, -2),
    (None, ("Apple Search Ads",), 33, 8),
])
def test_headline_and_comparison_across_renderers(missing, exclusions, net, delta):
    today = date(2026, 8, 4)
    report, chart = daily_report(today, missing, exclusions)
    for actual, expected in ((headline(report).net, net), (report["comparison"]["value"], delta)):
        if expected is None:
            assert isinstance(actual, Unavailable)
        else:
            assert actual == Amount(Decimal(expected))

    value = f"${net}" if net is not None else "unavailable"
    change = "unavailable" if delta is None else ("+" if delta > 0 else "-") + f"${abs(delta)}"
    telegram = pnl_telegram.render(report)
    assert f"<b>Net · {value}</b>" in telegram
    assert f"<b>vs Mar 1–4 · {change}</b>" in telegram
    rows = {kind: figure for kind, _, figure, _ in pnl_image._rows(report)}
    assert rows["net"] == value
    assert rows["comparison"] == change

    subject, html, text = pnl_email.render(report, chart, today)
    if net is None:
        assert subject.endswith(" — Net unavailable")
    elif delta is None:
        assert subject.endswith(f" — {value}, March comparison unavailable")
    assert f"Net: {value}" in text.splitlines()
    assert f"vs Mar 1–4: {change}" in text.splitlines()
    color = E.INK if delta is None else E.GREEN if delta > 0 else E.RED
    assert E.stat_grid([
        (value if net is not None else "—", "Net", E.INK),
        (change if delta is not None else "—", "vs Mar 1–4", color),
    ]) in html
