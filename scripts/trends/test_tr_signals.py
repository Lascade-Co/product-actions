import hashlib
import hmac
import json
from datetime import datetime, timezone

import pytest
import tr_signals
from tr_testkit import Fake, Resp

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
CHOKE = [{"name": "Hormuz", "latitude": 26.5, "longitude": 56.5, "radius": 100}]


def test_spike_query_keeps_all_entity_ids_including_shared_names_and_resigns_retry():
    rows = [[f"v_mmsi_{123456780+i}", "SAME NAME", 6, 1] for i in range(7)]
    session = Fake({"/query": [Resp(503), Resp(payload={"columns": ["entity_id", "name", "dev24", "devprev"], "rows": rows})]})
    times = iter([100, 101])
    results = tr_signals.search_spikes(session, "secret", clock=lambda: next(times), sleep=lambda _: None)
    assert len(results) == 7
    assert len({r["entity_id"] for r in results}) == 7
    for i, (_, _, request) in enumerate(session.calls):
        body = request["data"]
        ts = str(100+i)
        assert request["headers"]["X-Timestamp"] == ts
        assert request["headers"]["X-Signature"] == "sha256=" + hmac.new(b"secret", f"{ts}.{body}".encode(), hashlib.sha256).hexdigest()
        sql = json.loads(body)["sql"]
        assert "GROUP BY entity_id" in sql and "LIMIT" not in sql
        assert "entity_kind = 'vessel'" in sql
        assert "uniqExactIf(device_id" in sql
        assert "dev24 >= 3 * greatest(devprev, 1)" in sql


def test_non_retryable_query_failure_is_not_repeated():
    session = Fake({"/query": Resp(401)})
    with pytest.raises(RuntimeError):
        tr_signals.search_spikes(session, "secret", sleep=lambda _: None)
    assert len(session.calls) == 1


def point(lat, lon, time, speed=10):
    return {"lat": lat, "lon": lon, "speed": speed, "lastPositionUtc": time}


def test_gap_requires_old_moving_coastal_last_position():
    track = {"positions": [point(26.5, 56.5, "2026-12-05T05:59:59Z")]}
    assert tr_signals.anomalies(track, CHOKE, NOW) == ["gap"]
    for replacement in (point(26.5, 56.5, "2026-12-05T06:00:00Z"), point(26.5, 56.5, "2026-12-05T05:00:00Z", 3), point(0, 0, "2026-12-05T05:00:00Z")):
        assert tr_signals.anomalies({"positions": [replacement]}, CHOKE, NOW) == []


def test_jump_sorts_track_and_handles_antimeridian_and_equal_times():
    assert tr_signals.anomalies({"positions": [point(0, 1, "2026-12-05T11:00:00Z"), point(0, 0, "2026-12-05T10:00:00Z")]}, CHOKE, NOW) == ["jump"]
    assert tr_signals.anomalies({"positions": [point(0, 179.9, "2026-12-05T10:00:00Z"), point(0, -179.9, "2026-12-05T11:00:00Z")]}, CHOKE, NOW) == []
    assert tr_signals.anomalies({"positions": [point(0, 0, "2026-12-05T11:00:00Z"), point(0, 10, "2026-12-05T11:00:00Z")]}, CHOKE, NOW) == []


def test_signal_watchlist_uses_mmsi_not_ship_name_and_stores_positions():
    class Desk:
        def __init__(self): self.values = {}
        def get(self, ns, key): return self.values.get((ns, key))
        def put(self, ns, key, value, expires_at=None): self.values[ns,key] = value
        def list(self, ns): return []
    desk = Desk()
    session = Fake({"/query": Resp(payload={"columns": ["entity_id", "name", "dev24", "devprev"], "rows": [["v_mmsi_123456789", "SHIP", 6, 1]]}), "/ships/?": Resp(payload={"ships": [{"mmsi": 987654321, "name": "OTHER"}]}), "/track/": Resp(payload={"positions": [point(26.5, 56.5, "2026-12-05T05:00:00Z")]})})
    signals = tr_signals.discover(session, desk, CHOKE, NOW, ingest_secret="secret", ship_api_key="key", ship_api_origin="https://ships.example")
    assert {s["mmsi"] for s in signals} == {"123456789", "987654321"}
    assert all(s["query"] and "sources" not in s for s in signals)
    assert ("ais", "123456789") in desk.values
    tracks = [call for call in session.calls if "/track/" in call[1]]
    assert len(tracks) == 2
    assert tracks[0][2]["headers"]["Authorization"] == "Bearer key"


def test_watchlist_keeps_newest_positions_when_api_track_is_reverse_ordered():
    class Desk:
        def __init__(self): self.values = {}
        def get(self, ns, key): return self.values.get((ns, key))
        def put(self, ns, key, value, expires_at=None): self.values[ns,key] = value
        def list(self, ns): return []
    desk = Desk()
    newest = point(26.5, 56.5, '2026-12-05T11:00:00Z')
    middle = point(26.5, 56.5, '2026-12-05T10:00:00Z')
    oldest = point(26.5, 56.5, '2026-12-05T09:00:00Z')
    session = Fake({'/ships/?': Resp(payload={'ships':[{'mmsi':123456789,'name':'SHIP'}]}), '/track/':Resp(payload={'positions':[newest,middle,oldest]})})
    tr_signals.discover(session, desk, CHOKE, NOW, ship_api_key='key')
    assert desk.values['ais','123456789']['positions'] == [middle, newest]


