#!/usr/bin/env python3
"""Fetch one closed month of daily Marketing Net source data.

For March, pass the decoded v1 JSON to --from-v1 to retain all five series.
This import runs offline and requires no store credentials. The separate
Apple spend extraction requires ADS_CREDENTIALS_JSON_B64.
Before choosing --asa-* or --stripe-*, run fetch_apple_ads_daily (Platform API)
and fetch_stripe_daily (balance transactions) with March 31 as the end date.
Reconcile each daily sum against an independently calculated month total and
record the evidence privately. Supply each successful series as a JSON object
mapping YYYY-MM-DD to a USD decimal string. Only after failed extraction, use
--*-zero with evidence of no activity, or --*-exclude for unknown history.

Keep all files private (e.g. *.local.json). Follow these steps for publication.

1. --output writes raw UTF-8 JSON. Review the per-source diff and confirm
   that all five retained daily series are unchanged.
2. Encode the exact file bytes once as standard base64, without line wrapping.
   In a private session use base64.b64encode(Path(output).read_bytes()).decode("ascii")
   and validate that string with pnl_benchmark.decode_benchmark. Never log it.
3. Before merging or deploying the v2 reader, store that single-line string
   under MARKETING_NET_BENCHMARK_V2_B64 at Infisical pnl/prod path /.
   Leave MARKETING_NET_BENCHMARK_B64 (v1) unchanged.
4. Deploy the v2 reader and its new secret name together, then dry-run the
   report. For rollback restore the previous code and its v1 secret name together.
"""

from __future__ import annotations

import argparse
import base64
import calendar
import csv
import io
import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Optional

import requests

import pnl_appstore
import pnl_googleads
import pnl_metaads
from pnl_appstore import DayCache, parse_sales_tsv
from pnl_benchmark import (
    SCHEMA_VERSION,
    EXCLUDABLE,
    V1_REVENUE,
    V1_SPEND,
    BenchmarkError,
    ReportArgumentParser,
    categories,
    decode_benchmark,
    parse_amount,
    run_cli,
    validate_v1,
)
from pnl_fx import RateTable, build_rate_table, convert_all
from pnl_money import to_decimal
from pnl_playstore import (
    GcsStorage,
    _index_by_month,
    _read_totals,
    derive_net_factor,
    sum_earnings_csv,
)

_GOOGLE_DAILY_QUERY = """
    SELECT segments.date, metrics.cost_micros, customer.currency_code
    FROM customer
    WHERE segments.date BETWEEN '{start}' AND '{end}'
"""


class BuildError(RuntimeError):
    pass


def month_dates(month: date) -> list[date]:
    first = month.replace(day=1)
    count = calendar.monthrange(first.year, first.month)[1]
    return [first + timedelta(days=index) for index in range(count)]


def _convert(totals: dict, table: RateTable, label: str) -> Decimal:
    total, blocked = convert_all(totals, table)
    if total is None:
        raise BuildError(f"{label}: no USD rate for {', '.join(blocked)}")
    return total


def fetch_appstore_daily(
    config: dict,
    dates: list[date],
    table: RateTable,
    fetch_day: Optional[Callable] = None,
    cache: Optional[DayCache] = None,
) -> dict[date, Decimal]:
    fetch_day = fetch_day or pnl_appstore._fetch_day
    result = {}
    for day in dates:
        totals = cache.get(day) if cache else None
        if totals is None:
            text = fetch_day(config, day)
            if text is None:
                result[day] = Decimal("0")
                continue
            totals = parse_sales_tsv(text)
            if not totals:
                raise BuildError(f"App Store {day}: no rows parsed — check the report layout")
            if cache:
                cache.put(day, totals)
        result[day] = _convert(totals, table, f"App Store {day}")
    return result


