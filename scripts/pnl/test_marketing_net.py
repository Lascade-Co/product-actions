import base64
import calendar
import io
import json
import runpy
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import Mock, mock_open, patch

from PIL import ImageDraw

import adspend_fetch
import marketing_net
import pnl_stripe
from marketing_net import ConfigError, build_report, load_config
from pnl_fx import RateTable
from pnl_money import Amount, Unavailable
from pnl_telegram import render


def benchmark_b64(*excluded):
    revenue = {"App Store": "10", "Play Store": "20", "Web (Stripe)": "8"}
    spend = {"Influencer": "1", "Google Ads": "2", "Meta Ads": "3", "Apple Search Ads": "5"}
    for label in excluded:
        revenue.pop(label, None)
        spend.pop(label, None)
    days = {}
    for day in range(1, calendar.monthrange(2026, 3)[1] + 1):
        days[f"2026-03-{day:02d}"] = [*revenue.values(), *spend.values()]
    raw = json.dumps({
        "schema_version": 2,
        "exclusions": list(excluded),
        "month": "2026-03",
        "currency": "USD",
        "categories": {
            "revenue": list(revenue),
            "spend": list(spend),
        },
        "days": days,
    }).encode()
    return base64.b64encode(raw).decode()


ENV = {
    "PNL_API_KEY": "k",
    "APPSTORE_ISSUER_ID": "i",
    "APPSTORE_KEY_ID": "kid",
    "APPSTORE_P8_B64": "cDhjb250ZW50",
    "APPSTORE_VENDOR_NUMBER": "v",
    "PLAYSTORE_SA_JSON_B64": "e30=",
    "PLAYSTORE_BUCKET": "b",
    "ADS_CREDENTIALS_JSON_B64": "eyJnb29nbGUiOiB7fSwgIm1ldGEiOiB7fX0=",
    "MARKETING_NET_BENCHMARK_V2_B64": benchmark_b64(),
    "STRIPE_API_KEY": "a",
    "STRIPE_API_KEY_MARINERADAR": "b",
    "STRIPE_API_KEY_TRAVELANIMATOR": "c",
    "TELEGRAM_BOT_TOKEN": "t",
    "MARKETING_NET_CHAT_ID": "-1",
}


class LoadConfigTest(unittest.TestCase):
    def test_missing_key_names_itself(self):
        env = dict(ENV)
        del env["PLAYSTORE_BUCKET"]
        with self.assertRaises(ConfigError) as caught:
            load_config(env)
        self.assertIn("PLAYSTORE_BUCKET", str(caught.exception))

    def test_never_falls_back_to_telegram_chat_id(self):
        env = dict(ENV)
        del env["MARKETING_NET_CHAT_ID"]
        env["TELEGRAM_CHAT_ID"] = "-999"  # the PNL app's own chat
        with self.assertRaises(ConfigError) as caught:
            load_config(env)
        self.assertIn("MARKETING_NET_CHAT_ID", str(caught.exception))

    def test_decodes_base64_payloads(self):
        config = load_config(ENV)
        self.assertEqual(config["appstore"]["p8"], "p8content")
        self.assertEqual(config["ads"], {"google": {}, "meta": {}})
        self.assertEqual(config["benchmark"]["month"], date(2026, 3, 1))

    def test_old_benchmark_cannot_supply_the_new_decoder(self):
        env = dict(ENV)
        env["MARKETING_NET_BENCHMARK_B64"] = env.pop("MARKETING_NET_BENCHMARK_V2_B64")
        with self.assertRaisesRegex(ConfigError, "MARKETING_NET_BENCHMARK_V2_B64"):
            load_config(env)

    def test_stripe_requires_all_three_accounts(self):
        self.assertEqual(load_config(ENV)["stripe"], {
            "lascade": "a", "marineradar": "b", "travelanimator": "c",
        })
        for key in ("STRIPE_API_KEY", "STRIPE_API_KEY_MARINERADAR", "STRIPE_API_KEY_TRAVELANIMATOR"):
            with self.subTest(key=key), self.assertRaisesRegex(ConfigError, key):
                load_config({**ENV, key: ""})

    def test_invalid_benchmark_names_the_key_without_echoing_it(self):
        env = dict(ENV, MARKETING_NET_BENCHMARK_V2_B64="very-secret-bad-value")
        with self.assertRaises(ConfigError) as caught:
            load_config(env)
        self.assertIn("MARKETING_NET_BENCHMARK_V2_B64", str(caught.exception))
        self.assertNotIn("very-secret", str(caught.exception))


