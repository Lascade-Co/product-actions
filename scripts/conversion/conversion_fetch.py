#!/usr/bin/env python3
"""Adapty Analytics Export API layer for the conversion digest.

Endpoint docs: https://adapty.io/docs/api-export-analytics/operations/retrieveConversionData
Never logs API keys or response bodies.
"""
from datetime import date
from math import isfinite


def _number(raw, *, count=False):
    value = float(raw)
    if isinstance(raw, bool) or not isfinite(value) or (count and not value.is_integer()):
        raise ValueError("invalid conversion chart value")
    return int(value) if count else value


def fetch_install_to_paid(api_key, date_from, date_to, tz="Asia/Dubai"):
    """Fetch Install → Paid cohort conversion rates from Adapty.

    Calls POST https://api-admin.adapty.io/api/v1/client-api/metrics/conversion/
    with segmentation by day. The "Total" row in the response contains a
    per-install-date breakdown with installs, paid count, and conversion rate.

    Args:
        api_key: Adapty secret API key for the app.
        date_from: Start date (YYYY-MM-DD).
        date_to: End date (YYYY-MM-DD).
        tz: IANA timezone for date grouping (default Asia/Dubai).

    Returns:
        {
            "overall_rate": float,
            "total_installs": int,
            "total_paid": int,
            "cohorts": [{"date": str, "installs": int, "paid": int, "rate": float}, ...]
        }
        Cohorts are sorted newest-first. Unavailable reads have None totals and no cohorts.
    """
    import requests

    url = "https://api-admin.adapty.io/api/v1/client-api/metrics/conversion/"
    headers = {
        "Authorization": f"Api-Key {api_key}",
        "Content-Type": "application/json",
        "Adapty-Tz": tz,
    }
    # from_period is intentionally omitted — null means "install"
    payload = {
        "filters": {
            "date": [date_from, date_to],
        },
        "to_period": "1",
        "period_unit": "day",
        "date_type": "profile_install_date",
        "segmentation": "day",
        "format": "json",
    }

    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=30)
        if resp.status_code != 200:
            print(f"adapty conversion: HTTP {resp.status_code}")
            return _unavailable()

        rows = resp.json()["data"]
        totals = [row for row in rows if row["type"] == "total"]
        if len(totals) != 1 or not isinstance(totals[0]["values"], list):
            return _unavailable()

        total = totals[0]
        total_installs = _number(total["value_from"], count=True)
        total_paid = _number(total["value_to"], count=True)
        overall_rate = _number(total["value"])
        points = []
        for value in total["values"]:
            point = {
                "date": date.fromisoformat(value["x"][:10]).isoformat(),
                "installs": _number(value["value_from"], count=True),
                "paid": _number(value["value_to"], count=True),
                "rate": _number(value["y"]),
            }
            points.append(point)

        # Omitted days contribute zero. An empty series needs explicit zero totals.
        if (sum(p["installs"] for p in points) != total_installs
                or sum(p["paid"] for p in points) != total_paid):
            return _unavailable()

        cohorts = [p for p in points if date_from <= p["date"] <= date_to]
        if not cohorts and (points or overall_rate != 0):
            return _unavailable()
        # Exclude any extra days from the API aggregate as well as the chart.
        if len(cohorts) != len(points):
            total_installs = sum(p["installs"] for p in cohorts)
            total_paid = sum(p["paid"] for p in cohorts)
            overall_rate = total_paid / total_installs * 100 if total_installs else 0.0

        cohorts = [p for p in cohorts if p["installs"] > 0]
        cohorts.sort(key=lambda p: p["date"], reverse=True)

        return {
            "overall_rate": overall_rate,
            "total_installs": total_installs,
            "total_paid": total_paid,
            "cohorts": cohorts,
        }
    except (requests.RequestException, KeyError, ValueError, TypeError, OverflowError):
        print("adapty conversion: request failed or response incomplete")
        return _unavailable()


def _unavailable():
    return {"overall_rate": None, "total_installs": None, "total_paid": None, "cohorts": []}
