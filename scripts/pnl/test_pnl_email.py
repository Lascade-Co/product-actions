"""Synthetic daily data only. No actual revenue or spend in this repository."""
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest
from PIL import ImageDraw

import email_shell as E
import pnl_image
import pnl_telegram
from marketing_net import build_report
from pnl_charts import build_marketing_net_chart_data
from pnl_email import render
from pnl_money import Amount, Unavailable
from test_pnl_charts import benchmark, live


def fixture(today, *, extra_sales=0, extra_spend=0, extra_march_sales=0, exclusions=(), ends=None):
    revenue, spend = live(today)
    revenue["Play Store"][today] += Decimal(extra_sales)
    spend["Meta Ads"][today.replace(day=1)] += Decimal(extra_spend)
    for label, day in (ends or {}).items():
        rows = {**revenue, **spend}[label]
        for key in list(rows):
            if key.day > day:
                del rows[key]
    cutoffs = {label: max(rows) for label, rows in {**revenue, **spend}.items()}
    reference = benchmark(*exclusions)
    reference["days"]["2026-03-01"]["revenue"]["Play Store"] += Decimal(extra_march_sales)

    def total(daily):
        return lambda: Amount(sum(daily.values()))

    sources = {
        "appstore": total(revenue["App Store"]),
        "playstore": total(revenue["Play Store"]),
        "stripe": total(revenue["Web (Stripe)"]),
        "influencer": total(spend["Influencer"]),
        "google": total(spend["Google Ads"]),
        "meta": total(spend["Meta Ads"]),
        "apple": total(spend["Apple Search Ads"]),
    }
    report = build_report({"benchmark": reference}, today, sources, cutoffs=cutoffs,
                          apple_scope_daily={today: Decimal("0.75")})
    return report, build_marketing_net_chart_data(today, revenue, spend, reference, cutoffs=cutoffs)


# Through Aug 4, (12 + 30 + 20) revenue less (4 + 10 + 8 + 12) spend
# matches the synthetic March net of 28 before the specified changes.
@pytest.mark.parametrize("sales, spend, expected", [
    (0, 5, "$23 · $5 below March"),
    (1000, 0, "$1,028 · $1,000 above March"),
    (0, 0, "$28 · level with March"),
    (0, 38, "-$10 · $38 below March"),
])
def test_subject(sales, spend, expected):
    today = date(2026, 8, 4)
    report, data = fixture(today, extra_sales=sales, extra_spend=spend)
    subject, _, _ = render(report, data, today)
    assert subject == f"Marketing net · Tue 4 Aug · {expected}"
    assert len(subject) <= 60


def test_phone_subject_with_exclusions_uses_the_comparable_difference():
    today = date(2026, 8, 4)
    # A five-digit net and four-digit difference. Both totals fall below
    # March, but only the comparable total gives the correct difference.
    report, data = fixture(today, extra_sales=12000, extra_march_sales=15000,
                           exclusions=("Web (Stripe)", "Apple Search Ads"))
    subject, html, text = render(report, data, today)
    assert subject == "Marketing net · Tue 4 Aug · $12,028 · $3,000 below March"
    assert len(subject) == 56
    assert len(subject) <= 60
    summary = "$12,028 net · Comparable net $12,020, $3,000 below March"
    assert E.open_body(f"Aug 1–4 · {summary}") in html
    assert summary in text.splitlines()


def test_large_amounts_preserve_the_exact_basis_and_difference():
    today = date(2026, 8, 4)
    report, data = fixture(today, extra_sales=120000, extra_march_sales=150001,
                           exclusions=("Web (Stripe)", "Apple Search Ads"))
    subject, html, text = render(report, data, today)
    assert subject == "Marketing net · Tue 4 Aug · $120,028 · $30,001 below March"
    assert len(subject) <= 60
    summary = "$120,028 net · Comparable net $120,020, $30,001 below March"
    assert E.open_body(f"Aug 1–4 · {summary}") in html
    assert summary in text.splitlines()


@pytest.mark.parametrize("march_extra, expected", [
    (0, "level with March"),  # Only the comparable amount is level.
    (-5, "$5 above March"),   # Both are above March.
    (8, "$8 below March"),    # Only the headline equals March.
    (10, "$10 below March"),  # Both are below March.
])
def test_subject_attributes_the_delta_to_the_comparable_basis(march_extra, expected):
    today = date(2026, 8, 4)
    report, data = fixture(today, extra_march_sales=march_extra,
                           exclusions=("Web (Stripe)", "Apple Search Ads"))
    # $28 minus $20 of Stripe revenue plus $12 of excluded ad spend = $20.
    assert report["comparison"]["current_net"] == Amount(Decimal(20))
    subject, html, text = render(report, data, today)
    assert subject == f"Marketing net · Tue 4 Aug · $28 · {expected}"
    assert len(subject) <= 60
    summary = f"$28 net · Comparable net $20, {expected}"
    assert E.open_body(f"Aug 1–4 · {summary}") in html
    assert summary in text.splitlines()


