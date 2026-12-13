"""Production discovery wiring: durable cadence plus real metered HTTP boundaries."""
import json
from datetime import datetime, timedelta, timezone

import pytest
import tr_news
import tr_feeds
import tr_signals
import trends_main
from tr_budget import Budget, BudgetError, ClaudeClient, ClaudeError, MeteredSession
from tr_desk import DeskClient
from tr_report import Report
from tr_site import SiteClient
from tr_testkit import Fake, Resp
from test_tr_main import FakeSite

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
KEYS = {'gemini': 'fixture', 'scrapecreators': 'fixture'}
SIGNAL_ENV = {'INGEST_QUERY_SECRET':'fixture-ingest', 'SHIP_API_KEY':'fixture-ship', 'SHIP_API_ORIGIN':'https://ships.test'}


def environment(monkeypatch, gemini=None, claude=None):
    free_runs = []
    def feeds(session, config, desk, now, **kwargs):
        free_runs.append(('feeds', now))
        return [{'url': 'https://publisher.test/tanker', 'title': 'Tanker on fire', 'outlet': 'Publisher',
                 'date': now.date().isoformat(), 'provider': 'feed', 'official': False}]
    def signals(session, desk, points, now, **kwargs):
        free_runs.append(('signals', now))
        return [{'query': 'Tanker on fire'}]
    monkeypatch.setattr(tr_feeds, 'discover', feeds)
    monkeypatch.setattr(tr_signals, 'discover', signals)
    monkeypatch.setattr(tr_news, '_sleep', lambda _: None)
    site_http = FakeSite()
    site = SiteClient(site_http, 'https://site.test', 'fixture')
    desk = DeskClient(site)
    raw = Fake({'count_tokens': Resp(payload={'input_tokens': 100}),
                '/messages': claude or Resp(payload={'content': [{'type': 'text', 'text': '{"topics": []}'}], 'usage': {'input_tokens': 100, 'output_tokens': 10}}),
                'generativelanguage': gemini or Resp(payload={'candidates': []}),
                '/google/search': Resp(payload={'results': []}),
                '/reddit/search': Resp(payload={'posts': []}),
                '/tiktok/search': Resp(payload={'data': []}),
                '/instagram/reels/search': Resp(payload={'reels': []}),
                '/youtube/search': Resp(payload={'videos': []})})
    session = MeteredSession(raw, Budget(site, NOW), scrape_credit_micros=1000)
    generate = ClaudeClient(session, 'fixture', desk=desk).generate_json
    return session, raw, desk, generate, site_http, free_runs


def discover(session, desk, generate, now=NOW):
    return trends_main.discover_leads(session, desk, [f'seed {i}' for i in range(15)], KEYS, now, SIGNAL_ENV, [], generate, Report(False))


def test_real_discovery_paid_cadences_and_free_fast_runs(monkeypatch):
    session, raw, desk, generate, site_http, free_runs = environment(monkeypatch)
    leads = discover(session, desk, generate)
    assert len(leads) == 1 and leads[0].first_seen == '2026-12-05T12:00:00Z'
    counts = (len([c for c in raw.calls if 'generativelanguage' in c[1]]),
              len([c for c in raw.calls if '/google/search' in c[1]]),
              len([c for c in raw.calls if '/messages' in c[1] and 'count_tokens' not in c[1]]))
    assert counts == (3, 4, 1)  # three sweep phrases, one targeted query, one expansion
    paid = len(raw.calls)
    discover(session, desk, generate, NOW + timedelta(minutes=15))
    assert len(raw.calls) == paid  # cached targeted query, no repeated paid sweep
    assert len(free_runs) == 4  # free feeds and signals still run every time
    assert desk.get('lastrun', 'sweep') == '2026-12-05T12:00:00Z'
    reservations = [c for c in site_http.calls if '/spend/reserve' in c[1]]
    assert len(reservations) == paid - 1  # free token counting has no reservation
    assert all('x-mr-signature' in c[2]['headers'] for c in reservations)


