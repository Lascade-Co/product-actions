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
REFUNDS = {
    "refund", "payment_refund", "payment_failure_refund", "refund_failure", "payment_reversal",
}
REVENUE_TYPES = CHARGES | REFUNDS | {"adjustment", "dispute"}
# A standalone reverse-DNS app identifier, never part of an email or URL.
DESCRIPTION_RE = re.compile(
    r"(?<![\w.@/+-])(?!www\.)[A-Za-z][A-Za-z0-9_-]*(?:\.[A-Za-z][A-Za-z0-9_-]*){2,}(?![\w.@/-])"
)
_UNITS_PER_USD = {"aed": Decimal("3.6725"), "usd": Decimal("1")}
# Stripe charge amounts keep the two-decimal API representation for ISK and UGX.
_ZERO_DECIMAL = frozenset("bif clp djf gnf jpy kmf krw mga pyg rwf vnd vuv xaf xof xpf".split())
_THREE_DECIMAL = frozenset("bhd jod kwd omr tnd".split())
_MAX_PAGES = 1000
_BASE = "https://api.stripe.com/v1"


class _Incomplete(Exception):
    """A reason safe to include on the report, without Stripe payloads or IDs."""


def _minor_units(currency):
    """Stripe charge minor units in one major currency unit."""
    if currency in _ZERO_DECIMAL:
        return 1
    if currency in _THREE_DECIMAL:
        return 1000
    return 100


def _day_bounds(first: date, last: date) -> tuple[int, int]:
    start = datetime.combine(first, time.min, tzinfo=REPORTING_TZ)
    stop = datetime.combine(last + timedelta(days=1), time.min, tzinfo=REPORTING_TZ)
    return int(start.timestamp()), int(stop.timestamp())


def _day_of(created: int) -> date:
    return datetime.fromtimestamp(created, tz=REPORTING_TZ).date()


def _utc_day_of(created: int) -> date:
    return datetime.fromtimestamp(created, tz=timezone.utc).date()


# Pin the API version instead of inheriting each account's dashboard setting.
# Stripe removed the Charge object's `invoice` field in 2025-03-31.basil; the
# marineradar account runs 2026-07-29.dahlia, which is where we met it, while
# lascade runs 2024-11-20.acacia and kept working. Unpinned,
# every MarineRadar charge raised "invoice association unavailable" and the whole
# Stripe source went unavailable, so web revenue vanished from the report while
# the other account worked. Verified 2026-12-20: with this pin all three accounts
# return the field. A version is a contract; an account setting is not ours.
STRIPE_VERSION = "2024-11-20.acacia"


def _get(key, path, params=None):
    return requests.get(f"{_BASE}/{path}", params=params, auth=(key, ""), timeout=30,
                        headers={"Stripe-Version": STRIPE_VERSION})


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


def _originating_charge(key, kind, source):
    if kind in CHARGES or source.get("object") == "charge":
        return source
    # An earlier-month charge may only be available by id. Resolve once for
    # both ownership and tax, even when the reversal has its own description.
    charge = source.get("charge")
    if isinstance(charge, str) and charge:
        charge = _payload(_get(key, f"charges/{charge}"))
    if charge is None and kind == "adjustment":
        return None
    if not isinstance(charge, dict):
        raise _Incomplete("unresolved originating charge")
    return charge


def _belongs_to_lascade(txn, source, charge):
    # Attribute the sale and every reversal using the same charge description.
    # Only standalone adjustments have no originating charge.
    rows = (charge,) if charge is not None else (txn, source)
    descriptions = [(row.get("description") or "").strip() for row in rows]
    if not any(descriptions):
        raise _Incomplete("missing shared-account charge description")
    return any(DESCRIPTION_RE.search(text) for text in descriptions)


def _tax_amount(invoice):
    if invoice.get("tax") is not None:
        return invoice["tax"]
    for field in ("total_tax_amounts", "total_taxes"):
        if isinstance(invoice.get(field), list):
            return sum(item["amount"] for item in invoice[field])
    raise _Incomplete("invoice tax unavailable")


def _invoice_tax(key, charge, txn):
    """Return tax in settlement minor units, retaining fractions until daily rounding."""
    if "invoice" not in charge:
        raise _Incomplete("invoice association unavailable")
    invoice = charge["invoice"]
    if invoice is None:
        return Decimal("0")
    if isinstance(invoice, str):
        invoice = _payload(_get(key, f"invoices/{invoice}"))
    tax = Decimal(_tax_amount(invoice))
    if not tax:
        return tax
    currency = (invoice.get("currency") or charge.get("currency") or "").lower()
    if not currency:
        raise _Incomplete("invoice tax currency unavailable")
    # The transaction rate only converts from the payment's own currency.
    source = txn["source"]
    for item in (charge, source):
        if item.get("currency") and item["currency"].lower() != currency:
            raise _Incomplete("invoice and payment currencies disagree")
    rate = Decimal("1")
    settlement = txn["currency"].lower()
    if currency != settlement:
        rate = Decimal(str(txn.get("exchange_rate") or 0))
        if not rate.is_finite() or rate <= 0:
            raise _Incomplete("invoice tax exchange rate unavailable")
        # Exchange rates convert major units. Convert minor units on both ends.
        # UNRESOLVED, do not "fix" without evidence that discriminates: a review
        # argued Stripe's rate maps minor units directly, which would make this
        # line a 100x error against a zero-decimal currency. Live sampling on
        # 2026-12-20 could NOT settle it - every observed pair (usd/sgd/qar ->
        # aed) is 2-decimal to 2-decimal, where this factor is exactly 1, so the
        # data fits both readings. Settling it needs a real conversion involving
        # a zero-decimal currency (JPY, KRW), or Stripe's own statement of which
        # units exchange_rate relates.
        rate = rate * _minor_units(settlement) / _minor_units(currency)
    if txn["type"] in REFUNDS:
        # Prorate using gross amounts in a single currency, independent of fees.
        original = charge.get("amount") or invoice.get("total")
        if not original:
            raise _Incomplete("invalid refund tax allocation")
        if source.get("charge") and source.get("amount") is not None:
            refunded = abs(source["amount"])
        else:
            # Compare the reversal with the forward-rounded gross. Inverting
            # rounded settlement cents can exceed the entire original charge.
            original = (original * rate).quantize(Decimal("1"), ROUND_HALF_UP)
            refunded = abs(txn["amount"])
        if not 0 < refunded <= original:
            raise _Incomplete("invalid refund tax allocation")
        tax = tax * refunded / original
        # A failed refund restores the original charge, including its tax.
        if txn["type"] != "refund_failure":
            tax = -tax
    return tax * rate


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
                charge = _originating_charge(key, txn["type"], source)
                if not account.get("owns_bundle") and not _belongs_to_lascade(txn, source, charge):
                    continue
                net = txn.get("net")
                if net is None:
                    net = txn["amount"] - txn["fee"]
                tax = _invoice_tax(key, charge, txn) if txn["type"] in CHARGES | REFUNDS else 0
                minor[day, currency] += net - tax

            for (day, currency), amount in minor.items():
                usd = Decimal(amount) / _minor_units(currency) / _UNITS_PER_USD[currency]
                daily[day] += usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except _Incomplete as exc:
            return Unavailable(f"Stripe {label}: {exc}")
        except (requests.RequestException, OSError, ValueError, KeyError,
                TypeError, AttributeError, ArithmeticError) as exc:
            return Unavailable(f"Stripe {label}: {type(exc).__name__}")
    return daily
