import base64
import calendar
import io
import json
import runpy
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, mock_open, patch

from PIL import ImageDraw

import adspend_fetch
import marketing_net
import pnl_email
import pnl_image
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
            report = build_report(config, today, self.sources(), apple_scope_daily={today: Decimal(amount)},
                                  cutoffs={"App Store": date(2026, 12, 20)})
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
        self.assertEqual(report["comparison"]["value"], Amount(Decimal("12585")))
        self.assertNotIn("Comparison excludes", render(report))

    def test_source_failure_excludes_only_that_source_from_comparison(self):
        report = build_report(
            load_config(ENV),
            date(2026, 8, 10),
            self.sources(meta=lambda: Unavailable("expired")),
        )
        self.assertEqual(report["comparison"]["value"], Amount(Decimal("15570")))
        self.assertIn("Comparison excludes Meta Ads from both periods.", render(report))

    def test_card_and_text_disclose_missing_apple_and_excluded_stripe_once(self):
        config = load_config(dict(ENV, MARKETING_NET_BENCHMARK_V2_B64=benchmark_b64("Web (Stripe)")))
        report = build_report(config, date(2026, 12, 20), self.sources(
            apple=lambda: Unavailable("Apple Search Ads: missing daily metrics or inconsistent spend"),
            stripe=lambda: Unavailable("Stripe lascade: invoice association unavailable"),
        ))
        text = render(report)
        with patch.object(ImageDraw.ImageDraw, "text", autospec=True,
                          side_effect=ImageDraw.ImageDraw.text) as draw:
            marketing_net.render_png(report)
        lines = [call.args[2] for call in draw.call_args_list]
        note = "Comparison excludes Apple Search Ads, Web (Stripe) from both periods."
        self.assertEqual(text.count("Comparison excludes"), 1)
        self.assertIn(note, text)
        self.assertEqual([line for line in lines if line.startswith("Comparison excludes")], [note])
        # Both periods use the remaining five sources: 12,955 - 20 * (30 - 6).
        self.assertIn("vs Mar 1–20 · +$12,475", text)
        self.assertEqual(lines[lines.index("vs Mar 1–20") + 1], "+$12,475")
        for label, reason in (("Apple Search Ads", "incomplete daily spend"),
                              ("Web (Stripe)", "invoice association unavailable")):
            self.assertIn(f"{label} · unavailable", text)
            self.assertEqual(lines[lines.index(label) + 1], "unavailable")
            self.assertIn(f"⚠️ {label}: {reason}", text)
            self.assertIn(f"! {label}: {reason}", lines)


