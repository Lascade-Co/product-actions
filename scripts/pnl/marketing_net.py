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
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import requests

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
    # Preserve which trailing zeros were inferred before summing the daily
    # series. This metadata travels with the sealed report on recovery.
    report["estimated_from"] = {
        label: daily.estimated_from for label, daily in spend.items()
        if getattr(daily, "estimated_from", None)
    }
    for label, first in report["estimated_from"].items():
        reason = safe_reason(Unavailable("missing spend rows estimated at $0"))
        report["warnings"].append(f"{label}: {reason} from {first:%b %-d}")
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


def _no_telegram_retry(_seconds):
    # notify calls its sleep hook before a second POST. A read timeout
    # could already have delivered the album. Leave the attempt unresolved.
    raise NotifyError("Telegram acceptance unknown; reconciliation required")


def _telegram_post(*args, **kwargs):
    return requests.post(*args, **kwargs, allow_redirects=False)


def send_telegram(html, png, chart_images):
    _require(os.environ, ("TELEGRAM_BOT_TOKEN", "MARKETING_NET_CHAT_ID"))
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = os.environ["MARKETING_NET_CHAT_ID"]
    album = [("marketing-net.png", png), *chart_images] if png else []
    single = {"sleep": _no_telegram_retry, "post": _telegram_post}
    if len(album) >= 2:
        telegram_send_media_group(token, chat_id, album, **single)
    elif png:
        telegram_send_photo(token, chat_id, png, filename="marketing-net.png", **single)
    else:
        telegram_send(token, chat_id, html, parse_mode="HTML", **single)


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

    return lambda: send_telegram(html, png, chart_images)


def _encode_value(value):
    if isinstance(value, Amount):
        return {"usd": str(value.usd)}
    if isinstance(value, Unavailable):
        return {"reason": value.reason}
    if isinstance(value, Decimal):
        return {"decimal": str(value)}
    if isinstance(value, date):
        return {"date": value.isoformat()}
    raise TypeError("Unsupported report value")


def _decode_value(obj):
    if obj.keys() == {"usd"}:
        return Amount(Decimal(obj["usd"]))
    if obj.keys() == {"reason"}:
        return Unavailable(obj["reason"])
    if obj.keys() == {"decimal"}:
        return Decimal(obj["decimal"])
    if obj.keys() == {"date"}:
        return date.fromisoformat(obj["date"])
    # JSON stringifies the integer day numbers in the chart series.
    return {int(k) if k.isdigit() else k: v for k, v in obj.items()}


def _prepare_channel(channel, day):
    # Read a fresh copy for each renderer. Neither can change the other's
    # inputs, even if it fails part way through preparing a message.
    data = json.loads(Path("out/report.json").read_text(), object_hook=_decode_value)
    if data["delivery_day"] != day:
        raise ConfigError("Wrong snapshot date")
    if channel == "email":
        prepare_email(data["report"], data["charts"], day - timedelta(days=1), day)
    else:
        prepare_telegram(data["report"], data["charts"])


def prepare_snapshot(report, charts, day):
    """Seal the shared renderer inputs even if one or both templates fail."""
    Path("out").mkdir(exist_ok=True, mode=0o700)
    Path("out/delivery-date").write_text(day.isoformat())
    Path("out/report.json").write_text(json.dumps({
        "delivery_day": day, "report": report, "charts": charts,
    }, default=_encode_value))
    for channel in pnl_editions.CHANNELS:
        try:
            _prepare_channel(channel, day)
        except Exception as exc:
            # Preflight can retry this renderer from the sealed data. A
            # missing file alone is never permission to replace a payload.
            Path(f"out/retry-{channel}").touch()
            print(f"{channel} preparation failed: {safe_reason(exc)}", file=sys.stderr)


