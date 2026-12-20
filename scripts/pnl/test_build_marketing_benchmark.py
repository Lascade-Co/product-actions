import base64
import io
import json
import runpy
import tempfile
import traceback
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import requests

from build_marketing_benchmark import (
    BuildError,
    build_payload,
    fetch_appstore_daily,
    fetch_google_ads_daily,
    fetch_meta_ads_daily,
    fetch_playstore_daily,
    load_daily,
    main,
    month_dates,
)
from pnl_benchmark import BenchmarkError, SOURCES, decode_benchmark
from pnl_fx import RateTable


APPSTORE_HEADER = "Provider\tDeveloper Proceeds\tUnits\tCurrency of Proceeds"
SALES_HEADER = "Order Charged Date,Charged Amount,Currency of Sale,Financial Status"
EARNINGS_HEADER = (
    "Transaction Date,Amount (Merchant Currency),Merchant Currency,Transaction Type"
)


class FakeStorage:
    def __init__(self, files):
        self.files = files

    def list(self, prefix):
        return [name for name in self.files if name.startswith(prefix)]

    def read_zip_csv(self, name):
        return self.files[name]


class DateTest(unittest.TestCase):
    def test_covers_leap_month(self):
        dates = month_dates(date(2024, 2, 1))
        self.assertEqual((dates[0], dates[-1], len(dates)), (
            date(2024, 2, 1), date(2024, 2, 29), 29
        ))


class AppStoreDailyTest(unittest.TestCase):
    def test_preserves_each_day_and_converts_currency(self):
        dates = [date(2026, 3, 1), date(2026, 3, 2)]
        table = RateTable({"INR": Decimal("0.01")}, date(2026, 3, 31))

        def fetch(config, day):
            if day.day == 2:
                return None
            return APPSTORE_HEADER + "\nAPPLE\t2\t3\tUSD\nAPPLE\t100\t1\tINR\n"

        result = fetch_appstore_daily({}, dates, table, fetch_day=fetch)
        self.assertEqual(result, {
            date(2026, 3, 1): Decimal("7.00"),
            date(2026, 3, 2): Decimal("0"),
        })

    def test_unrecognised_layout_is_not_a_plausible_zero(self):
        with self.assertRaisesRegex(BuildError, "layout"):
            fetch_appstore_daily(
                {},
                [date(2026, 3, 1)],
                RateTable({}, date(2026, 3, 31)),
                fetch_day=lambda *_: "renamed,columns\n",
            )


class PlayStoreDailyTest(unittest.TestCase):
    def test_rejects_duplicate_or_missing_sales_columns_before_reading_rows(self):
        for text in (
            SALES_HEADER + ",Charged Amount\n2026-03-01,invalid,USD,Charged,300",
            SALES_HEADER + ",Financial Status\n2026-03-01,300,USD,Charged,Charged",
            "Charged Amount,Currency of Sale",
            "Order Charged Date,Currency of Sale",
            "Order Charged Date,Charged Amount",
        ):
            files = {
                "sales/sales_202603_a.zip": text,
                "earnings/earnings_202603_555-1.zip": EARNINGS_HEADER,
            }
            with self.subTest(text=text), self.assertRaisesRegex(BuildError, "invalid sales header"):
                fetch_playstore_daily({}, month_dates(date(2026, 3, 1)),
                                      RateTable({}, date(2026, 3, 31)), storage=FakeStorage(files))

    def test_refuses_mixed_valid_and_malformed_sales_before_computing_factor(self):
        for bad in (
            "bad-date,200,USD,Charged",
            "2026-03-02,invalid,USD,Charged",
            "2026-03-02,,USD,Charged",
            "2026-03-02,NaN,USD,Charged",
            "2026-03-02,200,,Charged",
            '2026-03-02,"2,00",USD,Charged',
            "2026-03-02,200,USD",
            "2026-03-02,200,USD,Charged,extra",
            "2026-04-01,200,USD,Charged",
        ):
            files = {
                "sales/sales_202603_a.zip": "\n".join([
                    SALES_HEADER, "2026-03-01,100,USD,Charged", bad,
                ]),
                "earnings/earnings_202603_555-1.zip": EARNINGS_HEADER,
            }
            with self.subTest(row=bad), patch("build_marketing_benchmark.derive_net_factor") as factor:
                with self.assertRaisesRegex(BuildError, "Play Store: .*sales"):
                    fetch_playstore_daily({}, month_dates(date(2026, 3, 1)),
                                          RateTable({}, date(2026, 3, 31)), storage=FakeStorage(files))
                factor.assert_not_called()

    def test_uses_settled_target_month_factor_per_sales_day(self):
        files = {
            "sales/sales_202603_a.zip": "\n".join([
                SALES_HEADER,
                "2026-03-01,100,USD,Charged",
                "2026-03-02,300,USD,Charged",
            ]),
            "earnings/earnings_202603_555-1.zip": "\n".join([
                EARNINGS_HEADER,
                '"Mar 1, 2026",200,USD,Charge',
            ]),
        }
        result = fetch_playstore_daily(
            {"bucket": "b"},
            [date(2026, 3, 1), date(2026, 3, 2), date(2026, 3, 3)],
            RateTable({}, date(2026, 3, 31)),
            storage=FakeStorage(files),
        )
        self.assertEqual(result, {
            date(2026, 3, 1): Decimal("50.0"),
            date(2026, 3, 2): Decimal("150.0"),
            date(2026, 3, 3): Decimal("0.0"),
        })

    def test_refuses_an_unsettled_month(self):
        files = {"sales/sales_202603_a.zip": SALES_HEADER}
        with self.assertRaisesRegex(BuildError, "not settled"):
            fetch_playstore_daily(
                {"bucket": "b"},
                [date(2026, 3, 1)],
                RateTable({}, date(2026, 3, 31)),
                storage=FakeStorage(files),
            )


