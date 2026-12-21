"""Load a closed-month benchmark and compare it with today's displayed net.

The benchmark is deliberately a secret rather than a repository file: daily
revenue and ad spend are business data. Values remain strings in JSON so money
never round-trips through a binary float.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import calendar
import json
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from pnl_money import Amount, Unavailable, round_usd

SCHEMA_VERSION = 2
V1_REVENUE = ("App Store", "Play Store")
V1_SPEND = ("Influencer", "Google Ads", "Meta Ads")
REVENUE_SOURCES = V1_REVENUE + ("Web (Stripe)",)
SPEND_SOURCES = V1_SPEND + ("Apple Search Ads",)
SOURCES = REVENUE_SOURCES + SPEND_SOURCES
EXCLUDABLE = frozenset(SOURCES).difference(V1_REVENUE, V1_SPEND)

_PUBLIC_REASONS = {
    "OSError": "OSError",
    "TimeoutError": "TimeoutError",
    "App Store: malformed monetary row": "incomplete sales report",
    "Play Store: malformed monetary row": "incomplete monetary report",
    "no published ad days for one or more accounts": "no published ad days for one or more accounts",
    "missing spend rows estimated at $0": "missing spend rows estimated at $0",
    "incomplete daily spend": "incomplete daily spend",
    "App Store: no published days in the window yet": "no published days yet",
    "App Store: invalid report layout": "sales report layout changed",
    "publication more than one day behind": "publication more than one day behind",
    "no covered days yet": "no covered days yet",
    "Play Store: no net factor derivable — excluded": "no settled net factor",
    "Play Store: no covered sales days": "no complete sales days yet",
    "Play Store: no sales report": "sales report unavailable",
    "Play Store: invalid sales layout": "sales report layout changed",
    "trailing sales days excluded": "trailing sales days excluded",
    "PNL daily spend attribution is unavailable": "daily attribution unavailable",
    "outside PNL’s current month": "outside PNL’s current month",
    "ad account timezone unavailable": "ad account timezone unavailable",
    "no closed ad days yet": "no closed ad days yet",
    "Apple Search Ads: ad account timezone unavailable": "ad account timezone unavailable",
    "Apple Search Ads: not configured": "account not configured",
    "Apple Search Ads: missing daily metrics or inconsistent spend": "incomplete daily spend",
    "Apple Search Ads: missing daily metrics or inconsistent installs": "incomplete daily installs",
    "missing shared-account charge description": "missing charge description",
    "unresolved originating charge": "unresolved originating charge",
    "invoice association unavailable": "invoice association unavailable",
    "invoice tax unavailable": "invoice tax unavailable",
    "invoice tax currency unavailable": "invoice tax currency unavailable",
    "invoice tax exchange rate unavailable": "invoice tax exchange rate unavailable",
    "invoice and payment currencies disagree": "invoice and payment currencies disagree",
    "invalid refund tax allocation": "invalid refund tax allocation",
}


def safe_reason(failure: Unavailable | Exception) -> str:
    """Public diagnostics shared by the report, charts and both command lines.

    A returned failure can contain just as much private data as a traceback.
    Select fixed messages, never interpolate arbitrary provider text.
    """
    if isinstance(failure, Exception):
        return type(failure).__name__
    reason = failure.reason
    if reason.startswith("Stripe "):
        # Discard account names and provider-specific details.
        reason = reason.partition(": ")[2]
        if reason.startswith("unexpected settlement currency on "):
            return "unexpected settlement currency"
    return _PUBLIC_REASONS.get(reason, "source unavailable")


class ReportArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's normal diagnostic echoes unrecognized command-line values.
        self.exit(2, "Invalid arguments. See --help for usage.\n")


def run_cli(command, label: str) -> int:
    """Keep exception chains and private arguments out of both job logs."""
    try:
        return command()
    except Exception as exc:
        print(f"{label} failed: {safe_reason(exc)}", file=sys.stderr)
        return 1


class BenchmarkError(ValueError):
    pass


def parse_amount(raw, path: str) -> Decimal:
    if not isinstance(raw, str):
        raise BenchmarkError(f"{path} must be a decimal string")
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise BenchmarkError(f"{path} is not a decimal string") from exc
    if not value.is_finite():
        raise BenchmarkError(f"{path} must be finite")
    return value


def _month(raw) -> date:
    if not isinstance(raw, str):
        raise BenchmarkError("month must be YYYY-MM")
    try:
        parsed = datetime.strptime(raw, "%Y-%m").date()
    except ValueError as exc:
        raise BenchmarkError("month must be YYYY-MM") from exc
    return parsed.replace(day=1)


def _expected_dates(month: date) -> list[str]:
    count = calendar.monthrange(month.year, month.month)[1]
    return [(month + timedelta(days=index)).isoformat() for index in range(count)]


def categories(exclusions) -> dict:
    """The day arrays contain only included sources, in this order."""
    return {
        "revenue": [label for label in REVENUE_SOURCES if label not in exclusions],
        "spend": [label for label in SPEND_SOURCES if label not in exclusions],
    }


def included_sources(benchmark: dict) -> frozenset[str]:
    return frozenset(SOURCES).difference(benchmark["exclusions"])


def decode_benchmark(encoded: str) -> dict:
    """Decode and strictly validate ``MARKETING_NET_BENCHMARK_V2_B64``."""
    try:
        raw = base64.b64decode(encoded, validate=True).decode("utf-8")
        payload = json.loads(raw)
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise BenchmarkError("value is not base64-encoded UTF-8 JSON") from exc

    return _validate(payload, SCHEMA_VERSION)


def validate_v1(payload: dict) -> dict:
    """Builder-only import of the five original series."""
    return _validate(payload, 1)


def _validate(payload: dict, version: int) -> dict:
    if not isinstance(payload, dict):
        raise BenchmarkError("root must be an object")
    if type(payload.get("schema_version")) is not int or payload["schema_version"] != version:
        raise BenchmarkError(f"schema_version must be {version}")
    if payload.get("currency") != "USD":
        raise BenchmarkError("currency must be USD")

    month = _month(payload.get("month"))
    if version == 1:
        if "exclusions" in payload:
            raise BenchmarkError("v1 does not support exclusions")
        exclusions = EXCLUDABLE
    else:
        names = payload.get("exclusions")
        if (
            not isinstance(names, list)
            or not all(isinstance(name, str) and name in EXCLUDABLE for name in names)
            or len(names) != len(set(names))
        ):
            raise BenchmarkError("exclusions must list unique, excludable source names")
        exclusions = frozenset(names)
    labels = categories(exclusions)
    if payload.get("categories") != labels:
        raise BenchmarkError("categories must contain the exact revenue and spend source order")
    sources = labels["revenue"] + labels["spend"]
    days = payload.get("days")
    if not isinstance(days, dict):
        raise BenchmarkError("days must be an object")

    expected = _expected_dates(month)
    if set(days) != set(expected):
        missing = sorted(set(expected) - set(days))
        extra = sorted(set(days) - set(expected))
        details = []
        if missing:
            details.append(f"missing {', '.join(missing)}")
        if extra:
            details.append(f"unexpected {', '.join(extra)}")
        raise BenchmarkError("days do not exactly cover the month: " + "; ".join(details))

    normalized = {}
    for day in expected:
        item = days[day]
        if not isinstance(item, list) or len(item) != len(sources):
            raise BenchmarkError(f"days.{day} must contain exactly {len(sources)} values")
        values = {
            label: parse_amount(item[index], f"days.{day}.{label}")
            for index, label in enumerate(sources)
        }
        normalized[day] = {
            section: {label: values[label] for label in names}
            for section, names in labels.items()
        }

    return {
        "schema_version": version,
        "month": month,
        "currency": "USD",
        "exclusions": exclusions,
        "days": normalized,
    }


def benchmark_report(benchmark: dict, today: date, *, cutoffs: dict[str, date] | None = None) -> dict:
    """Mirror each live source's inclusive day of month in the closed period."""
    month = benchmark["month"]
    last_day = calendar.monthrange(month.year, month.month)[1]
    through = min(today.day, last_day)
    labels = categories(benchmark["exclusions"])
    revenue = dict.fromkeys(labels["revenue"], Decimal("0"))
    spend = dict.fromkeys(labels["spend"], Decimal("0"))
    ends = {
        label: min(through, (cutoffs or {}).get(label, today).day)
        for label in revenue.keys() | spend.keys()
    }

    for day_text, item in benchmark["days"].items():
        day_number = date.fromisoformat(day_text).day
        for section, totals in (("revenue", revenue), ("spend", spend)):
            for label in totals:
                if day_number <= ends[label]:
                    totals[label] += item[section][label]

    return {
        "revenue": {label: Amount(value) for label, value in revenue.items()},
        "spend": {label: Amount(value) for label, value in spend.items()},
        "through": max(ends.values(), default=through),
    }


