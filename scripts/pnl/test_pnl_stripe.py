from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

import pnl_stripe as stripe
from pnl_money import Unavailable

LASCADE, MARINE, TRAVEL = stripe.ACCOUNT_LABELS
KEYS = {setting: f"test-{index}" for index, setting in enumerate(stripe.ACCOUNT_LABELS)}
TODAY = date(2026, 9, 3)


def utc(when):
    return int(datetime.fromisoformat(when).replace(tzinfo=timezone.utc).timestamp())


def txn(kind="charge", net=1000, description="com.example.one",
        when="2026-09-01T19:59:59", currency="aed", **kwargs):
    return {
        "id": "txn_fixture",
        "type": kind,
        "net": net,
        "description": description,
        "created": utc(when),
        "currency": currency,
        "source": {},
        **kwargs,
    }


def page(*rows, more=False):
    return {"data": list(rows), "has_more": more}


class Response:
    def __init__(self, payload):
        self.status_code = payload if isinstance(payload, int) else 200
        self.payload = payload

    def json(self):
        return self.payload


def serve(monkeypatch, pages, extras=None):
    """Queue balance pages per account, with optional charge and invoice lookups."""
    calls = []
    queues = {KEYS[key]: list(pages.get(key, [page()])) for key in KEYS}

    def get(url, *, auth, timeout, params=None):
        endpoint = url.removeprefix("https://api.stripe.com/v1/")
        calls.append((endpoint, auth[0], params))
        if endpoint == "balance_transactions":
            return Response(queues[auth[0]].pop(0))
        return Response(extras[endpoint])

    monkeypatch.setattr(stripe.requests, "get", get)
    return calls


def test_daily_balances_and_boundaries(monkeypatch):
    # 20:00 UTC starts a new Dubai date. MarineRadar's AED settlement
    # continues four more hours before its USD settlement starts.
    midnight = "2026-09-01T20:00:00"
    calls = serve(monkeypatch, {
        LASCADE: [
            page(
                txn(net=1100, source={"invoice": {"tax": 100}}),
                txn("payment", None, None, amount=1020, fee=20,
                    source={"description": "com.example.two"}),
                txn("charge", 9900, "ESIM_ENTITY 12.99"),
                txn("payout", -3400, None),
                txn("stripe_fee", -100, None),
                txn("application_fee", 100, None),
                txn("transfer", 100, None, id="txn_cursor"),
                more=True,
            ),
            page(
                txn("refund", -300, None, midnight, source={"charge": "ch_old"}),
                txn("dispute", -200, None, midnight,
                    source={"charge": {"description": "com.example.two"}}),
                txn("adjustment", -100, when=midnight),
            ),
        ],
        MARINE: [page(
            txn(net=200, description=None),
            txn(net=200, description=None, when=midnight),
            txn(net=1900, description=None, when="2026-09-02T00:00:00", currency="usd"),
        )],
        TRAVEL: [page(txn(description=None, when=midnight))],
    }, {"charges/ch_old": {"description": "com.example.one", "created": utc("2026-08-10")}})

    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert result == {
        date(2026, 9, 1): Decimal("5.99"),  # 5.45 + 0.54
        date(2026, 9, 2): Decimal("20.63"),  # -1.63 + 0.54 + 19 + 2.72
        date(2026, 9, 3): Decimal("0"),
    }
    assert all(isinstance(amount, Decimal) for amount in result.values())
    pages = [params for path, key, params in calls if path == "balance_transactions"]
    assert len(pages) == 4
    assert "starting_after" not in pages[0]
    assert pages[1]["starting_after"] == "txn_cursor"
    for params in pages:
        assert params["created[gte]"] == utc("2026-08-31T20:00:00")
        assert params["created[lt]"] == utc("2026-09-03T20:00:00")
        assert params["expand[]"] == ["data.source", "data.source.invoice"]
    assert any(path == "charges/ch_old" and key == KEYS[LASCADE] for path, key, _ in calls)


def test_pre_cutover_clock_difference_is_separate_from_parity(monkeypatch):
    # A synthetic late UTC payment moves in full to the next Dubai date.
    payment = txn(when="2026-12-17T21:00:00", net=482, currency="usd")
    serve(monkeypatch, {MARINE: [page(payment)]})
    daily = stripe.fetch_stripe_daily(KEYS, date(2026, 12, 21), None)
    utc_date = stripe._utc_day_of(payment["created"])
    assert utc_date == date(2026, 12, 17)
    assert daily[utc_date] - Decimal("4.82") == Decimal("-4.82")
    assert daily[date(2026, 12, 18)] == Decimal("4.82")


