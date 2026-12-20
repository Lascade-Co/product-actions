"""The chart's geometry and wording. Synthetic numbers only: this repo is public."""
import unittest
from datetime import date, timedelta

import wt_chart as K
import wt_model as M


class Geometry(unittest.TestCase):
    def test_every_column_sums_to_the_plot_height(self):
        # If it does not, one column is taller than the others and the whole
        # chart reads as a different shape than the data.
        for value in (0, 1, 37, 500, 1000):
            for mark in (None, 0, 1, 900, 1000):
                span = K.line_spans([mark], 1000)[0]
                segments = K.column(value, span, 1000)
                self.assertEqual(sum(n for _, n in segments), K.HEIGHT,
                                 f"value={value} mark={mark}")

    def test_a_mark_is_drawn_over_the_bar_not_beside_it(self):
        # The reference draws the line across the plot area, and so do we: a
        # mark inside a full-height bar must still be a mark, which is only
        # legible because the bar is near-black. test_wt_render checks that
        # contrast; here we check the geometry puts it there at all.
        segments = K.column(1000, (40, 43), 1000)       # a full-height bar
        kinds = [k for k, _ in segments]
        self.assertEqual(kinds, ["bar", "mark", "bar"])
        self.assertEqual(sum(px for _, px in segments), K.HEIGHT)

    def test_a_day_still_being_counted_is_drawn_apart(self):
        kinds = [k for k, _ in K.column(500, None, 1000, partial=True)]
        self.assertIn("part", kinds)
        self.assertNotIn("bar", kinds)

    def test_a_day_still_being_counted_carries_no_mark(self):
        # Its grey is only 1.5:1 against the green, so a mark there would be
        # invisible; and Google has not finalised today in any case.
        kinds = [k for k, _ in K.column(500, (10, 13), 1000, partial=True)]
        self.assertNotIn("mark", kinds)

    def test_the_line_joins_up_across_the_columns(self):
        # The whole point of a line rather than dashes: each column's stroke
        # must meet its neighbour's, so the two read as one line.
        spans = K.line_spans([100, 300, 200, 50, 500], 500)
        for a, b in zip(spans, spans[1:]):
            self.assertTrue(a[0] <= b[1] and b[0] <= a[1],
                            f"the line breaks between {a} and {b}")

    def test_a_day_google_has_not_finalised_breaks_the_line(self):
        # Drawing through the gap would invent a reading for an unmeasured day.
        spans = K.line_spans([100, None, 300], 500)
        self.assertIsNone(spans[1])
        self.assertIsNotNone(spans[0])
        self.assertIsNotNone(spans[2])

    def test_an_all_zero_series_does_not_divide_by_zero(self):
        self.assertEqual(K.scale([0, 0, None]), 1)
        self.assertEqual(K.column(0, None, 1), [("gap", K.HEIGHT)])

    def test_a_mark_at_either_extreme_stays_inside_the_chart(self):
        self.assertEqual(K.mark_offset(1000, 1000, K.HEIGHT), 0)
        self.assertEqual(K.mark_offset(0, 1000, K.HEIGHT), K.HEIGHT - K.MARK)
        self.assertIsNone(K.mark_offset(None, 1000, K.HEIGHT))

    def test_all_negative_series_start_at_the_top_and_share_the_line_minimum(self):
        bars, marks = [-4, -6], [-8, -12]
        top, bottom = K.shared_scale(bars, marks)
        self.assertEqual((top, bottom), (0, -12))
        self.assertEqual(K.baseline(top, bottom), 0)
        # 96 px / 12 = 8 px per unit, even though the largest bar is only 6.
        spans = K.line_spans(marks, top, bottom=bottom)
        self.assertEqual(spans, [(64, 81), (79, 96)])
        self.assertEqual(K.column(-4, spans[0], top, bottom=bottom),
                         [("bar", 32), ("gap", 32), ("mark", 17), ("gap", 15)])
        self.assertEqual(K.column(-6, spans[1], top, bottom=bottom),
                         [("bar", 48), ("gap", 31), ("mark", 17)])

    def test_crossing_zero_uses_one_baseline_and_one_scale_for_both_signs(self):
        bars, marks = [-4, 0, 2], [-2, 0, 8]
        top, bottom = K.shared_scale(bars, marks)
        self.assertEqual((top, bottom), (8, -4))
        self.assertEqual(K.baseline(top, bottom), 64)
        self.assertEqual([K.column(v, None, top, bottom=bottom) for v in bars], [
            [("gap", 64), ("bar", 32)],
            [("gap", 96)],
            [("gap", 48), ("bar", 16), ("gap", 32)],
        ])
        spans = K.line_spans(marks, top, bottom=bottom)
        self.assertEqual(spans, [(72, 82), (32, 74), (0, 34)])
        for value, span in zip(bars, spans):
            segments = K.column(value, span, top, bottom=bottom)
            self.assertEqual(sum(px for _, px in segments), K.HEIGHT)
            self.assertIn(("mark", span[1] - span[0]), segments)

    def test_a_small_loss_still_has_a_band_below_zero(self):
        self.assertEqual(K.baseline(1000, -1), K.HEIGHT - K.MIN_BAR)
        self.assertEqual(K.column(-1, None, 1000, bottom=-1),
                         [("gap", K.HEIGHT - K.MIN_BAR), ("bar", K.MIN_BAR)])

    def test_the_window_is_built_from_dates_not_from_the_rows_returned(self):
        days = K.window(date(2026, 12, 13))
        self.assertEqual(len(days), K.DAYS)
        self.assertEqual(days[-1], date(2026, 12, 13))
        self.assertEqual(days[0], date(2026, 12, 13) - timedelta(days=K.DAYS - 1))

    def test_a_day_the_source_never_reported_leaves_a_gap_in_its_own_place(self):
        days = K.window(date(2026, 12, 13))
        rows = {d: {"v": 10} for d in days}
        del rows[days[5]]
        got = K.series(days, rows, "v")
        self.assertIsNone(got[5])
        self.assertEqual(got[4], 10)
        self.assertEqual(got[6], 10)       # not shifted left


