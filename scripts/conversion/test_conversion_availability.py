"""Exercise conversion reads through to the rendered figures, with no network."""
from datetime import datetime
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

import requests

from conversion_fetch import fetch_install_to_paid
from conversion_model import build_model
from conversion_render import render


DAY = "2026-12-19"
TZ = ZoneInfo("Asia/Dubai")
POINT = {"x": f"{DAY}T00:00:00.000000+0400", "value_from": 10, "value_to": 0, "y": 0}
TOTAL = {"type": "total", "value_from": 10, "value_to": 0, "value": 0, "values": [POINT]}


class ConversionAvailabilityTests(TestCase):
    def read(self, rows, status=200, error=None, date_from=DAY):
        with patch("requests.post", side_effect=error) as post:
            post.return_value.status_code = status
            post.return_value.json.return_value = {"data": rows}
            result = fetch_install_to_paid("test", date_from, DAY, tz=str(TZ))
            self.assertEqual(post.call_args.kwargs["headers"]["Adapty-Tz"], "Asia/Dubai")
        model = build_model([{"name": "MarineRadar"}], {"MarineRadar": result},
                            datetime(2026, 12, 20, tzinfo=TZ), display_tz=TZ,
                            date_from=date_from, date_to=DAY)
        return render(model)

    def assert_unavailable(self, *args, **kwargs):
        tail, html = self.read(*args, **kwargs)
        self.assertIn("n/a", tail)
        self.assertIn(">n/a<", html)
        self.assertNotIn(">0.0%<", html)
        self.assertNotIn("paid to date.", html)
        self.assertNotIn('class="bar-chart-dm"', html)

    def test_failed_request_and_missing_total(self):
        self.assert_unavailable([], status=503)
        self.assert_unavailable([], error=requests.Timeout())
        self.assert_unavailable([])

    def test_conflicting_totals_are_unavailable_in_either_order(self):
        paid = dict(TOTAL, value_to=1, value=10, values=[dict(POINT, value_to=1, y=10)])
        for rows in ([TOTAL, paid], [paid, TOTAL]):
            with self.subTest(first_rate=rows[0]["value"]):
                self.assert_unavailable(rows)

    def test_incomplete_series_is_not_a_zero_or_a_partial_total(self):
        for row in [
            {key: value for key, value in TOTAL.items() if key != "values"},
            dict(TOTAL, values=[]),
            dict(TOTAL, value_from=0, values={}),
            dict(TOTAL, value_from=0, value=5, values=[]),
            dict(TOTAL, value_from=False, values=[]),
            dict(TOTAL, value_from=0.5, values=[]),
            dict(TOTAL, values=[dict(POINT, value_to=0.5)]),
            dict(TOTAL, values=[dict(POINT, y=False)]),
            dict(TOTAL, values=[dict(POINT, x="2026-12-20")]),
            dict(TOTAL, values=[dict(POINT, value_from=5)]),
            dict(TOTAL, values=[dict(POINT, y=None)]),
            dict(TOTAL, values=[dict(POINT, y=float("nan"))]),
        ]:
            with self.subTest(row=row):
                self.assert_unavailable([row])
        for field in ["value_from", "value_to", "value"]:
            with self.subTest(field=field):
                self.assert_unavailable([{k: v for k, v in TOTAL.items() if k != field}])
        for field in ["value_from", "value_to", "y", "x"]:
            with self.subTest(field=field):
                self.assert_unavailable([dict(TOTAL, values=[{k: v for k, v in POINT.items() if k != field}])])

    def test_zero_paid_renders_zero_rate_and_cohort(self):
        tail, html = self.read([TOTAL])
        self.assertEqual(tail, "MarineRadar 0.0%")
        self.assertIn("Dubai", html)
        self.assertIn("10 installs. 0 paid to date.", html)
        self.assertIn(">0.00%<", html)
        self.assertNotIn("n/a", html)

    def test_explicit_zero_installs_remains_zero(self):
        tail, html = self.read([dict(TOTAL, value_from=0, values=[dict(POINT, value_from=0)])])
        self.assertEqual(tail, "MarineRadar 0.0%")
        self.assertIn("0 installs. 0 paid to date.", html)
        self.assertNotIn("n/a", html)

    def test_empty_cohort_list_with_zero_totals_is_zero(self):
        tail, html = self.read([dict(TOTAL, value_from=0, values=[])])
        self.assertEqual(tail, "MarineRadar 0.0%")
        self.assertIn("0 installs. 0 paid to date.", html)
        self.assertNotIn("n/a", html)

    def test_omitted_days_preserve_the_sales_in_a_sparse_series(self):
        row = dict(TOTAL, value_to=1, value=10, values=[dict(POINT, value_to=1, y=10)])
        tail, html = self.read([row], date_from="2026-12-17")
        self.assertEqual(tail, "MarineRadar 10.0%")
        self.assertIn("10 installs, about 3 a day. 1 paid to date.", html)
        self.assertNotIn("n/a", html)
