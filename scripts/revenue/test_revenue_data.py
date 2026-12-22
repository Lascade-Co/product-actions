"""Offline coverage for Stripe reads and per-digest refund accounting."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests

from revenue_fetch import fetch_charges, fetch_refunds
from revenue_model import build_model

ROW = {"id": "fixture", "created": 150, "amount": 1999, "amount_captured": 1999,
       "status": "succeeded", "currency": "usd"}
END = datetime(2026, 12, 23, 5)
START = datetime(2026, 12, 22, 5)


def page(**body):
    return SimpleNamespace(status_code=200, json=lambda: body)


@pytest.mark.parametrize("fetch", [fetch_charges, fetch_refunds])
@pytest.mark.parametrize("failure", [
    SimpleNamespace(status_code=403),
    requests.Timeout("private response"),
    page(data=[ROW]),  # no pagination indicator
    page(data=[], has_more=True),
    page(data=[], has_more=False),
    page(data=[{"created": 150}], has_more=False),
])
def test_failed_second_page_discards_first_page(fetch, failure, capsys):
    with patch("requests.get", side_effect=[page(data=[ROW], has_more=True), failure]) as get:
        assert fetch("key", 100, 200, strict=True) is None
    assert get.call_args.kwargs["params"]["starting_after"] == ROW["id"]
    assert "private response" not in capsys.readouterr().out


@pytest.mark.parametrize("fetch", [fetch_charges, fetch_refunds])
def test_valid_empty_first_page_is_zero(fetch):
    with patch("requests.get", return_value=page(data=[], has_more=False)):
        assert fetch("key", 100, 200, strict=True) == []


@pytest.mark.parametrize("fetch", [fetch_charges, fetch_refunds])
def test_non_usd_is_fatal_for_travelanimator_only(fetch):
    with patch("requests.get", return_value=page(data=[dict(ROW, currency="jpy")], has_more=False)):
        with pytest.raises(ValueError, match="USD"):
            fetch("key", 100, 200, strict=True)
        assert fetch("key", 100, 200)[0]["currency"] == "jpy"


def test_missing_capture_amount_cannot_fall_back_to_authorization():
    row = ROW.copy()
    del row["amount_captured"]
    with patch("requests.get", return_value=page(data=[ROW, row], has_more=False)):
        assert fetch_charges("key", 100, 200, strict=True) is None


def test_completed_refund_policy_is_travelanimator_only():
    statuses = ["failed", "canceled", "pending", "succeeded"]
    rows = [dict(ROW, status=status, amount=100) for status in statuses]
    with patch("requests.get", side_effect=[
        page(data=[ROW], has_more=False),
        page(data=rows[:2], has_more=True),
        page(data=rows[2:], has_more=False),
    ]):
        charges = fetch_charges("key", 100, 200, strict=True)
        refunds = fetch_refunds("key", 100, 200, strict=True)
    assert [item["status"] for item in refunds] == statuses
    for ta, count in [(False, 4), (True, 1)]:
        model = build_model(charges, refunds, charges, refunds, END, START, travelanimator=ta)
        for period in ("today", "month"):
            assert model[f"{period}_refund_count"] == count
            assert model[f"{period}_refund_total"] == count * 1.00
        assert model["month_net"] == pytest.approx(19.99 - count)


@pytest.mark.parametrize("missing", ["today", "today_refund", "month", "month_refund"])
def test_unavailable_is_distinct_from_zero_for_each_series(missing):
    series = ["today", "today_refund", "month", "month_refund"]
    inputs = [None if name == missing else [] for name in series]
    model = build_model(*inputs, END, START, travelanimator=True)
    for name in series:
        for metric in ("total", "count"):
            assert model[f"{name}_{metric}"] == (None if name == missing else 0)
    assert model["month_net"] == (None if missing.startswith("month") else 0)
    assert model["packs"] == model["sources"] == []