class BuildReportTest(unittest.TestCase):
    def sources(self, **overrides):
        base = {
            "appstore": lambda: Amount(Decimal("12430")),
            "playstore": lambda: Amount(Decimal("8110")),
            "influencer": lambda: Amount(Decimal("350")),
            "google": lambda: Amount(Decimal("4220")),
            "meta": lambda: Amount(Decimal("3015")),
            "stripe": lambda: Amount(Decimal("100")),
            "apple": lambda: Amount(Decimal("200")),
        }
        base.update(overrides)
        return base

    def test_collects_all_seven_sources(self):
        report = build_report(load_config(ENV), date(2026, 8, 10), self.sources())
        self.assertEqual(report["revenue"]["App Store"], Amount(Decimal("12430")))
        self.assertEqual(report["spend"]["Meta Ads"], Amount(Decimal("3015")))
        self.assertEqual(report["revenue"]["Web (Stripe)"], Amount(Decimal("100")))
        self.assertEqual(report["spend"]["Apple Search Ads"], Amount(Decimal("200")))
        self.assertEqual(report["warnings"], [])

    def test_both_renderers_name_exclusions_and_measure_scope_each_run(self):
        config = load_config(dict(ENV, MARKETING_NET_BENCHMARK_V2_B64=benchmark_b64(
            "Web (Stripe)", "Apple Search Ads"
        )))
        today = date(2026, 12, 21)
        for amount in ("0.00", "13.17"):
            report = build_report(config, today, self.sources(), apple_scope_daily={today: Decimal(amount)})
            self.assertEqual(report["apple_scope_adjustment"], Amount(Decimal(amount)))
            self.assertEqual(report["benchmark_exclusions"], ["Apple Search Ads", "Web (Stripe)"])
            html = render(report)
            self.assertIn("Net · $12,855", html)  # all seven
            self.assertIn("vs Mar 1–21 · +$12,461", html)  # 12955 - (200 + 420 - 126)
            with patch.object(ImageDraw.ImageDraw, "text", autospec=True,
                              side_effect=ImageDraw.ImageDraw.text) as draw:
                marketing_net.render_png(report)
                lines = [call.args[2] for call in draw.call_args_list]
            for note in (
                f"Apple Ads includes ${amount} for app 6504743785 outside Metrics.",
                "Comparison excludes Apple Search Ads, Web (Stripe) from both periods.",
            ):
                self.assertIn(note, html)
                self.assertIn(note, lines)
            self.assertIn("$12,855", lines)
            self.assertIn("+$12,461", lines)

    def test_unavailable_apple_scope_never_shows_zero(self):
        report = build_report(load_config(ENV), date(2026, 12, 21),
                              self.sources(apple=lambda: Unavailable("HTTP 500")))
        self.assertIsInstance(report["apple_scope_adjustment"], Unavailable)
        self.assertIn("6504743785 is unavailable", render(report))
        self.assertIn("Apple Search Ads: source unavailable", report["warnings"])

    def test_fixed_local_diagnostic_can_be_displayed(self):
        sources = self.sources(
            influencer=lambda: Unavailable("PNL daily spend attribution is unavailable"),
            stripe=lambda: Unavailable("Stripe lascade: invoice association unavailable"),
        )
        report = build_report(load_config(ENV), date(2026, 8, 10), sources)
        self.assertEqual(report["warnings"], [
            "Web (Stripe): invoice association unavailable",
            "Influencer: daily attribution unavailable",
        ])

    def test_a_raising_source_does_not_abort_the_run(self):
        def boom():
            raise OSError("https://example.invalid/?access_token=private-fixture")

        report = build_report(load_config(ENV), date(2026, 8, 10), self.sources(google=boom))
        self.assertEqual(report["spend"]["Google Ads"], Unavailable("OSError"))
        self.assertEqual(report["warnings"], ["Google Ads: OSError"])
        self.assertNotIn("private-fixture", render(report))
        with patch.object(ImageDraw.ImageDraw, "text", autospec=True,
                          side_effect=ImageDraw.ImageDraw.text) as draw:
            marketing_net.render_png(report)
            self.assertNotIn("private-fixture", " ".join(c.args[2] for c in draw.call_args_list))

    def test_a_currency_nobody_could_price_is_reported(self):
        table = RateTable({}, date(2026, 8, 9), missing={"XYZ"})
        report = build_report(load_config(ENV), date(2026, 8, 10), self.sources(), table)
        self.assertEqual(report["warnings"], ["USD exchange rates unavailable for one or more currencies"])

    def test_month_label_spans_first_to_today(self):
        report = build_report(load_config(ENV), date(2026, 8, 10), self.sources())
        self.assertEqual(report["month_label"], "Aug 1–10")

    def test_adds_same_day_march_comparison(self):
        report = build_report(load_config(ENV), date(2026, 8, 10), self.sources())
        self.assertEqual(report["comparison"]["label"], "vs Mar 1–10")
        self.assertIsInstance(report["comparison"]["value"], Amount)

    def test_source_failure_makes_comparison_unavailable(self):
        report = build_report(
            load_config(ENV),
            date(2026, 8, 10),
            self.sources(meta=lambda: Unavailable("expired")),
        )
        self.assertIsInstance(report["comparison"]["value"], Unavailable)


