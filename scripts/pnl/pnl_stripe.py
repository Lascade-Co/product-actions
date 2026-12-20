"""Company-wide Stripe net after processing fees and recorded invoice tax.

Reporting dates are Dubai days. Settlement changes use the UTC transaction
date, so one reporting day can include two settlement currencies.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

import requests

from pnl_fx import RateTable
from pnl_money import Unavailable

# Mirror Dashlytics home/stripe.py. Only the shared account needs attribution.
DEFAULT_ACCOUNTS = (
    {
        "label": "lascade",
        "key_setting": "STRIPE_API_KEY",
        "currency": "aed",
    },
    {
        "label": "marineradar",
        "key_setting": "STRIPE_API_KEY_MARINERADAR",
        "currency": "usd",
        "former_currencies": {"aed": "2026-09-02"},
        "owns_bundle": "com.lascade.marinetracker",
    },
    {
        "label": "travelanimator",
        "key_setting": "STRIPE_API_KEY_TRAVELANIMATOR",
        "currency": "aed",
        "owns_bundle": "com.travelanimator.routemap",
    },
)
REPORTING_TZ = ZoneInfo("Asia/Dubai")
CHARGES = {"charge", "payment"}
REVENUE_TYPES = CHARGES | {
    "refund", "payment_refund", "payment_failure_refund", "adjustment", "dispute",
}
DESCRIPTION_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)+\b")
_UNITS_PER_USD = {"aed": Decimal("3.6725"), "usd": Decimal("1")}
_MAX_PAGES = 1000
_BASE = "https://api.stripe.com/v1"


class _Incomplete(Exception):
    """A reason safe to include on the report, without Stripe payloads or IDs."""


def _day_bounds(first: date, last: date) -> tuple[int, int]:
    start = datetime.combine(first, time.min, tzinfo=REPORTING_TZ)
    stop = datetime.combine(last + timedelta(days=1), time.min, tzinfo=REPORTING_TZ)
    return int(start.timestamp()), int(stop.timestamp())


def _day_of(created: int) -> date:
    return datetime.fromtimestamp(created, tz=REPORTING_TZ).date()


def _utc_day_of(created: int) -> date:
    return datetime.fromtimestamp(created, tz=timezone.utc).date()


def _get(key, path, params=None):
    return requests.get(f"{_BASE}/{path}", params=params, auth=(key, ""), timeout=30)


def _payload(response):
    if response.status_code != 200:
        raise _Incomplete(f"HTTP {response.status_code}")
    return response.json()


def _transactions(key, first, last):
    start, stop = _day_bounds(first, last)
    params = {
        "limit": 100,
        "created[gte]": start,
        "created[lt]": stop,
        "expand[]": ["data.source", "data.source.invoice"],
    }
    for _ in range(_MAX_PAGES):
        response = _get(key, "balance_transactions", params)
        if response.status_code == 400 and "data.source.invoice" in params["expand[]"]:
            params = {**params, "expand[]": ["data.source"]}
            response = _get(key, "balance_transactions", params)
        page = _payload(response)
        rows = page["data"]
        if not isinstance(rows, list) or not isinstance(page["has_more"], bool):
            raise _Incomplete("invalid transaction page")
        yield from rows
        if not page["has_more"]:
            return
        if not rows or not rows[-1].get("id"):
            raise _Incomplete("missing page cursor")
        params = {**params, "starting_after": rows[-1]["id"]}
    raise _Incomplete("transaction page limit exceeded")


def _belongs_to_lascade(key, txn, source):
    # The shared account also settles an eSIM project with undotted entity codes.
    descriptions = [(row.get("description") or "").strip() for row in (txn, source)]
    if any(DESCRIPTION_RE.search(text) for text in descriptions):
        return True
    if txn["type"] in CHARGES:
        if not any(descriptions):
            raise _Incomplete("missing shared-account charge description")
        return False
    # A refund or dispute may only say "Refund" and refer to a charge
    # from an earlier month. Resolve the original before classifying it.
    charge = source.get("charge")
    if isinstance(charge, str) and charge:
        charge = _payload(_get(key, f"charges/{charge}"))
    if not isinstance(charge, dict) or not (charge.get("description") or "").strip():
        raise _Incomplete("unresolved originating charge")
    return DESCRIPTION_RE.search(charge["description"]) is not None


def _invoice_tax(key, source):
    invoice = source.get("invoice")
    if invoice is None:
        return 0
    if isinstance(invoice, str):
        invoice = _payload(_get(key, f"invoices/{invoice}"))
    if invoice.get("tax") is not None:
        return invoice["tax"]
    for field in ("total_tax_amounts", "total_taxes"):
        if isinstance(invoice.get(field), list):
            return sum(item["amount"] for item in invoice[field])
    raise _Incomplete("invoice tax unavailable")


def fetch_stripe_daily(
    credentials: dict[str, str], today: date, table: RateTable
) -> dict[date, Decimal] | Unavailable:
    """Use fixed settlement rates, independent of the stores' daily FX table."""
    first = today.replace(day=1)
    daily = {today.replace(day=day): Decimal("0") for day in range(1, today.day + 1)}
    for account in DEFAULT_ACCOUNTS:
        label = account["label"]
        key = credentials.get(label)
        if not key:
            return Unavailable(f"Stripe {label}: missing credential")
        # Convert only after summing minor units per account, settlement
        # period and day. The dashboard additionally splits this by app.
        minor = defaultdict(int)
        try:
            for txn in _transactions(key, first, today):
                if txn["type"] not in REVENUE_TYPES:
                    continue
                day = _day_of(txn["created"])
                utc_day = _utc_day_of(txn["created"])
                currency = account["currency"]
                for former, cutoff in account.get("former_currencies", {}).items():
                    if utc_day < date.fromisoformat(cutoff):
                        currency = former
                if (txn.get("currency") or "").lower() != currency:
                    raise _Incomplete(f"unexpected settlement currency on {utc_day} UTC")

                source = txn.get("source")
                if source is None and txn["type"] not in CHARGES:
                    source = {}
                if not isinstance(source, dict):
                    raise _Incomplete("transaction source not expanded")
                if not account.get("owns_bundle") and not _belongs_to_lascade(key, txn, source):
                    continue
                net = txn.get("net")
                if net is None:
                    net = txn["amount"] - txn["fee"]
                tax = _invoice_tax(key, source) if txn["type"] in CHARGES else 0
                minor[day, currency] += net - tax

            for (day, currency), amount in minor.items():
                usd = Decimal(amount) / 100 / _UNITS_PER_USD[currency]
                daily[day] += usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except _Incomplete as exc:
            return Unavailable(f"Stripe {label}: {exc}")
        except (requests.RequestException, OSError, ValueError, KeyError,
                TypeError, AttributeError, ArithmeticError) as exc:
            return Unavailable(f"Stripe {label}: {type(exc).__name__}")
    return daily
