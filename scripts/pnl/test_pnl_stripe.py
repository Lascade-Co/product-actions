from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

import pnl_stripe as stripe
from pnl_money import Unavailable

LASCADE, MARINE, TRAVEL = "lascade", "marineradar", "travelanimator"
KEYS = {LASCADE: "test-a", MARINE: "test-b", TRAVEL: "test-c"}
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
        "source": {"description": description, "invoice": None} if kind in stripe.CHARGES else {},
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

    def get(url, *, auth, timeout, params=None, headers=None):
        endpoint = url.removeprefix("https://api.stripe.com/v1/")
        # Every call pins the API version; see test_every_request_pins_the_api_version.
        assert (headers or {}).get("Stripe-Version") == stripe.STRIPE_VERSION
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
                txn(net=1100, source={"description": "com.example.one",
                                      "invoice": {"tax": 100, "currency": "aed"}}),
                txn("payment", None, None, amount=1020, fee=20,
                    source={"description": "com.example.two", "invoice": None}),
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
    }, {"charges/ch_old": {"description": "com.example.one", "invoice": None,
                           "created": utc("2026-08-10")}})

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


@pytest.mark.parametrize("rate, expected", [(3.6725, "90.00"), ("3.50", "90.47")])
def test_usd_invoice_tax_uses_transaction_rate_before_subtracting_from_aed(monkeypatch, rate, expected):
    charge = txn(net=36725, exchange_rate=rate, source={
        "description": "com.example.one", "invoice": {"currency": "usd", "tax": 1000},
    })
    serve(monkeypatch, {LASCADE: [page(charge)]})
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert result[date(2026, 9, 1)] == Decimal(expected)


def test_jpy_tax_and_reversal_use_whole_yen_and_aed_fils(monkeypatch):
    # JPY 1,469 tax at 0.025 AED/JPY is 3,672.5 fils, or USD 10.
    charge = {"object": "charge", "description": "com.example.one", "amount": 14690,
              "currency": "jpy", "invoice": {"currency": "jpy", "tax": 1469}}
    serve(monkeypatch, {LASCADE: [page(
        txn(net=36725, exchange_rate="0.025", source=charge),
        txn("payment_reversal", -36725, None, "2026-09-02T10:00:00",
            amount=-36725, exchange_rate="0.025", source=charge),
    )]})
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert result[date(2026, 9, 1)] == Decimal("90.00")
    assert result[date(2026, 9, 2)] == Decimal("-90.00")


def test_tax_conversion_also_scales_the_settlement_currency():
    charge = {"currency": "usd", "invoice": {"currency": "usd", "tax": 125}}
    payment = txn(currency="jpy", exchange_rate="140", source=charge)
    assert stripe._invoice_tax("fixture", charge, payment) == Decimal("175")


@pytest.mark.parametrize("reversed_cents, expected", [(121, "-0.97"), (63, "-0.51")])
def test_direct_reversal_uses_forward_rounded_gross(monkeypatch, reversed_cents, expected):
    # 10,042 paise settle to 121 cents. The 24 cents of tax are reversed
    # either in full or in proportion to the settlement gross (63 / 121).
    charge = {"object": "charge", "amount": 10042, "currency": "inr",
              "invoice": {"currency": "inr", "tax": 2000}}
    serve(monkeypatch, {MARINE: [page(
        txn("payment_reversal", -reversed_cents, None, "2026-09-02T10:00:00",
            currency="usd", amount=-reversed_cents, exchange_rate="0.012", source=charge),
    )]})
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert result[date(2026, 9, 2)] == Decimal(expected)


@pytest.mark.parametrize("amount, expected", [(1000, "0.00"), (400, "5.40")])
def test_refund_reverses_only_its_share_of_invoice_tax(monkeypatch, amount, expected):
    when = "2026-09-02T12:00:00"
    charge = {"amount": 1000, "currency": "usd", "invoice": "in_origin"}
    calls = serve(monkeypatch, {MARINE: [page(
        txn(net=1000, currency="usd", when=when, source=charge),
        txn("refund", -amount, currency="usd", when=when,
            source={"charge": "ch_origin", "amount": amount}),
    )]}, {"charges/ch_origin": charge, "invoices/in_origin": {"currency": "usd", "tax": 100}})
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert result[date(2026, 9, 2)] == Decimal(expected)
    assert sum(path == "charges/ch_origin" for path, _, _ in calls) == 1


