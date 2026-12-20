"""Offline checks for Dubai calendar-day credit totals and unavailable readings."""
from datetime import date
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests

import container_credits_main
from container_credits_fetch import fetch_credit_revenue
from container_credits_model import build_model
from container_credits_render import render

PRODUCTS = json.loads((Path(__file__).resolve().parents[2] / "data/container_credits.json").read_text())
DAY = date(2026, 12, 31)


def chart(field, *values):
    rows = [{"title": product["name"], "value": value}
            for product, value in zip(PRODUCTS, values)]
    rows.append({"title": "Other item", "value": 999})
    return Mock(status_code=200, **{"json.return_value": {"data": {field: {"data": rows}}}})


def fetch(revenue, counts):
    with patch("requests.post", side_effect=[revenue, counts]) as post:
        result = fetch_credit_revenue("fixture", DAY.isoformat(), DAY.isoformat(), PRODUCTS, tz="Asia/Dubai")
    for call in post.call_args_list:
        assert call.kwargs["headers"]["Adapty-Tz"] == "Asia/Dubai"
        assert call.kwargs["json"]["filters"]["date"] == ["2026-12-31", "2026-12-31"]
    return result


def test_only_configured_packs_count_towards_dubai_day_and_month():
    data = fetch(chart("net_revenue", 1.5, 3, 0), chart("common", 1, 2, 0))
    tail, html = render(build_model(PRODUCTS, data, data, DAY))
    assert tail == "$4.50 (3 purchases)"
    assert "Thursday, 31 December 2026 · Dubai calendar day" in html
    assert "1–31 Dec 2026" in html
    assert "Since" not in html
    assert "Today" not in html


def test_explicit_zero_remains_zero():
    data = fetch(chart("net_revenue", 0, 0, 0), chart("common", 0, 0, 0))
    tail, html = render(build_model(PRODUCTS, data, data, DAY))
    assert tail == "$0.00 (0 purchases)"
    assert "No purchases" in html
    assert "n/a" not in html


def test_failed_request_and_missing_series_do_not_become_no_purchases():
    data = fetch(requests.Timeout(), chart("wrong_series", 0, 0, 0))
    tail, html = render(build_model(PRODUCTS, data, data, DAY))
    assert tail == "n/a (n/a purchases)"
    assert "n/a month to date" in html
    assert "n/a net revenue" in html
    assert "No purchases" not in html
    assert "$n/a" not in html
    assert "$0.00" not in html


def test_only_other_products_sold_renders_zero_for_all_three_packs():
    data = fetch(chart("net_revenue"), chart("common"))
    tail, html = render(build_model(PRODUCTS, data, data, DAY))
    assert tail == "$0.00 (0 purchases)"
    assert "n/a" not in html
    assert html.count(">$0.00</td>") == 7  # three daily, three month, month total
    for product in PRODUCTS:
        assert html.count(f">{product['name']}</td>") == 2


def test_only_ten_credit_pack_sold_preserves_real_sale_and_zero_rows():
    revenue = chart("net_revenue")
    counts = chart("common")
    amount = 16.18238095238095
    for response, field, value in [(revenue, "net_revenue", amount), (counts, "common", 1)]:
        response.json.return_value["data"][field]["data"].append(
            {"title": "10 Container Credits", "value": value})
    data = fetch(revenue, counts)
    assert [data["products"][p["id"]]["revenue"] for p in PRODUCTS] == [0, 0, amount]
    assert data["total_revenue"] == amount
    tail, html = render(build_model(PRODUCTS, data, data, DAY))
    assert tail == "$16.18 (1 purchase)"
    assert html.count(">$16.18</td>") == 3
    assert html.count(">$0.00</td>") == 4
    assert "n/a" not in html


@pytest.mark.parametrize("revenue", [
    Mock(status_code=503),
    chart("wrong_series"),
    chart("net_revenue", 3, 4, False),
    chart("net_revenue", 3, 4, float("nan")),
    Mock(status_code=200, **{"json.return_value": {"data": {"net_revenue": {"data": {}}}}}),
])
def test_failed_revenue_chart_invalidates_every_pack_but_keeps_counts(revenue):
    data = fetch(revenue, chart("common", 1, 2, 3))
    tail, html = render(build_model(PRODUCTS, data, data, DAY))
    assert tail == "n/a (6 purchases)"
    assert html.count(">n/a</td>") == 7
    for count in (1, 2, 3):
        assert html.count(f">{count}</td>") == 2


def test_fractional_count_invalidates_count_chart_only():
    data = fetch(chart("net_revenue", 3), chart("common", 1, 2.5))
    assert data["total_revenue"] == 3
    assert data["total_count"] is None
    assert all(p["count"] is None for p in data["products"].values())


@pytest.mark.parametrize("title", [None, 42, "", "   "])
def test_unidentifiable_sale_invalidates_revenue_instead_of_reporting_zero(title):
    revenue = chart("net_revenue")
    revenue.json.return_value["data"]["net_revenue"]["data"].append(
        {"title": title, "value": 16.18})
    data = fetch(revenue, chart("common", 1))
    tail, html = render(build_model(PRODUCTS, data, data, DAY))
    assert tail == "n/a (1 purchase)"
    assert "n/a net revenue" in html
    assert "$0.00" not in html


def test_invalid_value_for_an_unrelated_product_does_not_hide_pack_revenue():
    revenue = chart("net_revenue", 16.18)
    revenue.json.return_value["data"]["net_revenue"]["data"][-1]["value"] = float("nan")
    data = fetch(revenue, chart("common", 1))
    tail, html = render(build_model(PRODUCTS, data, data, DAY))
    assert tail == "$16.18 (1 purchase)"
    assert ">$16.18</td>" in html
    assert "n/a" not in html


def test_missing_key_fails_before_preview(monkeypatch):
    monkeypatch.delenv("ADAPTY_KEY_MARINERADAR", raising=False)
    with patch.object(container_credits_main, "write_preview") as preview, \
            pytest.raises(ValueError, match="ADAPTY_KEY_MARINERADAR not set"):
        container_credits_main.main(["--edition", "pt", "--report-date", "2027-01-04", "--dry-run"])
    preview.assert_not_called()


def test_failed_count_does_not_hide_known_revenue():
    data = fetch(chart("net_revenue", 1, 3, 4), Mock(status_code=503))
    tail, html = render(build_model(PRODUCTS, data, data, DAY))
    assert tail == "$8.00 (n/a purchases)"
    assert "$4.00" in html
    assert "No purchases" not in html


def test_absent_read_and_invalid_row_are_not_zero():
    data = fetch(chart("net_revenue", 2, 1, None), chart("common", 1, 1, 1))
    tail, html = render(build_model(PRODUCTS, data, {}, DAY))
    assert tail == "n/a (3 purchases)"
    assert "n/a month to date" in html
    assert "No purchases" not in html


def test_ambiguous_pack_revenue_cannot_overwrite_the_original_amount():
    revenue = chart("net_revenue", 1, 2, 3)
    rows = revenue.json.return_value["data"]["net_revenue"]["data"]
    rows.append({"title": PRODUCTS[0]["name"], "value": 4})
    data = fetch(revenue, chart("common", 1, 1, 1))
    assert data["total_revenue"] is None
    assert data["total_count"] == 3
