"""Durable signed desk state. Preview state is persisted in isolated namespaces."""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from tr_site import SiteError, form_encode

# Dispatches arrive every 30 minutes and GitHub's fallback schedule can run late; a stage whose interval
# has nearly passed is treated as due rather than waiting a whole extra cycle.
DUE_TOLERANCE = timedelta(minutes=30)
# Site limits (marine_radar_blog desk API): key <= 1024 characters, value <= 256 KiB; a list page holds
# at most 2000 rows / about 4 MiB and names the next page with `next`.
MAX_KEY_CHARS = 1024
MAX_VALUE_BYTES = 256 * 1024
MAX_LIST_PAGES = 50


class DeskValueTooLarge(SiteError):
    """One desk value is over the site's size limit (checked before sending, or HTTP 413). The caller
    skips that item; it is not an infrastructure failure."""


def desk_key(key):
    """Keys are often URLs; one over the site's limit is stored under its SHA-256 instead."""
    key = str(key)
    if len(key) <= MAX_KEY_CHARS:
        return key
    return 'sha256:' + hashlib.sha256(key.encode()).hexdigest()


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


class DeskClient:
    def __init__(self, site, dry=False):
        self.site, self.dry = site, dry

    def _ns(self, ns):
        return ('dry:' if self.dry else '') + ns

    def _response(self, response, what):
        self.site._check(response, what)
        if response.status_code != 200:
            raise SiteError(f'{what}: HTTP {response.status_code}', response.status_code)
        try:
            return response.json()
        except ValueError as exc:
            raise SiteError(f'{what}: invalid JSON') from exc

    def get(self, ns, key, default=None):
        path = '/api/trends/desk?' + form_encode([('ns', self._ns(ns)), ('key', desk_key(key))])
        response = self.site._send('GET', path)
        if response.status_code == 404:
            return default
        data = self._response(response, 'desk read')
        if 'value' not in data:
            raise SiteError('desk read: no value')
        return data['value']

    def list(self, ns):
        """Every live row of the namespace, following `next` cursors page by page (bounded)."""
        items, cursor = [], None
        for _ in range(MAX_LIST_PAGES):
            params = [('ns', self._ns(ns))] + ([('after', cursor)] if cursor else [])
            data = self._response(self.site._send('GET', '/api/trends/desk?' + form_encode(params)), 'desk list')
            if not isinstance(data.get('items'), list):
                raise SiteError('desk list: no items')
            items.extend(data['items'])
            cursor = data.get('next')
            if not cursor:
                return items
            if not isinstance(cursor, str):
                raise SiteError('desk list: invalid next cursor')
        raise SiteError(f'desk list: more than {MAX_LIST_PAGES} pages')

    def put(self, ns, key, value, expires_at=None):
        encode = lambda v: json.dumps({'ns': self._ns(ns), 'key': desk_key(key), 'value': v,
                                       'expiresAt': expires_at}, ensure_ascii=False).encode()
        body = encode(value)
        if len(body) > MAX_VALUE_BYTES and ns == 'event':
            from tr_events import bound_event
            body = encode(bound_event(value, MAX_VALUE_BYTES - 4096))
        if len(body) > MAX_VALUE_BYTES:
            raise DeskValueTooLarge(f'desk write: {ns} value over {MAX_VALUE_BYTES} bytes', 413)
        response = self.site._send('PUT', '/api/trends/desk', body, 'application/json')
        if response.status_code == 413:
            raise DeskValueTooLarge(f'desk write: {ns} value refused as too large', 413)
        return self._response(response, 'desk write')

    def delete(self, ns, key):
        path = '/api/trends/desk?' + form_encode([('ns', self._ns(ns)), ('key', desk_key(key))])
        return self._response(self.site._send('DELETE', path), 'desk delete')

    def _last(self, name):
        last = self.get('lastrun', name)
        return datetime.fromisoformat(last.replace('Z', '+00:00')) if last else None

    def due(self, name, interval_hours, now):
        """Due once the interval has passed, less DUE_TOLERANCE, so dispatch jitter (a late run followed by
        an on-time one) does not skip a whole cycle."""
        last = self._last(name)
        return not last or now - last >= timedelta(hours=interval_hours) - DUE_TOLERANCE

    def mark_success(self, name, now, interval_hours=None):
        """Record a run. With `interval_hours`, a run that came early within the tolerance records the
        scheduled time (previous + interval), so the stage never runs more often than once per interval."""
        stamp = now
        if interval_hours is not None:
            last = self._last(name)
            if last and now < last + timedelta(hours=interval_hours):
                stamp = last + timedelta(hours=interval_hours)
        self.put('lastrun', name, iso(stamp))
        return stamp
