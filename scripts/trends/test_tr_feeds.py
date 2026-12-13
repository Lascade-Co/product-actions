from datetime import datetime, timezone

import tr_feeds
from tr_testkit import Fake, Resp

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
FEED = {"name": "UKMTO", "url": "https://ukmto.org/products", "official": True}
RSS = '''<rss><channel><item><guid>a</guid><title>Ship attacked</title><link>https://ukmto.org/a/1</link><pubDate>Sat, 05 Dec 2026 09:12:00 GMT</pubDate></item><item><guid>old</guid><title>Old</title><link>https://ukmto.org/a/2</link><pubDate>Fri, 04 Dec 2026 12:00:00 GMT</pubDate></item></channel></rss>'''
ATOM = '''<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>a</id><title>Corrected report</title><link href="https://ukmto.org/a/1"/><published>2026-11-27T08:00:00Z</published><updated>2026-12-05T11:00:00Z</updated></entry></feed>'''


class Desk:
    def __init__(self):
        self.values = {}
    def get(self, ns, key):
        return self.values.get((ns, key))
    def put(self, ns, key, value, expires_at=None):
        self.values[ns, key] = value


def test_rss_drops_old_items_and_retains_full_timestamp_and_official_identity():
    leads = tr_feeds.parse_feed(RSS, FEED, NOW)
    assert len(leads) == 1
    assert leads[0]["published_at"] == "2026-12-05T09:12:00Z"
    assert leads[0]["first_seen"] == "2026-12-05T12:00:00Z"
    assert leads[0]["official"] is True


def test_atom_update_reenters_old_url_without_resetting_first_seen():
    desk = Desk()
    session = Fake({"ukmto.org": Resp(text=ATOM)})
    first = tr_feeds.discover(session, [FEED], desk, NOW)
    assert len(first) == 1
    assert desk.values == {}  # discovery must not consume an item before event persistence
    tr_feeds.mark_seen(desk, first[0], NOW)
    assert tr_feeds.discover(session, [FEED], desk, NOW) == []
    session = Fake({"ukmto.org": Resp(text=ATOM.replace("11:00:00", "11:30:00"))})
    updated = tr_feeds.discover(session, [FEED], desk, NOW)[0]
    assert updated["first_seen"] == first[0]["first_seen"]
    assert updated["updated"] == "2026-12-05T11:30:00Z"


def test_official_page_pdf_links_use_timestamp_not_poll_time():
    html = '<article><time datetime="2026-12-05T10:00:00Z"></time><a href="/products/alert.pdf">UKMTO warning</a></article><article><time datetime="2026-12-01T10:00:00Z"></time><a href="/products/old.pdf">Old warning</a></article>'
    leads = tr_feeds.parse_feed(html, {**FEED, "kind": "page"}, NOW)
    assert [l["url"] for l in leads] == ["https://ukmto.org/products/alert.pdf"]


def test_future_and_undated_feed_items_are_not_fresh():
    assert tr_feeds.parse_feed(ATOM.replace("2026-12-05T11:00:00Z", "2026-12-06T11:00:00Z"), FEED, NOW) == []
    assert tr_feeds.parse_feed('<rss><channel><item><title>Unknown</title><link>https://ukmto.org/a/1</link></item></channel></rss>', FEED, NOW) == []


def test_date_only_official_pdf_today_is_eligible_without_invented_time():
    html = '<a href="/products/20261205-ukmto_warning.pdf">UKMTO warning</a>'
    lead = tr_feeds.parse_feed(html, {**FEED, "kind": "page"}, NOW)[0]
    assert lead["published_at"] == "2026-12-05"
    assert lead["development_date"] == "2026-12-05"


def test_feed_newest_time_dedup_uses_publish_if_later_than_update():
    content = ATOM.replace('2026-11-27T08:00:00Z', '2026-12-05T11:30:00Z')
    desk = Desk()
    session = Fake({"ukmto.org": Resp(text=content)})
    lead = tr_feeds.discover(session, [FEED], desk, NOW)[0]
    tr_feeds.mark_seen(desk, lead, NOW)
    session = Fake({"ukmto.org": Resp(text=content.replace('11:30:00Z', '11:45:00Z'))})
    assert len(tr_feeds.discover(session, [FEED], desk, NOW)) == 1


def test_trade_press_page_dates_and_heading_are_scoped_to_the_article():
    html = '<article class="jeg_post"><div class="jeg_postblock_content"><h3><a href="/ship-grounded/">Ship grounded</a></h3><div class="jeg_meta_date"><a href="/ship-grounded/">December 5, 2026</a></div></div></article>'
    feed = {"name": "Safety4Sea", "url": "https://safety4sea.com/", "kind": "page", "item_selector": "h3 a[href]", "date_selector": ".jeg_meta_date"}
    leads = tr_feeds.parse_feed(html, feed, NOW)
    assert len(leads) == 1
    assert leads[0]["title"] == "Ship grounded"
    assert leads[0]["published_at"] == "2026-12-05"