class FixedDateReportTest(unittest.TestCase):
    def test_dec_21_card_and_charts_use_the_same_completed_dec_20_source_rows(self):
        today = date(2026, 12, 21)
        completed = date(2026, 12, 20)
        now = datetime(2026, 12, 21, 18, tzinfo=pnl_stripe.REPORTING_TZ)

        def daily(amount):
            values = {today.replace(day=d): Decimal("0") for d in range(1, 21)}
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

    def test_ist_build_uses_real_coverage_and_the_run_rate_date(self):
        # At the gate it is still the 15th in UTC. Dubai and IST have rolled.
        now = datetime(2026, 12, 15, 23, 35, tzinfo=timezone.utc)
        report_day = date(2026, 12, 15)
        dates = [date(2026, 12, n) for n in range(1, 16)]
        config = load_config(ENV)
        table = RateTable({}, report_day)

        def rows(end, value):
            return dict.fromkeys(dates[:end], Decimal(value))

        self.enterContext(patch.multiple(
            marketing_net, DayCache=Mock(return_value=None), build_rate_table=Mock(return_value=table),
            fetch_playstore_daily=Mock(return_value=rows(13, 20)),
            fetch_stripe_daily=Mock(return_value=rows(15, 8)),
            fetch_head_spend_daily=Mock(return_value=rows(15, 1)),
            fetch_google_ads_daily=Mock(return_value=rows(14, 2)),
            fetch_meta_ads_daily=Mock(return_value=rows(14, 3)),
            fetch_apple_ads_daily=Mock(return_value=rows(15, 5)),
        ))
        for available in (15, 14, 12):
            with self.subTest(app_store_through=available):
                requested = []

                def fetch_day(config, day):
                    requested.append(day)
                    if day.day <= available:
                        return "Provider\tDeveloper Proceeds\tUnits\tCurrency of Proceeds\nA\t10\t1\tUSD\n"

                with patch("pnl_appstore._fetch_day", side_effect=fetch_day):
                    report, charts = marketing_net.collect(config, report_day, now)
                self.assertEqual(requested, dates)
                self.assertEqual(report["cutoffs"]["App Store"], dates[available - 1])
                self.assertEqual(report["cutoffs"]["Play Store"], dates[12])
                # Live and March both use the exact same rates per day here.
                expected = 10 * available + 20 * 13 + 8 * 15 - (1 + 5) * 15 - (2 + 3) * 14
                self.assertEqual(report["comparison"]["current_net"], Amount(Decimal(expected)))
                self.assertEqual(report["comparison"]["reference_net"], Amount(Decimal(expected)))
                warnings = ["Play Store: trailing sales days excluded"]
                if available < 14:
                    warnings.insert(0, "App Store: publication more than one day behind")
                self.assertEqual(report["warnings"], warnings)
                self.assertEqual(max(charts["current_daily"]), min(13, available))
                self.assertEqual(charts["estimate"][31], Decimal(27 * 31))
                marketing_net.build_rate_table.assert_called_with([], report_day)
                marketing_net.fetch_playstore_daily.assert_called_with(config["playstore"], report_day, table)
                marketing_net.fetch_google_ads_daily.assert_called_with({}, report_day, table, now=now)

    def test_estimated_zero_is_labelled_in_the_sealed_report_and_charts(self):
        today = date(2026, 8, 3)
        now = datetime(2026, 8, 4, 12, 5, tzinfo=timezone.utc)
        table = RateTable({}, today)
        days = {today.replace(day=n): Decimal(1) for n in range(1, 4)}

        def search(token, account, query):
            if account == "manager":
                return [{"customerClient": {"id": child, "timeZone": "America/Los_Angeles"}}
                        for child in ("111", "222")]
            return []

        google = marketing_net.fetch_google_ads_daily(
            {"login_customer_id": "manager"}, today, table, search=search, now=now,
        )
        with patch("pnl_metaads._account_zone", return_value="America/Los_Angeles"):
            meta = marketing_net.fetch_meta_ads_daily(
                {"token": "t", "account_ids": ["111", "222"]}, today, table, now=now,
                insights=lambda token, account, start, end: [
                    {"date_start": "2026-08-01" if account == "111" else "2026-08-03", "spend": "4"}
                ],
            )
        with patch.multiple(
            marketing_net, DayCache=Mock(), build_rate_table=Mock(return_value=table),
            fetch_appstore_daily=Mock(return_value=days), fetch_playstore_daily=Mock(return_value=days),
            fetch_stripe_daily=Mock(return_value=days), fetch_google_ads_daily=Mock(return_value=google),
            fetch_meta_ads_daily=Mock(return_value=meta), fetch_apple_ads_daily=Mock(return_value=days),
            fetch_head_spend_daily=Mock(return_value=days),
        ):
            report, charts = marketing_net.collect(load_config(ENV), today, now)
        report, charts = json.loads(
            json.dumps([report, charts], default=marketing_net._encode_value),
            object_hook=marketing_net._decode_value,
        )
        self.assertEqual(report["estimated_from"], {"Google Ads": date(2026, 8, 1), "Meta Ads": date(2026, 8, 2)})
        self.assertEqual(report["spend"]["Google Ads"], Amount(Decimal(0)))
        self.assertEqual(report["spend"]["Meta Ads"], Amount(Decimal(8)))
        self.assertEqual(charts["current_daily"][3], Decimal(-3))
        _, html, text = pnl_email.render(report, charts, today)
        telegram = render(report)
        self.assertIn("Google Ads (estimated) · $0", telegram)
        self.assertIn("Google Ads (estimated): $0", text)
        self.assertIn("Meta Ads (estimated): $8", text)
        with patch.object(ImageDraw.ImageDraw, "text", autospec=True,
                          side_effect=ImageDraw.ImageDraw.text) as draw:
            marketing_net.render_png(report)
        card = [c.args[2] for c in draw.call_args_list]
        self.assertEqual(card[card.index("Google Ads (estimated)") + 1], "$0")
        for body in (html, text, telegram, "\n".join(card)):
            self.assertIn("Google Ads (estimated)", body)
            self.assertIn("Meta Ads (estimated)", body)
            self.assertIn("Google Ads: missing spend rows estimated at $0 from Aug 1", body)
            self.assertIn("Meta Ads: missing spend rows estimated at $0 from Aug 2", body)
        for c in draw.call_args_list:
            if "estimated" in c.args[2]:
                self.assertLessEqual(c.kwargs["font"].getlength(c.args[2]), pnl_image.WIDTH - 2 * pnl_image.PAD)
        for body in (html, text):
            self.assertIn("Aug 3 (includes estimated ad spend)", body)
        for renderer in (marketing_net.render_daily_marketing_net_png,
                         marketing_net.render_cumulative_marketing_net_png):
            with patch.object(ImageDraw.ImageDraw, "text", autospec=True,
                              side_effect=ImageDraw.ImageDraw.text) as draw:
                renderer(charts)
            self.assertTrue(any("Aug 3 (includes estimated ad spend)" in c.args[2] for c in draw.call_args_list))

    def test_jan_first_email_discloses_missing_december_influencer_spend(self):
        report_day = date(2026, 12, 31)
        now = datetime(2026, 12, 31, 23, 35, tzinfo=timezone.utc)
        days = {report_day.replace(day=n): Decimal(1) for n in range(1, 32)}
        with patch("pnl_spend.fetch_head_spend") as spend, patch.multiple(
            marketing_net, DayCache=Mock(), build_rate_table=Mock(return_value=RateTable({}, report_day)),
            fetch_appstore_daily=Mock(return_value=days), fetch_playstore_daily=Mock(return_value=days),
            fetch_stripe_daily=Mock(return_value=days), fetch_google_ads_daily=Mock(return_value=days),
            fetch_meta_ads_daily=Mock(return_value=days), fetch_apple_ads_daily=Mock(return_value=days),
        ):
            report, charts = marketing_net.collect(load_config(ENV), report_day, now)
        spend.assert_not_called()
        subject, html, text = pnl_email.render(report, charts, report_day)
        self.assertIn("Partial net", subject)
        self.assertIn("$868 below March", subject)
        for body in (html, text, render(report)):
            self.assertIn("Influencer spend is missing for Dec 1–31.", body)
            self.assertIn("Comparison excludes Influencer from both periods.", body)

    def test_recovering_december_in_january_uses_run_fx_and_refuses_current_month_spend(self):
        report_day = date(2026, 12, 29)
        run = datetime(2027, 1, 3, 6, tzinfo=pnl_stripe.REPORTING_TZ)
        table = RateTable({}, date(2027, 1, 2))
        days = {report_day.replace(day=n): Decimal(1) for n in range(1, 30)}
        with patch("pnl_spend.fetch_head_spend") as spend, patch.multiple(
            marketing_net, DayCache=Mock(), build_rate_table=Mock(return_value=table),
            fetch_appstore_daily=Mock(return_value=days), fetch_playstore_daily=Mock(return_value=days),
            fetch_stripe_daily=Mock(return_value=days), fetch_google_ads_daily=Mock(return_value=days),
            fetch_meta_ads_daily=Mock(return_value=days), fetch_apple_ads_daily=Mock(return_value=days),
        ):
            report, charts = marketing_net.collect(load_config(ENV), report_day, run)
            marketing_net.build_rate_table.assert_called_once_with([], date(2027, 1, 2))
            self.assertIs(marketing_net.fetch_playstore_daily.call_args.args[2], table)
        spend.assert_not_called()
        self.assertEqual(report["month_label"], "Dec 1–29")
        self.assertEqual(report["warnings"], ["Influencer: outside PNL’s current month"])
        self.assertEqual(charts["warning"], "Influencer: outside PNL’s current month")
        self.assertEqual(report["comparison"]["value"], Amount(Decimal("-812")))


