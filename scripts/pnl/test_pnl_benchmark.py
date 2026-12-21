import base64
import calendar
import json
import unittest
from datetime import date
from decimal import Decimal

from pnl_benchmark import (
    BenchmarkError,
    SOURCES,
    benchmark_report,
    comparison,
    decode_benchmark,
    displayed_net,
    safe_reason,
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
        report = benchmark_report(self.benchmark, date(2026, 8, 10),
                                  cutoffs={"App Store": date(2026, 8, 9)})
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

    def test_inclusive_source_windows_match_both_sides_without_shortening_other_sources(self):
        today = date(2026, 12, 5)
        cutoffs = {
            "App Store": date(2026, 12, 3), "Play Store": date(2026, 12, 2),
            "Web (Stripe)": today, "Influencer": today,
            "Google Ads": date(2026, 12, 4), "Meta Ads": date(2026, 12, 3),
            "Apple Search Ads": date(2026, 12, 4),
        }
        for day, sections in self.benchmark["days"].items():
            for amounts in sections.values():
                for source in amounts:
                    amounts[source] = Decimal(date.fromisoformat(day).day)
        # Day n contributes n dollars. The first 2, 3, 4 and 5 days sum to
        # 3, 6, 10 and 15 respectively.
        live = {
            "cutoffs": cutoffs,
            "revenue": {
                "App Store": Amount(Decimal(6)), "Play Store": Amount(Decimal(3)),
                "Web (Stripe)": Amount(Decimal(15)),
            },
            "spend": {
                "Influencer": Amount(Decimal(15)), "Google Ads": Amount(Decimal(10)),
                "Meta Ads": Amount(Decimal(6)), "Apple Search Ads": Amount(Decimal(10)),
            },
        }
        march = benchmark_report(self.benchmark, today, cutoffs=cutoffs)
        self.assertEqual(march["revenue"], live["revenue"])
        self.assertEqual(march["spend"], live["spend"])
        self.assertEqual(march["through"], 5)
        self.assertEqual(comparison(live, self.benchmark, today)["value"], Amount(Decimal(0)))


class CoverageReasonTest(unittest.TestCase):
    def test_public_wording_for_each_coverage_state(self):
        for raw, expected in {
            "App Store: malformed monetary row": "incomplete sales report",
            "Play Store: malformed monetary row": "incomplete monetary report",
            "no published ad days for one or more accounts": "no published ad days for one or more accounts",
            "missing spend rows estimated at $0": "missing spend rows estimated at $0",
            "incomplete daily spend": "incomplete daily spend",
            "App Store: no published days in the window yet": "no published days yet",
            "App Store: invalid report layout": "sales report layout changed",
            "publication more than one day behind": "publication more than one day behind",
            "no covered days yet": "no covered days yet",
            "Play Store: no covered sales days": "no complete sales days yet",
            "Play Store: no sales report": "sales report unavailable",
            "Play Store: invalid sales layout": "sales report layout changed",
            "trailing sales days excluded": "trailing sales days excluded",
            "outside PNL’s current month": "outside PNL’s current month",
            "ad account timezone unavailable": "ad account timezone unavailable",
            "no closed ad days yet": "no closed ad days yet",
            "Apple Search Ads: ad account timezone unavailable": "ad account timezone unavailable",
        }.items():
            with self.subTest(raw=raw):
                self.assertEqual(safe_reason(Unavailable(raw)), expected)
                self.assertEqual(safe_reason(Unavailable(raw + " private")), "source unavailable")


class ComparisonTest(unittest.TestCase):
    def setUp(self):
        self.benchmark = decode_benchmark(encoded())
        self.report = {
            "cutoffs": {"App Store": date(2026, 8, 9)},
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
        self.assertEqual(result["dropped"], [])

    def test_exclusions_affect_both_sides_but_leave_the_headline_whole(self):
        today = date(2026, 12, 10)
        self.report["cutoffs"]["App Store"] = today.replace(day=9)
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
        self.report["cutoffs"]["App Store"] = date(2026, 12, 9)
        self.report["revenue"]["Web (Stripe)"] = Unavailable("missing invoice")
        result = comparison(self.report, benchmark, date(2026, 12, 10))
        self.assertEqual(result["current_net"], Amount(Decimal("220")))
        self.assertEqual(result["reference_net"], Amount(Decimal("207")))
        self.assertEqual(result["value"], Amount(Decimal("13")))
        self.assertEqual(result["dropped"], [])

    def test_unavailable_apple_spend_is_removed_from_both_periods(self):
        today = date(2026, 8, 10)
        self.report["spend"]["Apple Search Ads"] = Unavailable("incomplete daily spend")
        without_apple = set(SOURCES) - {"Apple Search Ads"}
        self.report["cutoffs"] = dict.fromkeys(without_apple, today.replace(day=9))
        march = benchmark_report(self.benchmark, today, cutoffs=self.report["cutoffs"])
        current = displayed_net(self.report, without_apple)
        reference = displayed_net(march, without_apple)

        result = comparison(self.report, self.benchmark, today)
        self.assertEqual(result["value"], Amount(current.usd - reference.usd))
        self.assertEqual(result["current_net"], current)
        self.assertEqual(result["reference_net"], reference)
        self.assertEqual(result["dropped"], ["Apple Search Ads"])
        self.assertEqual(result["label"], "vs Mar 1–9")

    def test_unavailable_apple_spend_and_already_excluded_stripe(self):
        benchmark = decode_benchmark(encoded(payload(exclusions=["Web (Stripe)"])))
        self.report["revenue"]["Web (Stripe)"] = Unavailable("invoice association unavailable")
        self.report["spend"]["Apple Search Ads"] = Unavailable("incomplete daily spend")
        result = comparison(self.report, benchmark, date(2026, 8, 10))
        self.assertEqual(result["current_net"], Amount(Decimal("240")))
        self.assertEqual(result["reference_net"], Amount(Decimal("235")))
        self.assertEqual(result["value"], Amount(Decimal("5")))
        self.assertEqual(result["dropped"], ["Apple Search Ads"])

    def test_comparison_requires_at_least_one_revenue_and_one_spend_source(self):
        for section in ("revenue", "spend"):
            with self.subTest(section=section):
                report = self.report.copy()
                report[section] = dict.fromkeys(report[section], Unavailable("TimeoutError"))
                result = comparison(report, self.benchmark, date(2026, 8, 10))
                self.assertIsInstance(result["value"], Unavailable)


if __name__ == "__main__":
    unittest.main()