def _sales_daily_csv(text: str) -> dict[date, dict]:
    result: dict = {}
    reader = csv.DictReader(io.StringIO(text), strict=True)
    try:
        # DictReader silently keeps only the last value of a repeated column.
        fields = reader.fieldnames or []
        required = {"Order Charged Date", "Charged Amount", "Currency of Sale"}
        if len(set(fields)) != len(fields) or not required.issubset(fields):
            raise BuildError("Play Store: invalid sales header")
        for row in reader:
            day = datetime.fromisoformat(row["Order Charged Date"] or "").date()
            raw = (row["Charged Amount"] or "").strip()
            code = (row["Currency of Sale"] or "").strip().upper()
            if (
                None in row or None in row.values()
                or not re.fullmatch(r"[A-Z]{3}", code)
                or not re.fullmatch(r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?", raw)
            ):
                raise ValueError
            amount = Decimal(raw.replace(",", ""))
            bucket = result.setdefault(day, {})
            bucket[code] = bucket.get(code, Decimal("0")) + amount
    except (csv.Error, InvalidOperation, KeyError, ValueError):
        raise BuildError(f"Play Store: malformed sales row {reader.line_num}") from None
    return result


def _merge_daily(target: dict, incoming: dict) -> None:
    for day, totals in incoming.items():
        bucket = target.setdefault(day, {})
        for code, amount in totals.items():
            bucket[code] = bucket.get(code, Decimal("0")) + amount


def fetch_playstore_daily(
    config: dict,
    dates: list[date],
    table: RateTable,
    storage=None,
) -> dict[date, Decimal]:
    storage = storage or GcsStorage(config["bucket"], config["credentials"])
    target = f"{dates[0]:%Y%m}"
    sales_names = _index_by_month(storage.list("sales/"))
    earnings_names = _index_by_month(storage.list("earnings/"))
    if target not in sales_names or target not in earnings_names:
        raise BuildError(f"Play Store: {target} is not settled")

    # Derive the denominator from the same validated rows that feed the daily series.
    by_day = {}
    for name in sales_names[target]:
        parsed = _sales_daily_csv(storage.read_zip_csv(name))
        if not parsed:
            raise BuildError(f"Play Store: no daily rows parsed from {name}")
        if any(day not in dates for day in parsed):
            raise BuildError("Play Store: sales date outside the requested month")
        _merge_daily(by_day, parsed)
    sales = {}
    for totals in by_day.values():
        for code, amount in totals.items():
            sales[code] = sales.get(code, Decimal("0")) + amount
    factor = derive_net_factor(
        {target: sales},
        {target: _read_totals(storage, earnings_names[target], sum_earnings_csv)},
        table,
    )
    if factor is None:
        raise BuildError(f"Play Store: no net factor derivable for {target}")
    return {
        day: _convert(by_day.get(day, {}), table, f"Play Store {day}") * factor
        for day in dates
    }


def _google_session(creds: dict, search: Optional[Callable]):
    manager = str(creds["login_customer_id"])
    if search is not None:
        return "injected", manager, search
    pnl_googleads._search.dev_token = creds["dev_token"]
    pnl_googleads._search.login_customer_id = manager
    return pnl_googleads.access_token(creds), manager, pnl_googleads._search


def fetch_google_ads_daily(
    creds: dict,
    dates: list[date],
    table: RateTable,
    search: Optional[Callable] = None,
) -> dict[date, Decimal]:
    token, manager, search = _google_session(creds, search)
    skip = {str(value) for value in creds.get("skip_customer_ids", [])}
    children = search(token, manager, pnl_googleads.CHILDREN_QUERY)
    accounts = []
    for row in children:
        client = row.get("customerClient", {})
        customer_id = str(client.get("id", ""))
        if customer_id and customer_id not in skip:
            accounts.append((customer_id, client.get("currencyCode", "USD")))
    if not accounts:
        raise BuildError("Google Ads: the MCC returned no eligible child accounts")

    start, end = dates[0], dates[-1]
    query = _GOOGLE_DAILY_QUERY.format(start=start.isoformat(), end=end.isoformat())
    by_day = {}
    for customer_id, fallback_currency in accounts:
        for row in search(token, customer_id, query):
            day_text = row.get("segments", {}).get("date")
            if not day_text:
                raise BuildError(f"Google Ads: account {customer_id} returned no segments.date")
            day = date.fromisoformat(day_text)
            micros = to_decimal(row.get("metrics", {}).get("costMicros", 0))
            code = row.get("customer", {}).get("currencyCode") or fallback_currency
            bucket = by_day.setdefault(day, {})
            bucket[code] = bucket.get(code, Decimal("0")) + micros / Decimal("1000000")
    return {
        day: _convert(by_day.get(day, {}), table, f"Google Ads {day}")
        for day in dates
    }


def _meta_daily_rows(token: str, account_id: str, start: date, end: date) -> list:
    url = f"{pnl_metaads._BASE}/act_{account_id}/insights"
    params = {
        "fields": "spend,account_currency,date_start",
        "level": "account",
        "time_increment": 1,
        "limit": 500,
        "time_range": json.dumps({"since": start.isoformat(), "until": end.isoformat()}),
        "access_token": token,
    }
    rows = []
    while url:
        try:
            response = requests.get(url, params=params, timeout=pnl_metaads._TIMEOUT)
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            # Both the initial URL and pagination links can contain the token.
            raise BuildError(f"Meta Ads request failed: {type(exc).__name__}") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise BuildError("Meta Ads: expected a list in the report page data field")
        rows.extend(payload["data"])
        url = payload.get("paging", {}).get("next")
        params = None
    return rows


def fetch_meta_ads_daily(
    creds: dict,
    dates: list[date],
    table: RateTable,
    insights: Optional[Callable] = None,
) -> dict[date, Decimal]:
    insights = insights or _meta_daily_rows
    accounts = [str(value).replace("act_", "") for value in creds.get("account_ids", [])]
    if not accounts:
        raise BuildError("Meta Ads: no account ids configured")
    by_day = {}
    for account_id in accounts:
        for row in insights(creds["token"], account_id, dates[0], dates[-1]):
            day_text = row.get("date_start")
            if not day_text:
                raise BuildError(f"Meta Ads: account {account_id} returned no date_start")
            day = date.fromisoformat(day_text)
            code = row.get("account_currency", "USD")
            bucket = by_day.setdefault(day, {})
            bucket[code] = bucket.get(code, Decimal("0")) + to_decimal(row.get("spend", "0"))
    return {
        day: _convert(by_day.get(day, {}), table, f"Meta Ads {day}")
        for day in dates
    }


def load_daily(label: str, path: Optional[str], dates: list[date], zero: bool) -> dict[date, Decimal]:
    if zero:
        return {day: Decimal("0") for day in dates}
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BuildError(f"{label} input is unreadable: {type(exc).__name__}") from exc
    expected = {day.isoformat() for day in dates}
    if not isinstance(payload, dict) or set(payload) != expected:
        raise BuildError(f"{label} input must contain exactly one decimal string per month day")
    try:
        return {day: parse_amount(payload[day.isoformat()], f"{label} {day}") for day in dates}
    except BenchmarkError as exc:
        raise BuildError(str(exc)) from exc


def build_payload(
    month: date,
    fx_day: date,
    series: dict[str, dict[date, Decimal]],
    exclusions: set[str],
) -> dict:
    labels = categories(exclusions)
    order = labels["revenue"] + labels["spend"]
    if set(series) != set(order):
        raise BuildError("series must match included sources")
    days = {
        day.isoformat(): [format(series[label][day], "f") for label in order]
        for day in month_dates(month)
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "month": f"{month:%Y-%m}",
        "currency": "USD",
        "categories": labels,
        "exclusions": sorted(exclusions),
        "fx_rate_date": fx_day.isoformat(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "play_store_method": "settled target-month earnings/sales factor",
        "days": days,
    }


def _read_v1(path: Path, month: date) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BuildError(f"v1 input is unreadable: {type(exc).__name__}") from exc
    original = validate_v1(payload)
    if original["month"] != month:
        raise BuildError("v1 month must match --month")
    return original


def _retained_series(original: dict) -> dict:
    return {
        label: {
            date.fromisoformat(day): values[section][label]
            for day, values in original["days"].items()
        }
        for section, labels in (("revenue", V1_REVENUE), ("spend", V1_SPEND))
        for label in labels
    }


def _verify_retained(original: dict, rebuilt: dict) -> None:
    """Diff every day after the runtime decoder has read the new JSON."""
    changed = False
    for section, labels in (("revenue", V1_REVENUE), ("spend", V1_SPEND)):
        for label in labels:
            dates = [
                day for day, values in original["days"].items()
                if values[section][label] != rebuilt["days"][day][section][label]
            ]
            print(f"{label}: {len(dates)}/{len(original['days'])} days changed", *dates)
            changed |= bool(dates)
    if changed:
        raise BuildError("rebuild changed retained daily values")
    for label in sorted(EXCLUDABLE):
        status = "excluded" if label in rebuilt["exclusions"] else "added"
        print(f"{label}: {status}")


def _decoded(name: str) -> dict:
    try:
        return json.loads(base64.b64decode(os.environ[name]).decode("utf-8"))
    except (KeyError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise BuildError(f"{name} is missing or invalid") from exc


def _fetch_original_series(args, dates: list[date]) -> dict:
    fx_day = dates[-1]
    influencer = load_daily("Influencer", args.influencer_daily_json, dates, args.influencer_zero)
    required = (
        "APPSTORE_ISSUER_ID",
        "APPSTORE_KEY_ID",
        "APPSTORE_P8_B64",
        "APPSTORE_VENDOR_NUMBER",
        "PLAYSTORE_SA_JSON_B64",
        "PLAYSTORE_BUCKET",
    )
    missing = [name for name in required if not os.environ.get(name)]
    if not args.ads_credentials_json and not os.environ.get("ADS_CREDENTIALS_JSON_B64"):
        missing.append("ADS_CREDENTIALS_JSON_B64")
    if missing:
        raise BuildError("Missing required configuration: " + ", ".join(missing))

    appstore_config = {
        "issuer_id": os.environ["APPSTORE_ISSUER_ID"],
        "key_id": os.environ["APPSTORE_KEY_ID"],
        "p8": base64.b64decode(os.environ["APPSTORE_P8_B64"]).decode("utf-8"),
        "vendor_number": os.environ["APPSTORE_VENDOR_NUMBER"],
    }
    playstore_config = {
        "credentials": _decoded("PLAYSTORE_SA_JSON_B64"),
        "bucket": os.environ["PLAYSTORE_BUCKET"],
    }
    if args.ads_credentials_json:
        try:
            ads = json.loads(Path(args.ads_credentials_json).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BuildError(f"Ads credentials file is unreadable: {type(exc).__name__}") from exc
    else:
        ads = _decoded("ADS_CREDENTIALS_JSON_B64")
    table = build_rate_table([], fx_day)

    appstore = fetch_appstore_daily(
        appstore_config, dates, table, cache=DayCache(".appstore-cache")
    )
    playstore = fetch_playstore_daily(playstore_config, dates, table)
    google = fetch_google_ads_daily(ads["google"], dates, table)
    meta = fetch_meta_ads_daily(ads["meta"], dates, table)
    return {
        "App Store": appstore,
        "Play Store": playstore,
        "Influencer": influencer,
        "Google Ads": google,
        "Meta Ads": meta,
    }


def main(argv=None) -> int:
    parser = ReportArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--month", required=True, help="closed month in YYYY-MM")
    parser.add_argument("--output", required=True, type=Path, help="raw UTF-8 JSON output file")
    parser.add_argument(
        "--ads-credentials-json",
        help="local ignored JSON file; otherwise ADS_CREDENTIALS_JSON_B64 is used",
    )
    original = parser.add_mutually_exclusive_group(required=True)
    original.add_argument("--from-v1", type=Path, help="validated v1 JSON file, skips all fetches")
    original.add_argument("--influencer-daily-json")
    original.add_argument(
        "--influencer-zero",
        action="store_true",
        help="assert that the benchmark month had zero influencer spend",
    )
    additions = {"asa": "Apple Search Ads", "stripe": "Web (Stripe)"}
    for flag, label in additions.items():
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument(f"--{flag}-daily-json", help=f"daily USD values for {label}")
        group.add_argument(f"--{flag}-zero", action="store_true", help=f"assert zero for {label}")
        group.add_argument(f"--{flag}-exclude", action="store_true", help=f"exclude {label}")
    args = parser.parse_args(argv)

    output = args.output
    inputs = (args.from_v1, args.ads_credentials_json, args.influencer_daily_json,
              args.asa_daily_json, args.stripe_daily_json)
    for path in inputs:
        if path is None:
            continue
        source = Path(path)
        if output.resolve() == source.resolve() or (
            output.exists() and source.exists() and output.samefile(source)
        ):
            raise BuildError("output must be separate from all input files")

    try:
        month = datetime.strptime(args.month, "%Y-%m").date().replace(day=1)
    except ValueError as exc:
        raise BuildError("--month must be YYYY-MM") from exc
    dates = month_dates(month)
    if dates[-1] >= datetime.now(timezone.utc).date():
        raise BuildError("benchmark month must be closed")

    exclusions = set()
    series = {}
    for flag, label in additions.items():
        if getattr(args, f"{flag}_exclude"):
            exclusions.add(label)
        else:
            series[label] = load_daily(
                label, getattr(args, f"{flag}_daily_json"), dates, getattr(args, f"{flag}_zero")
            )

    if args.from_v1:
        previous = _read_v1(args.from_v1, month)
        series.update(_retained_series(previous))
    else:
        series.update(_fetch_original_series(args, dates))
    payload = build_payload(month, dates[-1], series, exclusions)

    # Compact output keeps the environment value small. The root categories
    # make each array position explicit.
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n"
    encoded = base64.b64encode(raw.encode()).decode()
    rebuilt = decode_benchmark(encoded)
    if args.from_v1:
        _verify_retained(previous, rebuilt)
    output.write_text(raw, encoding="utf-8")
    print("wrote raw UTF-8 JSON "
          f"({len(dates)} days, {len(encoded)} characters after base64 encoding)")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_cli(main, "Marketing benchmark"))