class PublicDiagnosticsTest(unittest.TestCase):
    marker = "private-fixture-value"
    reason = f"Google Ads: https://example.invalid/?access_token={marker}"

    def test_returned_failure_and_notify_error_never_reach_artifacts_or_logs(self):
        # Capture both bytes and the text drawn into each PNG, since reading
        # a compressed file alone cannot detect a credential drawn as pixels.
        output = mock_open()
        # Keep Google as the single unavailable source in all three images.
        covered = {date(2026, 12, n): Decimal(0) for n in range(1, 21)}
        self.enterContext(patch.object(marketing_net, "os", environ=ENV))
        self.enterContext(patch.object(marketing_net, "open", output, create=True))
        self.enterContext(patch.object(marketing_net, "datetime")).now.return_value = datetime(
            2026, 12, 21, 6, tzinfo=timezone.utc
        )
        self.enterContext(patch.multiple(
            marketing_net, DayCache=Mock(),
            build_rate_table=Mock(return_value=RateTable({}, date(2026, 12, 20), missing={self.reason})),
            fetch_appstore_daily=Mock(return_value=covered),
            fetch_playstore_daily=Mock(return_value=covered),
            fetch_stripe_daily=Mock(return_value=covered),
            fetch_head_spend_daily=Mock(return_value=covered),
            fetch_meta_ads_daily=Mock(return_value=covered),
            fetch_google_ads_daily=Mock(return_value=Unavailable(self.reason)),
            fetch_apple_ads_daily=Mock(return_value=covered),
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


class ChannelTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        self.env = dict(ENV, GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_RUN_ID="123")
        del self.env["TELEGRAM_BOT_TOKEN"], self.env["MARKETING_NET_CHAT_ID"]
        self.enterContext(patch.object(marketing_net, "os", environ=self.env))
        self.enterContext(patch.object(marketing_net, "datetime")).now.return_value = datetime(
            2026, 11, 4, 18, tzinfo=pnl_stripe.REPORTING_TZ
        )

        def daily(value, end=3):
            return Mock(return_value={date(2026, 11, day): Decimal(value) for day in range(1, end + 1)})

        self.album = Mock()
        self.enterContext(patch.multiple(
            marketing_net, DayCache=Mock(), build_rate_table=Mock(return_value=None),
            fetch_appstore_daily=daily(40, 2), fetch_playstore_daily=daily(20),
            fetch_stripe_daily=daily(10),
            fetch_head_spend_daily=daily(3), fetch_google_ads_daily=daily(2),
            fetch_meta_ads_daily=daily(4), fetch_apple_ads_daily=daily(1),
            render_png=Mock(return_value=b"card"),
            render_cumulative_marketing_net_png=Mock(return_value=b"cumulative"),
            render_daily_marketing_net_png=Mock(return_value=b"daily"),
            telegram_send_media_group=self.album,
            telegram_send=Mock(side_effect=AssertionError),
            telegram_send_photo=Mock(side_effect=AssertionError),
        ))
        self.post = self.enterContext(patch("delivery.requests.post", return_value=Mock(status_code=200)))

    def build_snapshot(self):
        # A Jan 31 delivery has a Jan 30 reporting and FX date. Simulate
        # the backup after Dubai midnight with no data credentials available.
        day = date(2027, 1, 31)
        self.env.update(GITHUB_EVENT_NAME="schedule")
        marketing_net.datetime.now.return_value = datetime(2027, 1, 31, 13, 5, tzinfo=timezone.utc)
        for fetch in (marketing_net.fetch_appstore_daily, marketing_net.fetch_playstore_daily,
                      marketing_net.fetch_stripe_daily, marketing_net.fetch_head_spend_daily,
                      marketing_net.fetch_google_ads_daily, marketing_net.fetch_meta_ads_daily,
                      marketing_net.fetch_apple_ads_daily):
            fetch.return_value = {date(2027, 1, d.day): value for d, value in fetch.return_value.items()}
        self.assertEqual(marketing_net.main(["--daily", "--delivery-date", str(day)]), 0)
        marketing_net.build_rate_table.assert_called_once_with([], date(2027, 1, 30))
        self.assertTrue(Path("out/marketing-net-daily.html").exists())
        self.assertTrue(Path("message.png").exists())
        self.post.assert_not_called()
        self.album.assert_not_called()
        self.env.pop("PNL_API_KEY")
        marketing_net.datetime.now.return_value = datetime(2027, 1, 31, 20, 11, tzinfo=timezone.utc)
        self.verify = self.enterContext(patch("pnl_editions.verify_attempt"))
        self.now = self.enterContext(patch("gate.now_utc"))
        self.now.return_value = datetime(2027, 1, 31, 13, 58, tzinfo=timezone.utc)
        self.day = day

    def deliver(self, channel):
        args = [channel, "--delivery-date", str(self.day)]
        self.assertEqual(marketing_net.main(["--preflight", *args]), 0)
        self.assertEqual(marketing_net.main(["--send", *args]), 0)

    def test_daily_build_once_then_release_both_with_the_dated_key(self):
        self.env.update(RESEND_API_KEY="example", MAIL_TO="ignored",
                        TELEGRAM_BOT_TOKEN="t", MARKETING_NET_CHAT_ID="-1")
        self.build_snapshot()

        def release(day, zone, target):
            self.assertEqual(day, self.day)
            self.assertEqual(zone, "America/Los_Angeles")
            self.now.return_value = datetime(2027, 1, 31, 14, tzinfo=timezone.utc) if target == "06:00" else (
                datetime(2027, 1, 31, 13, 58, tzinfo=timezone.utc)
            )

        with patch("hold.hold_until", side_effect=release) as hold:
            self.deliver("email")
            self.deliver("telegram")
        self.assertEqual([c.args[2] for c in hold.call_args_list], ["05:58", "06:00"] * 2)
        self.assertEqual([c.args[1] for c in self.verify.call_args_list], ["email", "telegram"])
        self.album.assert_called_once()
        self.post.assert_called_once()
        request = self.post.call_args.kwargs
        self.assertEqual(request["headers"]["Idempotency-Key"], "marketing-net/daily/2027-01-31")
        body = json.loads(request["data"])
        self.assertEqual(body["to"], ["cherian@lascade.com"])
        self.assertEqual(body["subject"], "Marketing net · Sat 30 Jan · $140 · $69 above March")
        self.assertIn("$140", body["html"])
        self.assertIn("Net · $140", Path("message.html").read_text())
        for fetch in (marketing_net.fetch_appstore_daily, marketing_net.fetch_playstore_daily,
                      marketing_net.fetch_stripe_daily, marketing_net.fetch_head_spend_daily,
                      marketing_net.fetch_google_ads_daily, marketing_net.fetch_meta_ads_daily,
                      marketing_net.fetch_apple_ads_daily):
            fetch.assert_called_once()
            self.assertIn(date(2027, 1, 30), fetch.call_args.args)

    def test_daily_telegram_credential_failure_records_email_and_only_retries_telegram(self):
        self.env.update(RESEND_API_KEY="example")
        self.build_snapshot()
        with self.assertRaisesRegex(ConfigError, "TELEGRAM_BOT_TOKEN"):
            self.deliver("telegram")
        self.verify.assert_not_called()
        self.env.update(GITHUB_EVENT_NAME="workflow_dispatch", RECOVERY="true")
        self.deliver("email")
        self.album.assert_not_called()
        self.env.update(TELEGRAM_BOT_TOKEN="t", MARKETING_NET_CHAT_ID="-1")
        self.deliver("telegram")
        self.album.assert_called_once()
        self.post.assert_called_once()
        marketing_net.build_rate_table.assert_called_once()

    def test_daily_resend_credential_failure_records_telegram_and_only_retries_email(self):
        self.env.update(TELEGRAM_BOT_TOKEN="t", MARKETING_NET_CHAT_ID="-1")
        self.build_snapshot()
        frozen = json.loads(Path("out/frozen-marketing-net-daily.json").read_text())["body"]
        with self.assertRaisesRegex(ConfigError, "RESEND_API_KEY"):
            self.deliver("email")
        self.verify.assert_not_called()
        self.env.update(GITHUB_EVENT_NAME="workflow_dispatch", RECOVERY="true")
        self.deliver("telegram")
        self.post.assert_not_called()
        self.env.update(RESEND_API_KEY="example")
        # A fresh checkout has only the unsealed bytes of the original report.
        import shutil
        with tempfile.TemporaryDirectory() as work:
            shutil.copytree("out", Path(work) / "out")
            with chdir(work):
                self.deliver("email")
        self.album.assert_called_once()
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.kwargs["data"], frozen)
        marketing_net.build_rate_table.assert_called_once()

    def test_oversleep_or_overdue_schedule_never_posts_even_with_no_receipt(self):
        self.env.update(TELEGRAM_BOT_TOKEN="t", MARKETING_NET_CHAT_ID="-1", RESEND_API_KEY="example")
        self.build_snapshot()
        late = datetime(2027, 1, 31, 20, 31, tzinfo=timezone.utc)
        for channel in ("email", "telegram"):
            self.now.return_value = late
            with self.assertRaisesRegex(ConfigError, "Overdue"):
                marketing_net.release_snapshot(channel, self.day)
            self.now.return_value = datetime(2027, 1, 31, 13, 58, tzinfo=timezone.utc)
            with patch("hold.hold_until", side_effect=lambda *a: setattr(self.now, "return_value", late)):
                with self.assertRaisesRegex(ConfigError, "Outside scheduled"):
                    marketing_net.release_snapshot(channel, self.day)
        self.post.assert_not_called()
        self.album.assert_not_called()

    def test_lost_attempt_record_or_mismatched_envelope_cannot_send(self):
        self.env.update(TELEGRAM_BOT_TOKEN="t", MARKETING_NET_CHAT_ID="-1", RESEND_API_KEY="example")
        self.build_snapshot()
        self.env.update(GITHUB_EVENT_NAME="workflow_dispatch", RECOVERY="true")
        self.verify.side_effect = RuntimeError("lost marker")
        with self.assertRaisesRegex(RuntimeError, "lost marker"):
            self.deliver("telegram")
        with self.assertRaisesRegex(ConfigError, "Wrong snapshot date"):
            marketing_net.snapshot_sender("email", date(2027, 2, 1))
        f = Path("out/frozen-marketing-net-daily.json")
        f.write_text(f.read_text().replace("cherian@lascade.com", "other@example.org"))
        with self.assertRaisesRegex(ConfigError, "Unexpected frozen email"):
            self.deliver("email")
        self.post.assert_not_called()
        self.album.assert_not_called()

    def test_daily_preview_has_no_hold_or_receipts(self):
        with patch("hold.hold_until") as hold, patch("gate.emit") as emit:
            self.assertEqual(marketing_net.main(["--daily", "--dry-run"]), 0)
        hold.assert_not_called()
        emit.assert_not_called()
        self.post.assert_not_called()
        self.album.assert_not_called()
        self.assertTrue(Path("out/marketing-net-daily.html").exists())
        self.assertTrue(Path("message.png").exists())

    def test_email_dispatch_without_telegram_credentials_uses_fixed_addresses(self):
        self.env.update(RESEND_API_KEY="example", MAIL_TO="other@example.org")
        self.assertEqual(marketing_net.main(["--email-only"]), 0)
        self.album.assert_not_called()
        marketing_net.render_png.assert_not_called()
        self.post.assert_called_once()
        request = self.post.call_args.kwargs
        self.assertEqual(request["headers"]["Idempotency-Key"], "marketing-net/manual/test/123")
        body = json.loads(request["data"])
        self.assertEqual(body["from"], "Lascade Marketing Net <noreply@metrics.lascade.com>")
        self.assertEqual(body["to"], ["cherian@lascade.com"])
        # Live: 2*40 + 3*(20+10-3-2-4-1) = 140. March: 2*10 + 3*(20+8-11) = 71.
        self.assertEqual(body["subject"], "Marketing net · Tue 3 Nov · $140 · $69 above March")
        self.assertIn("$140", body["html"])
        self.assertIn("+$69", body["html"])
        self.assertIn("$140, $69 above March", body["text"])

    def test_dry_run_needs_no_channel_credentials_and_cannot_send(self):
        self.assertEqual(marketing_net.main(["--email-only", "--dry-run"]), 0)
        self.assertIn("$140", Path("out/marketing-net-test.html").read_text())
        self.assertEqual(marketing_net.main(["--dry-run"]), 0)
        self.post.assert_not_called()
        self.album.assert_not_called()

    def test_email_delivery_requires_resend_and_manual_dispatch(self):
        with self.assertRaisesRegex(ConfigError, "RESEND_API_KEY"):
            marketing_net.main(["--email-only"])
        self.env.update(GITHUB_EVENT_NAME="schedule", RESEND_API_KEY="example")
        with self.assertRaisesRegex(ConfigError, "manual dispatch"):
            marketing_net.main(["--email-only"])
        self.post.assert_not_called()
        self.album.assert_not_called()

    def test_telegram_requires_its_own_credentials_only_at_delivery(self):
        self.env.update(TELEGRAM_CHAT_ID="-999")  # the PNL app's own chat
        with self.assertRaisesRegex(ConfigError, "TELEGRAM_BOT_TOKEN, MARKETING_NET_CHAT_ID"):
            marketing_net.main([])
        self.assertTrue(Path("message.png").exists())
        self.album.assert_not_called()
        self.env.update(TELEGRAM_BOT_TOKEN="t", MARKETING_NET_CHAT_ID="-1", GITHUB_EVENT_NAME="schedule")
        self.assertEqual(marketing_net.main([]), 0)
        self.album.assert_called_once_with("t", "-1", [
            ("marketing-net.png", b"card"),
            ("cumulative-marketing-net.png", b"cumulative"),
            ("daily-marketing-net.png", b"daily"),
        ], sleep=marketing_net._no_telegram_retry, post=marketing_net._telegram_post)
        self.post.assert_not_called()


class TransportTest(unittest.TestCase):
    """Telegram transport lives in notify; pnl_telegram only renders."""

    def test_ambiguous_telegram_result_never_reposts_album_card_or_fallback(self):
        import requests
        for card, charts in ((b"png", [("plot.png", b"chart")]), (b"png", []), (None, [])):
            with self.subTest(card=card, charts=charts), patch.dict("os.environ", ENV), patch(
                "requests.post", side_effect=[requests.ReadTimeout(), Mock(status_code=200)]
            ) as post:
                with self.assertRaisesRegex(marketing_net.NotifyError, "reconciliation"):
                    marketing_net.send_telegram("report", card, charts)
                post.assert_called_once()
                self.assertFalse(post.call_args.kwargs["allow_redirects"])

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
