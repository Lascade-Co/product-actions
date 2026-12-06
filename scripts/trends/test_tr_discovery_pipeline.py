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


def environment(monkeypatch, gemini=None, claude=None):
    free_runs = []
    def feeds(session, config, desk, now):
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
    return trends_main.discover_leads(session, desk, [f'seed {i}' for i in range(15)], KEYS, now, {}, [], generate, Report(False))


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
    with pytest.raises(ClaudeError):
        discover(session, desk, generate)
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
