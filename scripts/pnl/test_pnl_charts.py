import calendar
import io
import unittest
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from PIL import Image, ImageDraw

from pnl_charts import (
    HEIGHT,
    WIDTH,
    build_marketing_net_chart_data,
    render_cumulative_marketing_net_png,
    render_daily_marketing_net_png,
)
from pnl_money import Unavailable


def benchmark(*exclusions):
    month = date(2026, 3, 1)
    days = {}
    for offset in range(calendar.monthrange(month.year, month.month)[1]):
        day = month + timedelta(days=offset)
        days[day.isoformat()] = {
            "revenue": {
                "App Store": Decimal(day.day * 2),
                "Play Store": Decimal(day.day * 3),
            },
            "spend": {
                "Influencer": Decimal("1"),
                "Google Ads": Decimal(day.day),
                "Meta Ads": Decimal("2"),
            },
        }
        if "Web (Stripe)" not in exclusions:
            days[day.isoformat()]["revenue"]["Web (Stripe)"] = Decimal("5")
        if "Apple Search Ads" not in exclusions:
            days[day.isoformat()]["spend"]["Apple Search Ads"] = Decimal("3")
    return {"month": month, "days": days, "exclusions": frozenset(exclusions)}


def live(today):
    appstore = {}
    playstore = {}
    influencer = {}
    google = {}
    meta = {}
    for day_number in range(1, today.day + 1):
        day = today.replace(day=day_number)
        playstore[day] = Decimal(day_number * 3)
        influencer[day] = Decimal("1")
        google[day] = Decimal(day_number)
        meta[day] = Decimal("2")
        if day < today:
            appstore[day] = Decimal(day_number * 2)
    return (
        {"App Store": appstore, "Play Store": playstore,
         "Web (Stripe)": {day: Decimal("5") for day in playstore}},
        {"Influencer": influencer, "Google Ads": google, "Meta Ads": meta,
         "Apple Search Ads": {day: Decimal("3") for day in playstore}},
    )


