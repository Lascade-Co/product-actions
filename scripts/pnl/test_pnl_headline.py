"""The headline and the March comparison have different availability rules."""

from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest
from PIL import ImageDraw

import email_shell as E
import pnl_email
import pnl_image
import pnl_telegram
from pnl_benchmark import comparison, safe_reason
from pnl_charts import build_marketing_net_chart_data
from pnl_money import Amount, Unavailable, headline
from pnl_spend import fetch_head_spend_daily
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
            if missing in ("all", key, label):
                series[label] = Unavailable("TimeoutError")
                report["warnings"].append(f"{label}: TimeoutError")
                report[key][label] = series[label]
            else:
                report[key][label] = Amount(sum(days.values()))
    report["cutoffs"] = {label: max(rows) for label, rows in {**revenue, **spend}.items()
                         if isinstance(rows, dict)}
    report["comparison"] = comparison(report, reference, today)
    return report, build_marketing_net_chart_data(today, revenue, spend, reference)


# Live: (13 + 30 + 27) - (4 + 10 + 8 + 15) = 33.
# March: (12 + 30 + 20) - (4 + 10 + 8 + 12) = 28.
# Excluding Stripe compares 6 with 8. Excluding Apple Ads compares 48 with 40.
# Excluding both compares 21 with 20, even if Stripe is unavailable.
@pytest.mark.parametrize("missing, exclusions, net, delta, summary, subject_line", [
    (None, (), 33, 5, "$33, $5 above March", "Marketing net · Tue 4 Aug · $33 · $5 above March"),
    ("Meta Ads", (), 41, 5, "Partial net $41, $5 above March",
     "Marketing net · Tue 4 Aug · Partial net $41 · $5 above March"),
    ("revenue", (), None, None, "Net unavailable", "Marketing net · Tue 4 Aug · Net unavailable"),
    ("spend", (), None, None, "Net unavailable", "Marketing net · Tue 4 Aug · Net unavailable"),
    ("all", (), None, None, "Net unavailable", "Marketing net · Tue 4 Aug · Net unavailable"),
    (None, ("Web (Stripe)",), 33, -2, "$33 net · Comparable net $6, $2 below March",
     "Marketing net · Tue 4 Aug · $33 net is above March · Comparable net $6 is $2 below March"),
    ("Web (Stripe)", ("Web (Stripe)",), 6, -2, "Partial net $6 · Comparable net $6, $2 below March",
     "Marketing net · Tue 4 Aug · Partial net $6 · $2 below March"),
    (None, ("Apple Search Ads",), 33, 8, "$33 net · Comparable net $48, $8 above March",
     "Marketing net · Tue 4 Aug · $33 net is below March · Comparable net $48 is $8 above March"),
    (None, ("Web (Stripe)", "Apple Search Ads"), 33, 1,
     "$33 net · Comparable net $21, $1 above March", "Marketing net · Tue 4 Aug · $33 · $1 above March"),
    ("Web (Stripe)", ("Web (Stripe)", "Apple Search Ads"), 6, 1,
     "Partial net $6 · Comparable net $21, $1 above March",
     "Marketing net · Tue 4 Aug · Partial net $6 is below March · Comparable net $21 is $1 above March"),
    ("Meta Ads", ("Web (Stripe)",), 41, -2, "Partial net $41 · Comparable net $14, $2 below March",
     "Marketing net · Tue 4 Aug · Partial net $41 is above March · Comparable net $14 is $2 below March"),
])
def test_headline_and_comparison_across_renderers(missing, exclusions, net, delta, summary, subject_line):
    today = date(2026, 8, 4)
    report, chart = daily_report(today, missing, exclusions)
    for actual, expected in ((headline(report).net, net), (report["comparison"]["value"], delta)):
        if expected is None:
            assert isinstance(actual, Unavailable)
        else:
            assert actual == Amount(Decimal(expected))

    value = f"${net}" if net is not None else "unavailable"
    change = "unavailable" if delta is None else ("+" if delta > 0 else "-") + f"${abs(delta)}"
    label = "Partial net" if missing and net is not None else "Net"
    telegram = pnl_telegram.render(report)
    assert f"<b>{label} · {value}</b>" in telegram
    assert f"<b>vs Mar 1–4 · {change}</b>" in telegram
    assert [name for kind, name, _, _ in pnl_image._rows(report) if kind == "net"] == [label]
    rows = {kind: figure for kind, _, figure, _ in pnl_image._rows(report)}
    assert rows["net"] == value
    assert rows["comparison"] == change

    subject, html, text = pnl_email.render(report, chart, today)
    assert subject == subject_line
    assert E.open_body(f"Aug 1–4 · {summary}") in html
    assert text.splitlines()[:2] == ["Marketing net · Aug 1–4 vs Mar 1–4", summary]
    assert f'class="stat-value heading-dm">{value if net is not None else "—"}</p>' in html
    assert f'class="stat-label-dm">{label}</p>' in html
    assert 'class="stat-label-dm">vs Mar 1–4</p>' in html
    # Check both the inline light colour and the shell's dark-mode text hook.
    if delta is None:
        assert html.count('class="stat-value heading-dm">—</p>') == 1 + (net is None)
    else:
        light, dark = (E.GREEN, "badge-positive-dm") if delta > 0 else (E.RED, "badge-critical-dm")
        assert f'color:{light};" class="stat-value {dark}">{change}</p>' in html


def test_card_shows_the_full_exclusion_list_when_all_spend_is_missing():
    report, _ = daily_report(date(2026, 8, 4), "spend", ())
    with patch.object(ImageDraw.ImageDraw, "text", autospec=True,
                      side_effect=ImageDraw.ImageDraw.text) as draw:
        pnl_image.render_png(report)
    lines = []
    for call in draw.call_args_list:
        text = call.args[2]
        if text.startswith("Comparison excludes") or lines:
            lines.append(text)
            assert call.args[1][0] + call.kwargs["font"].getlength(text) <= pnl_image.WIDTH
            if text.endswith("from both periods."):
                break
    assert " ".join(lines) == (
        "Comparison excludes Apple Search Ads, Google Ads, Influencer, Meta Ads from both periods."
    )


def test_january_first_card_and_text_label_partial_december_net():
    missing = fetch_head_spend_daily(
        "https://pnl.example", "secret", "H", date(2026, 12, 31),
        pnl_today=date(2027, 1, 1), get=lambda *a, **kw: pytest.fail("wrong month"),
    )
    assert missing == Unavailable("outside PNL’s current month")
    report = {
        "month_label": "Dec 1–31",
        "revenue": {"App Store": Amount(Decimal(40))},
        "spend": {"Influencer": missing, "Google Ads": Amount(Decimal(7))},
        "warnings": [f"Influencer: {safe_reason(missing)}"],
    }
    telegram = pnl_telegram.render(report)
    assert "<b>Partial net · $33</b>" in telegram and "<b>Net · " not in telegram
    with patch.object(ImageDraw.ImageDraw, "text", autospec=True,
                      side_effect=ImageDraw.ImageDraw.text) as draw:
        pnl_image.render_png(report)
    lines = [call.args[2] for call in draw.call_args_list]
    assert "Net" not in lines and lines[lines.index("Partial net") + 1] == "$33"
    for body in (telegram, "\n".join(lines)):
        assert "Dec 1–31" in body
        assert "Influencer spend is missing for Dec 1–31." in body
        assert "Influencer: outside PNL’s current month" in body