def model_with(daily_rows, gsc=None, last=date(2026, 12, 13)):
    return M.charts([{**r, "day": r["day"]} for r in daily_rows], last, gsc)


class Series(unittest.TestCase):
    def rows(self, last=date(2026, 12, 13), n=40):
        return [{"day": last - timedelta(days=i), "visitors": 100 + i,
                 "organic_visitors": 60 + i} for i in range(n)]

    def test_the_two_series_keep_their_own_scales(self):
        charts = model_with(self.rows())
        self.assertNotEqual(charts["search"]["top"], charts["everyone"]["top"])
        self.assertEqual(charts["everyone"]["top"], max(
            v for v in charts["everyone"]["values"] if v))

    def test_the_marks_stop_where_search_console_stops(self):
        last = date(2026, 12, 13)
        gsc = {"daily": [{"day": last - timedelta(days=i + 2), "clicks": 5,
                          "impressions": 1000 + i} for i in range(20)]}
        charts = model_with(self.rows(), gsc)
        self.assertEqual(charts["search"]["marks_end"], last - timedelta(days=2))
        self.assertIsNone(charts["search"]["marks"][-1])
        self.assertIsNone(charts["search"]["marks"][-2])
        self.assertIsNotNone(charts["search"]["marks"][-3])

    def test_no_search_console_means_no_marks_and_no_crash(self):
        charts = model_with(self.rows(), None)
        self.assertTrue(all(m is None for m in charts["search"]["marks"]))
        self.assertIsNone(charts["search"]["marks_end"])

    def test_the_second_chart_never_carries_marks(self):
        last = date(2026, 12, 13)
        gsc = {"daily": [{"day": last, "clicks": 1, "impressions": 9}]}
        self.assertTrue(all(m is None for m in model_with(self.rows(), gsc)["everyone"]["marks"]))