def test_post_cutover_rounding_tolerance_for_matching_bundles(monkeypatch):
    day = date(2026, 12, 20)
    when = "2026-12-20T06:00:00"
    serve(monkeypatch, {
        LASCADE: [page(txn(when=when), txn(description="com.example.two", when=when))],
        MARINE: [page(txn(when=when, currency="usd"))],
    })
    result = stripe.fetch_stripe_daily(KEYS, date(2026, 12, 21), None)
    # Same transactions, before any estimated tax. Each AED app rounds
    # independently on the dashboard. One AED minor unit is 400/1469 USD
    # cents so a half-cent tie is impossible. The difference per group of
    # n apps is strictly below (n+1)/2 cents, hence at most n//2 cents.
    # USD is already in cents.
    recorded = {LASCADE: [Decimal("2.72"), Decimal("2.72")], MARINE: [Decimal("10.00")]}
    tolerance = Decimal("0.01") * (len(recorded[LASCADE]) // 2)
    assert result[day] == Decimal("15.45")
    assert abs(result[day] - sum(map(sum, recorded.values()))) == tolerance


def test_400_drops_only_invoice_expand_and_recovers_tax(monkeypatch):
    calls = serve(monkeypatch, {LASCADE: [
        400, page(txn(net=1100, source={"invoice": "in_test"}), more=True), page(),
    ]}, {"invoices/in_test": {"tax": 100}})
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert result[date(2026, 9, 1)] == Decimal("2.72")
    expands = [params["expand[]"] for path, key, params in calls
               if path == "balance_transactions" and key == KEYS[LASCADE]]
    assert expands == [
        ["data.source", "data.source.invoice"], ["data.source"], ["data.source"],
    ]


@pytest.mark.parametrize("kind", ["payment_refund", "payment_failure_refund"])
def test_resolve_shared_account_reversal_and_exclude_esim(monkeypatch, kind):
    serve(monkeypatch, {LASCADE: [page(
        txn(kind, -1000, "Refund", source={"charge": "ch_app"}),
        txn(kind, -1000, None, source={"charge": "ch_esim"}),
    )]}, {"charges/ch_app": {"description": "com.example.one"},
          "charges/ch_esim": {"description": "ESIM_ENTITY"}})
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert result[date(2026, 9, 1)] == Decimal("-2.72")


@pytest.mark.parametrize("field", ["total_tax_amounts", "total_taxes"])
def test_source_bundle_and_invoice_despite_generic_description(monkeypatch, field):
    source = {
        "description": "com.example.two",
        "invoice": {field: [{"amount": 20}, {"amount": 80}]},
    }
    serve(monkeypatch, {LASCADE: [page(txn(net=1100, description="Payment", source=source))]})
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert result[date(2026, 9, 1)] == Decimal("2.72")


@pytest.mark.parametrize("key, row, reason", [
    (LASCADE, txn(description=None), "description"),
    (TRAVEL, txn(source=None), "source"),
    (LASCADE, txn(source="ch_not_expanded"), "source"),
    (LASCADE, txn("refund", -100, None), "charge"),
    (LASCADE, txn("dispute", -100, None, source={"charge": "ch_missing"}), "404"),
    (LASCADE, txn(source={"invoice": "in_missing"}), "404"),
    (LASCADE, txn(source={"invoice": {}}), "tax"),
    (LASCADE, txn(currency="usd"), "currency"),
    (TRAVEL, txn(currency="eur"), "currency"),
    (MARINE, txn(currency="usd", when="2026-09-01T23:59:59"), "currency"),
    (MARINE, txn(currency="aed", when="2026-09-02T00:00:00"), "currency"),
])
def test_incomplete_source_never_returns_partial_totals(monkeypatch, key, row, reason):
    serve(monkeypatch, {key: [page(txn(), row)]},
          {"charges/ch_missing": 404, "invoices/in_missing": 404})
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert isinstance(result, Unavailable)
    assert reason in result.reason.lower()


def test_no_truncation_at_page_cap(monkeypatch):
    monkeypatch.setattr(stripe, "_MAX_PAGES", 1)
    serve(monkeypatch, {LASCADE: [page(txn(), more=True)]})
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert isinstance(result, Unavailable)
    assert "page" in result.reason.lower()


@pytest.mark.parametrize("pages", [[400, 400], [page(txn(), more=True), 500],
                                   [page(more=True)], [{"data": []}], [{"has_more": False}]])
def test_http_or_unreadable_page_is_unavailable(monkeypatch, pages):
    serve(monkeypatch, {LASCADE: pages})
    assert isinstance(stripe.fetch_stripe_daily(KEYS, TODAY, None), Unavailable)


def test_transport_failure_does_not_relay_exception_text(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("private data")

    monkeypatch.setattr(stripe.requests, "get", fail)
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert isinstance(result, Unavailable)
    assert "private data" not in result.reason
