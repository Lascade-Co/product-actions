#!/usr/bin/env python3
"""Adapty Analytics API layer for container tracking credit purchases.

Endpoint: POST https://api-admin.adapty.io/api/v1/client-api/metrics/analytics/
Uses chart_id "revenue" for dollar amounts and "non_subscriptions" for purchase counts.
Never logs API keys or response bodies.
"""
import math


def fetch_credit_revenue(api_key, date_from, date_to, products_config, tz="Asia/Dubai"):
    """Fetch non-subscription purchase revenue and counts from Adapty.

    Args:
        api_key: Adapty secret API key for MarineRadar.
        date_from: Start date (YYYY-MM-DD).
        date_to: End date (YYYY-MM-DD).
        products_config: list of {"id": str, "name": str} from container_credits.json.
        tz: IANA timezone for date grouping (default Asia/Dubai).

    Returns (None for every figure belonging to an unavailable chart):
        {
            "total_revenue": float (net, after store commission),
            "total_count": int,
            "products": {
                "config_id": {"revenue": float, "count": int},
                ...
            }
        }
    """
    import requests

    url = "https://api-admin.adapty.io/api/v1/client-api/metrics/analytics/"
    headers = {
        "Authorization": f"Api-Key {api_key}",
        "Content-Type": "application/json",
        "Adapty-Tz": tz,
    }
    name_to_id = {cfg["name"]: cfg["id"] for cfg in products_config}

    products = {cfg["id"]: {"revenue": None, "count": None} for cfg in products_config}
    totals = {"revenue": None, "count": None}

    # The revenue chart returns three tiers: `revenue` (gross), `proceeds`
    # (after store commission) and `net_revenue` (after commission and taxes).
    # This digest calls the figure "net revenue" in the email it sends, and the
    # Lascade rule makes net_revenue the canonical revenue figure everywhere,
    # so read that tier. Reading `revenue` overstated the number against both
    # its own label and Dashlytics, which reads `net_revenue` from this same
    # chart_id on this same endpoint.
    for chart_id, field, key in [
        ("revenue", "net_revenue", "revenue"),
        ("non_subscriptions", "common", "count"),
    ]:
        payload = {
            "chart_id": chart_id,
            "filters": {"date": [date_from, date_to]},
            "segmentation": "store_product_id",
            "period_unit": "day",
            "format": "json",
        }
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=30)
            if resp.status_code != 200:
                print(f"adapty credit {chart_id}: HTTP {resp.status_code}")
                continue
            rows = resp.json()["data"][field]["data"]
            if not isinstance(rows, list):
                raise ValueError("invalid chart data")
            values = {}
            for item in rows:
                title = item["title"]
                if not isinstance(title, str) or not title.strip():
                    raise ValueError("invalid chart title")
                cfg_id = name_to_id.get(title)
                if cfg_id is None:
                    continue
                if cfg_id in values or isinstance(item["value"], bool):
                    raise ValueError("ambiguous chart row")
                value = float(item["value"])
                if not math.isfinite(value) or (key == "count" and not value.is_integer()):
                    raise ValueError("invalid chart value")
                values[cfg_id] = value if key == "revenue" else int(value)
        except (requests.RequestException, KeyError, TypeError, ValueError, OverflowError):
            print(f"adapty credit {chart_id}: request or chart failed")
            continue
        # Adapty omits unsold packs. Only a fully parsed chart establishes zeros.
        for cfg_id, product in products.items():
            product[key] = values.get(cfg_id, 0)
        totals[key] = sum(values.values())

    return {
        "total_revenue": totals["revenue"],
        "total_count": totals["count"],
        "products": products,
    }
