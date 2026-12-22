"""Compare complete MarineRadar outputs and exercise Travel Animator through the CLI."""
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup
import pytest

import delivery
import revenue_main
import workflow


TA = "ta_web_revenue"
CREATED = int(datetime.fromisoformat("2026-12-22T05:06:00+00:00").timestamp())
SALE = {"id": "ch_fixture", "created": CREATED, "currency": "usd", "amount": 1999,
        "status": "succeeded", "metadata": {"placement": "Web & app"}}
TA_SALE = dict(SALE, amount_captured=1999)
REFUNDS = [dict(SALE, id="re_complete", amount=125),
           dict(SALE, id="re_failed", amount=325, status="failed")]


def page(rows, more=False):
    return Mock(status_code=200, **{"json.return_value": {"data": rows, "has_more": more}})


def preview(digest, edition, day, responses):
    args = workflow.digest_args(digest, {"edition": edition, "report_date": day, "mode": "dry"})
    assert args[:2] == ["-m", "revenue_main"]
    assert "--dry-run" in args
    with patch("requests.get", side_effect=responses) as get, patch.object(revenue_main, "send_digest") as send:
        revenue_main.main(args[2:])
        send.assert_not_called()
    stem = Path("out") / f"{digest}-{edition}"
    return stem.with_suffix(".subject.txt").read_bytes(), stem.with_suffix(".html").read_bytes(), get


def fixed_marine_preview(edition, day):
    return preview("revenue", edition, day, [page([SALE]), page(REFUNDS)] * 2)[:2]


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("STRIPE_API_KEY", "marine-fixture")
    monkeypatch.setenv("STRIPE_API_KEY_TRAVELANIMATOR", "ta-fixture")
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


# SHA-256 of the complete preview files from 5b88af9096d9, including the failed refund.
@pytest.mark.parametrize("edition,day,subject_hash,html_hash", [
    ("pt", "2026-12-22", "22d513fb839bf2052cd57ad06034e4330dd6c8674f36c82ce9b61ed618f0b633",
     "c8ed9396050ec615f5db4e9689ef76556552761c3b3c2125dedb17d8460df9a1"),
    ("ist", "2026-12-23", "b6724b25cd35d55d03356340ab8a4a8db74cab13d415130b5d22084cd9aece75",
     "d718d5ac4545f234403d12bb9d01eb42321162ffc6617654c69e2ff5199ab837"),
])
def test_marine_bytes(edition, day, subject_hash, html_hash):
    subject, html = fixed_marine_preview(edition, day)
    assert sha256(subject).hexdigest() == subject_hash
    assert sha256(html).hexdigest() == html_hash
    assert b"$4.50 refunded" in html


@pytest.mark.parametrize("edition,day,start,end", [
    ("ist", "2026-12-23", "2026-12-21T23:30:00Z", "2026-12-22T23:30:00Z"),
    ("pt", "2026-12-22", "2026-12-21T13:00:00Z", "2026-12-22T13:00:00Z"),
])
def test_creator_window_and_dedicated_account(edition, day, start, end, capsys):
    subject, html, get = preview(TA, edition, day, [page([TA_SALE]), page(REFUNDS)] * 2)
    assert get.call_count == 4
    assert all(call.kwargs["auth"] == ("ta-fixture", "") for call in get.call_args_list)
    for call in get.call_args_list[:2]:
        params = call.kwargs["params"]
        assert params["created[gte]"] == datetime.fromisoformat(start).timestamp() <= CREATED
        assert params["created[lt]"] == datetime.fromisoformat(end).timestamp() > CREATED
    assert subject.startswith(b"Travel Animator web revenue")
    assert subject.endswith(b"$19.99 (1 purchase)")
    assert b"MarineRadar" not in html and b"credit-pack" not in html
    assert b"dedicated Travel Animator Stripe account" in html and b"shared Lascade" in html
    assert b"charges and refunds by creation time" in html and b"late completions" in html
    assert b"$1.25 refunded" in html and b"$18.74" in html
    assert b"unavailable" not in html
    logs = capsys.readouterr().out
    assert "$19.99" not in logs and "ta-fixture" not in logs


