import base64
import json
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import patch

import adspend_fetch
from pnl_appleads import fetch_apple_ads_daily, load_ads_creds
from pnl_fx import RateTable
from pnl_money import Unavailable

TODAY = date(2026, 12, 21)
FIRST = TODAY.replace(day=1)
COMPLETED = TODAY.replace(day=20)
TABLE = RateTable({"AED": Decimal("0.25")}, COMPLETED)


def row(campaign, amount, app="111", currency="USD", day=COMPLETED):
    return adspend_fetch.Row(adspend_fetch.APPLE, "9", "Asia/Dubai", currency,
                             str(campaign), "", day, Decimal(amount), None, adam_id=app)


def test_apple_ads_counts_all_apps_rounding_each_campaign_day_and_measures_gap():
    rows = [row(i, "4.0044") for i in range(5)]
    rows += [row(6, "7.38", app="6504743785"), row(7, "4.02", currency="AED", day=TODAY)]
    scope = {}
    with patch.object(adspend_fetch, "fetch_apple", return_value=rows) as fetch:
        result = fetch_apple_ads_daily({"org_id": "9"}, TODAY, TABLE, scope_daily=scope)
    fetch.assert_called_once_with({"org_id": "9"}, FIRST, TODAY)
    expected = {TODAY.replace(day=n): Decimal("0") for n in range(1, TODAY.day + 1)}
    assert result == {**expected, COMPLETED: Decimal("27.38"), TODAY: Decimal("1.01")}
    assert all(isinstance(value, Decimal) for value in result.values())
    assert scope == {**expected, COMPLETED: Decimal("7.38")}
    assert result[COMPLETED] - scope[COMPLETED] == Decimal("20.00")


def test_apple_ads_first_day_can_be_quiet():
    scope = {}
    quiet = replace(row(1, "0", day=FIRST), installs=Decimal("1"))
    with patch.object(adspend_fetch, "fetch_apple", return_value=[quiet]) as fetch:
        result = fetch_apple_ads_daily({}, FIRST, TABLE, scope_daily=scope)
    fetch.assert_called_once_with({}, FIRST, FIRST)
    assert result == scope == {FIRST: Decimal("0")}


def test_live_apple_campaigns_and_scope_both_omit_the_open_account_day():
    rows = [replace(row(i, amount, app="6504743785", day=day), timezone="America/Los_Angeles")
            for i, (day, amount) in enumerate([(COMPLETED, "2"), (TODAY, "10")])]
    scope = {}
    with patch.object(adspend_fetch, "fetch_apple", return_value=rows):
        result = fetch_apple_ads_daily(
            {}, TODAY, TABLE, scope_daily=scope, now=datetime(2026, 12, 22, tzinfo=timezone.utc)
        )
    assert max(result) == COMPLETED
    assert result == scope
    assert sum(result.values()) == Decimal("2")


def test_idle_apple_account_uses_metadata_even_when_no_campaign_rows_exist():
    creds = dict.fromkeys(("client_id", "team_id", "key_id", "private_key", "org_id"), "9")
    acls = {"result": {"acls": [{"adAccount": {"id": 9}}]}}
    account = {"result": {"timezone": "America/Los_Angeles"}}
    report = {"result": {"rows": []}, "pagination": {"totalCount": 0}}
    with patch.object(adspend_fetch, "_get_apple", side_effect=[acls, account]), \
            patch.object(adspend_fetch, "_apple_secret", return_value="test"), \
            patch.object(adspend_fetch, "_request", side_effect=[{"access_token": "t"}, report]):
        result = fetch_apple_ads_daily(
            creds, TODAY, TABLE, now=datetime(2026, 12, 22, tzinfo=timezone.utc)
        )
    assert result == Unavailable("no published ad days for one or more accounts")


def test_apple_ads_trims_unpublished_closed_day_from_spend_and_scope():
    scope = {}
    with patch.object(adspend_fetch, "fetch_apple", return_value=[row(1, "2", app="6504743785")]):
        result = fetch_apple_ads_daily(
            {}, TODAY, TABLE, scope_daily=scope, now=datetime(2026, 12, 22, tzinfo=timezone.utc)
        )
    assert max(result) == COMPLETED
    assert result == scope
    assert sum(result.values()) == Decimal("2")


def test_apple_ads_failure_never_leaves_a_partial_scope_amount():
    for failure in (Unavailable("HTTP 503"), row(2, "1", currency="XYZ"),
                    row(2, "3", app=None), row(2, "4", day=date(2026, 11, 30))):
        rows = failure if isinstance(failure, Unavailable) else [row(1, "1", app="6504743785"), failure]
        scope = {}
        with patch.object(adspend_fetch, "fetch_apple", return_value=rows):
            result = fetch_apple_ads_daily({}, TODAY, TABLE, scope_daily=scope)
        assert isinstance(result, Unavailable)
        assert not scope


def test_ads_creds_mask_decoded_values_only_on_actions(capsys):
    ads = {"apple": {"client_id": "client", "key_id": "key", "private_key":
                     "-----BEGIN PRIVATE KEY-----\nfirst\nsecond\n-----END PRIVATE KEY-----"},
           "google": {"dev_token": "developer"}, "meta": {"token": "meta"}}
    env = {"ADS_CREDENTIALS_JSON_B64": base64.b64encode(json.dumps(ads).encode()).decode()}
    assert load_ads_creds(env) == ads
    assert capsys.readouterr().out == ""
    assert load_ads_creds({**env, "GITHUB_ACTIONS": "true"}) == ads
    assert set(capsys.readouterr().out.splitlines()) == {
        f"::add-mask::{value}" for value in ("client", "key", "first", "second", "developer", "meta")
    }


def test_missing_apple_block_keeps_other_ads_available():
    ads = {"google": {}, "meta": {}}
    env = {"ADS_CREDENTIALS_JSON_B64": base64.b64encode(json.dumps(ads).encode()).decode(),
           "GITHUB_ACTIONS": "true"}
    assert load_ads_creds(env) == ads
    assert isinstance(fetch_apple_ads_daily(None, TODAY, TABLE), Unavailable)
