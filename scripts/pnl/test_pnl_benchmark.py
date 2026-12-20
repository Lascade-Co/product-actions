import base64
import calendar
import json
import unittest
from datetime import date
from decimal import Decimal

from pnl_benchmark import (
    BenchmarkError,
    benchmark_report,
    comparison,
    decode_benchmark,
    displayed_net,
)
from pnl_money import Amount, Unavailable


def payload(month="2026-03", exclusions=()):
    year, number = (int(part) for part in month.split("-"))
    revenue = {"App Store": "10.25", "Play Store": "20.25", "Web (Stripe)": "4.25"}
    spend = {"Influencer": "1", "Google Ads": "2", "Meta Ads": "3", "Apple Search Ads": "2.75"}
    for name in exclusions:
        (revenue if name in revenue else spend).pop(name)
    days = {}
    for day in range(1, calendar.monthrange(year, number)[1] + 1):
        key = f"{month}-{day:02d}"
        days[key] = [*revenue.values(), *spend.values()]
    return {
        "schema_version": 2,
        "month": month,
        "currency": "USD",
        "categories": {"revenue": list(revenue), "spend": list(spend)},
        "exclusions": list(exclusions),
        "days": days,
    }


def encoded(value=None):
    raw = json.dumps(value or payload(), separators=(",", ":")).encode()
    return base64.b64encode(raw).decode()


class DecodeBenchmarkTest(unittest.TestCase):
    def test_decodes_money_as_decimal(self):
        result = decode_benchmark(encoded())
        self.assertEqual(
            result["days"]["2026-03-01"]["revenue"]["App Store"],
            Decimal("10.25"),
        )

    def test_requires_every_calendar_day(self):
        value = payload()
        del value["days"]["2026-03-17"]
        with self.assertRaisesRegex(BenchmarkError, "missing 2026-03-17"):
            decode_benchmark(encoded(value))

    def test_requires_exact_source_names(self):
        value = payload()
        value["categories"]["spend"][-1] = "Facebook"
        with self.assertRaisesRegex(BenchmarkError, "exact revenue and spend source order"):
            decode_benchmark(encoded(value))

    def test_runtime_rejects_v1(self):
        value = payload(exclusions=("Apple Search Ads", "Web (Stripe)"))
        del value["exclusions"]
        value["schema_version"] = 1
        with self.assertRaisesRegex(BenchmarkError, "schema_version must be 2"):
            decode_benchmark(encoded(value))

    def test_exclusions_are_explicit_and_restricted_to_the_two_new_series(self):
        value = payload()
        del value["exclusions"]
        with self.assertRaisesRegex(BenchmarkError, "exclusions"):
            decode_benchmark(encoded(value))
        for names in (None, "Web (Stripe)", ["App Store"], ["Typo"], ["Web (Stripe)"] * 2):
            with self.subTest(names=names), self.assertRaisesRegex(BenchmarkError, "exclusions"):
                decode_benchmark(encoded(dict(value, exclusions=names)))

    def test_exclusion_must_agree_with_categories_and_day_width(self):
        value = payload()
        value["exclusions"] = ["Apple Search Ads"]
        with self.assertRaisesRegex(BenchmarkError, "categories"):
            decode_benchmark(encoded(value))
        value["categories"]["spend"].pop()
        with self.assertRaisesRegex(BenchmarkError, "exactly 6 values"):
            decode_benchmark(encoded(value))

    def test_refuses_json_numbers_for_money(self):
        value = payload()
        value["days"]["2026-03-01"][0] = 10
        with self.assertRaisesRegex(BenchmarkError, "decimal string"):
            decode_benchmark(encoded(value))

    def test_refuses_invalid_base64_without_echoing_it(self):
        with self.assertRaisesRegex(BenchmarkError, "base64-encoded"):
            decode_benchmark("not a secret")