class GoogleAdsDailyTest(unittest.TestCase):
    def test_groups_rows_by_date_across_accounts(self):
        children = [
            {"customerClient": {"id": "111", "currencyCode": "USD"}},
            {"customerClient": {"id": "222", "currencyCode": "INR"}},
        ]

        def search(token, customer_id, query):
            if "customer_client" in query:
                return children
            return {
                "111": [{
                    "segments": {"date": "2026-03-01"},
                    "metrics": {"costMicros": "5000000"},
                }],
                "222": [{
                    "segments": {"date": "2026-03-01"},
                    "metrics": {"costMicros": "100000000"},
                }],
            }[customer_id]

        creds = {"login_customer_id": "999", "skip_customer_ids": []}
        result = fetch_google_ads_daily(
            creds,
            [date(2026, 3, 1), date(2026, 3, 2)],
            RateTable({"INR": Decimal("0.01")}, date(2026, 3, 31)),
            search=search,
        )
        self.assertEqual(result, {
            date(2026, 3, 1): Decimal("6.00"),
            date(2026, 3, 2): Decimal("0"),
        })


class MetaAdsDailyTest(unittest.TestCase):
    def test_refuses_missing_or_non_list_data_even_after_valid_spend(self):
        first = {"data": [{"date_start": "2026-03-01", "spend": "5"}],
                 "paging": {"next": "https://example.invalid/next"}}
        for bad in ({}, {"data": None}, {"data": {}}, {"data": ""}, []):
            for pages in ([bad], [first, bad]):
                with self.subTest(pages=pages), patch("build_marketing_benchmark.requests.get") as get:
                    get.return_value.json.side_effect = pages
                    with self.assertRaisesRegex(BuildError, "Meta Ads: .*data"):
                        fetch_meta_ads_daily({"token": "t", "account_ids": ["111"]},
                                             [date(2026, 3, 1)], RateTable({}, date(2026, 3, 31)))

    def test_explicit_empty_data_is_a_quiet_day(self):
        day = date(2026, 3, 1)
        with patch("build_marketing_benchmark.requests.get") as get:
            get.return_value.json.return_value = {"data": []}
            result = fetch_meta_ads_daily({"token": "t", "account_ids": ["111"]},
                                          [day], RateTable({}, day))
        self.assertEqual(result, {day: Decimal("0")})

    def test_request_and_http_failures_do_not_expose_urls_in_tracebacks(self):
        url = "https://example.invalid/?access_token=private-fixture"
        for stage in ("transport", "status"):
            with self.subTest(stage=stage), patch("build_marketing_benchmark.requests.get") as get:
                if stage == "transport":
                    get.side_effect = requests.ConnectionError(url)
                else:
                    get.return_value.raise_for_status.side_effect = requests.HTTPError(url)
                try:
                    fetch_meta_ads_daily({"token": "t", "account_ids": ["111"]},
                                         [date(2026, 3, 1)], RateTable({}, date(2026, 3, 31)))
                except BuildError as exc:
                    self.assertTrue(exc.__suppress_context__)
                    self.assertNotIn("private-fixture", traceback.format_exc())
                else:
                    self.fail("Expected a sanitized Meta Ads failure")

    def test_groups_rows_by_date_across_accounts(self):
        rows = {
            "111": [{
                "date_start": "2026-03-01",
                "spend": "5",
                "account_currency": "USD",
            }],
            "222": [{
                "date_start": "2026-03-01",
                "spend": "100",
                "account_currency": "INR",
            }],
        }
        result = fetch_meta_ads_daily(
            {"token": "t", "account_ids": ["111", "act_222"]},
            [date(2026, 3, 1), date(2026, 3, 2)],
            RateTable({"INR": Decimal("0.01")}, date(2026, 3, 31)),
            insights=lambda token, account, start, end: rows[account],
        )
        self.assertEqual(result, {
            date(2026, 3, 1): Decimal("6.00"),
            date(2026, 3, 2): Decimal("0"),
        })


