"""Model rules pinned on synthetic data.

`product-actions` is public, so nothing here is a real traffic figure, a real
search query or a real visitor id. Each case reproduces the *shape* of a case
observed on live data - the ratios the rule must separate - with invented
absolute numbers. The live regression lives in wt_backtest.py, which reads
PostHog at run time and commits no data.
"""
from __future__ import annotations

from datetime import date, timedelta
import re
import unittest

import wt_model as M


def day(d, *, visitors, pageviews, sessions=None, organic_sessions=0,
        excluded_sessions=0, excluded_pageviews=0, bot_pageviews=0):
    return {"day": d, "visitors": visitors, "pageviews": pageviews,
            "sessions": sessions if sessions is not None else visitors,
            "organic_sessions": organic_sessions,
            "excluded_sessions": excluded_sessions,
            "excluded_pageviews": excluded_pageviews,
            "bot_pageviews": bot_pageviews}


def pair(pageview_change, visitor_change, *, base_pv=10000, base_vis=4000):
    """Two rows a week apart with exactly the requested fractional changes."""
    before = date(2026, 6, 7)
    return (day(before + timedelta(days=7),
                visitors=round(base_vis * (1 + visitor_change)),
                pageviews=round(base_pv * (1 + pageview_change))),
            day(before, visitors=base_vis, pageviews=base_pv))


class Divergence(unittest.TestCase):
    def test_fires_when_pageviews_fall_while_visitors_rise(self):
        # Shape of the 13 Dec case: -26% pageviews against +14% visitors, gap 40.0.
        now, before = pair(-0.26, +0.14)
        fired, detail = M.divergence_leg(now, before)
        self.assertTrue(fired)
        self.assertAlmostEqual(detail["gap"], 0.40, places=2)

    def test_fires_on_the_smaller_real_detection(self):
        # Shape of the 12 Dec case: gap 27.2, the tightest case that must fire.
        now, before = pair(-0.096, +0.176)
        fired, detail = M.divergence_leg(now, before)
        self.assertTrue(fired)
        self.assertAlmostEqual(detail["gap"], 0.272, places=3)

    def test_quiet_day_with_opposite_signs_stays_below_the_margin(self):
        # Shape of the 9 Dec quiet day: opposite signs but gap only 20.7.
        now, before = pair(+0.067, -0.140)
        fired, detail = M.divergence_leg(now, before)
        self.assertFalse(fired)
        self.assertAlmostEqual(detail["gap"], 0.207, places=3)

    def test_margin_separates_the_quiet_day_from_the_detections(self):
        self.assertGreater(M.DIVERGENCE_MARGIN, 0.207)
        self.assertLessEqual(M.DIVERGENCE_MARGIN, 0.272)

    def test_same_direction_never_fires_however_large(self):
        now, before = pair(-0.60, -0.55)
        self.assertFalse(M.divergence_leg(now, before)[0])

    def test_missing_rows_do_not_fire(self):
        self.assertEqual(M.divergence_leg(None, None), (False, None))
        now, _ = pair(-0.3, +0.3)
        self.assertEqual(M.divergence_leg(now, day(date(2026, 6, 7), visitors=0,
                                                  pageviews=0)), (False, None))


