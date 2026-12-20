import unittest
from datetime import date
from decimal import Decimal

import adspend_fetch

class AppleSpendToleranceTest(unittest.TestCase):
    """Apple rounds the campaign total and its daily rows independently."""

    def _row(self, spend, installs=0):
        return adspend_fetch.Row(
            channel="apple", account_id="1", campaign_id="2", campaign="c",
            day=date(2026, 12, 1), spend=Decimal(spend), currency="USD",
            installs=Decimal(installs), adam_id="1", timezone="UTC",
        )

    def _check(self, total, rows):
        adspend_fetch._check_apple_totals(
            {"localSpend": {"amount": total, "currency": "USD"}},
            [self._row(r) for r in rows],
        )

    def test_apples_own_rounding_noise_is_accepted(self):
        # Both pairs measured live on 2026-12-20 over Dec 1-19.
        self._check("57.435", ["57.4351"])
        self._check("6.637", ["6.6372"])

    def test_a_dropped_day_still_raises(self):
        with self.assertRaises(adspend_fetch.FetchError) as caught:
            self._check("57.435", ["40.000"])
        self.assertIn("missing daily metrics", str(caught.exception))

    def test_the_tolerance_does_not_reach_a_cent(self):
        with self.assertRaises(adspend_fetch.FetchError):
            self._check("10.00", ["10.011"])