def test_failed_provider_does_not_repeat_expensive_sweep_on_next_fast_run(monkeypatch):
    session, raw, desk, generate, _, _ = environment(monkeypatch, gemini=Resp(503))
    discover(session, desk, generate)
    assert desk.get('lastrun', 'sweep') is None
    first_calls = len(raw.calls)
    discover(session, desk, generate, NOW + timedelta(minutes=15))
    assert len(raw.calls) == first_calls
    assert desk.get('lastrun', 'attempt:sweep') == '2026-12-05T12:00:00Z'


def test_failed_expansion_does_not_repeat_model_call_until_due(monkeypatch):
    session, raw, desk, generate, _, _ = environment(monkeypatch, claude=Resp(503))
    report = Report(False)
    trends_main.discover_leads(session, desk, [f'seed {i}' for i in range(15)], KEYS, NOW, SIGNAL_ENV, [],
                               generate, report)
    assert report.notices == ['Topic expansion skipped (Claude HTTP 503).']
    assert desk.get('lastrun', 'expansion') is None
    discover(session, desk, generate, NOW + timedelta(minutes=15))
    assert len([c for c in raw.calls if c[1].endswith('/messages')]) == 1


def test_budget_denial_propagates_and_no_inference_is_sent(monkeypatch):
    session, raw, desk, generate, _, _ = environment(monkeypatch)
    denied = Fake({'/reserve': Resp(409, payload={'ok': False})})
    denied.request = denied._go
    session.budget.site = SiteClient(denied, 'https://site.test', 'fixture')
    with pytest.raises(BudgetError):
        discover(session, desk, generate)
    assert len(raw.calls) == 1 and raw.calls[0][1].endswith('/count_tokens')


def test_failed_social_sweep_waits_full_cadence_before_retry(monkeypatch):
    session, raw, desk, generate, _, _ = environment(monkeypatch)
    raw.routes['/reddit/search'] = Resp(503)
    discover(session, desk, generate)
    assert desk.get('lastrun', 'social') is None
    first = len([c for c in raw.calls if '/reddit/search' in c[1]])
    discover(session, desk, generate, NOW + timedelta(minutes=15))
    assert len([c for c in raw.calls if '/reddit/search' in c[1]]) == first
    discover(session, desk, generate, NOW + timedelta(hours=6))
    assert len([c for c in raw.calls if '/reddit/search' in c[1]]) == 2 * first


@pytest.mark.parametrize('missing', [(), ('INGEST_QUERY_SECRET',), ('SHIP_API_KEY',), ('SHIP_API_ORIGIN',), tuple(SIGNAL_ENV)])
def test_missing_signal_configuration_skips_whole_stage_with_one_telegram_notice(monkeypatch, missing):
    session, raw, desk, generate, _, free_runs = environment(monkeypatch)
    env = {key:value for key,value in SIGNAL_ENV.items() if key not in missing}
    report = Report(False)
    leads = trends_main.discover_leads(session, desk, ['seed'], KEYS, NOW, env, [], generate, report)
    assert len(leads) == 1
    assert len([entry for entry in free_runs if entry[0] == 'signals']) == (0 if missing else 1)
    assert len(report.notices) == (1 if missing else 0)
    if missing:
        notice = report.notices[0]
        assert notice.startswith('Signals skipped:')
        assert report.render().count(notice) == 1
        assert 'fixture-ingest' not in notice and 'fixture-ship' not in notice and 'https://' not in notice
    assert any('/google/search' in call[1] for call in raw.calls)  # healthy paid discovery proceeds


