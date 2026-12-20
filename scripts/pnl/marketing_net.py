#!/usr/bin/env python3
"""Marketing net — month-to-date revenue minus month-to-date marketing spend.

Composes seven independent sources for Telegram or a manual email test. The
PNL app deliberately refuses to book revenue for a month still in progress,
and this must never become a way around that.
"""

from __future__ import annotations

import base64
import json
import os
import sys
from datetime import date, datetime
from decimal import Decimal

from pnl_appleads import UNMAPPED_ADAM_ID, fetch_apple_ads_daily, load_ads_creds
from pnl_appstore import DayCache, fetch_appstore_daily, window_days
from pnl_benchmark import (
    BenchmarkError, ReportArgumentParser, comparison, decode_benchmark, run_cli, safe_reason,
)
from pnl_charts import (
    build_marketing_net_chart_data,
    render_cumulative_marketing_net_png,
    render_daily_marketing_net_png,
)
from pnl_fx import build_rate_table, rate_date
from pnl_googleads import fetch_google_ads_daily
from pnl_metaads import fetch_meta_ads_daily
from pnl_money import Amount, SourceValue, Unavailable
from pnl_playstore import fetch_playstore_daily
from pnl_spend import fetch_head_spend, fetch_head_spend_daily
from pnl_stripe import DEFAULT_ACCOUNTS, REPORTING_TZ, fetch_stripe_daily
from pnl_image import render_png
from notify import NotifyError, telegram_send, telegram_send_media_group, telegram_send_photo
from pnl_telegram import render

PNL_BASE_URL = "https://pnl.lascade.com"
# The normalized key, which contains a SPACE — PNL derives keys from card
# statement descriptors, so "AWS BILL" and "INFLUENCER MARKETING" are the shape.
# The underscored spelling 404s, which the endpoint reports rather than passing
# off as a quiet month.
HEAD = "INFLUENCER MARKETING"
APPSTORE_CACHE_DIR = ".appstore-cache"
EMAIL_FROM = "Lascade Marketing Net <noreply@metrics.lascade.com>"
EMAIL_TO = "cherian@lascade.com"

REQUIRED = [
    "PNL_API_KEY",
    "APPSTORE_ISSUER_ID",
    "APPSTORE_KEY_ID",
    "APPSTORE_P8_B64",
    "APPSTORE_VENDOR_NUMBER",
    "PLAYSTORE_SA_JSON_B64",
    "PLAYSTORE_BUCKET",
    "ADS_CREDENTIALS_JSON_B64",
    *(account["key_setting"] for account in DEFAULT_ACCOUNTS),
    "MARKETING_NET_BENCHMARK_V2_B64",
]

# No currency list is kept here. A fixed one is a standing silent-loss bug: the
# apps sell in ~56 currencies and the set moves with the markets they reach, so
# the day a new one appears the list is wrong and nothing says so. The table
# resolves whatever each report actually contains, at one rate date per ADR-0006.


class ConfigError(RuntimeError):
    pass


def _b64(value: str) -> str:
    return base64.b64decode(value).decode("utf-8")


def _require(env: dict, keys) -> None:
    missing = [key for key in keys if not env.get(key)]
    if missing:
        raise ConfigError(f"Missing required configuration: {', '.join(missing)}")


def load_config(env: dict) -> dict:
    _require(env, REQUIRED)
    try:
        benchmark = decode_benchmark(env["MARKETING_NET_BENCHMARK_V2_B64"])
    except BenchmarkError as exc:
        raise ConfigError(f"MARKETING_NET_BENCHMARK_V2_B64 is invalid: {exc}") from exc
    return {
        "pnl_api_key": env["PNL_API_KEY"],
        "appstore": {
            "issuer_id": env["APPSTORE_ISSUER_ID"],
            "key_id": env["APPSTORE_KEY_ID"],
            "p8": _b64(env["APPSTORE_P8_B64"]),
            "vendor_number": env["APPSTORE_VENDOR_NUMBER"],
        },
        "playstore": {
            "bucket": env["PLAYSTORE_BUCKET"],
            "credentials": json.loads(_b64(env["PLAYSTORE_SA_JSON_B64"])),
        },
        "ads": load_ads_creds(env),
        "stripe": {account["label"]: env[account["key_setting"]] for account in DEFAULT_ACCOUNTS},
        "benchmark": benchmark,
    }