class Range(unittest.TestCase):
    """Pages per session leaving the trailing same-weekday range, either side."""

    def series(self, recent_pps, earlier_pps, spread=0.0):
        last = date(2026, 6, 14)
        rows = [day(last, visitors=900, sessions=1000, pageviews=round(1000 * recent_pps))]
        for week in range(1, M.FLOOR_WEEKS + 1):
            value = earlier_pps + (spread if week == 1 else 0.0)
            rows.append(day(last - timedelta(days=7 * week), visitors=900, sessions=1000,
                            pageviews=round(1000 * value)))
        return rows, last

    def test_fires_below_the_minimum_less_the_margin(self):
        rows, last = self.series(2.00, 2.30)          # low bound = 2.07
        fired, detail = M.range_leg(rows, last)
        self.assertTrue(fired)
        self.assertEqual(detail["side"], "below")
        self.assertAlmostEqual(detail["low"], 2.07, places=2)

    def test_does_not_fire_just_inside_the_low_bound(self):
        rows, last = self.series(2.10, 2.30)          # low bound = 2.07
        self.assertFalse(M.range_leg(rows, last)[0])

    def test_fires_above_the_maximum_plus_the_margin(self):
        # The arriving-junk case: the divergence leg is blind to it because
        # pageviews and visitors rise together.
        rows, last = self.series(2.60, 2.30)          # high bound = 2.53
        fired, detail = M.range_leg(rows, last)
        self.assertTrue(fired)
        self.assertEqual(detail["side"], "above")
        self.assertAlmostEqual(detail["high"], 2.53, places=2)

    def test_does_not_fire_just_inside_the_high_bound(self):
        rows, last = self.series(2.50, 2.30)          # high bound = 2.53
        self.assertFalse(M.range_leg(rows, last)[0])

    def test_bounds_come_from_the_trailing_extremes_not_the_mean(self):
        rows, last = self.series(2.55, 2.30, spread=0.20)   # one week at 2.50
        detail = M.range_leg(rows, last)[1]
        self.assertAlmostEqual(detail["maximum"], 2.50, places=2)
        self.assertFalse(M.range_leg(rows, last)[0])        # high bound = 2.75

    def test_reports_insufficient_history_instead_of_firing(self):
        rows, last = self.series(1.00, 2.30)
        fired, detail = M.range_leg(rows[:-1], last)   # one weekday short
        self.assertFalse(fired)
        self.assertEqual(detail["state"], "not-enough-history")
        self.assertEqual(detail["need"], M.FLOOR_WEEKS)

    def test_pages_per_session_divides_by_sessions_not_visitors(self):
        row = day(date(2026, 6, 14), visitors=500, sessions=1000, pageviews=2000)
        self.assertAlmostEqual(M.pages_per_session(row), 2.0)


class Band(unittest.TestCase):
    def test_needs_eight_prior_changes(self):
        self.assertIsNone(M.flat_band([0.01] * (M.BAND_WEEKS - 1)))
        self.assertIsNotNone(M.flat_band([0.01, -0.02] * 4))

    def test_never_narrower_than_the_floor(self):
        self.assertAlmostEqual(M.flat_band([0.0] * M.BAND_WEEKS), M.BAND_FLOOR)

    def test_widens_with_a_noisy_site(self):
        self.assertGreater(M.flat_band([0.3, -0.3] * 4), M.BAND_FLOOR)

    def test_uses_only_the_eight_most_recent(self):
        noisy_then_calm = [0.9, -0.9] + [0.0] * M.BAND_WEEKS
        self.assertAlmostEqual(M.flat_band(noisy_then_calm), M.BAND_FLOOR)

    def test_verdicts(self):
        self.assertEqual(M.verdict(0.10, 0.05), "growing")
        self.assertEqual(M.verdict(-0.10, 0.05), "falling")
        self.assertEqual(M.verdict(0.01, 0.05), "flat")
        self.assertEqual(M.verdict(None, 0.05), "unknown")
        self.assertEqual(M.verdict(0.10, None), "unknown")


