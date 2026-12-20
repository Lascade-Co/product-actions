#!/usr/bin/env python3
"""Marketing net — month-to-date revenue minus month-to-date marketing spend.

Composes seven independent sources for Telegram and email. The
PNL app deliberately refuses to book revenue for a month still in progress,
and this must never become a way around that.
"""

from __future__ import annotations

import base64
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from decimal import Decimal

import gate
import hold
import pnl_editions
from pnl_appleads import UNMAPPED_ADAM_ID, fetch_apple_ads_daily, load_ads_creds
from pnl_appstore import DayCache, fetch_appstore_daily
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
from pnl_spend import fetch_head_spend_daily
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


def _call(source):
    try:
        return source()
    except Exception as exc:
        return Unavailable(safe_reason(exc))


def _daily_total(value) -> SourceValue:
    if isinstance(value, Unavailable):
        return value
    return Amount(sum(value.values(), Decimal("0")))


def build_report(config: dict, today: date, sources: dict, table=None, *,
                 apple_scope_daily=None, cutoffs=None) -> dict:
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
    if cutoffs is not None:
        for label, tolerance, reason in (
            ("App Store", 1, "publication more than one day behind"),
            ("Play Store", 0, "trailing sales days excluded"),
        ):
            if label in cutoffs and (today - cutoffs[label]).days > tolerance:
                warnings.append(f"{label}: {safe_reason(Unavailable(reason))}")
    report = {
        "month_label": f"{today:%b} 1–{today.day}",
        "revenue": revenue,
        "spend": spend,
        "cutoffs": cutoffs,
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


def collect(config: dict, report_day: date, now: datetime) -> tuple[dict, dict]:
    # ADR-0006: one rate table for the run, even when recovering a past report.
    pnl_today = now.astimezone(REPORTING_TZ).date()
    table = build_rate_table([], rate_date(pnl_today))
    ads = config["ads"]
    scope_daily = {}
    revenue = {
        "App Store": _call(lambda: fetch_appstore_daily(
            config["appstore"], report_day, table, cache=DayCache(APPSTORE_CACHE_DIR)
        )),
        "Play Store": _call(lambda: fetch_playstore_daily(config["playstore"], report_day, table)),
        "Web (Stripe)": _call(lambda: fetch_stripe_daily(config["stripe"], report_day, table)),
    }
    spend = {
        "Influencer": _call(lambda: fetch_head_spend_daily(
            PNL_BASE_URL, config["pnl_api_key"], HEAD, report_day, pnl_today=pnl_today
        )),
        "Google Ads": _call(lambda: fetch_google_ads_daily(ads["google"], report_day, table, now=now)),
        "Meta Ads": _call(lambda: fetch_meta_ads_daily(ads["meta"], report_day, table, now=now)),
        "Apple Search Ads": _call(lambda: fetch_apple_ads_daily(
            ads.get("apple"), report_day, table, now=now, scope_daily=scope_daily
        )),
    }
    cutoffs = {}
    for section in (revenue, spend):
        for label, daily in section.items():
            if isinstance(daily, Unavailable):
                continue
            if not daily:
                section[label] = Unavailable("no covered days yet")
            else:
                cutoffs[label] = max(daily)

    sources = {
        "appstore": lambda: _daily_total(revenue["App Store"]),
        "playstore": lambda: _daily_total(revenue["Play Store"]),
        "stripe": lambda: _daily_total(revenue["Web (Stripe)"]),
        "influencer": lambda: _daily_total(spend["Influencer"]),
        "google": lambda: _daily_total(spend["Google Ads"]),
        "meta": lambda: _daily_total(spend["Meta Ads"]),
        "apple": lambda: _daily_total(spend["Apple Search Ads"]),
    }
    report = build_report(config, report_day, sources, table,
                          apple_scope_daily=scope_daily, cutoffs=cutoffs)
    chart_data = build_marketing_net_chart_data(
        report_day, revenue, spend, config["benchmark"], cutoffs=cutoffs,
    )
    return report, chart_data


def prepare_email(report, chart_data, report_day, delivery_day, *, test=False, dry_run=False):
    import delivery
    import pnl_email

    subject, html, text = pnl_email.render(report, chart_data, report_day)
    edition = "test" if test else "daily"
    delivery.write_preview("marketing-net", edition, subject, html, text)
    if dry_run:
        return
    if test:
        if os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
            raise ConfigError("Email tests require a manual dispatch")
        _require(os.environ, ("GITHUB_RUN_ID",))
        key = delivery.idempotency_key(
            "marketing-net", "manual", test_to=EMAIL_TO, run_id=os.environ["GITHUB_RUN_ID"],
        )
    else:
        key = delivery.idempotency_key("marketing-net", "daily", delivery_day.isoformat())
    path = delivery.freeze_envelope(f"out/frozen-marketing-net-{edition}.json", key, {
        "from": EMAIL_FROM, "to": [EMAIL_TO], "subject": subject, "html": html, "text": text,
    })

    def send():
        _require(os.environ, ("RESEND_API_KEY",))
        delivery.send_frozen(path, os.environ["RESEND_API_KEY"])

    return send


def prepare_telegram(report, chart_data, *, dry_run=False):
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

    if dry_run:
        print(html)
        print(f"[dry run] image: {'message.png' if png else 'unavailable'}")
        for filename, _ in chart_images:
            print(f"[dry run] chart: {filename}")
        return

    def send():
        # TELEGRAM_CHAT_ID belongs to the PNL app. Never fall back to it.
        _require(os.environ, ("TELEGRAM_BOT_TOKEN", "MARKETING_NET_CHAT_ID"))
        token = os.environ["TELEGRAM_BOT_TOKEN"]
        chat_id = os.environ["MARKETING_NET_CHAT_ID"]
        album = [("marketing-net.png", png), *chart_images] if png else []
        if len(album) >= 2:
            telegram_send_media_group(token, chat_id, album)
        elif png:
            telegram_send_photo(token, chat_id, png, filename="marketing-net.png")
        else:
            telegram_send(token, chat_id, html, parse_mode="HTML")

    return send


def deliver_daily(report, charts, report_day, delivery_day, dry_run):
    """Prepare from one snapshot, then release both transports together.

    Each successful transport emits its own receipt even on a partial failure.
    The workflow turns these into independently dated Actions steps.
    """
    prepared = {}
    failed = False
    for channel, prepare in (
        ("email", lambda: prepare_email(report, charts, report_day, delivery_day, dry_run=dry_run)),
        ("telegram", lambda: prepare_telegram(report, charts, dry_run=dry_run)),
    ):
        if not dry_run and os.environ[f"SEND_{channel.upper()}"] != "true":
            continue
        try:
            prepared[channel] = prepare()
        except Exception as exc:
            print(f"{channel} preparation failed: {safe_reason(exc)}", file=sys.stderr)
            failed = True

    if not dry_run and prepared:
        hold.hold_until(delivery_day, pnl_editions.zone_for(delivery_day), pnl_editions.RELEASE)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {pool.submit(send): channel for channel, send in prepared.items()}
            for future in as_completed(futures):
                channel = futures[future]
                try:
                    future.result()
                except Exception as exc:
                    print(f"{channel} delivery failed: {safe_reason(exc)}", file=sys.stderr)
                    failed = True
                else:
                    gate.emit(**{channel: "accepted"})
    return int(failed)


def main(argv=None) -> int:
    parser = ReportArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="render but do not send")
    parser.add_argument("--delivery-date", type=date.fromisoformat)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--email-only", action="store_true", help="manual email test, skip Telegram")
    mode.add_argument("--daily", action="store_true", help="one shared build for email and Telegram")
    args = parser.parse_args(argv)
    now = datetime.now(REPORTING_TZ)
    delivery_day = args.delivery_date or pnl_editions.latest_delivery(now)
    report_day = delivery_day - timedelta(days=1)
    report, charts = collect(load_config(os.environ), report_day, now)
    if args.daily:
        return deliver_daily(report, charts, report_day, delivery_day, args.dry_run)
    if args.email_only:
        send = prepare_email(report, charts, report_day, delivery_day, test=True, dry_run=args.dry_run)
    else:
        send = prepare_telegram(report, charts, dry_run=args.dry_run)
    if send:
        try:
            send()
        except NotifyError as exc:
            print(f"Telegram delivery failed: {safe_reason(exc)}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(run_cli(main, "Marketing net"))