def _call(source) -> SourceValue:
    try:
        return source()
    except Exception as exc:
        return Unavailable(safe_reason(exc))


def _daily_total(value) -> SourceValue:
    if isinstance(value, Unavailable):
        return value
    return Amount(sum(value.values(), Decimal("0")))


def build_report(config: dict, today: date, sources: dict, table=None, *, apple_scope_daily=None) -> dict:
    revenue = {
        "App Store": _call(sources["appstore"]),
        "Play Store": _call(sources["playstore"]),
        "Web (Stripe)": _call(sources["stripe"]),
    }
    spend = {
        "Influencer": _call(sources["influencer"]),
        "Google Ads": _call(sources["google"]),
        "Meta Ads": _call(sources["meta"]),
        "Apple Search Ads": _call(sources["apple"]),
    }
    warnings = []
    for section in (revenue, spend):
        for label, value in section.items():
            if isinstance(value, Unavailable):
                reason = safe_reason(value)
                section[label] = Unavailable(reason)
                warnings.append(f"{label}: {reason}")
    # Missing currency codes also originate in provider data.
    if getattr(table, "missing", None):
        warnings.append("USD exchange rates unavailable for one or more currencies")
    days = window_days(today)
    report = {
        "month_label": f"{today:%b} 1–{today.day}",
        "revenue": revenue,
        "spend": spend,
        "appstore_window_label": f"to {days[-1]:%b %-d}" if days else None,
        "warnings": warnings,
        "benchmark_exclusions": sorted(config["benchmark"]["exclusions"]),
        "apple_scope_adam_id": UNMAPPED_ADAM_ID,
        "apple_scope_adjustment": (
            _daily_total(apple_scope_daily)
            if apple_scope_daily and isinstance(spend["Apple Search Ads"], Amount)
            else Unavailable("Apple Search Ads scope unavailable")
        ),
    }
    report["comparison"] = comparison(report, config["benchmark"], today)
    return report


def _email_test(report: dict, chart_data: dict, today: date, dry_run: bool) -> int:
    # Keep the scheduled Telegram path independent of the email renderer.
    import delivery
    import pnl_email

    subject, html, text = pnl_email.render(report, chart_data, today)
    delivery.write_preview("marketing-net", "test", subject, html, text)
    if dry_run:
        return 0
    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        raise ConfigError("Email tests require a manual dispatch")
    _require(os.environ, ("RESEND_API_KEY", "GITHUB_RUN_ID"))
    key = delivery.idempotency_key(
        "marketing-net", "manual", test_to=EMAIL_TO, run_id=os.environ["GITHUB_RUN_ID"],
    )
    # Both addresses are pinned, including when MAIL_FROM is missing.
    path = delivery.freeze_envelope("out/frozen-marketing-net-test.json", key, {
        "from": EMAIL_FROM, "to": [EMAIL_TO], "subject": subject, "html": html, "text": text,
    })
    delivery.send_frozen(path, os.environ["RESEND_API_KEY"])
    return 0


