"""Search/AIS signals trigger news searches only; never use a signal as evidence."""
import hashlib
import hmac
import json
import logging
import math
import re
import time
from datetime import timedelta

import requests

from tr_feeds import iso, timestamp

LOG = logging.getLogger(__name__)
# Bound the free-but-slow ship API work per run (see DISCOVERY.md).
AIS_SHIPS_PER_CHOKEPOINT = 20
AIS_TRACKS_PER_RUN = 60
SPIKE_SQL = """
SELECT entity_id, argMax(entity_name, event_time) AS name,
  uniqExactIf(device_id, event_time >= now() - INTERVAL 24 HOUR AND event_time <= now()) AS dev24,
  uniqExactIf(device_id, event_time >= now() - INTERVAL 48 HOUR AND event_time < now() - INTERVAL 24 HOUR) AS devprev
FROM ingestlascadedb.entity_open
WHERE entity_kind = 'vessel'
  AND event_time >= now() - INTERVAL 48 HOUR AND event_time <= now()
  AND entity_name NOT IN ('MSC IRINA', 'MSC LORETO', 'Unknown Vessel', 'NATO WARSHIP', '')
GROUP BY entity_id
HAVING dev24 >= 3 AND dev24 >= 3 * greatest(devprev, 1)
ORDER BY dev24 DESC, dev24 / greatest(devprev, 1) DESC
"""


def search_spikes(session, secret, endpoint="https://ingest.lascade.com/query", *, clock=time.time, sleep=time.sleep):
    if not secret:
        return []
    body = json.dumps({"sql": SPIKE_SQL}, separators=(",", ":"))
    for attempt in range(3):
        ts = str(int(clock()))
        headers = {"Content-Type": "application/json", "X-Timestamp": ts,
                   "X-Signature": "sha256=" + hmac.new(secret.encode(), f"{ts}.{body}".encode(), hashlib.sha256).hexdigest(),
                   "User-Agent": "marineradar-trends/0.1"}
        try:
            response = session.post(endpoint, data=body, headers=headers, timeout=20)
            if response.status_code == 200:
                data = response.json()
                return [dict(zip(data["columns"], row)) for row in data["rows"]]
            if response.status_code not in (429, 502, 503, 504) or attempt == 2:
                raise RuntimeError(f"Spike query HTTP {response.status_code}")
        except requests.RequestException:
            if attempt == 2:
                raise
        sleep(0.15 * 2 ** attempt)
    return []


