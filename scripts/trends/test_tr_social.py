from datetime import datetime, timezone
from tr_testkit import Fake, Resp

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)


def test_social_ports_four_search_shapes_without_followup_calls():
    from tr_social import discover
    raw = Fake({
        '/reddit/search': Resp(payload={'posts': [{'title': 'Tanker Star fire', 'url': 'https://reddit.com/r/ships/1', 'created_at': '2026-12-05T10:00:00Z'}]}),
        '/tiktok/search/keyword': Resp(payload={'search_item_list': [{'aweme_info': {'desc': 'Ship blaze at port', 'create_time': 1796464800, 'aweme_id': '123'}}]}),
        '/instagram/reels/search': Resp(payload={'reels': [{'caption': {'text': 'Port shutdown'}, 'taken_at': 1796464800, 'code': 'abcd'}]}),
        '/youtube/search': Resp(payload={'videos': [{'title': 'Collision at sea', 'url': 'https://youtube.com/watch?v=x', 'publishedTime': '2026-12-05T10:00:00Z'}]}),
    })
    queries, failed = discover(raw, ['ship incident'], NOW, 'test')
    assert not failed and len(queries) == 4
    assert all(isinstance(query, str) and not query.startswith('http') for query in queries)
    assert len(raw.calls) == 4
    assert raw.calls[0][2]['params'] == {'query': 'ship incident', 'sort': 'new', 'timeframe': 'month'}
    assert raw.calls[1][2]['params'] == {'query': 'ship incident', 'sort_by': 'relevance'}
    assert raw.calls[2][2]['params'] == {'query': 'ship incident'}
    assert raw.calls[3][2]['params'] == {'query': 'ship incident'}


def test_shared_refusal_is_not_four_social_source_failures():
    from tr_social import discover
    raw = Fake({})
    raw.refused = {'scrapecreators': 402}
    assert discover(raw, ['ship incident'], NOW, 'test') == ([], ['scrapecreators'])
    assert not raw.calls


def test_social_reports_bad_payload_and_http_failure_without_untrusted_text(capsys):
    from tr_social import discover
    raw = Fake({'/reddit/search': Resp(payload={'success': False}),
                '/tiktok/': Resp(429, payload={'message': 'SECRET'}),
                '/instagram/': Resp(payload={'data': []}), '/youtube/': Resp(payload={'videos': []})})
    assert discover(raw, ['SECRET'], NOW, 'test') == ([], ['reddit', 'tiktok'])
    log = capsys.readouterr().out
    assert 'HTTP 429' in log and 'SECRET' not in log


def test_social_old_posts_and_duplicate_queries_do_not_trigger_news(monkeypatch):
    from tr_social import discover
    import tr_news
    monkeypatch.setattr(tr_news, '_sleep', lambda _: None)
    raw = Fake({'/reddit/search': Resp(payload={'posts': [{'title': 'Old fire', 'created_at': '2026-10-01'}]}),
                '/tiktok/': Resp(payload={'data': []}), '/instagram/': Resp(payload={'data': []}),
                '/youtube/': Resp(payload={'videos': []})})
    queries, failed = discover(raw, ['one', 'two', 'three'], NOW, 'test')
    assert queries == [] and failed == []
    assert len(raw.calls) == 4  # budget allows one rotating topic on four sources