def test_blocked_official_feed_notice_reaches_telegram_and_healthy_discovery_continues(monkeypatch, tmp_path):
    real_feeds = tr_feeds.discover
    session, raw, desk, generate, _, _ = environment(monkeypatch)
    monkeypatch.setattr(tr_feeds, 'discover', real_feeds)
    config = tmp_path / 'data'
    config.mkdir()
    (config / 'trends_feeds.json').write_text(json.dumps([
        {'name':'UKMTO','url':'https://ukmto.test/feed','official':True},
        {'name':'Healthy','url':'https://healthy.test/feed','official':False}]))
    (config / 'trends_chokepoints.json').write_text('[]')
    monkeypatch.setattr(trends_main, 'ROOT', tmp_path)
    raw.routes['ukmto.test'] = Resp(403, text='private blocked response')
    raw.routes['healthy.test'] = Resp(text='<rss><channel><item><title>Port closed</title><link>https://healthy.test/port-closed</link><pubDate>Sat, 05 Dec 2026 11:00:00 GMT</pubDate></item></channel></rss>')
    report = Report(False)
    leads = trends_main.discover_leads(session, desk, ['seed'], KEYS, NOW, SIGNAL_ENV, [], generate, report)
    assert len(leads) == 1 and leads[0].title == 'Port closed'
    assert len(report.notices) == 1 and 'UKMTO' in report.notices[0] and '403' in report.notices[0]
    assert report.notices[0] in report.render()
    assert 'private blocked response' not in report.render()


def test_main_survives_missing_signals_and_blocked_feed_and_delivers_telegram(monkeypatch, tmp_path):
    config = tmp_path / 'data'
    config.mkdir()
    (config / 'trends_feeds.json').write_text(json.dumps([
        {'name':'UKMTO','url':'https://ukmto.test/feed','official':True},
        {'name':'Healthy','url':'https://healthy.test/feed','official':False}]))
    (config / 'trends_chokepoints.json').write_text('[]')
    topics = config / 'topics.json'
    topics.write_text('["vessel incident"]')
    monkeypatch.setattr(trends_main, 'ROOT', tmp_path)
    class Session(FakeSite):
        def request(self, method, url, **kwargs):
            if 'ukmto.test' in url:
                self.calls.append((method, url, kwargs))
                return Resp(403, text='PRIVATE blocked body')
            if 'healthy.test/feed' in url:
                self.calls.append((method, url, kwargs))
                return Resp(text='<rss><channel><item><title>Port closed</title><link>https://healthy.test/news/port-closed</link><pubDate>Sat, 05 Dec 2026 11:00:00 GMT</pubDate></item></channel></rss>')
            if 'healthy.test/news/port-closed' in url:
                self.calls.append((method, url, kwargs))
                return Resp(text='<html><head><meta property="article:published_time" content="2026-12-05T11:00:00Z"></head><body>' + 'The port closed today because of severe storm damage. ' * 10 + '</body></html>')
            return super().request(method, url, **kwargs)
        def get(self, url, **kwargs):
            return self.request('GET', url, **kwargs)
    session = Session()
    model_calls, sent = [], []
    def generate(prompt, task='writing'):
        model_calls.append((task,prompt))
        if task == 'expansion':
            return {'topics':[]}
        assert task == 'grouping'
        return {'events':[]}
    def send(token, chat, text, **kwargs):
        sent.append(text)
    env = {'TRENDS_PUBLISH_SECRET':'fixture', 'MARINERADAR_SITE_ORIGIN':'https://site.test',
           'TELEGRAM_BOT_TOKEN':'fixture-telegram', 'TELEGRAM_CHAT_ID':'fixture-chat'}
    result = trends_main.main(['--out',str(tmp_path/'out'),'--topics',str(topics)], session=session,
                              generate=generate, send=send, now=NOW, environ=env)
    assert result == 0
    assert len(sent) == 1 and sent[0].count('Signals skipped:') == 1
    assert 'Official feed UKMTO unavailable (HTTP 403).' in sent[0]
    assert 'PRIVATE' not in sent[0] and 'fixture-telegram' not in sent[0]
    assert any(task == 'grouping' and 'Port closed' in prompt for task,prompt in model_calls)
    assert not any('ingest.lascade.com' in call[1] or '/ships/' in call[1] for call in session.calls)