def test_partial_refund_uses_gross_and_its_own_fx_rate_on_refund_day(monkeypatch):
    charge = {"description": "com.example.one", "amount": 10000, "currency": "usd",
              "invoice": {"currency": "usd", "tax": 1000}}
    serve(monkeypatch, {LASCADE: [page(
        txn("refund", -17550, None, amount=-17500, fee=50, exchange_rate="3.50",
            source={"amount": 5000, "currency": "usd", "charge": charge}),
    )]})
    # AED -175.50 plus AED 17.50 of reversed tax, converted at 3.6725.
    assert stripe.fetch_stripe_daily(KEYS, TODAY, None)[date(2026, 9, 1)] == Decimal("-43.02")


def test_refund_tax_rejects_mixed_gross_currencies(monkeypatch):
    charge = {"description": "com.example.one", "amount": 1000, "currency": "usd",
              "invoice": {"currency": "usd", "tax": 100}}
    serve(monkeypatch, {LASCADE: [page(
        txn("refund", -500, None, exchange_rate="3.50",
            source={"amount": 500, "currency": "eur", "charge": charge}),
    )]})
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert isinstance(result, Unavailable)
    assert "currencies disagree" in result.reason


@pytest.mark.parametrize("kind, net, expected", [
    ("refund_failure", 1000, "2.45"),
    ("payment_reversal", -1000, "-2.45"),
])
def test_reversal_sign_tax_and_shared_account_ownership(monkeypatch, kind, net, expected):
    origins = {
        "charges/ch_app": {"description": "com.example.one", "amount": 1000,
                           "invoice": {"tax": 100, "currency": "aed"}},
        "charges/ch_esim": {"description": "ESIM_ENTITY"},
    }
    serve(monkeypatch, {LASCADE: [page(
        txn(kind, net, None, amount=net, source={"charge": "ch_app"}),
        txn(kind, net, "com.example.one", amount=net, source={"charge": "ch_esim"}),
    )]}, origins)
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert result[date(2026, 9, 1)] == Decimal(expected)


def test_payment_reversal_with_expanded_charge_and_failed_refund_cancel_tax(monkeypatch):
    charge = {"object": "charge", "description": "com.example.one", "amount": 1000,
              "invoice": {"currency": "aed", "tax": 100}}
    serve(monkeypatch, {LASCADE: [page(
        txn(net=1000, source=charge),
        txn("refund", -300, None, source={"charge": charge, "amount": 300}),
        txn("refund_failure", 300, None, source={"charge": charge, "amount": 300}),
        txn("payment_reversal", -1000, None, amount=-1000, source=charge),
    )]})
    assert stripe.fetch_stripe_daily(KEYS, TODAY, None)[date(2026, 9, 1)] == Decimal("0")


def test_linked_charge_controls_dispute_even_if_description_looks_like_a_bundle(monkeypatch):
    calls = serve(monkeypatch, {LASCADE: [page(
        txn("dispute", -500, "user@example.com", source={"charge": "ch_esim"}),
        txn("dispute", -500, "com.example.one", source={"charge": "ch_esim"}),
        txn("dispute", -1000, "ESIM_ENTITY", source={"charge": {"description": "com.example.one"}}),
    )]}, {"charges/ch_esim": {"description": "ESIM_ENTITY"}})
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert result[date(2026, 9, 1)] == Decimal("-2.72")
    assert any(path == "charges/ch_esim" for path, _, _ in calls)


@pytest.mark.parametrize("owner, misleading, expected", [
    ("ESIM_ENTITY", "com.example.one", "0"),
    ("com.example.one", "ESIM_ENTITY", "2.72"),
])
def test_conflicting_descriptions_use_charge_ownership_on_both_days(
    monkeypatch, owner, misleading, expected
):
    origin = {"description": owner, "invoice": None}
    serve(monkeypatch, {LASCADE: [page(
        txn(description=misleading, source=origin),
        txn("refund", -1000, misleading, "2026-09-02T10:00:00", source={"charge": origin}),
    )]})
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert result[date(2026, 9, 1)] == Decimal(expected)
    assert result[date(2026, 9, 2)] == -Decimal(expected)


@pytest.mark.parametrize("kind", ["charge", "refund"])
def test_transaction_bundle_cannot_replace_missing_charge_description(monkeypatch, kind):
    charge = {"invoice": None}
    source = charge if kind == "charge" else {"charge": charge}
    serve(monkeypatch, {LASCADE: [page(txn(kind, source=source))]})
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert isinstance(result, Unavailable)
    assert "description" in result.reason


