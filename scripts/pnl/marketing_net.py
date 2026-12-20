#!/usr/bin/env python3
"""Marketing net — month-to-date revenue minus month-to-date marketing spend.

Composes seven independent sources and posts one figure to Telegram. Nothing is
persisted: the PNL app deliberately refuses to book revenue for a month still in
progress, and this must never become a way around that.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from datetime import date, datetime
from decimal import Decimal

from pnl_appleads import UNMAPPED_ADAM_ID, fetch_apple_ads_daily, load_ads_creds
from pnl_appstore import DayCache, fetch_appstore_daily, window_days
from pnl_benchmark import BenchmarkError, comparison, decode_benchmark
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
from pnl_stripe import ACCOUNT_LABELS, REPORTING_TZ, fetch_stripe_daily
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

REQUIRED = [
    "PNL_API_KEY",
    "APPSTORE_ISSUER_ID",
    "APPSTORE_KEY_ID",
    "APPSTORE_P8_B64",
    "APPSTORE_VENDOR_NUMBER",
    "PLAYSTORE_SA_JSON_B64",
    "PLAYSTORE_BUCKET",
    "ADS_CREDENTIALS_JSON_B64",
    "MARKETING_NET_STRIPE_KEY_SETTINGS",
    "MARKETING_NET_BENCHMARK_V2_B64",
    "TELEGRAM_BOT_TOKEN",
    # Deliberately not TELEGRAM_CHAT_ID: that key exists in the same Infisical
    # project and belongs to the PNL app's own alerting. Falling back to it
    # would deliver to the wrong chat and succeed while doing so.
    "MARKETING_NET_CHAT_ID",
]

# No currency list is kept here. A fixed one is a standing silent-loss bug: the
# apps sell in ~56 currencies and the set moves with the markets they reach, so
# the day a new one appears the list is wrong and nothing says so. The table
# resolves whatever each report actually contains, at one rate date per ADR-0006.


class ConfigError(RuntimeError):
    pass


def _b64(value: str) -> str:
    return base64.b64decode(value).decode("utf-8")


def load_config(env: dict) -> dict:
    missing = [key for key in REQUIRED if not env.get(key)]
    if missing:
        raise ConfigError(f"Missing required configuration: {', '.join(missing)}")
    try:
        settings = json.loads(env["MARKETING_NET_STRIPE_KEY_SETTINGS"])
    except ValueError:
        raise ConfigError("Invalid MARKETING_NET_STRIPE_KEY_SETTINGS") from None
    if (not isinstance(settings, dict) or set(settings) != set(ACCOUNT_LABELS)
            or not all(isinstance(name, str) and "STRIPE" in name for name in settings.values())
            or len(set(settings.values())) != len(ACCOUNT_LABELS)):
        raise ConfigError("Expected one distinct Stripe key setting per account")
    for label, name in settings.items():
        if not env.get(name):
            raise ConfigError(f"Missing Stripe credential for {label}")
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
        "stripe": {label: env[name] for label, name in settings.items()},
        "benchmark": benchmark,
        "telegram_token": env["TELEGRAM_BOT_TOKEN"],
        "chat_id": env["MARKETING_NET_CHAT_ID"],
    }


def _call(source) -> SourceValue:
    try:
        return source()
    except Exception as exc:
        return Unavailable(f"{type(exc).__name__}: {exc}")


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
    warnings = [
        f"{label}: {value.reason}"
        for label, value in list(revenue.items()) + list(spend.items())
        if isinstance(value, Unavailable)
    ]
    # A currency nobody could price is reported even when every source still
    # produced a figure — the sources that met it withheld their whole total,
    # and the reader is owed the reason rather than a gap.
    unpriced = sorted(getattr(table, "missing", None) or ())
    if unpriced:
        warnings.append(f"No USD rate for: {', '.join(unpriced)}")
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


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Post the marketing net to Telegram.")
    parser.add_argument("--dry-run", action="store_true", help="render but do not send")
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
        print(f"image rendering failed, falling back to text: {exc}", file=sys.stderr)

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
            print(f"{filename} rendering failed: {exc}", file=sys.stderr)

    if args.dry_run:
        print(html)
        print(f"[dry run] image: {'message.png' if png else 'unavailable'}")
        for filename, _ in chart_images:
            print(f"[dry run] chart: {filename}")
        return 0

    try:
        album = [("marketing-net.png", png), *chart_images] if png else []
        if len(album) >= 2:
            telegram_send_media_group(config["telegram_token"], config["chat_id"], album)
        elif png:
            telegram_send_photo(config["telegram_token"], config["chat_id"], png, filename="marketing-net.png")
        else:
            telegram_send(config["telegram_token"], config["chat_id"], html, parse_mode="HTML")
    except NotifyError as exc:
        # The only red condition: no message means no surface carrying the
        # warnings, so the workflow status is the sole remaining signal.
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