class FixedDateReportTest(unittest.TestCase):
    def test_dec_21_card_and_charts_use_the_same_completed_dec_20_source_rows(self):
        today = date(2026, 12, 21)
        completed = date(2026, 12, 20)
        now = datetime(2026, 12, 21, 18, tzinfo=pnl_stripe.REPORTING_TZ)

        def daily(amount):
            values = {today.replace(day=d): Decimal("0") for d in range(1, 22)}
            values[completed] = Decimal(amount)
            return values

        def campaign(app, amount):
            return adspend_fetch.Row(
                adspend_fetch.APPLE, "9", "Asia/Dubai", "USD", f"campaign-{app}",
                "", completed, Decimal(amount), None, adam_id=app,
            )

        def balance(key, path, params):
            # MarineRadar charge on Dec 20 in Dubai, Dec 19 in UTC.
            rows = [{
                "type": "charge", "created": int(datetime(
                    2026, 12, 20, 1, tzinfo=pnl_stripe.REPORTING_TZ
                ).timestamp()),
                "currency": "usd", "net": 1120, "source": {"invoice": {"tax": 120, "currency": "usd"}},
            }] if key == "b" else []
            response = Mock(status_code=200)
            response.json.return_value = {"data": rows, "has_more": False}
            return response

        self.enterContext(patch.object(marketing_net, "os", environ=ENV))
        self.enterContext(patch.object(marketing_net, "open", mock_open(), create=True))
        self.enterContext(patch.object(marketing_net, "datetime")).now.return_value = now
        self.enterContext(patch.object(adspend_fetch, "fetch_apple", return_value=[
            campaign("111", "12.344"), campaign("6504743785", "1.23"),
        ]))
        self.enterContext(patch.object(pnl_stripe, "_get", side_effect=balance))
        self.enterContext(patch.multiple(
            marketing_net, DayCache=Mock(),
            build_rate_table=Mock(return_value=RateTable({}, completed)),
            fetch_appstore_daily=Mock(return_value=daily("100")),
            fetch_playstore_daily=Mock(return_value=daily("50")),
            fetch_head_spend=Mock(return_value=Amount(Decimal("1.2345"))),
            fetch_head_spend_daily=Mock(return_value=daily("1.2345")),
            fetch_meta_ads_daily=Mock(return_value=daily("2")),
            fetch_google_ads_daily=Mock(return_value=daily("3")),
        ))
        card = self.enterContext(patch.object(marketing_net, "render", wraps=render))
        chart = self.enterContext(patch.object(
            marketing_net, "render_daily_marketing_net_png",
            wraps=marketing_net.render_daily_marketing_net_png,
        ))
        with patch("builtins.print"):
            self.assertEqual(marketing_net.main(["--dry-run"]), 0)

        report = card.call_args.args[0]
        self.assertEqual(report["warnings"], [])
        self.assertEqual(report["revenue"]["Web (Stripe)"], Amount(Decimal("10.00")))
        apple = report["spend"]["Apple Search Ads"].usd
        self.assertEqual(apple - report["apple_scope_adjustment"].usd, Decimal("12.34"))
        self.assertIn("Apple Ads includes $1.23", render(report))
        self.assertIn("Net · $140", render(report))
        data = chart.call_args.args[0]
        self.assertIsNone(data["warning"])
        self.assertEqual(data["current_daily"][20], Decimal("140.1955"))
        self.assertNotIn(21, data["current_daily"])


