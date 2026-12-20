import unittest
from datetime import date, datetime, timezone
from decimal import Decimal

from pnl_fx import RateTable
from pnl_googleads import fetch_google_ads, fetch_google_ads_daily
from pnl_money import Amount, Unavailable

CREDS = {
    "client_id": "c",
    "client_secret": "s",
    "refresh_token": "r",
    "dev_token": "d",
    "login_customer_id": "1111111111",
    "skip_customer_ids": ["1111111111", "2222222222"],
}


def searcher(children, costs, seen=None):
    def search(token, customer_id, query):
        if "customer_client" in query:
            seen is None or seen.append(customer_id)
            return children
        return costs.get(customer_id, [])

    return search


class FetchGoogleAdsTest(unittest.TestCase):
    def setUp(self):
        self.table = RateTable({"INR": Decimal("0.01")}, date(2026, 8, 9))

    def test_sums_children_and_converts(self):
        children = [
            {"customerClient": {"id": "111", "currencyCode": "USD"}},
            {"customerClient": {"id": "222", "currencyCode": "INR"}},
        ]
        costs = {
            "111": [{"metrics": {"costMicros": "5000000"}}],   # $5
            "222": [{"metrics": {"costMicros": "100000000"}}],  # 100 INR -> $1
        }
        result = fetch_google_ads(CREDS, date(2026, 8, 10), self.table,
                                  search=searcher(children, costs))
        self.assertEqual(result, Amount(Decimal("6")))

    def test_skip_list_is_applied_explicitly(self):
        children = [
            {"customerClient": {"id": "111", "currencyCode": "USD"}},
            {"customerClient": {"id": "2222222222", "currencyCode": "USD"}},
        ]
        costs = {
            "111": [{"metrics": {"costMicros": "5000000"}}],
            "2222222222": [{"metrics": {"costMicros": "999000000"}}],
        }
        result = fetch_google_ads(CREDS, date(2026, 8, 10), self.table,
                                  search=searcher(children, costs))
        self.assertEqual(result, Amount(Decimal("5")))

    def test_no_children_is_unavailable_not_zero(self):
        result = fetch_google_ads(CREDS, date(2026, 8, 10), self.table,
                                  search=searcher([], {}))
        self.assertIsInstance(result, Unavailable)

    def test_api_error_is_unavailable(self):
        def search(token, customer_id, query):
            raise OSError("503 backend error")

        result = fetch_google_ads(CREDS, date(2026, 8, 10), self.table, search=search)
        self.assertIsInstance(result, Unavailable)

    def test_child_with_no_spend_rows_contributes_nothing_but_does_not_fail(self):
        children = [{"customerClient": {"id": "111", "currencyCode": "USD"}}]
        result = fetch_google_ads(CREDS, date(2026, 8, 10), self.table,
                                  search=searcher(children, {"111": []}))
        self.assertEqual(result, Amount(Decimal("0")))