class MarketingNetChartDataTest(unittest.TestCase):
    def test_earliest_included_cutoff_limits_both_series_and_projection_denominator(self):
        today = date(2026, 12, 5)
        for slower in ("App Store", "Play Store", "Google Ads"):
            with self.subTest(slower=slower):
                revenue, spend = live(today)
                sources = {**revenue, **spend}
                cutoffs = {name: max(days) for name, days in sources.items()}
                cutoffs["Apple Search Ads"] = date(2026, 12, 1)  # excluded
                cutoffs[slower] = date(2026, 12, 2)
                for day in list(sources[slower]):
                    if day > cutoffs[slower]:
                        del sources[slower][day]
                data = build_marketing_net_chart_data(
                    today, revenue, spend, benchmark("Apple Search Ads"), cutoffs=cutoffs
                )
                self.assertIsNone(data["warning"])
                self.assertEqual(data["through_label"], "Dec 2")
                self.assertEqual(data["current_daily"], {1: Decimal(6), 2: Decimal(10)})
                self.assertEqual(data["current_cumulative"], {1: Decimal(6), 2: Decimal(16)})
                self.assertEqual(data["benchmark_daily"], {1: Decimal(6), 2: Decimal(10)})
                self.assertEqual(data["benchmark_cumulative"], {1: Decimal(6), 2: Decimal(16)})
                self.assertEqual(data["estimate"][31], Decimal(248))  # 16 / 2 * 31

    def test_report_day_is_inclusive_and_missing_rows_inside_coverage_still_fail(self):
        today = date(2026, 12, 4)
        revenue, spend = live(today)
        cutoffs = dict.fromkeys({**revenue, **spend}, today)
        data = build_marketing_net_chart_data(today, revenue, spend, benchmark(), cutoffs=cutoffs)
        self.assertIn("2026-12-04", data["warning"])
        self.assertFalse(data["estimate"])
        revenue["App Store"][today] = Decimal(8)
        data = build_marketing_net_chart_data(today, revenue, spend, benchmark(), cutoffs=cutoffs)
        self.assertEqual(data["through_label"], "Dec 4")
        self.assertEqual(data["current_daily"][4], Decimal(15))

    def test_subtracts_all_four_spend_sources_per_complete_day(self):
        today = date(2026, 8, 4)
        data = build_marketing_net_chart_data(today, *live(today), benchmark())
        self.assertEqual(
            data["current_daily"],
            {
                1: Decimal("3"),
                2: Decimal("7"),
                3: Decimal("11"),
            },
        )
        self.assertNotIn(4, data["current_daily"])
        self.assertEqual(data["current_cumulative"][3], Decimal("21"))

    def test_march_series_is_daily_revenue_minus_daily_spend(self):
        today = date(2026, 8, 4)
        data = build_marketing_net_chart_data(today, *live(today), benchmark())
        self.assertEqual(data["benchmark_daily"][1], Decimal("3"))
        self.assertEqual(data["benchmark_daily"][3], Decimal("11"))
        self.assertEqual(data["benchmark_cumulative"][3], Decimal("21"))

    def test_estimate_projects_completed_day_average_net_to_month_end(self):
        today = date(2026, 8, 4)
        data = build_marketing_net_chart_data(today, *live(today), benchmark())
        self.assertEqual(data["estimate"][3], Decimal("21"))
        self.assertEqual(data["estimate"][31], Decimal("217"))

    def test_unavailable_spend_never_becomes_a_partial_current_series(self):
        today = date(2026, 8, 4)
        revenue, spend = live(today)
        spend["Google Ads"] = Unavailable("API down")
        data = build_marketing_net_chart_data(today, revenue, spend, benchmark())
        self.assertEqual(data["current_daily"], {})
        self.assertIn("Google Ads", data["warning"])

    def test_exclusion_applies_to_both_series_and_projection_even_if_source_failed(self):
        today = date(2026, 12, 4)
        revenue, spend = live(today)
        revenue["Web (Stripe)"] = Unavailable("down")
        data = build_marketing_net_chart_data(today, revenue, spend, benchmark("Web (Stripe)"))
        self.assertIsNone(data["warning"])
        self.assertEqual(data["current_daily"][1], Decimal("-2"))
        self.assertEqual(data["benchmark_daily"][1], Decimal("-2"))
        self.assertEqual(data["estimate"][31], Decimal("62"))

    def test_missing_included_date_blocks_series_and_estimate(self):
        today = date(2026, 12, 4)
        revenue, spend = live(today)
        del spend["Apple Search Ads"][today.replace(day=2)]
        data = build_marketing_net_chart_data(today, revenue, spend, benchmark())
        self.assertIn("2026-12-02", data["warning"])
        self.assertFalse(data["current_daily"])
        self.assertFalse(data["estimate"])


class MarketingNetChartRenderTest(unittest.TestCase):
    def setUp(self):
        today = date(2026, 8, 26)
        self.data = build_marketing_net_chart_data(today, *live(today), benchmark())

    def _assert_high_resolution_png(self, rendered):
        image = Image.open(io.BytesIO(rendered))
        self.assertEqual(image.size, (WIDTH, HEIGHT))
        self.assertGreaterEqual(image.width, 1600)

    def test_cumulative_chart_is_high_resolution_png(self):
        self._assert_high_resolution_png(
            render_cumulative_marketing_net_png(self.data)
        )

    def test_daily_chart_is_high_resolution_png(self):
        self._assert_high_resolution_png(render_daily_marketing_net_png(self.data))

    def test_both_images_name_exclusions_and_scope_the_estimate(self):
        today = date(2026, 12, 26)
        data = build_marketing_net_chart_data(
            today, *live(today), benchmark("Web (Stripe)", "Apple Search Ads")
        )
        for renderer, scope in (
            (render_daily_marketing_net_png, "Both periods exclude"),
            (render_cumulative_marketing_net_png, "Both periods and the estimate exclude"),
        ):
            with patch.object(ImageDraw.ImageDraw, "text", autospec=True,
                              side_effect=ImageDraw.ImageDraw.text) as draw:
                self._assert_high_resolution_png(renderer(data))
                self.assertIn(f"{scope} Apple Search Ads, Web (Stripe)",
                              [call.args[2] for call in draw.call_args_list])

    def test_unavailable_chart_still_renders_an_explanatory_image(self):
        today = date(2026, 8, 26)
        revenue, spend = live(today)
        spend["Meta Ads"] = Unavailable("down")
        data = build_marketing_net_chart_data(today, revenue, spend, benchmark())
        self._assert_high_resolution_png(render_cumulative_marketing_net_png(data))


if __name__ == "__main__":
    unittest.main()