def test_email_domains_urls_and_prices_are_not_shared_account_bundles(monkeypatch):
    descriptions = ("user@example.com", "buyer@sub.example.com", "www.example.com",
                    "https://com.example.one/", "ESIM_ENTITY 9.99", "example.com")
    serve(monkeypatch, {LASCADE: [page(
        *(txn(description=value) for value in descriptions),
        txn(description="Renewal (com.example.one)"),
    )]})
    assert stripe.fetch_stripe_daily(KEYS, TODAY, None)[date(2026, 9, 1)] == Decimal("2.72")


def test_400_drops_only_invoice_expand_and_recovers_tax(monkeypatch):
    calls = serve(monkeypatch, {LASCADE: [
        400, page(txn(net=1100, source={"description": "com.example.one", "invoice": "in_test"}),
                  more=True), page(),
    ]}, {"invoices/in_test": {"tax": 100, "currency": "aed"}})
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert result[date(2026, 9, 1)] == Decimal("2.72")
    expands = [params["expand[]"] for path, key, params in calls
               if path == "balance_transactions" and key == KEYS[LASCADE]]
    assert expands == [
        ["data.source", "data.source.invoice"], ["data.source"], ["data.source"],
    ]


def test_missing_invoice_after_expand_failure_is_not_an_explicit_null(monkeypatch):
    source = {"description": "com.example.one"}
    serve(monkeypatch, {LASCADE: [400, page(txn(source=source))]})
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert isinstance(result, Unavailable)
    assert "invoice association" in result.reason

    serve(monkeypatch, {LASCADE: [400, page(txn(source={**source, "invoice": None}))]})
    assert stripe.fetch_stripe_daily(KEYS, TODAY, None)[date(2026, 9, 1)] == Decimal("2.72")


@pytest.mark.parametrize("kind", ["payment_refund", "payment_failure_refund"])
def test_resolve_shared_account_reversal_and_exclude_esim(monkeypatch, kind):
    serve(monkeypatch, {LASCADE: [page(
        txn(kind, -1000, "Refund", source={"charge": "ch_app"}),
        txn(kind, -1000, None, source={"charge": "ch_esim"}),
    )]}, {"charges/ch_app": {"description": "com.example.one", "invoice": None},
          "charges/ch_esim": {"description": "ESIM_ENTITY"}})
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert result[date(2026, 9, 1)] == Decimal("-2.72")


@pytest.mark.parametrize("field", ["total_tax_amounts", "total_taxes"])
def test_source_bundle_and_invoice_despite_generic_description(monkeypatch, field):
    source = {
        "description": "com.example.two",
        "invoice": {"currency": "aed", field: [{"amount": 20}, {"amount": 80}]},
    }
    serve(monkeypatch, {LASCADE: [page(txn(net=1100, description="Payment", source=source))]})
    result = stripe.fetch_stripe_daily(KEYS, TODAY, None)
    assert result[date(2026, 9, 1)] == Decimal("2.72")


@pytest.mark.parametrize("key, row, reason", [
    (LASCADE, txn(description=None), "description"),
    (TRAVEL, txn(source=None), "source"),
    (LASCADE, txn(source="ch_not_expanded"), "source"),
    (LASCADE, txn("refund", -100, None), "charge"),
    (LASCADE, txn("refund", -100, None, source={"charge": {"description": "com.example.one"}}),
     "invoice association"),
    (LASCADE, txn("dispute", -100, None, source={"charge": "ch_missing"}), "404"),
    (LASCADE, txn(source={"description": "com.example.one", "invoice": "in_missing"}), "404"),
    (LASCADE, txn(source={"description": "com.example.one", "invoice": {}}), "tax"),
    (LASCADE, txn(source={"description": "com.example.one", "invoice": {"tax": 100}}), "tax currency"),
    (LASCADE, txn(source={"description": "com.example.one",
                          "invoice": {"currency": "usd", "tax": 100}}), "exchange rate"),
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


def test_every_request_pins_the_api_version(monkeypatch):
    """An account's own version setting must not change what we read.

    The Charge object lost its `invoice` field in 2026-07-29.dahlia. On
    2026-12-20 the marineradar account ran that version while lascade ran
    2024-11-20.acacia, so unpinned requests made Stripe revenue unavailable.
    """
    seen = []

    def fake_get(url, params=None, auth=None, timeout=None, headers=None):
        seen.append((headers or {}).get("Stripe-Version"))
        raise RuntimeError("stop after the request is built")

    monkeypatch.setattr(stripe.requests, "get", fake_get)
    with pytest.raises(RuntimeError):
        stripe._get("key", "balance_transactions")
    assert seen == [stripe.STRIPE_VERSION]
    assert stripe.STRIPE_VERSION == "2024-11-20.acacia"