def test_official_feed_does_not_confer_authority_on_external_story_links():
    external = RSS.replace('https://ukmto.org/a/1', 'https://shipping-blog.example/reports/attack')
    lead = tr_feeds.parse_feed(external, FEED, NOW)[0]
    assert lead['official'] is False
    assert tr_feeds.parse_feed(RSS, FEED, NOW)[0]['official'] is True


def test_official_url_requires_configured_authority_and_rejects_lookalikes():
    feeds = [FEED, {'name':'Trade press','url':'https://news.example/feed','official':False}]
    assert tr_feeds.is_official_url('https://www.ukmto.org/products/alert.pdf', feeds)
    assert not tr_feeds.is_official_url('https://ukmto.org.attacker.example/products/alert.pdf', feeds)
    assert not tr_feeds.is_official_url('https://fakeukmto.org/products/alert.pdf', feeds)
    assert not tr_feeds.is_official_url('https://news.example/official-statement', feeds)
    assert not tr_feeds.is_official_url('https://ukmto.org@attacker.example/report', feeds)
    assert not tr_feeds.is_official_url('http://ukmto.org/products/alert.pdf', feeds)


def test_only_explicitly_allowed_official_mirror_is_authoritative():
    mirrored = RSS.replace('https://ukmto.org/a/1', 'https://mscio.eu/media/documents/alert.pdf')
    assert not tr_feeds.parse_feed(mirrored, FEED, NOW)[0]['official']
    trusted = {**FEED, 'allowed_hosts':['mscio.eu']}
    assert tr_feeds.parse_feed(mirrored, trusted, NOW)[0]['official']
    assert tr_feeds.is_official_url('https://mscio.eu/media/documents/alert.pdf', [trusted])
    assert not tr_feeds.is_official_url('https://mscio.eu.evil.example/alert.pdf', [trusted])


def test_official_feed_failures_report_safe_notices_and_keep_healthy_leads():
    import requests
    feeds = [
        {**FEED, 'url':'https://ukmto.org/blocked?token=private'},
        {**FEED, 'name':'MARAD', 'url':'https://marad.test/timeout'},
        {**FEED, 'name':'USCG', 'url':'https://uscg.test/empty'},
        {**FEED, 'name':'JMIC', 'url':'https://jmic.test/bad-xml'},
        {**FEED, 'name':'Healthy', 'url':'https://healthy.test/feed'},
    ]
    session = Fake({'/blocked':Resp(403,text='PRIVATE_RESPONSE'), '/timeout':requests.Timeout('private-token'),
                    '/empty':Resp(text=''), '/bad-xml':Resp(text='<html>Access denied</html>'),
                    'healthy.test':Resp(text=RSS)})
    notices = []
    leads = tr_feeds.discover(session, feeds, Desk(), NOW, on_failure=notices.append)
    assert len(leads) == 1 and leads[0]['outlet'] == 'Healthy'
    assert len(notices) == 4
    assert any('UKMTO' in notice and '403' in notice for notice in notices)
    assert all('\n' not in notice and 'private' not in notice.lower() and 'https://' not in notice for notice in notices)


def test_valid_quiet_feed_does_not_claim_failure():
    notices = []
    leads = tr_feeds.discover(Fake({'ukmto.org':Resp(text='<rss><channel/></rss>')}), [FEED], Desk(), NOW,
                             on_failure=notices.append)
    assert leads == [] and notices == []


def test_trade_press_feed_failure_also_reports_safe_notice():
    notices = []
    feed = {**FEED, 'name':'Trade press', 'official':False}
    assert tr_feeds.discover(Fake({'ukmto.org':Resp(503)}), [feed], Desk(), NOW,
                             on_failure=notices.append) == []
    assert notices == ['Feed Trade press unavailable (HTTP 503).']


def configured(name):
    import json
    from pathlib import Path
    feeds = json.loads((Path(__file__).resolve().parents[2] / 'data/trends_feeds.json').read_text())
    return next(f for f in feeds if f['name'].startswith(name))


def test_maib_atom_trust_is_limited_to_direct_report_pages():
    feed = configured('MAIB')
    assert feed['url'] == 'https://www.gov.uk/government/organisations/marine-accident-investigation-branch.atom'
    report = 'https://www.gov.uk/maib-reports/grounding-and-subsequent-loss-of-the-guard-vessel-resolute'
    atom = ATOM.replace('https://ukmto.org/a/1', report)
    lead, = tr_feeds.parse_feed(atom, feed, NOW)
    assert lead['official'] and not lead['tip'] and lead['url'] == report
    assert not tr_feeds.parse_feed(atom.replace('11:00:00', '05:59:59'), feed, NOW)
    for other in (report.replace('www.', 'other.'), report.replace('www.', ''),
                  report.replace('maib-reports', 'government/news'), report + '/../other', feed['url']):
        assert not tr_feeds.is_official_url(other, [feed])