def test_straddle_subject_names_both_directions_even_when_long():
    today = date(2026, 8, 4)
    report, data = fixture(today, extra_march_sales=3,
                           exclusions=("Web (Stripe)", "Apple Search Ads"))
    assert report["comparison"]["current_net"] == Amount(Decimal(20))
    assert report["comparison"]["reference_net"] == Amount(Decimal(23))
    subject, html, text = render(report, data, today)
    assert subject == ("Marketing net · Tue 4 Aug · $28 net is above March · "
                       "Comparable net $20 is $3 below March")
    assert len(subject) > 60
    summary = "$28 net · Comparable net $20, $3 below March"
    assert E.open_body(f"Aug 1–4 · {summary}") in html
    assert summary in text.splitlines()


def test_layout_notes_and_warnings_in_both_parts():
    today = date(2026, 8, 4)
    report, data = fixture(today, exclusions=("Web (Stripe)", "Apple Search Ads"))
    report["warnings"] = ["A & B <check>"]
    _, html, text = render(report, data, today)

    parts = [
        E.masthead("Aug 1–4", "Marketing net"),
        E.stat_grid([("$28", "Net", E.INK), ("$0", "vs Mar 1–4", E.INK)]),
        "Cumulative net through Aug 3",
        E.table(["Revenue", "USD"], [
            ("App Store", "$12"), ("Play Store", "$30"), ("Web (Stripe)", "$20"),
            ("Total", "$62"),
        ], aligns=["left", "right"]),
        E.table(["Spend", "USD"], [
            ("Influencer", "$4"), ("Google Ads", "$10"), ("Meta Ads", "$8"),
            ("Apple Search Ads", "$12"), ("Total", "$34"),
        ], aligns=["left", "right"]),
        "Comparison excludes Apple Search Ads, Web (Stripe) from both periods.",
        "Apple Ads includes $0.75 for app 6504743785 outside Metrics.",
        "App Store through Aug 3. Play Store through Aug 4.",
        "Play Store revenue is an estimate",
        E.callout("warning", "Warnings", "A & B <check>"),
    ]
    positions = [html.index(part) for part in parts]
    assert positions == sorted(positions)
    assert "<check>" not in html
    assert "A & B <check>" in text
    for note in parts[5:9]:
        assert note in text
    for source in (*report["revenue"], *report["spend"]):
        assert source in text
    assert "Total: $62" in text and "Total: $34" in text


def test_report_dates_agree_across_email_telegram_and_card():
    today = date(2026, 12, 15)
    report, data = fixture(today, ends={"Play Store": 13, "Google Ads": 14, "Meta Ads": 14})
    _, html, text = render(report, data, today)
    telegram = pnl_telegram.render(report)
    with patch.object(ImageDraw.ImageDraw, "text", autospec=True,
                      side_effect=ImageDraw.ImageDraw.text) as draw:
        pnl_image.render_png(report)
    lines = [call.args[2] for call in draw.call_args_list]
    for body in (html, text, telegram, "\n".join(lines)):
        assert "Other sources through today" not in body
        for note in (
            "App Store through Dec 14.", "Play Store through Dec 13.",
            "Web (Stripe) through Dec 15.", "Influencer through Dec 15.",
            "Google Ads through Dec 14.", "Meta Ads through Dec 14.",
            "Apple Search Ads through Dec 15.",
            "Play Store gives no completion signal. We omit its latest sales day.",
        ):
            assert note in body
    for body in (html, text):
        assert "Cumulative net through Dec 13" in body
        assert "Mar 2026 through day 13" in body
    for call in draw.call_args_list:
        if "through" in call.args[2] or "completion signal" in call.args[2]:
            assert call.kwargs["font"].getlength(call.args[2]) <= pnl_image.WIDTH - 2 * pnl_image.PAD


def test_sources_come_from_the_report_and_are_escaped():
    today = date(2026, 8, 4)
    report, data = fixture(today)
    report["revenue"]["A & B <shop>"] = Unavailable("private detail")
    _, html, text = render(report, data, today)
    assert "A &amp; B &lt;shop&gt;" in html
    assert "A & B <shop>: unavailable" in text
    assert "private detail" not in html + text


def test_month_end_with_negative_days_and_warnings_fits_gmail():
    today = date(2026, 8, 31)
    report, data = fixture(today, extra_spend=400, exclusions=("Web (Stripe)", "Apple Search Ads"))
    report["warnings"] = ["USD exchange rates unavailable for one or more currencies"]
    _, html, _ = render(report, data, today)
    assert len(data["current_cumulative"]) == 30
    assert html.count(f'bgcolor="{E.GREEN}"') >= 30
    size = len(html.encode("utf-8"))
    assert size < 92 * 1024, f"{size} bytes, Gmail clips around 102 KB"
