#!/usr/bin/env python3
"""Build or send install-to-paid cohorts through the last complete Dubai day."""
import argparse
from datetime import date, datetime, time, timedelta, timezone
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
from conversion_fetch import fetch_install_to_paid
from conversion_model import build_model
from conversion_render import render

LOOKBACK_DAYS = 14


def _build(data_date, apps, lookback, data_tz, api_keys):
    date_to = data_date.isoformat()
    date_from = (data_date - timedelta(days=lookback - 1)).isoformat()
    app_data = {}
    for app in apps:
        api_key = api_keys[app["api_key_env"]]
        if not api_key:
            continue
        mask(api_key)
        app_data[app["name"]] = fetch_install_to_paid(api_key, date_from, date_to, tz=data_tz)
    print(f"records: apps={len(app_data)} cohorts={sum(len(data['cohorts']) for data in app_data.values())}")
    end = datetime.combine(data_date + timedelta(days=1), time.min, ZoneInfo(data_tz))
    return build_model(apps, app_data, end, display_tz=end.tzinfo, date_from=date_from, date_to=date_to)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--edition", choices=("pt", "ist"), default="pt")
    parser.add_argument("--report-date", type=date.fromisoformat)
    parser.add_argument("--data-date", type=date.fromisoformat, help="Last Dubai cohort day, inclusive")
    parser.add_argument("--apps", default=str(ROOT / "data" / "conversion_apps.json"))
    parser.add_argument("--snapshot-dir", type=Path, help="Private directory shared by both editions")
    parser.add_argument("--workflow-mode", choices=("dry", "test", "real"), help=argparse.SUPPRESS)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--to", default="", help="Send a [TEST] email to this address only")
    parser.add_argument("--lookback", type=int, default=LOOKBACK_DAYS)
    args = parser.parse_args(argv)
    if args.lookback < 1:
        parser.error("--lookback must be positive")
    config = load_config()
    tz = ZoneInfo(config["editions"][args.edition]["tz"])
    report_date = args.report_date or report_date_for(datetime.now(timezone.utc), tz)
    digest = config["digests"]["conversion"]
    data_tz = digest["data_tz"]
    data_date = args.data_date or data_date_for(report_date, tz, data_tz)

    with open(args.apps, encoding="utf-8") as source:
        apps = json.load(source)
    api_keys = {app["api_key_env"]: os.environ.get(app["api_key_env"], "") for app in apps}
    model = frozen_model(args.snapshot_dir, "conversion", data_date, _build,
                         mode=snapshot_mode(args),
                         apps=apps, lookback=args.lookback, data_tz=data_tz, api_keys=api_keys)
    tail, html = render(model)
    title = subject(digest["name"], report_date, tail)
    if args.dry_run:
        write_preview("conversion", args.edition, title, html)
    else:
        send_digest("conversion", args.edition, title, html, test_to=args.to, config=config,
                    report_date=report_date.isoformat())


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit(f"Conversion digest failed ({type(exc).__name__})") from None
