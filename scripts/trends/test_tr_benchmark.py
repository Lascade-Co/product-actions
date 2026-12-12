"""Coverage observations survive failures in publication discovery and verification."""
import json

import pytest
import trends_main
import tr_feeds
from tr_budget import ClaudeError
from tr_desk import DeskClient
from tr_report import measures, Report
from tr_site import SiteClient
from test_tr_main import FakeSite, NOW
from test_tr_discovery_pipeline import environment, KEYS, SIGNAL_ENV


def test_official_benchmark_survives_later_discovery_failure(monkeypatch):
    session, raw, desk, generate, _, _ = environment(monkeypatch)
    monkeypatch.setattr(tr_feeds, 'discover', lambda *a, **kw: [
        {'url': 'https://www.ukmto.org/warning.pdf', 'title': 'Warning', 'outlet': 'UKMTO',
         'published_at': '2026-12-04T11:00:00Z', 'official': True, 'provider': 'feed'}])
    def unavailable(*a, **kw):
        raise ClaudeError('unavailable')
    report = Report(False)
    trends_main.discover_leads(session, desk, ['seed'], KEYS, NOW, SIGNAL_ENV, [], unavailable, report)
    assert 'Topic expansion skipped (unavailable).' in report.notices
    rows = [row['value'] for row in desk.list('benchmark')]
    assert len(rows) == 1 and rows[0]['benchmark'] is True
    assert measures([], rows, [], NOW)['coverage'] == '0/1'


def test_trade_benchmark_scores_before_fetch_and_survives_grouping_failure(monkeypatch, tmp_path):
    from tr_benchmark import record_benchmarks
    site = FakeSite()
    desk = DeskClient(SiteClient(site, 'https://site.test', 'fixture'))
    leads = [{'url': 'https://gcaptain.com/missed', 'title': 'Tanker seized', 'outlet': 'gCaptain',
              'published_at': '2026-12-04T11:00:00Z'},
             {'url': 'https://splash247.com/earnings', 'title': 'Company profits rise', 'outlet': 'Splash247'}]
    calls = []
    def score(prompt, task):
        calls.append(task)
        return {'scores': [[1, 4], [2, 1]]}
    record_benchmarks(desk, leads, NOW, score)
    record_benchmarks(desk, leads, NOW, score)
    assert calls == ['grouping']  # Existing task quota; no repeat for unchanged observations.
    rows = [row['value'] for row in desk.list('benchmark')]
    assert measures([], rows, [], NOW)['coverage'] == '0/1'
    assert all(row['url'] and row['title'] for row in rows)
    index = [{'eventId': 'evt', 'sourceUrls': ['https://gcaptain.com/missed']}]
    assert measures(index, rows, [], NOW)['coverage'] == '1/1'


def test_unscored_benchmark_is_retained_and_reported():
    from tr_benchmark import record_benchmarks
    site = FakeSite()
    desk = DeskClient(SiteClient(site, 'https://site.test', 'fixture'), dry=True)
    def failed(*a, **kw):
        raise ClaudeError('daily Claude call ceiling')
    notices = []
    record_benchmarks(desk, [{'url': 'https://splash247.com/fire', 'title': 'Ship fire'}], NOW, failed,
                      on_failure=notices.append)
    rows = [row['value'] for row in desk.list('benchmark')]
    assert len(rows) == 1 and rows[0]['importance'] is None
    assert measures([], rows, [], NOW)['benchmark_unscored'] == 1
    assert notices and ('benchmark', rows[0]['url']) not in site.desk


def test_benchmark_is_headline_coverage_even_before_events_are_grouped():
    rows = [{'url': 'https://a/news', 'benchmark': True, 'importance': 3},
            {'url': 'https://b/news', 'benchmark': True, 'importance': 3}]
    assert measures([], rows, [], NOW)['coverage'] == '0/2'
    for row in rows:
        row['event_id'] = 'evt'
    assert measures([{'eventId': 'evt'}], rows, [], NOW)['coverage'] == '2/2'


@pytest.mark.parametrize('fetch_ok', [False, True])
def test_main_keeps_qualified_headline_when_fetch_or_event_grouping_fails(monkeypatch, tmp_path, fetch_ok):
    from tr_links import LinkResult
    site = FakeSite()
    monkeypatch.setattr(tr_feeds, 'discover', lambda *a, **kw: [
        {'url': 'https://gcaptain.com/missed', 'title': 'Tanker seized', 'outlet': 'gCaptain',
         'published_at': '2026-12-04T11:00:00Z', 'provider': 'feed', 'official': False}])
    monkeypatch.setattr(trends_main, 'check_url', lambda session, url, **kw:
                        LinkResult(url, url, 200 if fetch_ok else 403, fetch_ok, '', 'Tanker seized.', '2026-12-04'))
    def generate(prompt, task='writing'):
        if '<headlines>' in prompt:
            return {'scores': [[1, 4]]}
        if task == 'expansion':
            return {'topics': []}
        raise ClaudeError('event grouping unavailable')
    code = trends_main.main(['--out', str(tmp_path)], session=site, generate=generate, now=NOW,
                            environ={'TRENDS_PUBLISH_SECRET': 'fixture'}, send=lambda *a, **kw: None)
    assert code == 0  # a grouping failure skips grouping for the run; it is not an infrastructure failure
    rows = [value['value'] for (ns, key), value in site.desk.items() if ns == 'dry:benchmark']
    assert measures([], rows, [], NOW)['coverage'] == '0/1'
    assert not site.posts('/api/trends/stories')