def main(argv=None) -> int:
    parser = ReportArgumentParser(description="Post the marketing net to Telegram or test the email.")
    parser.add_argument("--dry-run", action="store_true", help="render but do not send")
    parser.add_argument("--email-only", action="store_true", help="manual email test, skip Telegram")
    args = parser.parse_args(argv)

    config = load_config(os.environ)
    today = datetime.now(REPORTING_TZ).date()
    # Seeded with nothing: every code is fetched the first time a report shows it.
    table = build_rate_table([], rate_date(today))

    appstore_daily = _call(
        lambda: fetch_appstore_daily(
            config["appstore"], today, table, cache=DayCache(APPSTORE_CACHE_DIR)
        )
    )
    playstore_daily = _call(
        lambda: fetch_playstore_daily(config["playstore"], today, table)
    )
    stripe_daily = _call(
        lambda: fetch_stripe_daily(config["stripe"], today, table)
    )
    influencer_total = _call(
        lambda: fetch_head_spend(PNL_BASE_URL, config["pnl_api_key"], HEAD)
    )
    influencer_daily = _call(
        lambda: fetch_head_spend_daily(
            PNL_BASE_URL, config["pnl_api_key"], HEAD, today
        )
    )
    google_daily = _call(
        lambda: fetch_google_ads_daily(config["ads"]["google"], today, table)
    )
    meta_daily = _call(
        lambda: fetch_meta_ads_daily(config["ads"]["meta"], today, table)
    )
    scope_daily = {}
    apple_daily = _call(
        lambda: fetch_apple_ads_daily(
            config["ads"].get("apple"), today, table, scope_daily=scope_daily
        )
    )
    sources = {
        "appstore": lambda: _daily_total(appstore_daily),
        "playstore": lambda: _daily_total(playstore_daily),
        "stripe": lambda: _daily_total(stripe_daily),
        "influencer": lambda: influencer_total,
        "google": lambda: _daily_total(google_daily),
        "meta": lambda: _daily_total(meta_daily),
        "apple": lambda: _daily_total(apple_daily),
    }

    report = build_report(config, today, sources, table, apple_scope_daily=scope_daily)
    chart_data = build_marketing_net_chart_data(
        today,
        {"App Store": appstore_daily, "Play Store": playstore_daily, "Web (Stripe)": stripe_daily},
        {
            "Influencer": influencer_daily,
            "Google Ads": google_daily,
            "Meta Ads": meta_daily,
            "Apple Search Ads": apple_daily,
        },
        config["benchmark"],
    )
    if args.email_only:
        return _email_test(report, chart_data, today, args.dry_run)

    html = render(report)
    with open("message.html", "w", encoding="utf-8") as handle:
        handle.write(html)

    # The card is the message; the text rendering survives only as a fallback,
    # because a missing font must not cost us the delivery entirely.
    png = None
    try:
        png = render_png(report)
        with open("message.png", "wb") as handle:
            handle.write(png)
    except Exception as exc:
        print(f"image rendering failed, falling back to text: {safe_reason(exc)}", file=sys.stderr)

    chart_images = []
    for filename, renderer in (
        ("cumulative-marketing-net.png", render_cumulative_marketing_net_png),
        ("daily-marketing-net.png", render_daily_marketing_net_png),
    ):
        try:
            rendered = renderer(chart_data)
            with open(filename, "wb") as handle:
                handle.write(rendered)
            chart_images.append((filename, rendered))
        except Exception as exc:
            print(f"{filename} rendering failed: {safe_reason(exc)}", file=sys.stderr)

    if args.dry_run:
        print(html)
        print(f"[dry run] image: {'message.png' if png else 'unavailable'}")
        for filename, _ in chart_images:
            print(f"[dry run] chart: {filename}")
        return 0

    # TELEGRAM_CHAT_ID belongs to the PNL app's own alerting in the same
    # Infisical project. Never fall back to it when this chat is missing.
    _require(os.environ, ("TELEGRAM_BOT_TOKEN", "MARKETING_NET_CHAT_ID"))
    token, chat_id = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["MARKETING_NET_CHAT_ID"]
    try:
        album = [("marketing-net.png", png), *chart_images] if png else []
        if len(album) >= 2:
            telegram_send_media_group(token, chat_id, album)
        elif png:
            telegram_send_photo(token, chat_id, png, filename="marketing-net.png")
        else:
            telegram_send(token, chat_id, html, parse_mode="HTML")
    except NotifyError as exc:
        # The only red condition: no message means no surface carrying the
        # warnings, so the workflow status is the sole remaining signal.
        print(f"Telegram delivery failed: {safe_reason(exc)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(run_cli(main, "Marketing net"))