def displayed_net(report: dict, included=frozenset(SOURCES)):
    """Net using the same round-each-line-once arithmetic as both renderers."""
    net = Decimal("0")
    for section, labels, sign in (("revenue", REVENUE_SOURCES, 1), ("spend", SPEND_SOURCES, -1)):
        if included.isdisjoint(labels):
            return Unavailable(f"comparison requires at least one {section} source")
        for label in labels:
            if label not in included:
                continue
            value = report[section].get(label)
            if not isinstance(value, Amount):
                return Unavailable(f"comparison requires {label}")
            net += sign * round_usd(value.usd)
    return Amount(net)


def comparison(report: dict, benchmark: dict, today: date) -> dict:
    eligible = included_sources(benchmark)
    dropped = {
        label for section in ("revenue", "spend")
        for label, value in report[section].items()
        if label in eligible and isinstance(value, Unavailable)
    }
    included = eligible - dropped
    # Dropped sources must not extend the date in the comparison label either.
    scoped = {**benchmark, "exclusions": set(SOURCES) - included}
    reference = benchmark_report(scoped, today, cutoffs=report.get("cutoffs"))
    current_net = displayed_net(report, included)
    reference_net = displayed_net(reference, included)
    label = f"vs {benchmark['month']:%b} 1–{reference['through']}"
    delta = (
        Amount(current_net.usd - reference_net.usd)
        if isinstance(current_net, Amount) else current_net
    )
    return {
        "label": label,
        "dropped": sorted(dropped),
        "current_net": current_net,
        "reference_net": reference_net,
        "value": delta,
    }