def test_targeted_query_rotation_is_persistent_and_isolated_in_dry_namespace(monkeypatch):
    session, raw, live_desk, _, site_http, _ = environment(monkeypatch)
    dry_desk = DeskClient(live_desk.site, dry=True)
    queries = ['first ship fire', 'second ship fire']
    tr_news.targeted_search(session, queries, NOW, KEYS, live_desk, active=True)
    tr_news.targeted_search(session, queries, NOW, KEYS, dry_desk, active=True)
    # A new DeskClient represents another workflow run: persisted state rotates it.
    dry_desk = DeskClient(live_desk.site, dry=True)
    tr_news.targeted_search(session, queries, NOW+timedelta(minutes=15), KEYS, dry_desk, active=True)
    searches = [call[2]['params']['query'] for call in raw.calls if '/google/search' in call[1]]
    assert searches == ['first ship fire news', 'first ship fire news', 'second ship fire news']
    assert len([key for ns,key in site_http.desk if ns == 'lastrun' and key.startswith('search:')]) == 1
    assert len([key for ns,key in site_http.desk if ns == 'dry:lastrun' and key.startswith('search:')]) == 2


def _sweeps(raw):
    return len([c for c in raw.calls if 'generativelanguage' in c[1]]) // 3


def test_late_sweep_followed_by_on_time_run_does_not_skip_a_cycle(monkeypatch):
    session, raw, desk, generate, _, _ = environment(monkeypatch)
    late = NOW + timedelta(minutes=20)
    discover(session, desk, generate, late)
    assert _sweeps(raw) == 1
    # The next on-time dispatch is 5h40 after the late sweep: inside the 30-minute tolerance.
    discover(session, desk, generate, NOW + timedelta(hours=6))
    assert _sweeps(raw) == 2
    # The recorded slot stays on the late schedule, so the sweep after that is not early.
    assert desk.get('lastrun', 'sweep') == '2026-12-05T18:20:00Z'


def test_on_time_half_hourly_runs_keep_the_sweep_at_one_per_six_hours(monkeypatch):
    session, raw, desk, generate, _, _ = environment(monkeypatch)
    times = [NOW + timedelta(minutes=30 * i) for i in range(72 * 2)]  # 72 hours of 30-minute dispatches
    for when in times:
        session.budget._clock = lambda when=when: when  # daily Claude counters follow the run's day
        discover(session, desk, generate, when)
    # First sweep at 0h, then each slot fires up to 30 minutes early (5h30, 11h30, ...) but the recorded
    # slots stay six hours apart: ceil((72h + 30m) / 6h) = 13, not the 14 an unanchored tolerance gives.
    assert _sweeps(raw) == 13
    assert desk.get('lastrun', 'attempt:sweep') == '2026-12-08T12:00:00Z'


def test_daily_expansion_and_benchmark_limits_do_not_fail_discovery(monkeypatch):
    session, raw, desk, generate, _, _ = environment(monkeypatch)
    def feeds(session, config, desk, now, **kwargs):
        return [{'url': 'https://gcaptain.com/tanker', 'title': 'Tanker on fire', 'outlet': 'gCaptain',
                 'date': now.date().isoformat(), 'provider': 'feed', 'official': False}]
    monkeypatch.setattr(tr_feeds, 'discover', feeds)
    for task, used in (('expansion', 1), ('grouping', 48)):
        desk.put('calls', NOW.strftime('%Y-%m-%d') + ':' + task, used)
    report = Report(False)
    leads = trends_main.discover_leads(session, desk, ['seed'], KEYS, NOW, SIGNAL_ENV, [], generate, report)
    assert len(leads) == 1
    assert not [c for c in raw.calls if 'anthropic' in c[1]]
    assert report.notices == ['Daily Claude limit reached for grouping; that work resumes after 00:00 UTC.',
                              'Daily Claude limit reached for expansion; that work resumes after 00:00 UTC.']
    assert desk.get('lastrun', 'expansion') is None  # retried after the attempt interval, not marked done