class FetchGoogleAdsDailyTest(unittest.TestCase):
    def setUp(self):
        self.table = RateTable({"INR": Decimal("0.01")}, date(2026, 8, 3))
        self.children = [
            {"customerClient": {"id": "111", "currencyCode": "USD"}},
            {"customerClient": {"id": "222", "currencyCode": "INR"}},
        ]

    def test_all_queries_end_when_the_last_child_closes_even_if_idle(self):
        calls = []

        def search(token, account, query):
            calls.append((account, query))
            if account == CREDS["login_customer_id"]:
                return [
                    {"customerClient": {"id": "111", "timeZone": "Asia/Dubai"}},
                    {"customerClient": {"id": "222", "timeZone": "America/Los_Angeles"}},
                    {"customerClient": {"id": "2222222222"}},  # skipped
                ]
            return [] if account == "222" else [
                {"segments": {"date": "2026-12-14"}, "metrics": {"costMicros": "3000000"}},
            ]

        day = date(2026, 12, 15)
        for hour, end in ((0, 14), (8, 15)):  # 05:30 IST, then exactly midnight PST
            calls.clear()
            result = fetch_google_ads_daily(
                CREDS, day, self.table, search=search,
                now=datetime(2026, 12, 16, hour, tzinfo=timezone.utc),
            )
            self.assertIn("customer_client.time_zone", calls[0][1])
            self.assertEqual([account for account, _ in calls[1:]], ["111", "222"])
            for _, query in calls[1:]:
                self.assertIn(f"BETWEEN '2026-12-01' AND '2026-12-{end}'", query)
            # Midnight allows querying the 15th but it is still inside the cost lag.
            self.assertEqual(max(result), day.replace(day=14))
            self.assertEqual(sum(result.values()), Decimal("3"))

    def test_slowest_child_limits_all_spend_before_filling_gaps(self):
        day = date(2026, 12, 15)
        children = [{"customerClient": {"id": id_, "timeZone": "America/Los_Angeles"}}
                    for id_ in ("111", "222")]
        costs = {
            "111": [
                {"segments": {"date": "2026-12-15"}, "metrics": {"costMicros": "99000000"}},
                {"segments": {"date": "2026-12-12"}, "metrics": {"costMicros": "1000000"}},
            ],
            "222": [{"segments": {"date": "2026-12-14"}, "metrics": {"costMicros": "2000000"}}],
        }

        def fetch(hour=13, minute=0):
            return fetch_google_ads_daily(
                CREDS, day, self.table, search=searcher(children, costs),
                now=datetime(2026, 12, 16, hour, minute, tzinfo=timezone.utc),
            )

        # Even a positive row could still be partial at 02:59 PST.
        daily = fetch(10, 59)
        self.assertEqual(max(daily), day.replace(day=14))
        self.assertEqual(daily.verified_through, day.replace(day=14))
        self.assertIsNone(daily.estimated_from)
        self.assertEqual(daily[day.replace(day=13)], Decimal("0"))
        self.assertEqual(sum(daily.values()), Decimal("3"))
        # After the lag, child 222's missing 15th must not erase child 111's cost.
        self.assertEqual(sum(fetch(11).values()), Decimal("102"))
        daily = fetch()
        self.assertEqual(max(daily), day)
        self.assertEqual(daily.verified_through, day.replace(day=14))
        self.assertEqual(daily.estimated_from, day)
        self.assertEqual(daily[day.replace(day=13)], Decimal("0"))
        self.assertEqual(sum(daily.values()), Decimal("102"))
        self.assertEqual(fetch()[day], Decimal("99"))
        costs["222"] = []
        self.assertEqual(sum(fetch().values()), Decimal("100"))
        costs["222"] = [{"segments": {"date": "2026-12-15"}, "metrics": {}}]
        self.assertEqual(fetch(), Unavailable("incomplete daily spend"))

    def test_closed_first_day_waits_for_last_child_cost_refresh_even_if_both_idle(self):
        children = [
            {"customerClient": {"id": "111", "timeZone": "Asia/Dubai"}},
            {"customerClient": {"id": "222", "timeZone": "America/Los_Angeles"}},
        ]
        day = date(2026, 12, 1)

        def fetch(hour):
            return fetch_google_ads_daily(
                CREDS, day, self.table, search=searcher(children, {}),
                now=datetime(2026, 12, 2, hour, tzinfo=timezone.utc),
            )

        self.assertEqual(fetch(10), Unavailable("no published ad days for one or more accounts"))
        self.assertEqual(fetch(11), {day: Decimal("0")})
        self.assertIsNone(fetch(11).verified_through)
        self.assertEqual(fetch(11).estimated_from, day)

    def test_missing_account_zone_and_open_first_day_never_book_zero(self):
        now = datetime(2026, 12, 2, tzinfo=timezone.utc)
        for zone, message in ((None, "ad account timezone unavailable"),
                              ("bad/zone", "ad account timezone unavailable"),
                              ("America/Los_Angeles", "no closed ad days yet")):
            children = [{"customerClient": {"id": "111", "timeZone": zone}}]
            result = fetch_google_ads_daily(
                CREDS, date(2026, 12, 1), self.table, search=searcher(children, {}), now=now,
            )
            self.assertEqual(result, Unavailable(message))

    def test_groups_accounts_by_segments_date_and_converts(self):
        costs = {
            "111": [
                {
                    "segments": {"date": "2026-08-01"},
                    "metrics": {"costMicros": "5000000"},
                },
                {
                    "segments": {"date": "2026-08-02"},
                    "metrics": {"costMicros": "2000000"},
                },
            ],
            "222": [
                {
                    "segments": {"date": "2026-08-01"},
                    "metrics": {"costMicros": "100000000"},
                }
            ],
        }
        result = fetch_google_ads_daily(
            CREDS,
            date(2026, 8, 3),
            self.table,
            search=searcher(self.children, costs),
        )
        self.assertEqual(sum(result.values()), Decimal("8"))
        self.assertEqual(result[date(2026, 8, 1)], Decimal("6"))
        self.assertEqual(result[date(2026, 8, 2)], Decimal("2"))
        self.assertEqual(result[date(2026, 8, 3)], Decimal("0"))

        # The same sparse response at the 05:05 Pacific production build.
        children = [
            {"customerClient": dict(child["customerClient"], timeZone=zone)}
            for child, zone in zip(self.children, ("America/Los_Angeles", "Asia/Kolkata"))
        ]
        morning = fetch_google_ads_daily(
            CREDS, date(2026, 8, 3), self.table, search=searcher(children, costs),
            now=datetime(2026, 8, 4, 12, 5, tzinfo=timezone.utc),
        )
        self.assertEqual(morning, result)

    def test_missing_segments_date_refuses_the_series(self):
        result = fetch_google_ads_daily(
            CREDS,
            date(2026, 8, 3),
            self.table,
            search=searcher(
                self.children,
                {"111": [{"metrics": {}}], "222": []},
            ),
        )
        self.assertIsInstance(result, Unavailable)