def test_only_travel_animator_counts_captured_amounts():
    charges = [dict(SALE, id="ch_authorized", amount_captured=0),
               dict(SALE, id="ch_partial", amount_captured=725)]
    responses = [page(charges), page([])] * 2
    subject, html, _ = preview(TA, "ist", "2026-12-23", responses)
    assert subject.endswith(b"$7.25 (1 purchase)")
    assert b"$7.25 month to date" in html and b"$19.99" not in html
    subject, html, _ = preview("revenue", "ist", "2026-12-23", responses)
    assert subject.endswith(b"$39.98 (2 purchases)")
    assert b"$39.98 month to date" in html


def test_zero_sales_and_outage_are_distinct():
    zero, empty, _ = preview(TA, "ist", "2026-12-23", [page([])] * 4)
    assert zero.endswith(b"$0.00 (0 purchases)") and b"unavailable" not in empty
    failed, outage, _ = preview(TA, "ist", "2026-12-23", [Mock(status_code=403)] * 4)
    assert failed.endswith(b"Revenue unavailable")
    assert b"Stripe reads failed" in outage and b"$0.00" not in outage


@pytest.mark.parametrize("index", range(4), ids=["daily-sales", "daily-refunds", "mtd-sales", "mtd-refunds"])
@pytest.mark.parametrize("partial", [False, True], ids=["first-page", "second-page"])
def test_independent_stripe_failures(index, partial):
    rows = [[TA_SALE], REFUNDS, [TA_SALE, dict(SALE, amount=1000, amount_captured=1000)],
            REFUNDS + [dict(REFUNDS[0], amount=100)]]
    responses = [page(items) for items in rows]
    failure = [Mock(status_code=503)]
    if partial:
        failure.insert(0, page(rows[index][:1], more=True))
    responses[index:index+1] = failure
    subject, html, _ = preview(TA, "ist", "2026-12-23", responses)
    soup = BeautifulSoup(html, "html.parser")
    assert b"Stripe reads failed" in html
    counts = ["1", "1", "2", "2"]
    counts[index] = "—"
    assert [node.text for node in soup.select(".stat-value")] == counts
    assert (b"Revenue unavailable" in subject) == (index == 0)
    assert (b"$19.99 revenue" in html) == (index != 0)
    assert (b"Purchases by Price" in html) == (index != 0)
    assert (b"Refunds unavailable" in html) == (index == 1)
    assert (b"$1.25 refunded" in html) == (index != 1)
    assert (b"$29.99 month to date" in html) == (index != 2)
    amounts = [td.text for td in soup.find("th", string="Metric").find_parent("table").select("td:last-child")]
    assert amounts == ["unavailable" if index == 2 else "$29.99",
                       "unavailable" if index == 3 else "−$2.25",
                       "unavailable" if index >= 2 else "$27.74"]


def test_missing_key_never_falls_back_to_marine(monkeypatch):
    monkeypatch.delenv("STRIPE_API_KEY_TRAVELANIMATOR")
    with patch("requests.get") as get, pytest.raises(ValueError, match="STRIPE_API_KEY_TRAVELANIMATOR"):
        revenue_main.main(["--digest", TA, "--dry-run"])
    get.assert_not_called()


@pytest.mark.parametrize("recipient", ["other@example.test", "cherian@lascade.com,other@example.test"])
def test_revenue_cli_rejects_override(recipient):
    with patch("requests.get", return_value=page([])), patch.object(delivery, "send_frozen") as send:
        with pytest.raises(delivery.DeliveryError, match="recipient not allowed"):
            revenue_main.main(["--digest", TA, "--edition", "ist", "--report-date", "2026-12-23",
                               "--to", recipient])
        send.assert_not_called()
        assert not Path("out").exists()
