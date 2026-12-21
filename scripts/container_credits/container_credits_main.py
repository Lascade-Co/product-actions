#!/usr/bin/env python3
"""Report the last complete Dubai day of container tracking credit purchases."""
import argparse
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from dates import report_date_for, subject
from workflow import data_date_for, frozen_model, snapshot_mode
from delivery import load_config, mask, send_digest, write_preview
from container_credits_fetch import fetch_credit_revenue
from container_credits_model import build_model
from container_credits_render import render


def _build(data_date, products_config, data_tz, api_key):
    day = data_date.isoformat()
    first = data_date.replace(day=1).isoformat()
    today_data = fetch_credit_revenue(api_key, day, day, products_config, tz=data_tz)
    month_data = (today_data if first == day else
                  fetch_credit_revenue(api_key, first, day, products_config, tz=data_tz))

    return build_model(products_config, today_data, month_data, data_date)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--edition", choices=("pt", "ist"), default="pt")
    parser.add_argument("--report-date", type=date.fromisoformat)
    parser.add_argument("--data-date", type=date.fromisoformat, help="Dubai calendar day to count")
    parser.add_argument("--products", default=str(ROOT / "data" / "container_credits.json"))
    parser.add_argument("--snapshot-dir", type=Path, help="Private directory shared by both editions")
    parser.add_argument("--workflow-mode", choices=("dry", "test", "real"), help=argparse.SUPPRESS)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--to", default="", help="Send a [TEST] email to this address only")
    args = parser.parse_args(argv)
    config = load_config()
    tz = ZoneInfo(config["editions"][args.edition]["tz"])
    report_date = args.report_date or report_date_for(datetime.now(timezone.utc), tz)
    digest = config["digests"]["container_credits"]
    data_tz = digest["data_tz"]
    data_date = args.data_date or data_date_for(report_date, tz, data_tz)

    api_key = os.environ.get("ADAPTY_KEY_MARINERADAR", "")
    if not api_key:
        raise ValueError("ADAPTY_KEY_MARINERADAR not set")
    mask(api_key)
    with open(args.products, encoding="utf-8") as source:
        products = json.load(source)
    model = frozen_model(args.snapshot_dir, "container_credits", data_date, _build,
                         mode=snapshot_mode(args),
                         products_config=products, data_tz=data_tz, api_key=api_key)
    tail, html = render(model)
    title = subject(digest["name"], data_date, tail)
    if args.dry_run:
        write_preview("container_credits", args.edition, title, html)
    else:
        send_digest("container_credits", args.edition, title, html, test_to=args.to, config=config,
                    report_date=report_date.isoformat())


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit(f"Container credits digest failed ({type(exc).__name__})") from None
