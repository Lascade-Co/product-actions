#!/usr/bin/env python3
"""Pure data model for the container tracking credit digest. No I/O, no clock."""
from dates import SHORT_MONTHS, long_date


def format_money(amount):
    return "n/a" if amount is None else f"${amount:,.2f}"


def format_num(n):
    return "n/a" if n is None else f"{n:,}"


def build_model(products_config, today_data, month_data, data_date):
    """Label the Dubai calendar day counted and the month through that same day."""
    products = []
    for cfg in products_config:
        pid = cfg["id"]
        today = today_data.get("products", {}).get(pid, {})
        month = month_data.get("products", {}).get(pid, {})
        products.append({
            "id": pid,
            "name": cfg["name"],
            "today_count": today.get("count"),
            "today_revenue": today.get("revenue"),
            "month_count": month.get("count"),
            "month_revenue": month.get("revenue"),
        })

    return {
        "today_revenue": today_data.get("total_revenue"),
        "today_count": today_data.get("total_count"),
        "month_revenue": month_data.get("total_revenue"),
        "month_count": month_data.get("total_count"),
        "products": products,
        "date_str": long_date(data_date),
        "month_label": f"1–{data_date.day} {SHORT_MONTHS[data_date.month - 1]} {data_date.year}",
    }