class Movers(unittest.TestCase):
    def test_both_floors_must_clear(self):
        found = M.movers({"/a": 500, "/b": 28, "/c": 10}, {"/a": 420, "/b": 2, "/c": 1})
        paths = [row["path"] for row in found["risers"]]
        self.assertIn("/b", paths)          # +26 visitors and +1300%: clears both
        self.assertNotIn("/a", paths)       # +80 visitors but only +19%: fails the percentage floor
        self.assertNotIn("/c", paths)       # +900% but only +9 visitors: fails the absolute floor

    def test_exactly_on_both_floors_counts_as_clearing_them(self):
        found = M.movers({"/edge": 100}, {"/edge": 80})   # +20 visitors, +25%
        self.assertEqual([row["path"] for row in found["risers"]], ["/edge"])

    def test_small_page_cannot_appear(self):
        found = M.movers({"/tiny": 8}, {"/tiny": 2})
        self.assertEqual(found["risers"], [])

    def test_caps_each_side_and_orders_by_size(self):
        current = {f"/up{i}": 100 + i * 10 for i in range(8)}
        previous = {f"/up{i}": 1 for i in range(8)}
        current.update({f"/down{i}": 1 for i in range(8)})
        previous.update({f"/down{i}": 100 + i * 10 for i in range(8)})
        found = M.movers(current, previous)
        self.assertEqual(len(found["risers"]), M.MOVER_LIMIT)
        self.assertEqual(len(found["fallers"]), M.MOVER_LIMIT)
        self.assertEqual(found["risers"][0]["path"], "/up7")
        self.assertEqual(found["fallers"][0]["path"], "/down7")

    def test_a_new_page_has_no_base_and_is_left_out(self):
        self.assertEqual(M.movers({"/new": 900}, {})["risers"], [])


class Windows(unittest.TestCase):
    def test_visitors_are_never_summed_across_days(self):
        rows = [day(date(2026, 6, 8) + timedelta(days=i), visitors=100, pageviews=200)
                for i in range(7)]
        totals = M._sum_window(rows, date(2026, 6, 14))
        self.assertNotIn("visitors", totals)
        self.assertEqual(totals["pageviews"], 1400)

    def test_missing_days_count_as_zero(self):
        rows = [day(date(2026, 6, 14), visitors=10, pageviews=20)]
        self.assertEqual(M._sum_window(rows, date(2026, 6, 14))["pageviews"], 20)


class Breakdown(unittest.TestCase):
    def test_known_channels_keep_their_order_then_size(self):
        current = {"Direct": {"visitors": 50}, "Organic Search": {"visitors": 500},
                   "Weird New Channel": {"visitors": 5}}
        previous = {"Direct": {"visitors": 40}, "Organic Search": {"visitors": 450}}
        rows = M.breakdown(current, previous, order=M.CHANNEL_ORDER)
        self.assertEqual([row["name"] for row in rows],
                         ["Organic Search", "Direct", "Weird New Channel"])
        self.assertAlmostEqual(rows[1]["change"], 0.25)

    def test_empty_rows_are_dropped(self):
        rows = M.breakdown({"Email": {"visitors": 0}}, {"Email": {"visitors": 0}})
        self.assertEqual(rows, [])


class Subject(unittest.TestCase):
    organic = {"visitors": 15260, "change": 0.08, "verdict": "growing"}

    def test_names_the_metric_and_the_move(self):
        line = M.subject("MarineRadar", self.organic, {"fired": False})
        self.assertEqual(line, "MarineRadar · 15,260 search visitors · +8% in 7 days")

    def test_states_the_figure_the_verdict_uses_not_a_derived_daily_rate(self):
        # It used to divide the 7-day unique count by 7 and call it "/day". That
        # number is below every column the chart draws, because weekly uniques
        # count a returning person once, so the two would have contradicted
        # each other in the same email.
        line = M.subject("MarineRadar", self.organic, {"fired": False})
        self.assertIn("15,260", line)
        self.assertNotIn("/day", line)
        self.assertNotIn(f'{self.organic["visitors"] / 7:,.0f}', line)

    def test_marks_a_guarded_day(self):
        line = M.subject("MarineRadar", self.organic, {"fired": True})
        self.assertTrue(line.startswith("⚠ "))

    def test_test_sends_are_labelled(self):
        line = M.subject("MarineRadar", self.organic, {"fired": False}, test_number=3)
        self.assertTrue(line.startswith("[Test 3] "))

    def test_no_base_is_said_not_guessed(self):
        line = M.subject("MarineRadar", {"visitors": 0, "change": None,
                                         "verdict": "unknown"}, {"fired": False})
        self.assertIn("no base", line)


if __name__ == "__main__":
    unittest.main()