class InfluencerDailyTest(unittest.TestCase):
    def test_zero_must_be_asserted_explicitly(self):
        dates = [date(2026, 3, 1), date(2026, 3, 2)]
        self.assertEqual(
            load_daily("Influencer", None, dates, zero=True),
            {day: Decimal("0") for day in dates},
        )

    def test_input_requires_every_day(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json") as handle:
            json.dump({"2026-03-01": "10"}, handle)
            handle.flush()
            with self.assertRaisesRegex(BuildError, "exactly one"):
                load_daily(
                    "Influencer",
                    handle.name,
                    [date(2026, 3, 1), date(2026, 3, 2)],
                    zero=False,
                )


class PayloadTest(unittest.TestCase):
    def test_output_satisfies_runtime_contract(self):
        month = date(2026, 3, 1)
        dates = month_dates(month)
        zeros = {day: Decimal("0") for day in dates}
        payload = build_payload(month, dates[-1], dict.fromkeys(SOURCES, zeros), set())
        encoded = base64.b64encode(json.dumps(payload).encode()).decode()
        decoded = decode_benchmark(encoded)
        self.assertEqual(decoded["schema_version"], 2)
        self.assertEqual(decoded["month"], month)
        self.assertEqual(len(decoded["days"]), 31)
        self.assertEqual(decoded["exclusions"], set())
        self.assertEqual(decoded["days"]["2026-03-31"]["revenue"]["Web (Stripe)"], Decimal(0))
        self.assertEqual(decoded["days"]["2026-03-31"]["spend"]["Apple Search Ads"], Decimal(0))


class BenchmarkCliTest(unittest.TestCase):
    def test_cli_reports_only_exception_class_or_fixed_usage_diagnostic(self):
        args = ["build_marketing_benchmark.py", "--month", "2026-03", "--output", "v2.json",
                "--from-v1", "v1.json", "--asa-zero", "--stripe-zero"]
        private = "https://example.invalid/?access_token=private-fixture-value"
        for extra, code, message in (
            ([], 1, "Marketing benchmark failed: RuntimeError"),
            ([private], 2, "Invalid arguments. See --help for usage."),
        ):
            stderr, stdout = io.StringIO(), io.StringIO()
            with self.subTest(code=code), patch("sys.argv", args + extra), \
                    patch.object(Path, "read_text", side_effect=RuntimeError(private)), \
                    redirect_stderr(stderr), redirect_stdout(stdout), self.assertRaises(SystemExit) as status:
                runpy.run_module("build_marketing_benchmark", run_name="__main__")
            self.assertEqual(status.exception.code, code)
            self.assertEqual(stderr.getvalue().strip(), message)
            self.assertEqual(stdout.getvalue(), "")


class RebuildTest(unittest.TestCase):
    def setUp(self):
        self.original = {
            "schema_version": 1,
            "month": "2026-03",
            "currency": "USD",
            "categories": {
                "revenue": ["App Store", "Play Store"],
                "spend": ["Influencer", "Google Ads", "Meta Ads"],
            },
            "days": {
                day.isoformat(): [f"{day.day}.{n}0010" for n in range(5)]
                for day in month_dates(date(2026, 3, 1))
            },
        }
        self.args = ["--month", "2026-03", "--from-v1", "v1.json", "--output", "v2.json"]
        self.log = io.StringIO()
        self.enterContext(redirect_stdout(self.log))
        self.write = self.enterContext(patch.object(Path, "write_text"))
        self.read = self.enterContext(patch.object(Path, "read_text"))
        self.request = self.enterContext(patch.object(
            requests.Session, "request", side_effect=AssertionError("v1 import must stay offline"),
        ))

    def rebuild(self, flags, *daily):
        self.read.side_effect = [json.dumps(data) for data in (*daily, self.original)]
        self.assertEqual(main(self.args + flags), 0)
        self.write.assert_called_once()
        raw = self.write.call_args.args[0]
        self.assertEqual(json.loads(raw)["schema_version"], 2)
        self.assertIn("raw UTF-8 JSON", self.log.getvalue())
        return decode_benchmark(base64.b64encode(raw.encode()).decode())

    def test_from_v1_with_supplied_daily_series_needs_no_store_credentials(self):
        asa = {day: "2.75" for day in self.original["days"]}
        stripe = {day: "5.25" for day in self.original["days"]}
        with patch("build_marketing_benchmark.os.environ", {}):
            rebuilt = self.rebuild(
                ["--asa-daily-json", "asa.json", "--stripe-daily-json", "stripe.json"],
                asa, stripe,
            )
        self.request.assert_not_called()
        self.assertEqual(len(rebuilt["days"]), 31)
        self.assertFalse(rebuilt["exclusions"])

    def test_retains_each_daily_value_and_reports_diff_with_exclusion(self):
        stripe = {day: "-11.19" for day in self.original["days"]}
        result = self.rebuild(["--asa-exclude", "--stripe-daily-json", "stripe.json"], stripe)
        self.assertEqual(result["exclusions"], {"Apple Search Ads"})
        for day, item in result["days"].items():
            self.assertNotIn("Apple Search Ads", item["spend"])
            self.assertEqual(item["revenue"]["Web (Stripe)"], Decimal("-11.19"))
            values = [
                str(item[section][name])
                for section, names in self.original["categories"].items()
                for name in names
            ]
            self.assertEqual(values, self.original["days"][day])
        log = self.log.getvalue()
        for names in self.original["categories"].values():
            for name in names:
                self.assertIn(f"{name}: 0/31 days changed", log)
        self.assertIn("Apple Search Ads: excluded", log)
        self.assertIn("Web (Stripe): added", log)

    def test_asa_daily_and_stripe_asserted_zero(self):
        asa = {day: "53.08" for day in self.original["days"]}
        result = self.rebuild(["--asa-daily-json", "asa.json", "--stripe-zero"], asa)
        self.assertFalse(result["exclusions"])
        for item in result["days"].values():
            self.assertEqual(item["spend"]["Apple Search Ads"], Decimal("53.08"))
            self.assertEqual(item["revenue"]["Web (Stripe)"], Decimal(0))

    def test_asa_asserted_zero_and_stripe_excluded(self):
        result = self.rebuild(["--asa-zero", "--stripe-exclude"])
        self.assertEqual(result["exclusions"], {"Web (Stripe)"})
        for item in result["days"].values():
            self.assertEqual(item["spend"]["Apple Search Ads"], Decimal(0))
            self.assertNotIn("Web (Stripe)", item["revenue"])

    def test_refuses_to_overwrite_original(self):
        with patch.object(Path, "exists", return_value=True), patch.object(
            Path, "samefile", return_value=True
        ):
            with self.assertRaisesRegex(BuildError, "separate"):
                self.rebuild(["--asa-zero", "--stripe-exclude"])
        self.write.assert_not_called()

    def test_all_input_paths_are_protected_before_fetching_or_reading(self):
        for original in ("--from-v1", "--influencer-daily-json"):
            inputs = {
                original: "original.json",
                "--ads-credentials-json": "credentials.json",
                "--asa-daily-json": "asa.json",
                "--stripe-daily-json": "stripe.json",
            }
            args = ["--month", "2026-03"]
            for flag, path in inputs.items():
                args.extend([flag, path])
            for path in inputs.values():
                with self.subTest(original=original, output=path):
                    with self.assertRaisesRegex(BuildError, "separate"):
                        main(args + ["--output", f"subdir/../{path}"])
        self.read.assert_not_called()
        self.write.assert_not_called()

    def test_rejects_missing_or_conflicting_flags(self):
        for flags in (["--asa-zero"], ["--stripe-zero"],
                      ["--asa-zero", "--stripe-zero", "--stripe-exclude"],
                      ["--asa-zero", "--stripe-zero", "--influencer-zero"]):
            with self.subTest(flags=flags), self.assertRaises(SystemExit):
                main(self.args + flags)
        self.write.assert_not_called()

    def test_refuses_invalid_original(self):
        self.original["days"]["2026-03-03"][3] = 100
        with self.assertRaisesRegex(BenchmarkError, "decimal string"):
            self.rebuild(["--asa-zero", "--stripe-exclude"])
        self.write.assert_not_called()

    def test_requires_same_month(self):
        self.args[1] = "2026-04"
        with self.assertRaisesRegex(BuildError, "month must match"):
            self.rebuild(["--asa-zero", "--stripe-exclude"])
        self.write.assert_not_called()

    def test_blocks_write_if_serialization_changes_a_day(self):
        def changed(*args):
            rebuilt = build_payload(*args)
            rebuilt["days"]["2026-03-04"][0] = "0"
            return rebuilt

        with patch("build_marketing_benchmark.build_payload", side_effect=changed):
            with self.assertRaisesRegex(BuildError, "changed retained"):
                self.rebuild(["--asa-zero", "--stripe-exclude"])
        self.assertIn("App Store: 1/31 days changed 2026-03-04", self.log.getvalue())
        self.write.assert_not_called()


if __name__ == "__main__":
    unittest.main()