def distance_nm(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(math.radians, (lat1, lon1, lat2, lon2))
    a = math.sin((lat2-lat1)/2)**2 + math.cos(lat1)*math.cos(lat2)*math.sin((lon2-lon1)/2)**2
    return 3440.065 * 2 * math.asin(min(1, math.sqrt(a)))


def _positions(track):
    result = []
    for point in track.get("positions", []):
        at = timestamp(point.get("lastPositionUtc"))
        try:
            lat, lon = float(point["lat"]), float(point["lon"])
            if at and -90 <= lat <= 90 and -180 <= lon <= 180:
                result.append({**point, "lat": lat, "lon": lon, "at": at})
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(result, key=lambda p: p["at"])


def anomalies(track, chokepoints, now):
    points = _positions(track)
    if not points:
        return []
    flags = []
    last = points[-1]
    speed = last.get("speed")
    if speed is not None and float(speed) > 3 and now - last["at"] > timedelta(hours=6):
        if any(distance_nm(last["lat"], last["lon"], c["latitude"], c["longitude"]) <= 100 for c in chokepoints):
            flags.append("gap")
    for previous, current in zip(points, points[1:]):
        hours = (current["at"] - previous["at"]).total_seconds()/3600
        if hours > 0 and distance_nm(previous["lat"], previous["lon"], current["lat"], current["lon"])/hours > 40:
            flags.append("jump")
            break
    return flags


def _get(session, url, key, params=None):
    response = session.get(url, headers={"Authorization": f"Bearer {key}"}, params=params or {}, timeout=20)
    if response.status_code != 200:
        raise RuntimeError(f"Ship API HTTP {response.status_code}")
    return response.json()


def discover(session, desk, chokepoints, now, *, ingest_secret="", ship_api_key="", ingest_endpoint="https://ingest.lascade.com/query", ship_api_origin="https://staging.ship.lascade.com", on_notice=None):
    signals, spiked, nearby = [], {}, {}
    if ingest_secret:
        try:
            for spike in search_spikes(session, ingest_secret, ingest_endpoint):
                match = re.fullmatch(r"v_mmsi_(\d{9})", str(spike.get("entity_id", "")))
                mmsi = match.group(1) if match else ""
                name = spike.get("name", "")
                signals.append({"kind": "search_spike", "entity_id": spike["entity_id"], "mmsi": mmsi,
                                "query": f'{name} vessel shipping incident', "first_seen": iso(now)})
                if mmsi:
                    spiked[mmsi] = name
        except (requests.RequestException, RuntimeError):
            LOG.warning("Search spike service unavailable")
    if not ship_api_key:
        return signals
    origin = ship_api_origin.rstrip("/")
    skipped = 0
    for choke in chokepoints:
        try:
            data = _get(session, f"{origin}/ships/?", ship_api_key,
                        {"longitude": choke["longitude"], "latitude": choke["latitude"], "radius": choke.get("radius", 100)})
            ships = [s for s in data.get("ships", []) if re.fullmatch(r"\d{9}", str(s.get("mmsi", "")))]
            # The API's order is kept; ships past the per-chokepoint bound neither qualify nor get polled.
            skipped += max(0, len(ships) - AIS_SHIPS_PER_CHOKEPOINT)
            for ship in ships[:AIS_SHIPS_PER_CHOKEPOINT]:
                mmsi = str(ship["mmsi"])
                nearby.setdefault(mmsi, ship.get("name") or mmsi)
        except (requests.RequestException, RuntimeError):
            LOG.warning("Nearby ship lookup unavailable at %s", choke["name"])
    # Only a current spike/proximity result renews the seven-day watch. Updating
    # a retained ship's positions must not make that watch permanent.
    qualified = {**nearby, **spiked}
    expiry = {mmsi: iso(now + timedelta(days=7)) for mmsi in qualified}
    names, checked = dict(qualified), {}
    # The desk omits expired rows, so an expired, unqualified ship is not polled.
    for entry in desk.list("ais"):
        value = entry["value"]
        names.setdefault(entry["key"], value.get("name") or entry["key"])
        expiry.setdefault(entry["key"], entry["expiresAt"])
        checked[entry["key"]] = value.get("checked_at") or ""
    # Search spikes first; every other watched ship by least recently checked (never checked first),
    # so ships over the per-run bound are polled on a later run.
    others = sorted((m for m in names if m not in spiked), key=lambda m: checked.get(m, ""))
    order = [*spiked, *others]
    skipped += max(0, len(order) - AIS_TRACKS_PER_RUN)
    for mmsi in order[:AIS_TRACKS_PER_RUN]:
        name = names[mmsi]
        try:
            track = _get(session, f"{origin}/ships/{mmsi}/track/", ship_api_key,
                         {"start_date": (now-timedelta(hours=48)).date().isoformat(), "end_date": now.date().isoformat()})
            previous = desk.get("ais", mmsi) or {}
            if not track.get("positions") and previous.get("positions"):
                track = {"positions": previous["positions"]}
            flags = anomalies(track, chokepoints, now)
            saved = [{k: v for k, v in p.items() if k != "at"} for p in _positions(track)[-2:]]
            desk.put("ais", mmsi, {"name": name, "positions": saved, "checked_at": iso(now)},
                     expires_at=expiry[mmsi])
            for flag in flags:
                signals.append({"kind": f"ais_{flag}", "entity_id": f"v_mmsi_{mmsi}", "mmsi": mmsi,
                                "query": f'{name} vessel incident latest news', "first_seen": iso(now)})
        except (requests.RequestException, RuntimeError):
            LOG.warning("Track lookup unavailable for %s", mmsi)
    if skipped and on_notice:
        on_notice(f"AIS: {skipped} ship lookups skipped this run (limits {AIS_SHIPS_PER_CHOKEPOINT} per chokepoint, "
                  f"{AIS_TRACKS_PER_RUN} tracks per run).")
    return signals
