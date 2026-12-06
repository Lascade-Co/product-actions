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