class BenchmarkReportTest(unittest.TestCase):
    def setUp(self):
        self.benchmark = decode_benchmark(encoded())

    def test_mirrors_live_source_windows(self):
        report = benchmark_report(self.benchmark, date(2026, 8, 10))
        self.assertEqual(report["revenue"]["App Store"], Amount(Decimal("92.25")))
        self.assertEqual(report["revenue"]["Play Store"], Amount(Decimal("202.50")))
        self.assertEqual(report["revenue"]["Web (Stripe)"], Amount(Decimal("42.50")))
        self.assertEqual(report["spend"]["Google Ads"], Amount(Decimal("20")))
        self.assertEqual(report["spend"]["Apple Search Ads"], Amount(Decimal("27.50")))
        self.assertEqual(report["through"], 10)

    def test_months_longer_than_benchmark_cap_at_its_last_day(self):
        feb = decode_benchmark(encoded(payload("2026-02")))
        report = benchmark_report(feb, date(2026, 8, 31))
        self.assertEqual(report["through"], 28)


class ComparisonTest(unittest.TestCase):
    def setUp(self):
        self.benchmark = decode_benchmark(encoded())
        self.report = {
            "revenue": {
                "App Store": Amount(Decimal("100")),
                "Play Store": Amount(Decimal("200")),
                "Web (Stripe)": Amount(Decimal("50")),
            },
            "spend": {
                "Influencer": Amount(Decimal("10")),
                "Google Ads": Amount(Decimal("20")),
                "Meta Ads": Amount(Decimal("30")),
                "Apple Search Ads": Amount(Decimal("20")),
            },
        }

    def test_returns_signed_difference_from_same_day_in_march(self):
        result = comparison(self.report, self.benchmark, date(2026, 8, 10))
        # Current: 350 - 80 = 270. Benchmark: 92 + 203 + 43 - 60 - 28 = 250.
        self.assertEqual(result["current_net"], Amount(Decimal("270")))
        self.assertEqual(result["reference_net"], Amount(Decimal("250")))
        self.assertEqual(result["value"], Amount(Decimal("20")))
        self.assertEqual(result["label"], "vs Mar 1–10")

    def test_exclusions_affect_both_sides_but_leave_the_headline_whole(self):
        today = date(2026, 12, 10)
        for exclusions, current, reference, difference in (
            (["Web (Stripe)"], "220", "207", "13"),
            (["Apple Search Ads"], "290", "278", "12"),
            (["Web (Stripe)", "Apple Search Ads"], "240", "235", "5"),
        ):
            with self.subTest(exclusions=exclusions):
                benchmark = decode_benchmark(encoded(payload(exclusions=exclusions)))
                self.assertEqual(benchmark["exclusions"], set(exclusions))
                result = comparison(self.report, benchmark, today)
                self.assertEqual(result["current_net"], Amount(Decimal(current)))
                self.assertEqual(result["reference_net"], Amount(Decimal(reference)))
                self.assertEqual(result["value"], Amount(Decimal(difference)))
                self.assertEqual(displayed_net(self.report), Amount(Decimal("270")))

    def test_excluded_unavailable_source_does_not_block_comparison(self):
        benchmark = decode_benchmark(encoded(payload(exclusions=["Web (Stripe)"])))
        self.report["revenue"]["Web (Stripe)"] = Unavailable("missing invoice")
        result = comparison(self.report, benchmark, date(2026, 12, 10))
        self.assertEqual(result["current_net"], Amount(Decimal("220")))
        self.assertEqual(result["reference_net"], Amount(Decimal("207")))
        self.assertEqual(result["value"], Amount(Decimal("13")))

    def test_incomplete_current_report_refuses_comparison(self):
        self.report["spend"]["Meta Ads"] = Unavailable("expired")
        result = comparison(self.report, self.benchmark, date(2026, 8, 10))
        self.assertEqual(result["current_net"], Unavailable("comparison requires Meta Ads"))
        self.assertEqual(result["reference_net"], Amount(Decimal("250")))
        self.assertIsInstance(result["value"], Unavailable)


if __name__ == "__main__":
    unittest.main()