class Sentence(unittest.TestCase):
    def test_a_small_rise_inside_the_flat_band_is_called_flat(self):
        # Reading direction off the rounded percentage would call this "up 2%"
        # while the verdict beside it said flat.
        said = M.sentence("Search visitors", 41500, 0.026, "flat")
        self.assertIn("about the same", said)
        self.assertNotIn("up", said)

    def test_it_states_the_number_it_was_given(self):
        self.assertIn("41,500", M.sentence("Search visitors", 41500, 0.4, "growing"))

    def test_growing_and_falling_read_plainly(self):
        self.assertIn("up 40%", M.sentence("x", 10, 0.4, "growing"))
        self.assertIn("down 40%", M.sentence("x", 10, -0.4, "falling"))

    def test_no_earlier_week_is_said_not_guessed(self):
        said = M.sentence("x", 10, None, "unknown")
        self.assertIn("No earlier week", said)

    def test_thin_history_is_disclosed_rather_than_called(self):
        self.assertIn("not enough history", M.sentence("x", 10, 0.4, "unknown"))


class GuardWording(unittest.TestCase):
    """Each leg may say only what that leg observed."""

    def statements(self, divergence, ranged):
        model = {"organic": {"verdict": "flat"},
                 "guard": {"fired": divergence or ranged,
                           "divergence": {"fired": divergence},
                           "range": {"fired": ranged}},
                 "movers": {"fallers": [], "risers": []},
                 "gsc": {"state": "missing", "reason": "not-configured"}}
        return {s["id"]: s["text"] for s in M.approved_statements(model)}

    def test_the_range_leg_alone_never_claims_a_divergence(self):
        # The range leg fires on pages per session alone. It also fires when
        # pageviews and visitors both rise, where "opposite directions" is false.
        said = self.statements(False, True)
        self.assertIn("guard_range", said)
        self.assertNotIn("guard_divergence", said)
        self.assertNotIn("opposite", said["guard_range"])

    def test_the_divergence_leg_may_say_opposite_directions(self):
        said = self.statements(True, False)
        self.assertIn("opposite directions", said["guard_divergence"])

    def test_a_quiet_guard_says_nothing_about_pageviews(self):
        said = self.statements(False, False)
        self.assertNotIn("guard_range", said)
        self.assertNotIn("guard_divergence", said)

    def test_no_guard_sentence_names_a_cause(self):
        for legs in ((True, False), (False, True), (True, True)):
            for text in self.statements(*legs).values():
                for word in ("tracking", "Rohit", "broke", "bug"):
                    self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()


class SubjectAgreesWithSentence(unittest.TestCase):
    """The subject and the sentence beside it must never read as contradicting."""

    def line_and_sentence(self, change, verdict):
        organic = {"visitors": 41500, "change": change, "verdict": verdict}
        return (M.subject("Site", organic, {"fired": False}),
                M.sentence("Search visitors", 41500, change, verdict))

    def test_a_small_rise_inside_the_band_says_flat_in_both(self):
        # +2.6% rounds to "+3%". The old subject printed that next to a sentence
        # saying "about the same".
        line, said = self.line_and_sentence(0.026, "flat")
        self.assertIn("flat", line)
        self.assertNotIn("3%", line)
        self.assertIn("about the same", said)

    def test_a_real_move_shows_the_same_direction_in_both(self):
        for change, word in ((0.40, "growing"), (-0.40, "falling")):
            line, said = self.line_and_sentence(change, word)
            direction = "up" if change > 0 else "down"
            self.assertIn("40%", line)
            self.assertIn(f"{direction} 40%", said)

    def test_thin_history_is_marked_in_both(self):
        line, said = self.line_and_sentence(0.40, "unknown")
        self.assertIn("so far", line)
        self.assertIn("not enough history", said)

    def test_no_baseline_is_said_in_both(self):
        line, said = self.line_and_sentence(None, "unknown")
        self.assertIn("no base", line)
        self.assertIn("No earlier week", said)