class Paths(unittest.TestCase):
    TYPES = {"Vessels": ["vessel", "vessels"], "Ports": ["port"], "Hub": ["hub"]}
    ROOTS = ["vessel", "vessels", "port"]

    def test_locale_prefix_is_stripped(self):
        self.assertEqual(M.segments("/ar/vessel/x"), ["vessel", "x"])
        self.assertEqual(M.segments("/vessel/x"), ["vessel", "x"])
        self.assertEqual(M.segments("/pt-br/port/lisbon"), ["port", "lisbon"])

    def test_a_two_letter_section_that_is_not_a_locale_survives(self):
        # Guard against eating a real section that happens to be two letters.
        self.assertEqual(M.segments("/hub/ais")[0], "hub")

    def test_classify_names_the_type_or_says_other(self):
        self.assertEqual(M.classify("/vessel/mmsi-1/x", self.TYPES), "Vessels")
        self.assertEqual(M.classify("/tr/hub", self.TYPES), "Hub")
        self.assertEqual(M.classify("/", self.TYPES), "Home")
        self.assertEqual(M.classify("/brand-new-section/x", self.TYPES), "Other")

    def test_entity_detail_is_one_ships_page_not_the_listing(self):
        self.assertTrue(M.is_entity_detail("/vessel/mmsi-636016321/tyndall", self.ROOTS))
        self.assertTrue(M.is_entity_detail("/ar/port/rotterdam", self.ROOTS))
        self.assertFalse(M.is_entity_detail("/vessel", self.ROOTS))          # the listing
        self.assertFalse(M.is_entity_detail("/vessel-directory", self.ROOTS))
        self.assertFalse(M.is_entity_detail("/hub/ais", self.ROOTS))
        self.assertFalse(M.is_entity_detail("/vessel/x", []))                # no roots configured

    def test_movers_can_skip_entity_detail_pages(self):
        current = {"/vessel/mmsi-1/a": 10, "/container-tracking": 200}
        previous = {"/vessel/mmsi-1/a": 200, "/container-tracking": 10}
        skip = lambda p: M.is_entity_detail(p, self.ROOTS)
        plain = M.movers(current, previous)
        filtered = M.movers(current, previous, skip=skip)
        self.assertEqual(len(plain["fallers"]), 1)
        self.assertEqual(filtered["fallers"], [])
        self.assertEqual([r["path"] for r in filtered["risers"]], ["/container-tracking"])


class ContentSection(unittest.TestCase):
    """A site with no declared page types gets no page-type section at all."""

    FACTS = {
        "daily": [day(date(2026, 6, 8) + timedelta(days=i), visitors=100,
                      sessions=110, pageviews=250) for i in range(14)],
        "windows": {"visitors": {"current": 700, "previous": 690},
                    "organic_visitors": {"current": 400, "previous": 390}},
        "weekly_organic_changes": [0.01] * 8,
        "channels": {"current": {"Organic Search": {"visitors": 400}}, "previous": {}},
        "content": {"current": {"Home": {"visitors": 300}, "Other": {"visitors": 200}},
                    "previous": {}},
        "movers": {"current": {}, "previous": {}},
        "gsc": None,
    }

    def build(self, site):
        return M.build_model(date(2026, 6, 22), site=site, facts=self.FACTS)

    def test_absent_when_the_registry_names_no_types(self):
        model = self.build({"key": "travel", "name": "T", "host": "t.com"})
        self.assertEqual(model["content"], [])

    def test_present_when_it_does(self):
        model = self.build({"key": "marine", "name": "M", "host": "m.com",
                            "content_types": {"Vessels": ["vessel"]}})
        self.assertTrue(model["content"])

    def test_a_missing_search_console_is_disclosed_not_hidden(self):
        model = self.build({"key": "travel", "name": "T", "host": "t.com"})
        self.assertEqual(model["gsc"]["state"], "missing")
        self.assertIn("gsc_missing", [s["id"] for s in model["statements"]])