def test_only_maritime_incident_headlines_become_paid_follow_up_queries(monkeypatch):
    session, raw, desk, generate, _, _ = environment(monkeypatch)
    titles = ['‘Fox in the box’ Keyrol Figueroa gets Port Vale boss purring with winning goal - Shropshire Star',
              'PDO: The Anchor Held, But The Ship Is Rocking (NYSE:PDO) - Seeking Alpha',
              'gulfnews.com',
              'Tanker on fire off Fujairah, crew evacuated']
    def feeds(session, config, desk, now, **kwargs):
        return [{'url': f'https://publisher.test/{i}', 'title': t, 'outlet': 'Publisher',
                 'date': now.date().isoformat(), 'provider': 'feed', 'official': False} for i, t in enumerate(titles)]
    monkeypatch.setattr(tr_feeds, 'discover', feeds)
    monkeypatch.setattr(tr_signals, 'discover', lambda *a, **kw: [])
    asked = []
    def targeted(session, queries, now, keys, desk, active=False):
        asked.extend(queries)
        return [], []
    monkeypatch.setattr(tr_news, 'targeted_search', targeted)
    trends_main.discover_leads(session, desk, ['seed'], KEYS, NOW, SIGNAL_ENV, [], generate, Report(False))
    assert asked == ['Tanker on fire off Fujairah, crew evacuated']


@pytest.mark.parametrize('title, wanted', [
    ('Tanker on fire off Fujairah, crew evacuated', True),
    ('Houthi missile strikes bulk carrier in the Red Sea', True),
    ('Panama Canal halts transits after grounding', True),
    ('Container ship collides with anchored tanker on the Danube', True),
    ('‘Fox in the box’ Keyrol Figueroa gets Port Vale boss purring with winning goal', False),
    ('PDO: The Anchor Held, But The Ship Is Rocking (NYSE:PDO) - Seeking Alpha', False),
    ('What Punta Gorda Public Works does behind-the-scenes for storm maintenance', False),
    ('gulfnews.com', False),
    ('', False),
])
def test_worth_searching_needs_a_maritime_term_and_an_incident(title, wanted):
    assert tr_news.worth_searching(title) is wanted


def test_tips_only_feed_headlines_seed_follow_up_searches_but_are_not_leads(monkeypatch):
    session, raw, desk, generate, _, _ = environment(monkeypatch)
    def feeds(session, config, desk, now, **kwargs):
        base = {'outlet': 'Feed', 'date': now.date().isoformat(), 'provider': 'feed', 'official': False}
        return [{**base, 'url': 'https://gcaptain.com/tanker', 'title': 'Tanker on fire', 'tip': False},
                {**base, 'url': 'https://news.google.com/rss/articles/CBMiAA', 'tip': True,
                 'title': 'Houthi drones target bulk carrier in the Red Sea - The National'},
                {**base, 'url': 'https://news.google.com/rss/articles/CBMiBB', 'tip': True,
                 'title': 'Port Vale boss purring with winning goal - Shropshire Star'}]
    monkeypatch.setattr(tr_feeds, 'discover', feeds)
    monkeypatch.setattr(tr_signals, 'discover', lambda *a, **kw: [])
    asked = []
    monkeypatch.setattr(tr_news, 'targeted_search', lambda s, q, *a, **kw: (asked.extend(q), ([], []))[1])
    report = Report(False)
    leads = trends_main.discover_leads(session, desk, ['seed'], KEYS, NOW, SIGNAL_ENV, [], generate, report)
    assert [l.url for l in leads] == ['https://gcaptain.com/tanker']
    assert asked == ['Tanker on fire', 'Houthi drones target bulk carrier in the Red Sea - The National']
    assert 'Tips: 2 headlines from tips-only feeds, 1 queued for follow-up search.' in report.notices