def snapshot_sender(channel, day):
    """Read the original payload and use credentials only from the environment."""
    import delivery

    if Path("out/delivery-date").read_text() != day.isoformat():
        raise ConfigError("Wrong snapshot date")
    retry = Path(f"out/retry-{channel}")
    if retry.exists():
        _prepare_channel(channel, day)
        retry.unlink()
    if channel == "email":
        _require(os.environ, ("RESEND_API_KEY",))
        path = "out/frozen-marketing-net-daily.json"
        envelope = delivery._read_envelope(path)
        body = json.loads(envelope["body"])
        if (envelope["key"] != delivery.idempotency_key("marketing-net", "daily", day.isoformat())
                or body.get("to") != [EMAIL_TO] or body.get("from") != EMAIL_FROM
                or set(body) != {"to", "from", "subject", "html", "text"}):
            raise ConfigError("Unexpected frozen email")
        return lambda: delivery.send_frozen(path, os.environ["RESEND_API_KEY"], session=ReleaseSession(day))

    _require(os.environ, ("TELEGRAM_BOT_TOKEN", "MARKETING_NET_CHAT_ID"))
    text = Path("message.html").read_text(encoding="utf-8")
    card = Path("message.png")
    png = card.read_bytes() if card.exists() else None
    charts = [(name, Path(name).read_bytes())
              for name in ("cumulative-marketing-net.png", "daily-marketing-net.png")
              if Path(name).exists()]
    return lambda: send_telegram(text, png, charts)


class ReleaseSession:
    """Keep even Resend's idempotent retries inside the scheduled release minute."""

    def __init__(self, day):
        self.day = day

    def post(self, *args, **kwargs):
        check_deadline(self.day)
        return requests.post(*args, **kwargs)


def check_deadline(day):
    if os.environ["GITHUB_EVENT_NAME"] == "schedule":
        elapsed = gate.now_utc() - pnl_editions.release(day)
        if not timedelta(0) <= elapsed < timedelta(minutes=1):
            raise ConfigError("Outside scheduled release minute")


def _before_transport(channel, day, preflight):
    send = snapshot_sender(channel, day)
    scheduled = os.environ["GITHUB_EVENT_NAME"] == "schedule"
    if not scheduled and not (os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch"
                              and os.environ.get("RECOVERY") == "true"):
        raise ConfigError("Only scheduled delivery or explicit recovery can send")
    if day < pnl_editions.FIRST_LIVE:
        raise ConfigError("No production snapshot before rollout")
    if preflight:
        if scheduled:
            hold.hold_until(day, pnl_editions.zone_for(day), "05:58")
            if gate.now_utc() >= pnl_editions.release(day):
                raise ConfigError("Missed scheduled release")
        return
    pnl_editions.verify_attempt(day, channel, os.environ)
    if scheduled:
        if gate.now_utc() >= pnl_editions.release(day):
            raise ConfigError("Overdue scheduled delivery requires explicit recovery")
        hold.hold_until(day, pnl_editions.zone_for(day), pnl_editions.RELEASE)
        check_deadline(day)
    return send


def release_snapshot(channel, day, *, preflight=False):
    try:
        send = _before_transport(channel, day, preflight)
    except Exception:
        if not preflight:
            gate.emit(no_transport="true")
        raise
    # No exception from here on can prove the provider did not accept it.
    if send:
        send()


def main(argv=None) -> int:
    parser = ReportArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="render but do not send")
    parser.add_argument("--delivery-date", type=date.fromisoformat)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--email-only", action="store_true", help="manual email test, skip Telegram")
    mode.add_argument("--daily", action="store_true", help="one shared build for email and Telegram")
    mode.add_argument("--preflight", choices=pnl_editions.CHANNELS)
    mode.add_argument("--send", choices=pnl_editions.CHANNELS)
    args = parser.parse_args(argv)
    if args.send or args.preflight:
        if not args.delivery_date or args.dry_run:
            raise ConfigError("A production delivery date is required")
        release_snapshot(args.send or args.preflight, args.delivery_date, preflight=bool(args.preflight))
        return 0
    if os.environ.get("GITHUB_ACTIONS") == "true" and not (args.daily or args.email_only or args.dry_run):
        raise ConfigError("Untracked Telegram delivery is disabled in Actions")
    now = datetime.now(REPORTING_TZ)
    delivery_day = args.delivery_date or pnl_editions.latest_delivery(now)
    report_day = delivery_day - timedelta(days=1)
    report, charts = collect(load_config(os.environ), report_day, now)
    if args.daily:
        if args.dry_run:
            prepare_email(report, charts, report_day, delivery_day, dry_run=True)
            prepare_telegram(report, charts, dry_run=True)
        else:
            prepare_snapshot(report, charts, delivery_day)
        return 0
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