class ExpiringDesk:
    """Desk API fixture: expired rows are omitted from reads and list responses."""
    def __init__(self, now):
        self.now = now
        self.entries = {}
    def list(self, ns):
        return [entry for (namespace, _), entry in self.entries.items()
                if namespace == ns and (entry['expiresAt'] is None or tr_signals.timestamp(entry['expiresAt']) > self.now)]
    def get(self, ns, key):
        return next((entry['value'] for entry in self.list(ns) if entry['key'] == key), None)
    def put(self, ns, key, value, expires_at=None):
        self.entries[ns,key] = {'key':key, 'value':value, 'expiresAt':expires_at}


def test_track_updates_preserve_unqualified_watch_expiry_and_expired_vessel_is_not_polled():
    from datetime import timedelta
    desk = ExpiringDesk(NOW)
    session = Fake({'/ships/?':Resp(payload={'ships':[{'mmsi':123456789,'name':'SHIP'}]}),
                    '/track/':Resp(payload={'positions':[point(26.5,56.5,'2026-12-05T11:00:00Z')]})})
    tr_signals.discover(session, desk, CHOKE, NOW, ship_api_key='key')
    assert desk.entries['ais','123456789']['expiresAt'] == '2026-12-12T12:00:00Z'
    session.routes['/ships/?'] = Resp(payload={'ships':[]})
    session.routes['/track/'] = Resp(payload={'positions':[point(20,60,'2026-12-11T11:00:00Z')]})
    desk.now = NOW + timedelta(days=6)
    tr_signals.discover(session, desk, CHOKE, desk.now, ship_api_key='key')
    entry = desk.entries['ais','123456789']
    assert entry['expiresAt'] == '2026-12-12T12:00:00Z'
    assert entry['value']['checked_at'] == '2026-12-11T12:00:00Z'
    assert entry['value']['positions'][0]['lat'] == 20
    tracks_before = len([call for call in session.calls if '/track/' in call[1]])
    desk.now = NOW + timedelta(days=7,minutes=1)
    tr_signals.discover(session, desk, CHOKE, desk.now, ship_api_key='key')
    assert len([call for call in session.calls if '/track/' in call[1]]) == tracks_before


@pytest.mark.parametrize('qualification', ['spike','nearby'])
def test_watch_expiry_is_extended_only_when_ship_qualifies_again(qualification):
    desk = ExpiringDesk(NOW)
    desk.put('ais','123456789',{'name':'SHIP','positions':[]},expires_at='2026-12-06T12:00:00Z')
    rows = [['v_mmsi_123456789','SHIP',6,1]] if qualification == 'spike' else []
    ships = [{'mmsi':123456789,'name':'SHIP'}] if qualification == 'nearby' else []
    session = Fake({'/query':Resp(payload={'columns':['entity_id','name','dev24','devprev'],'rows':rows}),
                    '/ships/?':Resp(payload={'ships':ships}),
                    '/track/':Resp(payload={'positions':[point(26.5,56.5,'2026-12-05T11:00:00Z')]})})
    tr_signals.discover(session, desk, CHOKE, NOW, ingest_secret='secret', ship_api_key='key')
    assert desk.entries['ais','123456789']['expiresAt'] == '2026-12-12T12:00:00Z'


def test_ais_work_is_bounded_per_chokepoint_and_per_run_with_spikes_first_and_rotation():
    from datetime import timedelta
    chokes = [{"name": f"C{i}", "latitude": 26.5, "longitude": 50 + i, "radius": 100} for i in range(4)]
    desk = ExpiringDesk(NOW)

    class Ships(Fake):
        def _go(self, method, url, **kw):
            if "/ships/?" in url:
                lon = kw["params"]["longitude"]
                # 30 ships near each chokepoint; MMSIs are unique per chokepoint.
                return Resp(payload={"ships": [{"mmsi": 100000000 + lon * 1000 + i, "name": f"S{lon}-{i}"}
                                               for i in range(30)]})
            return super()._go(method, url, **kw)
    session = Ships({"/query": Resp(payload={"columns": ["entity_id", "name", "dev24", "devprev"],
                                             "rows": [["v_mmsi_999999999", "SPIKED", 9, 1]]}),
                     "/track/": Resp(payload={"positions": [point(26.5, 56.5, "2026-12-05T11:00:00Z")]})})
    notices = []
    tr_signals.discover(session, desk, chokes, NOW, ingest_secret="secret", ship_api_key="key",
                        on_notice=notices.append)
    tracks = [c[1] for c in session.calls if "/track/" in c[1]]
    assert len(tracks) == tr_signals.AIS_TRACKS_PER_RUN == 60
    assert "/ships/999999999/track/" in tracks[0], "a search spike is polled first"
    # 4 x 10 ships over the per-chokepoint bound, then 1 spike + 80 qualified - 60 polled.
    assert notices == ["AIS: 61 ship lookups skipped this run (limits 20 per chokepoint, 60 tracks per run)."]
    first = {url.split("/ships/")[1].split("/")[0] for url in tracks}
    session.calls.clear()
    later = NOW + timedelta(minutes=30)
    desk.now = later
    tr_signals.discover(session, desk, chokes, later, ship_api_key="key", on_notice=notices.append)
    second = {c[1].split("/ships/")[1].split("/")[0] for c in session.calls if "/track/" in c[1]}
    never_polled = {str(100000000 + (50 + c) * 1000 + i) for c in range(4) for i in range(20)} - first
    assert never_polled and never_polled <= second, "ships skipped by the run bound go first next run"
