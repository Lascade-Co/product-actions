"""Month-to-date Apple Search Ads spend from the shared Platform API reader."""

from __future__ import annotations

import base64
import json
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP

import adspend_fetch
from pnl_ad_days import closed_through, published_through
from pnl_fx import RateTable
from pnl_money import Unavailable

# The dashboard does not map this App Store id. Keep its campaigns in the total.
UNMAPPED_ADAM_ID = "6504743785"


def load_ads_creds(env: dict) -> dict:
    """Decode the existing ads secret without importing adspend_main or its AI client."""
    ads = json.loads(base64.b64decode(env["ADS_CREDENTIALS_JSON_B64"]))
    if env.get("GITHUB_ACTIONS") != "true":
        return ads  # Mask commands would echo credentials to a local terminal.
    for group in ("apple", "google", "meta"):
        block = ads.get(group)
        if not isinstance(block, dict):
            continue
        # Mask each decoded key line separately. PEM headers are public.
        for name in ("client_id", "key_id", "team_id", "org_id", "private_key",
                     "client_secret", "refresh_token", "dev_token", "token"):
            for line in str(block.get(name) or "").splitlines():
                if line.strip() and not line.startswith("-----"):
                    print(f"::add-mask::{line.strip().replace('%', '%25')}")
    return ads


def fetch_apple_ads_daily(
    creds: dict | None,
    today: date,
    table: RateTable,
    *,
    scope_daily: dict[date, Decimal] | None = None,
    now: datetime | None = None,
) -> dict[date, Decimal] | Unavailable:
    """Return all campaigns and optionally record the dashboard gap from the same rows."""
    zones = []

    def account_get(url, headers):
        # The shared reader omits idle campaigns. Retain the account's timezone
        # even for an empty report, without repeating authentication or lookup.
        payload = adspend_fetch._get_apple(url, headers)
        if "/ad-accounts/" in url:
            zones.append(payload["result"].get("timezone"))
        return payload

    opts = {"get": account_get} if now is not None else {}
    rows = adspend_fetch.fetch_apple(creds, today.replace(day=1), today, **opts)
    if isinstance(rows, Unavailable):
        return rows
    end = today
    if now is not None:
        end = closed_through(today, now, zones or [row.timezone for row in rows])
        if isinstance(end, Unavailable):
            return end
    # The shared reader selects exactly one Apple ad account. Even an open
    # day's row can bound earlier quiet days, but never include its spend.
    if any(not today.replace(day=1) <= row.day <= today for row in rows):
        return Unavailable("Campaign date outside the requested month-to-date range")
    end = published_through(end, [{row.day for row in rows}])
    if isinstance(end, Unavailable):
        return end
    daily = {today.replace(day=n): Decimal("0") for n in range(1, end.day + 1)}
    unmapped = daily.copy()
    for row in rows:
        if row.day > end:
            continue
        if row.spend and not (row.adam_id or "").isdecimal():
            return Unavailable("Missing or invalid App Store id for campaign spend")
        usd = table.to_usd(row.spend, row.currency)
        if usd is None or not usd.is_finite():
            return Unavailable("Cannot convert campaign spend to USD")
        # Each campaign-day is booked to cents on the dashboard, before summing.
        booked = usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        daily[row.day] += booked
        if row.adam_id == UNMAPPED_ADAM_ID:
            unmapped[row.day] += booked
    if scope_daily is not None:
        scope_daily.update(unmapped)
    return daily