class ContentGrouping(unittest.TestCase):
    """The SQL that groups by content type must mean what ``classify`` means.

    They are two implementations of one rule, in two languages, and the reason
    the SQL exists at all is that grouping by path and summing in Python counted
    a person once per page they landed on.
    """

    TYPES = {"Vessels": ["/vessel", "/vessel-directory", "/vessels"],
             "Ports": ["/port", "/ports"], "Hub": ["/hub"], "Flags": ["/flag"],
             "Lighthouses": ["/lighthouse", "/lighthouses"], "Trends": ["/trends"]}

    PATHS = ["/", "/vessel/ever-given", "/vessels", "/vessel-directory/a",
             "/port/rotterdam", "/ports", "/hub/x", "/flag/pa", "/lighthouse/y",
             "/trends/jam", "/ar/vessel/ever-given", "/en-gb/port/rotterdam",
             "/tr/hub/x", "/something-new/z", "/ru/", "/vesselish/z"]

    def sql_arm(self, path):
        """What the generated CASE would answer, evaluated in Python."""
        import wt_fetch as F
        parts = [p for p in path.split("/") if p]
        head = parts[0] if parts else ""
        if parts and re.fullmatch(F.SQL_LOCALE.strip("^$"), head):
            head = parts[1] if len(parts) > 1 else ""
        if head == "":
            return "Home"
        for name, prefixes in self.TYPES.items():
            if head in {p.strip("/") for p in prefixes}:
                return name
        return "Other"

    def test_the_sql_and_the_classifier_agree(self):
        for path in self.PATHS:
            self.assertEqual(self.sql_arm(path), M.classify(path, self.TYPES),
                             f"the SQL and classify() disagree on {path}")

    def test_the_locale_patterns_match(self):
        import wt_fetch as F
        self.assertEqual(F.SQL_LOCALE, M.LOCALE.pattern)

    def test_every_configured_prefix_reaches_the_sql(self):
        import wt_fetch as F
        sql = F.content_case(self.TYPES)
        for name, prefixes in self.TYPES.items():
            self.assertIn(f"THEN '{name}'", sql)
            for prefix in prefixes:
                self.assertIn(f"'{prefix.strip('/')}'", sql)

    def test_an_unknown_section_lands_in_other_rather_than_vanishing(self):
        import wt_fetch as F
        self.assertIn("ELSE 'Other' END", F.content_case(self.TYPES))
        self.assertEqual(self.sql_arm("/something-new/z"), "Other")


class ApprovedStatements(unittest.TestCase):
    """The read is the email's first line, so it may not oversell."""

    @staticmethod
    def model(movers):
        return {"organic": {"visitors": 100, "change": 0.0, "verdict": "flat"},
                "guard": {"divergence": {"fired": False}, "range": {"fired": False}},
                "movers": movers, "gsc": None}

    def texts(self, movers):
        return [s["text"] for s in M.approved_statements(self.model(movers))]

    def test_the_mover_sentences_claim_only_what_the_floors_guarantee(self):
        # A mover clears MOVER_MIN_VISITORS and MOVER_MIN_CHANGE, so a page can
        # qualify while barely past the absolute floor. "a lot" was false of
        # those; the only size true of every mover is MOVER_MIN_CHANGE.
        found = M.movers({"/down": 60, "/up": 100}, {"/down": 83, "/up": 70})
        self.assertTrue(found["fallers"] and found["risers"])
        said = " ".join(self.texts(found))
        self.assertNotIn("a lot", said)
        self.assertIn("a quarter or more", said)
        share = int(round(M.MOVER_MIN_CHANGE * 100))
        self.assertEqual(share, 25, "the wording says a quarter; the floor must agree")
        for row in found["fallers"] + found["risers"]:
            self.assertGreaterEqual(abs(row["change"]), M.MOVER_MIN_CHANGE)

    def test_a_quiet_week_says_nothing_about_pages(self):
        said = " ".join(self.texts({"risers": [], "fallers": []}))
        self.assertNotIn("landing pages", said)
