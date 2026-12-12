import json
from datetime import datetime, timezone
import pytest
from tr_site import SiteClient, SiteError
from tr_testkit import Fake, Resp


def client(routes, dry=False):
    from tr_desk import DeskClient
    raw = Fake(routes)
    raw.request = raw._go
    return DeskClient(SiteClient(raw, 'https://example.com', 'test', clock=lambda: 10), dry=dry), raw


def test_desk_roundtrip_encodes_namespace_and_preserves_expiry():
    desk, raw = client({'/api/trends/desk': Resp(payload={'value': {'x': 1}, 'expiresAt': None})})
    assert desk.get('event', 'a & b') == {'x': 1}
    assert raw.calls[0][1].endswith('ns=event&key=a+%26+b')
    desk.put('event', 'a', {'x': 2}, expires_at='2026-12-06T00:00:00Z')
    assert json.loads(raw.calls[-1][2]['data'])['expiresAt'] == '2026-12-06T00:00:00Z'


def test_dry_desk_writes_isolated_namespace_and_live_reads_never_leak():
    desk, raw = client({'/api/trends/desk': Resp(payload={'items': []})}, dry=True)
    desk.put('seen', 'one', {'yes': True})
    assert json.loads(raw.calls[-1][2]['data'])['ns'] == 'dry:seen'
    assert '?dry=1' not in raw.calls[-1][1]  # dry state must actually persist
    assert desk.list('seen') == []
    assert 'ns=dry%3Aseen' in raw.calls[-1][1]
    desk.delete('seen', 'one')
    assert raw.calls[-1][0] == 'DELETE'


def test_missing_state_default_and_server_errors():
    desk, _ = client({'/api/trends/desk': Resp(404)})
    assert desk.get('seen', 'x', default=7) == 7
    with pytest.raises(SiteError):
        desk.list('seen')


def test_list_follows_next_cursor_across_pages():
    from tr_testkit import Fake
    from tr_desk import DeskClient
    raw = Fake({'after=c1': Resp(payload={'items': [{'key': 'b', 'value': 2}], 'truncated': False}),
                '/api/trends/desk': Resp(payload={'items': [{'key': 'a', 'value': 1}], 'truncated': True, 'next': 'c1'})})
    raw.request = raw._go
    desk = DeskClient(SiteClient(raw, 'https://example.com', 'test', clock=lambda: 10))
    assert [row['key'] for row in desk.list('event')] == ['a', 'b']
    assert raw.calls[0][1].endswith('ns=event') and raw.calls[1][1].endswith('ns=event&after=c1')


def test_list_stops_at_a_page_bound():
    import tr_desk
    desk, raw = client({'/api/trends/desk': Resp(payload={'items': [], 'truncated': True, 'next': 'again'})})
    with pytest.raises(SiteError, match='pages'):
        desk.list('event')
    assert len(raw.calls) == tr_desk.MAX_LIST_PAGES


def test_long_url_keys_are_hashed_consistently():
    from tr_desk import desk_key
    long_url = 'https://example.com/' + 'a' * 2000
    desk, raw = client({'/api/trends/desk': Resp(payload={'value': 1})})
    desk.put('seen', long_url, {'x': 1})
    desk.get('seen', long_url)
    stored = json.loads(raw.calls[0][2]['data'])['key']
    assert stored == desk_key(long_url) and stored.startswith('sha256:') and len(stored) <= 1024
    assert stored.split(':')[1] in raw.calls[1][1]
    assert desk_key('https://short.test/a') == 'https://short.test/a'


def test_oversized_values_are_bounded_or_refused_as_a_per_item_error():
    from tr_desk import DeskValueTooLarge, MAX_VALUE_BYTES
    desk, raw = client({'/api/trends/desk': Resp(payload={})})
    text = 'x' * 6000
    source = {'url': 'https://a.test', 'text': text,
              'versions': [{'url': 'https://a.test', 'text': text} for _ in range(60)]}
    event = {'event_id': 'evt', 'sources': [dict(source, url=f'https://s{i}.test') for i in range(6)]}
    desk.put('event', 'evt', event)
    sent = raw.calls[-1][2]['data']
    assert len(sent) <= MAX_VALUE_BYTES
    saved = json.loads(sent)['value']
    assert [s['url'] for s in saved['sources']] == [f'https://s{i}.test' for i in range(6)]
    assert all(len(s['versions']) <= 1 for s in saved['sources'])
    calls = len(raw.calls)
    with pytest.raises(DeskValueTooLarge):
        desk.put('cache', 'k', ['y' * (MAX_VALUE_BYTES + 1)])
    assert len(raw.calls) == calls, 'an oversized value is not sent'
    refused, _ = client({'/api/trends/desk': Resp(413)})
    with pytest.raises(DeskValueTooLarge):
        refused.put('seen', 'k', {'x': 1})
