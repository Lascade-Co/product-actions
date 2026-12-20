import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import Mock, call, patch

from pnl_fx import RateTable
from pnl_metaads import fetch_meta_ads, fetch_meta_ads_daily
from pnl_money import Amount, Unavailable


class FetchMetaAdsTest(unittest.TestCase):
    def setUp(self):
        self.table = RateTable({"INR": Decimal("0.01")}, date(2026, 8, 9))

    def test_sums_accounts_and_converts(self):
        def insights(token, account_id, start, end):
            return {
                "111": [{"spend": "25.50", "account_currency": "USD"}],
                "222": [{"spend": "1000", "account_currency": "INR"}],
            }[account_id]

        creds = {"token": "t", "account_ids": ["111", "222"]}
        result = fetch_meta_ads(creds, date(2026, 8, 10), self.table, insights=insights)
        self.assertEqual(result, Amount(Decimal("35.50")))

    def test_strips_act_prefix(self):
        seen = []

        def insights(token, account_id, start, end):
            seen.append(account_id)
            return []

        creds = {"token": "t", "account_ids": ["act_3333333333333333"]}
        fetch_meta_ads(creds, date(2026, 8, 10), self.table, insights=insights)
        self.assertEqual(seen, ["3333333333333333"])

    def test_empty_insights_is_a_real_zero(self):
        creds = {"token": "t", "account_ids": ["111"]}
        result = fetch_meta_ads(creds, date(2026, 8, 10), self.table,
                                insights=lambda *a: [])
        self.assertEqual(result, Amount(Decimal("0")))

    def test_no_accounts_configured_is_unavailable(self):
        result = fetch_meta_ads({"token": "t", "account_ids": []}, date(2026, 8, 10),
                                self.table, insights=lambda *a: [])
        self.assertIsInstance(result, Unavailable)

    def test_expired_token_is_unavailable_not_zero(self):
        def insights(token, account_id, start, end):
            raise OSError("190 access token expired")

        creds = {"token": "t", "account_ids": ["111"]}
        result = fetch_meta_ads(creds, date(2026, 8, 10), self.table, insights=insights)
        self.assertIsInstance(result, Unavailable)

    def test_one_bad_account_refuses_the_whole_source(self):
        # Summing only the accounts that answered understates spend, and
        # understated spend overstates the net with nothing on screen to say so.
        # Matches Google Ads and the all-or-nothing currency rule.
        def insights(token, account_id, start, end):
            if account_id == "222":
                raise OSError("permission denied")
            return [{"spend": "10", "account_currency": "USD"}]

        creds = {"token": "t", "account_ids": ["111", "222"]}
        result = fetch_meta_ads(creds, date(2026, 8, 10), self.table, insights=insights)
        self.assertIsInstance(result, Unavailable)
        self.assertIn("222", result.reason)


