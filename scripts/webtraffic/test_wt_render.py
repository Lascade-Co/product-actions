"""Rendering guards. Synthetic numbers only: this repository is public.

The size budget is the real one: Gmail clips an HTML part over about 102 KB,
and a clipped email hides whatever is at the bottom.
"""
import re
import unittest
from datetime import date, timedelta

import wt_chart as K
import wt_model as M
import wt_render_email as R

LAST = date(2026, 12, 13)
GMAIL_CLIP = 102 * 1024
BUDGET = 92 * 1024          # leaves room for the headers and encoding


def worst_case_model(guard_fired=False, gsc_ready=True):
    """A heavy but believable email: long paths, every section filled."""
    daily = []
    for i in range(80):
        day = LAST - timedelta(days=i)
        pv = 9000 if (guard_fired and i == 0) else 2400 + i
        daily.append({"day": day, "sessions": 1200 + i, "pageviews": pv,
                      "visitors": 1000 + i, "organic_sessions": 700 + i,
                      "organic_visitors": 650 + i, "direct_visitors": 240,
                      "referral_visitors": 31, "ai_visitors": 77,
                      "excluded_sessions": 3, "excluded_pageviews": 60,
                      "bot_pageviews": 40})
    paths = {f"/a-fairly-long-landing-page-path-number-{n}/with-a-slug": 400 + n * 40
             for n in range(12)}
    older = {p: v // 3 for p, v in paths.items()}
    gsc = ({"state": "ready",
            "daily": [{"day": LAST - timedelta(days=i + 2), "clicks": 900 + i,
                       "impressions": 90000 + i * 300} for i in range(30)],
            "start": LAST - timedelta(days=8), "end": LAST - timedelta(days=2),
            "previous_start": LAST - timedelta(days=15),
            "previous_end": LAST - timedelta(days=9),
            "current": {"clicks": 44800, "impressions": 3250000, "ctr": 0.012,
                        "position": 10.0},
            "previous": {"clicks": 12855, "impressions": 1029825, "ctr": 0.0125,
                         "position": 9.7},
            "query_movers": [{"name": f"a fairly long search phrase {n}",
                              "now": 300 - n * 7, "before": 100,
                              "delta": 200 - n * 7} for n in range(10)],
            "page_movers": [{"name": f"https://www.example.com/long/path/{n}",
                             "now": 300 - n * 7, "before": 100,
                             "delta": 200 - n * 7} for n in range(10)]}
           if gsc_ready else None)
    facts = {
        "daily": daily,
        "windows": {"visitors": {"current": 63200, "previous": 60400},
                    "organic_visitors": {"current": 41500, "previous": 41000}},
        "weekly_organic_changes": [0.047, -0.028, -0.067, -0.086, -0.004, 0.139,
                                   -0.017, 0.042],
        "channels": {"current": {n: {"visitors": 500 + i * 90, "sessions": 1, "pageviews": 2}
                                 for i, n in enumerate(M.CHANNEL_ORDER)},
                     "previous": {n: {"visitors": 400 + i * 90, "sessions": 1, "pageviews": 2}
                                  for i, n in enumerate(M.CHANNEL_ORDER)}},
        "content": {"current": {f"Type {n}": {"visitors": 900 - n * 40} for n in range(9)},
                    "previous": {f"Type {n}": {"visitors": 700 - n * 40} for n in range(9)}},
        "movers": {"current": paths, "previous": older},
        "gsc": gsc,
    }
    site = {"key": "x", "name": "LongProductName", "host": "www.example.com",
            "content_types": {f"Type {n}": [f"t{n}"] for n in range(9)}}
    return M.build_model(LAST + timedelta(days=1), site=site, facts=facts)


def render(model):
    return R.render_html(model, "A two sentence summary of the numbers below. "
                                "It says what changed and what to do about it.")


class Size(unittest.TestCase):
    def test_a_full_email_stays_clear_of_gmails_clip(self):
        size = len(render(worst_case_model()).encode())
        self.assertLess(size, BUDGET,
                        f"{size / 1024:.0f} KB; Gmail clips around "
                        f"{GMAIL_CLIP / 1024:.0f} KB and hides the rest")

    def test_the_guarded_version_is_no_larger(self):
        self.assertLess(len(render(worst_case_model(guard_fired=True)).encode()), BUDGET)


class Structure(unittest.TestCase):
    def setUp(self):
        self.model = worst_case_model()
        self.html = render(self.model)

    def test_both_charts_draw_every_day(self):
        self.assertEqual(self.html.count('valign="bottom"'), K.DAYS * 2)

    def test_every_column_is_exactly_the_plot_height(self):
        blocks = re.findall(r'valign="bottom".*?</table></td>', self.html, re.S)
        sums = {sum(int(h) for h in re.findall(r'height="(\d+)"', b)) for b in blocks}
        self.assertEqual(sums, {K.HEIGHT})

    def test_the_mark_stays_legible_against_the_bar_it_crosses(self):
        # The marks are drawn over the columns, so this ratio is the whole
        # reason that is allowed. An earlier blue bar sat at 1.0:1 against the
        # green and 22 of 29 live marks were invisible inside one.
        def luminance(hex_colour):
            parts = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
                   for c in parts]
            return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

        def ratio(one, two):
            a, b = sorted((luminance(one), luminance(two)), reverse=True)
            return round((a + 0.05) / (b + 0.05), 2)

        for other in (R.BAR, R.TRACK):
            self.assertGreaterEqual(ratio(R.MARK, other), 3.0,
                                    f"the mark is not legible against {other}")

    def test_the_bars_stay_visible_in_dark_mode(self):
        # The gap this test did not have. Dark mode repaints the track
        # #1a1a18 while a near-black bar stays #222222: about 1.1:1, so the
        # whole chart disappears in the client it is read in at 6 am. Light
        # mode passing says nothing about this.
        def luminance(hex_colour):
            parts = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
                   for c in parts]
            return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

        def ratio(one, two):
            a, b = sorted((luminance(one), luminance(two)), reverse=True)
            return round((a + 0.05) / (b + 0.05), 2)

        self.assertGreaterEqual(ratio(R.DARK_BAR, R.DARK_TRACK), 3.0,
                                "the bars vanish into the dark-mode track")
        self.assertGreaterEqual(ratio(R.MARK, R.DARK_BAR), 3.0,
                                "the mark vanishes into a dark-mode bar")
        # And the classes have to actually be on the cells, or none of the above
        # is what the client renders.
        self.assertIn('class="bar-fill-dm"', self.html)
        self.assertIn('class="bar-track-dm"', self.html)

    def test_the_latest_complete_day_is_printed_over_its_column(self):
        # The figure the reader is actually after. It must be the model's own
        # last complete day, not the tallest and not the part-day beside it.
        charts = self.model["charts"]
        days, partial = charts["days"], charts.get("partial")
        for key in ("search", "everyone"):
            i = max(n for n, d in enumerate(days) if d != partial)
            label = f"{days[i].strftime('%-d %b')}: {R.num(charts[key]['values'][i])}"
            self.assertIn(label, self.html, f"{key} is missing its latest day")

    def test_no_colour_slot_holds_anything_but_a_colour(self):
        # The stat cards once rendered `color:7-13 Dec · +4.4% w/w;`, which every
        # client discards, so those figures silently vanished from the HTML.
        values = [v.strip() for v in re.findall(r'color:([^;"]+)', self.html)]
        bad = [v for v in values
               if not re.fullmatch(r'(#[0-9a-fA-F]{3,8}|[a-z-]+)( !important)?', v)]
        self.assertEqual(bad, [], f"not colours: {bad[:5]}")

    def test_every_chart_segment_carries_what_outlook_needs(self):
        segments = re.findall(r'<td height="\d+" bgcolor="[^"]+"[^>]*>', self.html)
        self.assertTrue(segments)
        for tag in segments:
            self.assertIn("mso-line-height-rule:exactly", tag)
            self.assertRegex(tag, r'style="height:\d+px')

    def test_the_charts_come_before_the_tables(self):
        self.assertLess(self.html.index('valign="bottom"'),
                        self.html.index("Where visitors came from"))

    def test_the_headings_are_inside_the_table_not_hoisted_above_it(self):
        # h2() and p() are bare elements; emitted straight into a section table a
        # browser lifts them out and every sentence lands above every chart.
        for match in re.finditer(r'<h2[^>]*>', self.html):
            before = self.html[:match.start()]
            self.assertGreater(before.count("<td"), before.count("</td>"),
                               "an h2 is sitting outside a table cell")

    def test_a_missing_search_console_still_renders(self):
        html = render(worst_case_model(gsc_ready=False))
        self.assertEqual(html.count('valign="bottom"'), K.DAYS * 2)
        self.assertNotIn("Green marks", html)


if __name__ == "__main__":
    unittest.main()