def test_marine_insight_incident_is_direct_trade_press_not_an_official_source():
    feed = configured('Marine Insight')
    assert feed['url'] == 'https://www.marineinsight.com/category/shipping-news/feed/'
    url = 'https://www.marineinsight.com/ro-ro-ship-filipinas-jagna-aground-leyte/'
    lead, = tr_feeds.parse_feed(RSS.replace('https://ukmto.org/a/1', url), feed, NOW)
    assert lead['url'] == url and not lead['official'] and not lead['tip']


def test_jmic_uses_day_first_issue_date_not_poll_date_or_guessed_year():
    feed = configured('JMIC')
    assert feed['url'] == 'https://www.ukmto.org/partner-products/jmic-products'
    html = '''<li><a href="/products/jmic-advisory-update-121.pdf">JMIC_Advisory_Update_121_FINAL (Latest) 05 Dec 2026</a></li>
              <li>05/12/2026 <a href="/products/jmic-update-05-dec.pdf">JMIC update</a></li>
              <li>12/05/2026 <a href="/products/jmic-update-12-may.pdf">Stale</a></li>
              <li><a href="/products/jmic-update-05-dec.pdf?rev=old">No year</a></li>'''
    assert [(l['title'], l['published']) for l in tr_feeds.parse_feed(html, feed, NOW)] == [
        ('JMIC_Advisory_Update_121_FINAL (Latest) 05 Dec 2026', '2026-12-05'), ('JMIC update', '2026-12-05')]


def test_marad_uses_effective_date_not_expiration_or_another_row():
    html = '''<table><tr><th>Advisory</th><th>Effective Date</th><th>Expire Date</th></tr>
              <tr><td><a href="/msci/2026-015-update">New</a></td><td>12/05/2026</td><td>04/19/2027</td></tr>
              <tr><td><a href="/msci/2026-009-old">Old</a></td><td>05/12/2026</td><td>12/05/2026</td></tr>
              <tr><td><a href="/msci/2026-001-unknown">Unknown</a></td><td></td><td>12/05/2026</td></tr></table>'''
    assert [l['title'] for l in tr_feeds.parse_feed(html, configured('MARAD'), NOW)] == ['New']


def test_coast_guard_syndication_does_not_authorize_other_govdelivery_accounts():
    feed = configured('US Coast Guard')
    assert feed['url'] == 'https://content.govdelivery.com/accounts/USDHSCG/feed.rss'
    url = 'https://content.govdelivery.com/accounts/USDHSCG/bulletins/4363a4a'
    lead, = tr_feeds.parse_feed(RSS.replace('https://ukmto.org/a/1', url), feed, NOW)
    assert lead['official'] and lead['url'] == url
    assert tr_feeds.is_official_url('https://www.news.uscg.mil/Press-Releases/Article/1/', [feed])
    for other in (url.replace('USDHSCG', 'OTHER'), url.replace('content.', 'fake.content.'),
                  url.replace('USDHSCG', 'USDHSCGextra'), url + '/../../other', feed['url']):
        assert not tr_feeds.is_official_url(other, [feed])


def test_recorded_ukmto_empty_listings_are_reported_as_unavailable():
    import hashlib
    import json
    from pathlib import Path
    fixtures = Path(__file__).with_name('fixtures')
    provenance = json.loads((fixtures / 'ukmto_listing_provenance.json').read_text())
    for record in provenance['responses']:
        content = (fixtures / record['fixture']).read_bytes()
        assert hashlib.sha256(content).hexdigest() == record['fixture_sha256']
        feed = {**FEED, 'url': record['url'], 'kind': 'page', 'item_selector': "a[href*='.pdf']"}
        notices = []
        assert tr_feeds.parse_feed(content.decode(), feed, NOW, on_failure=notices.append) == []
        assert notices == ['no readable items']


def test_tips_only_feed_marks_its_items_as_tips():
    assert [l["tip"] for l in tr_feeds.parse_feed(RSS, FEED, NOW)] == [False]
    assert [l["tip"] for l in tr_feeds.parse_feed(RSS, {**FEED, "tips_only": True}, NOW)] == [True]


def test_only_google_news_is_configured_as_tips_only():
    import json
    from pathlib import Path
    feeds = json.loads((Path(__file__).resolve().parents[2] / "data/trends_feeds.json").read_text())
    tips = [f for f in feeds if f.get('tips_only')]
    assert {f['name'] for f in tips} == {'Google News marine incidents', 'Google News UKMTO and MARAD'}
    for feed in tips:
        assert feed['url'].startswith('https://news.google.com/rss/search?') and not feed['official']
        lead, = tr_feeds.parse_feed(RSS, feed, NOW)
        assert lead['tip'] and not lead['official']