class FetchMetaAdsDailyTest(unittest.TestCase):
    def setUp(self):
        self.table = RateTable({"INR": Decimal("0.01")}, date(2026, 8, 3))
        self.creds = {"token": "t", "account_ids": ["111", "222"]}

    def test_uses_real_account_timezones_and_the_same_earliest_closed_end(self):
        def account_info(url, *, params, timeout):
            self.assertEqual(params["fields"], "timezone_name")
            zone = {"act_111": "America/Los_Angeles", "act_222": "Asia/Dubai"}[url.split("/")[-1]]
            response = Mock()
            response.json.return_value = {"timezone_name": zone}
            return response

        insights = Mock(side_effect=[[], [{"date_start": "2026-12-14", "spend": "4"}]])
        with patch("pnl_metaads.requests.get", side_effect=account_info) as get:
            result = fetch_meta_ads_daily(
                self.creds, date(2026, 12, 15), self.table, insights=insights,
                now=datetime(2026, 12, 16, tzinfo=timezone.utc),
            )
        self.assertEqual(get.call_count, 2)
        end = date(2026, 12, 14)
        self.assertEqual(insights.call_args_list, [
            call("t", account, date(2026, 12, 1), end) for account in ("111", "222")
        ])
        self.assertEqual(max(result), end)
        self.assertEqual(sum(result.values()), Decimal("4"))
        self.assertEqual(result.estimated_from, date(2026, 12, 1))

    def test_another_accounts_later_rows_do_not_establish_publication(self):
        day = date(2026, 12, 15)
        rows = {
            "111": [{"date_start": "2026-12-13", "spend": "2"}],
            "222": [{"date_start": "2026-12-15", "spend": "88"},
                    {"date_start": "2026-12-11", "spend": "1"}],
        }

        def fetch(hour=11, minute=0):
            with patch("pnl_metaads._account_zone", return_value="America/Los_Angeles"):
                return fetch_meta_ads_daily(
                    self.creds, day, self.table, insights=lambda token, id_, start, end: rows[id_],
                    now=datetime(2026, 12, 16, hour, minute, tzinfo=timezone.utc),
                )

        # At midnight and through 02:59 Pacific the 15th is still too fresh.
        daily = fetch(8)
        self.assertEqual(max(daily), day.replace(day=14))
        self.assertEqual(daily.verified_through, day.replace(day=13))
        self.assertEqual(daily[day.replace(day=12)], Decimal("0"))
        self.assertEqual(sum(daily.values()), Decimal("3"))
        self.assertEqual(fetch(10, 59), daily)
        # At 03:00 count the 15th, but only the 13th is bounded for both.
        self.assertEqual(fetch().estimated_from, day.replace(day=14))
        self.assertEqual(fetch()[day], Decimal("88"))
        self.assertEqual(sum(fetch().values()), Decimal("91"))
        rows["111"] = []
        self.assertEqual(sum(fetch().values()), Decimal("89"))
        self.assertIsNone(fetch().verified_through)
        self.assertEqual(fetch().estimated_from, day.replace(day=1))
        rows["111"] = [{"date_start": "2026-12-15"}]
        self.assertEqual(fetch(), Unavailable("incomplete daily spend"))

    def test_unready_first_day_cannot_be_booked_as_zero(self):
        with patch("pnl_metaads._account_zone", return_value="America/Los_Angeles"):
            result = fetch_meta_ads_daily(
                self.creds, date(2026, 12, 1), self.table, insights=lambda *args: [],
                now=datetime(2026, 12, 2, 10, 59, tzinfo=timezone.utc),
            )
        self.assertEqual(result, Unavailable("no published ad days for one or more accounts"))

    def test_account_metadata_failure_excludes_the_whole_source(self):
        insights = Mock()
        with patch("pnl_metaads._account_zone", side_effect=["Asia/Dubai", OSError("private")]):
            result = fetch_meta_ads_daily(
                self.creds, date(2026, 12, 15), self.table, insights=insights,
                now=datetime(2026, 12, 16, tzinfo=timezone.utc),
            )
        self.assertEqual(result, Unavailable("ad account timezone unavailable"))
        insights.assert_not_called()

    def test_groups_accounts_by_date_start_and_converts(self):
        def insights(token, account_id, start, end):
            return {
                "111": [
                    {
                        "date_start": "2026-08-01",
                        "spend": "5",
                        "account_currency": "USD",
                    },
                    {
                        "date_start": "2026-08-02",
                        "spend": "2",
                        "account_currency": "USD",
                    },
                ],
                "222": [
                    {
                        "date_start": "2026-08-01",
                        "spend": "100",
                        "account_currency": "INR",
                    }
                ],
            }[account_id]

        result = fetch_meta_ads_daily(
            self.creds, date(2026, 8, 3), self.table, insights=insights
        )
        self.assertEqual(sum(result.values()), Decimal("8"))
        self.assertEqual(result[date(2026, 8, 1)], Decimal("6"))
        self.assertEqual(result[date(2026, 8, 2)], Decimal("2"))
        self.assertEqual(result[date(2026, 8, 3)], Decimal("0"))
        with patch("pnl_metaads._account_zone", side_effect=["America/Los_Angeles", "Asia/Kolkata"]):
            morning = fetch_meta_ads_daily(
                self.creds, date(2026, 8, 3), self.table, insights=insights,
                now=datetime(2026, 8, 4, 12, 5, tzinfo=timezone.utc),
            )
        self.assertEqual(morning, result)
        self.assertEqual(morning.verified_through, date(2026, 8, 1))
        self.assertEqual(morning.estimated_from, date(2026, 8, 2))

    def test_missing_date_start_refuses_the_series(self):
        result = fetch_meta_ads_daily(
            {"token": "t", "account_ids": ["111"]},
            date(2026, 8, 3),
            self.table,
            insights=lambda *args: [{"spend": "5", "account_currency": "USD"}],
        )
        self.assertIsInstance(result, Unavailable)
