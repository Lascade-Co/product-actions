#!/usr/bin/env python3
"""Build or send the revenue digest for an edition-local report date."""
import argparse
from datetime import date, datetime, timezone
import os
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from dates import report_date_for, subject, window_for
from delivery import load_config, mask, send_digest, write_preview
from revenue_fetch import fetch_charges, fetch_refunds
from revenue_model import build_model
from revenue_render import render

STRIPE_KEYS = {
    "revenue": "STRIPE_API_KEY",
    "ta_web_revenue": "STRIPE_API_KEY_TRAVELANIMATOR",
}


class MissingStripeKey(ValueError):
    """Only the configured environment variable name is safe to log."""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--digest", choices=STRIPE_KEYS, default="revenue")
    parser.add_argument("--edition", choices=("pt", "ist"), default="pt")
    parser.add_argument("--report-date", type=date.fromisoformat)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--to", default="", help="Send a [TEST] email to this address only")
    args = parser.parse_args(argv)
    config = load_config()
    tz = ZoneInfo(config["editions"][args.edition]["tz"])
    report_date = args.report_date or report_date_for(datetime.now(timezone.utc), tz)
    start, end = window_for(report_date, tz)
    month_start = end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    since, until = int(start.timestamp()), int(end.timestamp())
    month_since = int(month_start.timestamp())

    ta = args.digest == "ta_web_revenue"
    key_name = STRIPE_KEYS[args.digest]
    stripe_key = os.environ.get(key_name, "")
    if not stripe_key.strip():
        raise MissingStripeKey(f"{key_name} not set")
    mask(stripe_key)
    options = {"strict": True} if ta else {}
    today_charges = fetch_charges(stripe_key, since, until, **options)
    today_refunds = fetch_refunds(stripe_key, since, until, **options)
    month_charges = fetch_charges(stripe_key, month_since, until, **options)
    month_refunds = fetch_refunds(stripe_key, month_since, until, **options)
    if not ta:
        print(f"records: daily_charges={len(today_charges)} daily_refunds={len(today_refunds)} "
              f"month_charges={len(month_charges)} month_refunds={len(month_refunds)}")
    model = build_model(today_charges, today_refunds, month_charges, month_refunds,
                        end, start, display_tz=tz, travelanimator=ta)
    entry = config["digests"][args.digest]
    tail, html = render(model, travelanimator=ta)
    title = subject(entry["name"], report_date, tail)
    if args.dry_run:
        write_preview(args.digest, args.edition, title, html)
    else:
        send_digest(args.digest, args.edition, title, html, test_to=args.to, config=config,
                    report_date=report_date.isoformat() if ta else "")


if __name__ == "__main__":
    try:
        main()
    except MissingStripeKey as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        raise SystemExit(f"Revenue digest failed ({type(exc).__name__})") from None