class PublicDiagnosticsTest(unittest.TestCase):
    marker = "private-fixture-value"
    reason = f"Google Ads: https://example.invalid/?access_token={marker}"

    def test_returned_failure_and_notify_error_never_reach_artifacts_or_logs(self):
        # Capture both bytes and the text drawn into each PNG, since reading
        # a compressed file alone cannot detect a credential drawn as pixels.
        output = mock_open()
        self.enterContext(patch.object(marketing_net, "os", environ=ENV))
        self.enterContext(patch.object(marketing_net, "open", output, create=True))
        self.enterContext(patch.object(marketing_net, "datetime")).now.return_value = datetime(2026, 12, 21)
        self.enterContext(patch.multiple(
            marketing_net, DayCache=Mock(),
            build_rate_table=Mock(return_value=RateTable({}, date(2026, 12, 20), missing={self.reason})),
            fetch_appstore_daily=Mock(return_value={}),
            fetch_playstore_daily=Mock(return_value={}),
            fetch_stripe_daily=Mock(return_value={}),
            fetch_head_spend=Mock(return_value=Amount(Decimal("0"))),
            fetch_head_spend_daily=Mock(return_value={}),
            fetch_meta_ads_daily=Mock(return_value={}),
            fetch_google_ads_daily=Mock(return_value=Unavailable(self.reason)),
            fetch_apple_ads_daily=Mock(return_value={}),
        ))
        send = self.enterContext(patch.object(
            marketing_net, "telegram_send_media_group", side_effect=marketing_net.NotifyError(self.reason),
        ))
        self.enterContext(patch.object(marketing_net, "telegram_send_photo", side_effect=AssertionError))
        self.enterContext(patch.object(marketing_net, "telegram_send", side_effect=AssertionError))
        draw = self.enterContext(patch.object(
            ImageDraw.ImageDraw, "text", autospec=True, side_effect=ImageDraw.ImageDraw.text,
        ))
        card = self.enterContext(patch.object(marketing_net, "render", wraps=render))
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(marketing_net.main(["--dry-run"]), 0)
            self.assertEqual(marketing_net.main([]), 1)
        send.assert_called_once()
        self.assertEqual(stderr.getvalue(), "Telegram delivery failed: NotifyError\n")
        self.assertIn("Google Ads: source unavailable", stdout.getvalue())
        self.assertNotIn(self.marker, stdout.getvalue() + stderr.getvalue())
        self.assertNotIn(self.marker, repr(card.call_args_list))
        drawn = [call.args[2] for call in draw.call_args_list]
        self.assertNotIn(self.marker, " ".join(drawn))
        self.assertEqual(sum("Google Ads: source unavailable" in line for line in drawn), 6)
        writes = [call.args[0] for call in output().write.call_args_list]
        self.assertEqual(len(writes), 8)
        for content in writes:
            if isinstance(content, bytes):
                self.assertTrue(content.startswith(b"\x89PNG"))
                self.assertNotIn(self.marker.encode(), content)
            else:
                self.assertIn("Google Ads: source unavailable", content)
                self.assertNotIn(self.marker, content)

    def test_report_cli_suppresses_credential_bearing_exception_chain(self):
        def fail(*args):
            try:
                raise OSError(self.reason)
            except OSError as exc:
                raise RuntimeError(self.reason) from exc

        stderr = io.StringIO()
        with patch("sys.argv", ["marketing_net.py"]), patch("os.environ", ENV), \
                patch("pnl_fx.build_rate_table", side_effect=fail), redirect_stderr(stderr), \
                self.assertRaises(SystemExit) as exit_status:
            runpy.run_module("marketing_net", run_name="__main__")
        self.assertEqual(exit_status.exception.code, 1)
        self.assertEqual(stderr.getvalue(), "Marketing net failed: RuntimeError\n")


class TransportTest(unittest.TestCase):
    """Telegram transport lives in notify; pnl_telegram only renders."""

    def test_marketing_net_sends_through_notify(self):
        import marketing_net
        import notify

        self.assertIs(marketing_net.telegram_send, notify.telegram_send)
        self.assertIs(marketing_net.telegram_send_photo, notify.telegram_send_photo)
        self.assertIs(marketing_net.telegram_send_media_group, notify.telegram_send_media_group)
        self.assertIs(marketing_net.NotifyError, notify.NotifyError)

    def test_pnl_telegram_has_no_transport(self):
        import pnl_telegram

        for name in ("send", "send_photo", "send_media_group", "DeliveryError", "requests"):
            self.assertFalse(hasattr(pnl_telegram, name), name)
